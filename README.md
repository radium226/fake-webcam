# Fake Webcam

> [!IMPORTANT]
> If you're watching this page from [the repo in GitHub](https://github.com/radium226/fake-webcam), please note it's only a read-only mirror from [the repo in SourceHut](https://git.sr.ht/~radium226/fake-webcam). 
> You can follow the tickets in [this tracker](https://todo.sr.ht/~radium226/fake-webcam).

## Usage

Pick **Fake Webcam** as the camera and **Fake Microphone** as the microphone in your
video-call app. Your real camera and microphone are only used while an app reads them.

```sh
fake-webcam status --watch            # what's shown, what's heard
fake-webcam show loop -s 5            # the last 5 seconds of camera, back and forth
fake-webcam show freeze               # the current frame, frozen
fake-webcam show video talk.mp4       # a video (its sound goes to the microphone)
fake-webcam show camera               # back to the real camera
fake-webcam effects --blur            # blur your background (--background IMG, --mirror, --text BRB)
fake-webcam effects --background beach.mp4  # a video behind you, looped (--no-loop: once), or an image
fake-webcam effects --background https://youtu.be/…  # a YouTube video (downloaded once, with yt-dlp)
fake-webcam effects --face young.jpg  # swap your face with the one in the photo (--no-face)
fake-webcam effects --mouth 80        # let your real lips show through the swapped face
fake-webcam effects --smiley 😎        # a smiley over your head, turning with it (or an image)
fake-webcam mic mute                  # close the real microphone
fake-webcam play music.mp3 --replace  # music instead of your voice
fake-webcam sound play airhorn        # the soundboard: ~/.local/share/fake-webcam/sounds/
fake-webcam stop                      # stop all sounds
```

### Tray

`fake-webcam tray` puts an icon in the panel (waybar's `tray` module, KDE...): click it for
the popup, right-click for the quick actions. Its colour says what the webcam shows (green:
the camera, orange: something else, red: an error, grey: no daemon), a red dot that the
microphone is muted, a blue one that a sound plays.

To start it with the session: `systemctl --user enable --now fake-webcam-tray.service`
(needs `graphical-session.target`, e.g. sway started with `systemctl --user` integration),
or `exec fake-webcam tray` in your sway config.

The daemon speaks [Varlink](https://varlink.org/): `varlinkctl introspect unix:$XDG_RUNTIME_DIR/fake-webcam.sock`.

### Logs

The daemon and the tray log what they do, as events with values (`camera.opening
path=/dev/video4`, `reader.opened process=firefox`, `microphone.listeners apps=[...]`,
`pipeline.stats fps=30.0 frame_ms=38.2`...):

```sh
journalctl --user -fu fake-webcam                     # the daemon
fake-webcam -vv daemon                                # with debug events (every call, ffmpeg command...)
FAKE_WEBCAM_LOG_FORMAT=json fake-webcam daemon        # one JSON object per line (or --log-format json)
```

## Layout

* `app/`: the Python project (uv, src layout, namespace package `radium226.fake_webcam`)
* `arch/`: the Arch Linux package (v4l2loopback config, systemd user units, desktop entry)

## Development

Everything goes through [mise](https://mise.jdx.dev/): `mise tasks` lists what's available.

```sh
mise run sync          # install dependencies (`mise run sync -- --extra gpu` for CUDA effects)
mise run module:load   # load v4l2loopback (/dev/video10, "Fake Webcam")
mise run dev           # daemon + tray, all state in .dev/ (asks for the camera)
mise run arch:install  # build & install the Arch package
```
