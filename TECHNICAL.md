# How Fake Webcam works

A walkthrough of the software, from the kernel device to the tray icon: what
runs, what talks to what, and why it's built this way. File paths are relative
to `app/src/radium226/fake_webcam/` unless they say otherwise.

- [The big picture](#the-big-picture)
- [Repository layout](#repository-layout)
- [Configuration and paths](#configuration-and-paths)
- [The daemon](#the-daemon)
- [Varlink: how clients talk to the daemon](#varlink-how-clients-talk-to-the-daemon)
- [The video pipeline](#the-video-pipeline)
- [Effects](#effects)
- [The fake microphone](#the-fake-microphone)
- [The clients: CLI and tray](#the-clients-cli-and-tray)
- [Logs](#logs)
- [System integration and packaging](#system-integration-and-packaging)
- [Development and tests](#development-and-tests)
- [Design choices, in short](#design-choices-in-short)

---

## The big picture

Fake Webcam gives video-call apps a camera and a microphone they think are real,
and puts you in control of what goes through them: your real camera, a frozen
frame, a loop of the last seconds, a video, effects (blurred or replaced
background, face swap, a smiley over your head...), your real microphone,
sounds and music.

Three programs, all from the same Python package (`fake-webcam`):

| Program               | What it does                                                                 |
| --------------------- | ---------------------------------------------------------------------------- |
| `fake-webcam daemon`  | Does all the work: video, effects, audio. Runs as a systemd user service.    |
| `fake-webcam tray`    | The tray icon and its popup. A client of the daemon.                         |
| `fake-webcam <cmd>`   | The CLI (`show`, `effects`, `mic`, `play`...). Also a client of the daemon.  |

```
                         ┌──────────── fake-webcam daemon ────────────┐
 real camera ──ffmpeg──▶ │  Pipeline (thread)                          │ ──ffmpeg──▶ /dev/video10 ──▶ Firefox, Meet...
 /dev/videoN             │    source → effects (Compositor) → writer   │            (v4l2loopback,
                         │                                             │             "Fake Webcam")
                         │  FakeMicrophone (asyncio)                   │
 real microphone ──────▶ │    PipeWire modules, loaded with pactl      │ ──────────▶ "Fake Microphone" ──▶ the apps
 sounds, music ──ffmpeg▶ │                                             │
                         │  Varlink server (asyncio, Unix socket)      │
                         └─────────────────────▲───────────────────────┘
                                               │ JSON over $XDG_RUNTIME_DIR/fake-webcam.sock
                                  ┌────────────┴────────────┐
                              fake-webcam tray         fake-webcam CLI
```

A few principles show up everywhere:

- **No root at runtime.** The kernel module (v4l2loopback) is loaded at boot by
  the package's config. Everything else is a user process: the daemon, PipeWire
  modules, ffmpeg.
- **The real devices are only used while an app uses the fake ones.** The real
  camera turns on when an app reads `/dev/video10`, and the real microphone is
  only forwarded when an app records from the fake one. Both are released a few
  seconds (`release_after`) after the last app stops.
- **ffmpeg does the media work.** Decoding the camera, videos and sounds,
  encoding to the loopback device, playing audio into PipeWire: all done by
  ffmpeg subprocesses. Python handles raw frames (NumPy arrays) in between.
- **Heavy effects are optional.** Background segmentation and face swap use ONNX
  models, downloaded on first use, which run on the GPU (CUDA) when there is
  one. Without the `gpu` extra, everything else still works.

---

## Repository layout

```
app/                                  the Python project (uv, src layout)
  pyproject.toml                      dependencies; the "gpu" extra (CuPy, ONNX Runtime)
  src/radium226/fake_webcam/          namespace package radium226.fake_webcam
    __main__.py, cli.py               the command line (click)
    config.py                         Paths (where things live) and Config (settings)
    daemon.py                         the daemon: startup, Varlink services, shutdown
    model.py                          the data both sides share (Source, Effects, Status...), as JSON
    client.py                         a typed client of the daemon (used by the CLI and the tray)
    systemd.py                        socket activation and sd_notify, without libsystemd
    logs.py                           structured logs (structlog)
    interfaces/*.varlink              the two Varlink interfaces (IDL), served as-is
    varlink/                          a small Varlink implementation (protocol, server, client)
    video/
      pipeline.py                     the heart: a thread writing frames at a steady rate
      sources.py                      what can be shown (camera, freeze, loop, video, image)
      ffmpeg.py                       ffmpeg processes reading and writing raw frames
      devices.py                      V4L2 devices: cameras, and who reads the loopback device
      frame.py                        frame helpers (letterbox, JPEG, placeholder)
    effects/
      compositor.py                   applies the effects to each frame
      models.py                       model downloads (checked) and ONNX Runtime sessions
      matting.py                      person segmentation (Robust Video Matting)
      face.py                         face detection, face swap, face parsing
      smiley.py                       the smiley over your head (head pose, ball rendering)
      background.py                   video backgrounds
      web_video.py                    videos from the web (yt-dlp)
    audio/
      microphone.py                   the fake microphone (PipeWire graph, playback)
      pulse.py                        a thin async wrapper around pactl
    ui/
      tray.py                         the tray icon and its menu
      popup.py                        the popup window (all controls)
      bridge.py                       between Qt's event loop and asyncio
      icons.py                        the tray icon, drawn
  tests/                              pytest (unit, and end-to-end against a real daemon)
arch/                                 the Arch Linux package: PKGBUILD, systemd units, module config
mise.toml, mise/tasks/                development tasks (mise)
```

---

## Configuration and paths

### Where things live (`config.py`, `Paths`)

By default, the XDG base directories:

| What                     | Where                                                         |
| ------------------------ | ------------------------------------------------------------- |
| The daemon's socket      | `$XDG_RUNTIME_DIR/fake-webcam.sock`                           |
| The configuration        | `~/.config/fake-webcam/config.toml`                           |
| Data                     | `~/.local/share/fake-webcam/`                                 |
| ...saved effects         | `…/effects.json`                                              |
| ...downloaded models     | `…/models/` (ONNX models, emoji pictures in `models/emoji/`)  |
| ...downloaded videos     | `…/videos/` (background videos from the web)                  |
| ...the soundboard        | `…/sounds/`                                                   |

Setting `FAKE_WEBCAM_HOME=/some/dir` puts everything under that one folder
instead (`run/fake-webcam.sock`, `config.toml`, `data/`). Development uses it to
keep a separate daemon in `.dev/` that never clashes with the installed one.

### Settings (`Config`)

A frozen dataclass whose fields are the settings, with their defaults. Read in
three layers, each overriding the previous one:

1. the defaults in the dataclass;
2. `config.toml` (unknown keys are an error, not silently ignored);
3. environment variables `FAKE_WEBCAM_<SETTING>` (e.g. `FAKE_WEBCAM_DEVICE`),
   parsed according to the field's type.

`fake-webcam daemon --device/--camera/--hwaccel` override on top.

The main settings: `device` (the loopback device, or `preview` for a window, or
`null` for nowhere), `camera` (empty: the first one found), `width`, `height`,
`fps`, `hwaccel` (ffmpeg's hardware decoding), `transition` (cross-fade
seconds), `gpu`, `release_after`, `loop_max_seconds`, and the audio ones
(`audio`, `audio_name`, `microphone`, `sounds_dir`, `sound_volume`, `monitor`,
`monitor_sink`). `fix_wireplumber` is for development (see
[below](#the-wireplumber-check)).

---

## The daemon

`daemon.py`, started by `fake-webcam daemon` (from `cli.py`, which loads the
`Config` and calls `daemon.run()` with asyncio).

### Threads and loops

The daemon mixes asyncio and threads, each for what it's good at:

- **The asyncio loop** (main thread): the Varlink server, the fake microphone
  (which only runs `pactl` and ffmpeg subprocesses), periodic checks.
- **The pipeline thread**: the video loop. It must keep a steady frame rate,
  whatever the event loop does.
- **ffmpeg reader threads**: one per running ffmpeg decoder, reading its stdout.
- **Short-lived threads** for slow, blocking calls made from Varlink methods:
  changing the source (spawns ffmpeg, reads files), changing effects (can
  download models). See `off_loop` below.

Changes can come from any thread (a camera failing in a reader thread, a model
download progressing in another). They all end up calling
`Notifier.changed()`, which is thread-safe (`call_soon_threadsafe`) and wakes up
every `Watch()` call (see [Varlink](#watch-streaming-status)).

### Startup, step by step (`daemon.run`)

1. **Log the configuration** (`daemon.starting`).
2. **Create the pipeline** and its **compositor** (the effects), with the
   notifier as their change callback. Nothing runs yet.
3. **Create the Varlink server** with two interfaces: `io.radium226.FakeWebcam`
   and `io.radium226.FakeMicrophone`. The microphone service starts in a
   "Starting" state: calls to it wait (up to 10 s) for the microphone to be
   attached.
4. **Get the socket.** From systemd, if started by socket activation
   (`systemd.listen_socket()` checks `LISTEN_PID`/`LISTEN_FDS` and takes fd 3);
   else bind it ourselves (`bind_socket()`, mode 0600 through the umask).
5. **Start the pipeline thread and the server.** Signal handlers for SIGINT and
   SIGTERM set a `stop` event.
6. **Wait for the first frame to be written** to the device (up to 5 s), then
   **tell systemd we're ready** (`READY=1`). This ordering matters: see
   [the WirePlumber problem](#why-the-daemon-starts-before-wireplumber).
7. **Restore the saved effects** (`effects.json`), in the background: it can
   take a while (loading models, downloading a video).
8. **Start the fake microphone** (PipeWire modules), attach it to its Varlink
   service, and give its "sounds" sink to the pipeline (videos play their sound
   there).
9. **Start the WirePlumber check** (only for a real device).
10. Wait for the `stop` event.

Shutdown reverses it: tell systemd `STOPPING=1`, cancel the server and the
tasks, stop the pipeline (closes the source, the camera, the writer, the
compositor and its background video), stop the microphone (kills players,
unloads every PipeWire module it loaded).

### The Varlink services (`FakeWebcamService`, `FakeMicrophoneService`)

Thin adapters: they validate parameters (`InvalidParameter`), call the pipeline
or the microphone, and turn exceptions into the interface's errors
(`FileNotFound`, `CameraNotFound`, `NothingToLoop`, `EffectsUnavailable`,
`NoFaceInPhoto`, `UnknownSmiley`, `DownloadFailed`, `MicrophoneNotFound`,
`PlaybackNotFound`, `SoundNotFound`, `Unavailable`).

`SetEffects` saves the effects to `effects.json` once applied, so that they
come back on the next start.

### `off_loop`: slow work that doesn't block stopping

`asyncio.to_thread` would be the obvious way to run blocking work from a
coroutine, but asyncio waits for those threads when the loop shuts down: a
450 MB model download on a slow network would hold the daemon's shutdown. So
`off_loop` runs the function in a daemon thread and settles a future when it's
done (and does nothing if the loop is gone by then).

### The WirePlumber check

`_check_visible()` runs `pw-dump` every 10 s and looks for the loopback device
among PipeWire's `Video/Source` nodes. If it's missing, apps using PipeWire's
camera portal (Firefox, browsers on Wayland) won't list the fake webcam: the
status gets a warning explaining how to fix it (restart WirePlumber). With
`fix_wireplumber = true` (development), the daemon restarts WirePlumber itself,
at most once a minute.

---

## Varlink: how clients talk to the daemon

[Varlink](https://varlink.org/) is a simple IPC protocol: JSON messages over a
Unix socket, each ended by a NUL byte, with interfaces described in a small IDL.
systemd uses it too, and `varlinkctl` can talk to any Varlink service:

```sh
varlinkctl introspect unix:$XDG_RUNTIME_DIR/fake-webcam.sock
varlinkctl call unix:$XDG_RUNTIME_DIR/fake-webcam.sock io.radium226.FakeWebcam.GetStatus '{}'
```

### The wire (`varlink/protocol.py`)

A call is `{"method": "io.radium226.FakeWebcam.Show", "parameters": {...}}`,
optionally with `"more": true` (stream replies) or `"oneway": true` (no reply).
A reply is `{"parameters": {...}}`, with `"continues": true` if more follow, or
an error: `{"error": "io.radium226.FakeWebcam.FileNotFound", "parameters": {...}}`.
Messages can be up to 16 MiB.

### The server (`varlink/server.py`)

A small asyncio server. An `Interface` is a name, its IDL text (served by
`org.varlink.service.GetInterfaceDescription`), and a dict of methods:

- a **coroutine** method returns its reply's parameters;
- an **async generator** method can stream: each `yield` is a reply. Called with
  `more`, every yield is sent (with `continues`); called without, only the first.

The server also implements `org.varlink.service` (`GetInfo`,
`GetInterfaceDescription`), required by the spec. Calls on a connection are
answered one at a time, in order. A method raising `VarlinkError` sends that
error; any other exception is logged with its traceback and sent as
`<interface>.InternalError`. Each connection's log lines carry a connection
number, the method, and who's on the other end (process name and pid, read with
`SO_PEERCRED`).

### The interfaces (`interfaces/*.varlink`)

The IDL files are the reference for the API, with every type, method and error
documented. In short:

- `io.radium226.FakeWebcam`: `GetStatus`, `Watch`, `Show(source)`,
  `SetEffects(effects)`, `ListCameras`, `SetCamera(path)`.
- `io.radium226.FakeMicrophone`: `GetStatus`, `Watch`, `ListMicrophones`,
  `SetMicrophone`, `SetMuted`, `SetVolume`, `SetMonitor`, `Play`, `Stop`,
  `ListSounds`, `PlaySound`.

`model.py` mirrors these types as frozen dataclasses (`Source`, `Effects`,
`Status`, `MicrophoneStatus`...), each with `to_json`/`from_json` (camelCase on
the wire, optional fields left out when unset). Validation lives in their
`__post_init__` (an image background needs an image, `blur` is 1 to 100...), so
both sides reject the same things.

### Watch: streaming status

`Watch()` is an async generator: it yields the current status, then waits on a
queue that `Notifier.changed()` fills, computes the status again, and yields it
only if it differs from the last one sent. The queue holds at most one item, so
a burst of changes (a download reporting progress) collapses into one update.
Clients keep a dedicated connection open for each `Watch`.

### The client (`varlink/client.py`, `client.py`)

`varlink.Client` sends calls and reads replies (`call()` and `call_more()` for
streams), one call at a time per connection. `FakeWebcamClient` wraps it with
typed methods (`show()`, `set_effects()`, `watch()`...), and
`client.microphone` with the microphone's. Both the CLI and the tray use it.

---

## The video pipeline

`video/pipeline.py`: one thread that, at each tick, takes a frame from the
current source, applies the effects, and writes it to the device.

### The tick loop (`Pipeline._run`, `_tick`)

```
every 1/fps second (or 1/2 s when nobody watches):
    every second: who reads the device? (scan /proc)
    active = someone reads it, or someone did less than release_after ago
    if the source has finished (a video played once): back to the camera
    open the real camera if (active and the source needs it), else close it
    frame = source.frame(latest camera frame)   (None: keep the last one)
    if active: frame = compositor.apply(frame)  (else pause the effects' own work)
    cross-fade from the previous source, if switching
    write the frame
```

It ticks on a fixed schedule (`next_tick += 1/fps`). When it falls more than a
second behind (suspend, debugger) it doesn't try to catch up. Every minute
while active, and whenever activity changes, it logs its frame rate, how long
frames take (average and worst), how many were late, and the effects' share
(`pipeline.stats`).

The **pipeline always writes**, even when idle (at 2 fps, with the camera off):
a v4l2loopback device with `exclusive_caps=1` only presents itself as a capture
device while something writes to it, and apps would lose the camera otherwise.

### Who's watching (`devices.readers`)

There's no notification when a process opens `/dev/video10`. So once a second,
the pipeline scans `/proc/*/fd` for links to the device, leaving out our own
process and our ffmpeg writer. Each change is logged with the reader's process
name (`reader.opened process=firefox`). The `preview` and `null` devices are
always "active".

### The real camera (`sources.CameraFeed`)

An ffmpeg process reading the V4L2 device and writing raw BGR frames (the
pipeline's size) to its stdout, read by a thread that keeps the latest frame.
It first asks the camera for MJPEG at our size and frame rate (what USB cameras
do best); if ffmpeg gets no frame that way, it retries letting ffmpeg pick the
format. If the camera fails for good, the pipeline shows a placeholder frame
with the error, rather than retrying in a loop, until asked for something else.

Each camera frame also goes to a `Recorder`: the last `loop_max_seconds` (30 s)
of camera, as JPEG (raw 720p is ~80 MB a second), for `show loop`.

Cameras are found by querying every `/dev/videoN` with the `VIDIOC_QUERYCAP`
ioctl (`devices.py`), opened non-blocking so that the camera doesn't start (no
LED). Loopback devices and devices that can't capture are left out.

### Sources (`video/sources.py`)

What the fake webcam shows. Each has `frame(camera_frame)`, `close()`, and says
whether it needs the camera.

| Source         | Shows                                                                        |
| -------------- | ---------------------------------------------------------------------------- |
| `CameraSource` | the latest camera frame                                                      |
| `StillSource`  | always the same frame: `freeze` (the last frame shown) or `image`            |
| `LoopSource`   | the recorded seconds, forward then backward (ping-pong: no visible jump)    |
| `VideoSource`  | a video file, decoded by ffmpeg at its real speed (`-re`), looped or once   |

A video's sound plays into the fake microphone, from the same ffmpeg process as
its frames (an extra output to the PulseAudio sink), so sound and picture share
one clock. Played once, the video sets `finished`, and the pipeline goes back to
the camera. Images and videos are letterboxed to the pipeline's size.

Changing the source (`Pipeline.show`) builds the new source outside the lock
(it can be slow), swaps it in, starts a cross-fade from the last frame written
(`transition`, 0.3 s), resets the effects' tracking (a cut), and closes the old
source.

### Writers (`video/ffmpeg.py`)

- `FrameWriter.v4l2`: ffmpeg reading raw BGR frames on stdin and writing YUV
  4:2:0 to the loopback device.
- `FrameWriter.preview`: ffplay, in a window (without the kernel module).
- `NullWriter`: discards frames (tests).

If the writer dies, the pipeline starts a new one at the next frame.

---

## Effects

`effects/compositor.py`. The `Compositor` holds the current `Effects` and
whatever they need (models, images, videos), and applies them to each frame.

### Order of operations (`Compositor.apply`)

Only frames showing the person (camera, freeze, loop) get the person effects;
a video or an image only gets the banner.

```
1. face swap                (your face → the one in the photo)
2. background               (blur, image or video, behind the person)
3. smiley                   (over the background: all of it shows, even past your hair)
4. mirror                   (flip left and right)
5. banner                   (text at the bottom: on every source)
```

### Changing effects (`Compositor.set_effects`)

Runs in a thread (`off_loop`), one change at a time (a lock: models load once,
even if asked twice). Everything that can fail is done **before** swapping the
new effects in: reading the background image, checking the video, downloading
and loading models, reading the face photo, getting the smiley picture. So a
failed change leaves the previous effects running. Models are only loaded when
an effect first needs them, and kept afterwards.

While it works, `compositor.loading` says what's happening ("Downloading
hyperswap_1a_256.onnx: 120 / 384 MB", "Loading the face swap…", "Downloading the
video: 42%"). Every change of it notifies watchers, so the tray and
`fake-webcam status` show the progress.

The frame loop and the changes share a lock, held only to read the current
effects (and for the face swap, during the swap: its photo can't change
mid-frame).

### Models (`effects/models.py`)

Each model is a `Model(name, url, sha256, megabytes)`. `ensure()` downloads it
the first time to a temporary file, checks its SHA-256, and moves it into place
(so a half-downloaded model is never used). Leftover `.part` files from a
daemon stopped mid-download are removed once stale. `session()` creates an ONNX
Runtime session on CUDA when asked and available (memory allocated as needed,
not in doubling chunks: laptop GPUs are small and several models share them),
else on the CPU.

| Model                         | Used for                             | Size   | Source                        |
| ----------------------------- | ------------------------------------ | ------ | ----------------------------- |
| RVM (MobileNetV3)             | person segmentation                  | 15 MB  | Robust Video Matting          |
| YuNet                         | face detection, 5 landmarks          | 1 MB   | OpenCV zoo                    |
| ArcFace (w600k r50)           | the identity of the face in a photo  | 166 MB | InsightFace (via FaceFusion)  |
| HyperSwap 1a 256              | face swap (default)                  | 384 MB | FaceFusion                    |
| inswapper 128 (fp16, and fp32)| face swap                            | 265 MB | InsightFace (via FaceFusion)  |
| BiSeNet (ResNet-18)           | face parsing (skin, lips...)         | 51 MB  | FaceFusion                    |

The licenses differ (GPL, MIT, non-commercial for InsightFace's): see the
comments in `models.py`.

### CPU or GPU

The blending of person and background runs with **CuPy** on the GPU when it can,
else with NumPy: CuPy has NumPy's API, so it's the same code with `xp` standing
for either module (`_array_module` probes CUDA once, kernel compilation
included). The models run with ONNX Runtime on CUDA when available. The status
reports where effects run (`effectsDevice`) and how long they take per frame
(`frameTime`, smoothed).

### Background (`matting.py`, `compositor.py`, `background.py`, `web_video.py`)

**Who's the person.** Robust Video Matting gives, for each pixel, how much it's
the person (an alpha matte, 0 to 1). It's made for video: it carries a
recurrent memory from frame to frame, which keeps the matte steady. That memory
is reset on every cut (new source, camera reopened). The frame is blended:
`person × alpha + background × (1 − alpha)`.

**What's behind:**

- **blur**: the frame itself, blurred cheaply (scaled down 4×, Gaussian blur,
  scaled back up);
- **image**: read once, scaled to cover the frame (cropping what's over);
- **video** (`BackgroundVideo`): an ffmpeg process decoding the file at its real
  speed, scaled to cover the frame, without sound, looped (`-stream_loop -1`)
  or played once (then its last frame stays). It only runs while it's needed:
  the compositor pauses it when no app watches or when the source isn't the
  person, and the next frame asked starts it again. Until its first frame
  arrives, the background is blurred. It's checked (a file, with a video
  stream, via `ffprobe`) when set, not when it starts;
- **a video from the web** (`web_video.py`): `backgroundVideo` can be an
  `http(s)://` address. It's downloaded once with **yt-dlp** (video only, no
  taller than the webcam's frame), named after a hash of the address in
  `data/videos/`, then played like a file. Downloaded rather than streamed: a
  loop would download it again and again, a stream's address expires, and the
  file lets the daemon restart with it offline. yt-dlp's progress (a template
  printing the percentage) feeds `compositor.loading`.

### Face swap (`face.py`)

Swaps your face with the one in a photo (a younger you, say), keeping your
expression, pose and lighting.

**Once, when the photo is chosen:** YuNet finds the face and its 5 landmarks;
ArcFace computes its identity (a 512-number embedding); the swapper turns it
into its own latent form.

**On each frame:**

1. **Find the face.** YuNet, on the frame scaled down to 640 px wide, every 2nd
   frame (`DETECT_EVERY`). The landmarks are smoothed (`SMOOTHING`, 0.6 of the
   new ones) for steadiness, and the last face is kept for up to 8 frames
   (`HOLD_FRAMES`) when it's not found (a blink, motion blur), so that your real
   face doesn't flash through.
2. **Align.** A similarity transform (rotation, scale, translation, estimated
   with `estimateAffinePartial2D`) maps the 5 landmarks onto the template the
   model was trained with, and the face is cropped to the model's size.
3. **Swap.** The model redraws the crop with the photo's identity:
   - **HyperSwap** (default): 256×256, sharper, about as fast; it also gives its
     own face mask. Its input format (template, value range) was checked by
     swapping a face with its own identity and measuring how close the result is.
   - **inswapper**: 128×128, half precision (2.4× faster on the GPU); some
     identities overflow it (all NaN), and only for those, the full-precision
     model is used. A frame that still fails shows the real face rather than
     broken pixels.
4. **Mask.** Where the swapped face shows: with the face parser (BiSeNet, CUDA
   only: too slow on the CPU), exactly your face's skin, brows, eyes, nose and
   lips, eroded a bit and softened, so that the seam falls on your skin and hair,
   ears, glasses and hands in front stay real; the swapped face's colors are
   matched to your real ones there (mean and spread, in Lab). Without the
   parser, HyperSwap's own mask, or a soft square.
5. **Real mouth** (`mouth`, 0 to 100): your real lips can show through the
   swapped face, for speech that looks right. The parser gives the exact lips
   and mouth (dilated, softened); without it, an ellipse from the mouth corners.
6. **Paste back.** The crop is warped back with the inverse transform, only
   over the face's bounding box, and blended with the mask.

### Smiley (`smiley.py`)

A smiley over your head, as a ball that turns as your head does (yaw, pitch and
roll).

1. **The face's 5 landmarks** (YuNet, smoothed, every 2nd frame, like the face
   swap; the last pose is held for about a second when the face is lost).
2. **The head's pose in 3D.** `solvePnP` (SQPnP) matches the landmarks with an
   average face in millimetres, for a typical webcam's focal length: it gives
   the head's rotation and position. The rotation is smoothed too (averaged with
   the previous one, then made a proper rotation again with an SVD).
3. **The ball.** Its center is in the middle of the head (behind the nose), its
   radius covers the whole head. Projected, it's a disc. For each pixel of that
   disc, the point of the ball it shows is turned back into the head's frame:
   its x and y say where it is in the picture, painted on the ball's front half;
   the back half takes the color of the picture's edge. It's lit from the camera
   (edges a bit darker), with a soft edge.
4. **Fast enough on the CPU.** The mapping is smooth, so it's worked out every
   2 pixels and scaled up; the blending is done with OpenCV on a few large
   arrays. About 3 ms per 720p frame at a normal distance, 9 ms for a head that
   fills the frame.

The smiley is an emoji, whose picture comes from Noto Emoji (downloaded once,
per emoji, into `models/emoji/`), or an image file. Pictures are cropped to
their drawing, made square, and premultiplied by their alpha (no dark fringe
when sampled between pixels).

### Mirror and banner

The mirror flips the frame left to right. The banner darkens the bottom of the
frame and writes the text in it, centered (`cv2.putText`); it applies to every
source.

---

## The fake microphone

`audio/microphone.py`. The fake microphone is a small graph of PipeWire nodes,
created by loading PulseAudio-compatible modules into PipeWire (with `pactl`,
through `audio/pulse.py`):

```
real microphone ──(loopback)──────────────────▶ fake-webcam-mix ──(remap)──▶ fake-webcam-mic
                                                  (null sink,                 "Fake Microphone":
sounds, music, video ──▶ fake-webcam-sounds ─────▶ hidden)                    what apps record
                         (null sink, hidden)  │
                                              └──(loopback)──▶ your headphones ("monitor")
```

- `{name}-mix`: a hidden null sink where everything is mixed;
- `{name}-mic`: a source remapped from the mix's monitor. That's what apps see
  as "Fake Microphone";
- `{name}-sounds`: a hidden null sink where everything we play goes. A loopback
  sends it to the mix; with `monitor` on, another loopback sends it to your
  headphones, so you hear what you play (but not your own voice).

### The real microphone, only when needed

Every second, `_update()` lists PipeWire's source outputs (streams recording
from a source), keeps those recording from the fake microphone (leaving out
level meters, like pavucontrol's), and decides whether the real microphone must
be forwarded: there's a real microphone, it's not muted, no sound plays in
"replace" mode, and some app records (or did, less than `release_after` ago).
Forwarding is a `module-loopback` from the real microphone to the mix, loaded
and unloaded as needed. **Muting closes it**: the real microphone isn't just
silenced, it's not captured at all.

**Never another microphone than the chosen one.** If a loopback's source
disappears, PipeWire would capture from the default source instead. So the
loopback is loaded with `node.dont-fallback=true`, and once loaded, we check
which source it really captures from; if it's not the chosen one, it's closed
and an error is reported.

The volume of the real microphone is the volume of the loopback's stream.

### Playing into the microphone

`play()` runs an ffmpeg process decoding the file at its real speed, with a
volume filter, to the `{name}-sounds` sink (`-f pulse`), looped or not.
`replace` mode closes the real microphone while it plays. Each playback gets an
id (to stop it); when it ends, the real microphone is reconsidered. The
soundboard is a folder of audio files (`data/sounds/`), each playable by name.

### Cleaning up

On start, modules of ours left by a daemon that didn't stop cleanly are found
(by their arguments) and unloaded. On stop, everything we loaded is unloaded, in
reverse order.

---

## The clients: CLI and tray

### The CLI (`cli.py`)

A click application. `daemon` and `tray` run the services; every other command
connects to the daemon's socket, makes a call, and prints the result
(`run_client`). Varlink errors become readable messages
(`FileNotFound: path=/x.png`). `status --watch` keeps two `Watch` calls open
(webcam and microphone) and prints the status at each change.

`effects` only changes what's given: it reads the current effects, applies the
options with `dataclasses.replace`, and sends the result. `--background` takes a
file or a web address and decides what it is (an image if OpenCV can read it,
else a video; GIFs are videos). Relative paths are made absolute, since the
daemon runs elsewhere.

### The tray (`ui/`)

A PySide6 (Qt) application: an icon in the panel (StatusNotifierItem: waybar,
KDE...), a context menu with quick actions, and a popup with all the controls.

**The bridge** (`bridge.py`): Qt has its own event loop, the Varlink client is
asyncio. The bridge runs an asyncio loop in a thread; it watches the daemon
(both `Watch` calls, reconnecting every 2 s when the daemon is gone or
restarts) and reports through Qt signals, which Qt delivers in the UI thread.
Actions from the UI (`bridge.do(lambda client: ...)`) run on that loop with a
fresh connection; failures come back as a `failed` signal (shown in the popup,
or as a notification).

**The icon** (`icons.py`) is drawn, not loaded: a camera whose color says what
the fake webcam shows (green: the camera; orange: something else; red: an error
or a warning; grey: no daemon), with a red dot when the microphone is muted and
a blue one while a sound plays.

**The popup** (`popup.py`) is rebuilt from every status: what's shown, the
camera, the effects (background, blur, mirror, banner, face swap, smiley...),
the microphone and the soundboard. Sliders aren't updated while dragged, the
banner's text field isn't while it has focus, and a value the daemon uses but
the popup doesn't list (a camera that's gone, a smiley from the CLI) is added
to its list. It has a fixed size, so that tiling window managers (sway) float
it.

---

## Logs

`logs.py`. Everything logs **events with values** (structlog), not sentences:
`camera.opening path=/dev/video4 size=1280x720`, `reader.opened process=firefox`,
`pipeline.stats fps=30.0 frame_ms=38.2`. Library logs (standard `logging`) go
through the same renderer. The output adapts: colored and aligned in a terminal,
plain under systemd (the journal adds timestamps), or one JSON object per line
with `--log-format json`.

The services log what they do at INFO (`-vv` adds DEBUG: every Varlink call,
ffmpeg command lines, `pactl` calls). Things that take time are logged with
their duration (`logs.timed`: `effects.set ms=812.4`, or `….failed`). Events
that would repeat every frame are logged when they start and stop, or counted
(a face swap failing is logged the 1st time, then every 100th).

---

## System integration and packaging

### The loopback device

[v4l2loopback](https://github.com/umlaeute/v4l2loopback) is a kernel module that
creates video devices: what one process writes, others read as a camera. The
package loads it at boot (`modules-load.d`) with these options (`modprobe.d`):

```
devices=1 video_nr=10 card_label="Fake Webcam" exclusive_caps=1
```

`exclusive_caps=1` makes the device present itself as a capture device only
while something writes to it, which browsers need to list it as a camera. That
setting has a consequence, below.

### Why the daemon starts before WirePlumber

WirePlumber (PipeWire's session manager) decides **once**, when it first sees
`/dev/video10`, whether it's a camera, and with `exclusive_caps=1` it's one
only if something writes to it at that moment. So the systemd unit orders the
daemon `Before=wireplumber.service`, with `Type=notify`: the daemon says it's
ready (`READY=1`) only once its first frame is written, and only then does
WirePlumber start and look. If WirePlumber missed it anyway, the daemon's
periodic check says so (see [the WirePlumber check](#the-wireplumber-check)).

### systemd user units (`arch/`)

- `fake-webcam.socket`: listens on `%t/fake-webcam.sock` (mode 0600). A client
  connecting starts the daemon if it isn't running (socket activation).
- `fake-webcam.service`: the daemon (`Type=notify`, restarted on failure).
- `fake-webcam-tray.service`: the tray, part of `graphical-session.target`.
- `fake-webcam-tray.desktop`: the tray in application launchers.

### The Arch package (`arch/PKGBUILD`)

Built from the local tree, not from a release: `uv build` makes a wheel of
`app/`, installed with `python-installer`, plus the units and module config.
Dependencies are Arch packages (python, opencv, pyside6, ffmpeg, pipewire,
v4l2loopback-dkms...); the GPU effects (CuPy, ONNX Runtime with CUDA) and yt-dlp
are optional.

---

## Development and tests

### mise

Every development task goes through [mise](https://mise.jdx.dev/) (`mise tasks`
lists them): `sync` (dependencies, `-- --extra gpu` for CUDA), `test`, `lint`,
`fmt`, `daemon`, `tray`, `cli`, `module:load`/`module:unload` (v4l2loopback by
hand, with the package's options), `arch:build`/`arch:install`. `mise.toml` sets
`FAKE_WEBCAM_HOME=.dev`, so that the development daemon keeps its socket,
config and data in the repository, apart from the installed one, and names its
microphone `fake-webcam-dev`.

`mise run dev` (`mise/tasks/dev`) runs a daemon and the tray together: it loads
the kernel module if needed (else writes to a preview window), asks which camera
to use when there are several, lets the daemon restart WirePlumber when needed,
and stops the daemon when the tray exits (Ctrl+C).

### Tests (`app/tests/`)

pytest, with pytest-asyncio. Three kinds:

- **Unit tests** of the pieces: the Varlink protocol and server, logs,
  `off_loop`, face alignment and masks, head pose and ball rendering, web video
  downloads...
- **Effects** on synthetic frames (gradients, noise) and generated videos
  (ffmpeg's `lavfi` sources). Models are downloaded once, into
  `~/.cache/fake-webcam-tests/`, and shared by all test runs. Some tests check
  CUDA against the CPU and are skipped without a GPU.
- **End to end**: `conftest.py` starts a real daemon in a subprocess, in a
  temporary `FAKE_WEBCAM_HOME`, writing to the `null` device, with a camera that
  doesn't exist (tests must never turn on a real camera) and without audio. The
  microphone tests (`test_microphone.py`) start their own daemon with audio, on
  the real PipeWire (skipped without it), with their own device names and null
  sinks standing for the real microphone and your headphones. The tray's popup
  is tested off-screen (`QT_QPA_PLATFORM=offscreen`) against a real daemon.

External tools are faked where needed: a fake `yt-dlp` script on the `PATH` for
web videos, a fake list of PipeWire cameras for the WirePlumber check.

---

## Design choices, in short

| Choice                                   | Why                                                                                    |
| ---------------------------------------- | -------------------------------------------------------------------------------------- |
| A daemon, and thin clients               | The camera and the microphone outlive any window; the CLI and the tray share one state. |
| Varlink over a Unix socket               | Simple (JSON), introspectable (`varlinkctl`), systemd's own IPC; socket activation.    |
| Our own small Varlink implementation     | A few hundred lines, asyncio-native, streaming as async generators.                    |
| ffmpeg subprocesses                      | Every format and device, hardware decoding, audio and video in sync, robust.           |
| A pipeline thread at a fixed rate        | Apps expect a steady stream; the event loop can be busy.                               |
| Real devices only while in use           | Privacy (no camera LED, no microphone open for nothing), and resources.               |
| PipeWire modules through `pactl`         | No compiled bindings; works with PipeWire's PulseAudio compatibility.                  |
| Models downloaded on first use, checked  | A small package; only what's used is downloaded; never a corrupted model.              |
| CuPy/NumPy behind `xp`                   | One code path for the GPU and the CPU.                                                 |
| Effects changed off the frame loop       | Loading a model or a video never freezes the webcam; a failed change changes nothing.  |
| Structured logs                          | "What did it do, and how long did it take": greppable, and JSON when needed.           |
| No root at runtime                       | Only the kernel module needs root, once, at boot.                                      |
