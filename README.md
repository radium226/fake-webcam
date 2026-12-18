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
fake-webcam mic mute                  # close the real microphone
fake-webcam play music.mp3 --replace  # music instead of your voice
fake-webcam sound play airhorn        # the soundboard: ~/.local/share/fake-webcam/sounds/
fake-webcam stop                      # stop all sounds
```

The daemon speaks [Varlink](https://varlink.org/): `varlinkctl introspect unix:$XDG_RUNTIME_DIR/fake-webcam.sock`.

## Layout

* `app/`: the Python project (uv, src layout, namespace package `radium226.fake_webcam`)
* `arch/`: the Arch Linux package (v4l2loopback config, systemd user units, desktop entry)

## Development

Everything goes through [mise](https://mise.jdx.dev/): `mise tasks` lists what's available.

```sh
mise run sync          # install dependencies
mise run module:load   # load v4l2loopback (/dev/video10, "Fake Webcam")
mise run dev           # daemon + client, all state in .dev/ (asks for the camera)
mise run arch:install  # build & install the Arch package
```
