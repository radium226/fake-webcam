# Fake Webcam

> [!IMPORTANT]
> If you're watching this page from [the repo in GitHub](https://github.com/radium226/fake-webcam), please note it's only a read-only mirror from [the repo in SourceHut](https://git.sr.ht/~radium226/fake-webcam). 
> You can follow the tickets in [this tracker](https://todo.sr.ht/~radium226/fake-webcam).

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
