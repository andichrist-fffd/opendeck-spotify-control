# Spotify Control for OpenDeck

An [OpenDeck](https://github.com/nekename/OpenDeck) plugin that controls the **local Spotify desktop client** on Linux.
Pure Python standard library – no pip packages, no Node.js.

## Actions

| Action | What it does |
|---|---|
| **Play / Pause** | Toggles playback. The key shows a big green play/pause symbol and, while a track is loaded, the album cover. |
| **Next / Previous** | Skips tracks. |
| **Now playing** | Shows title and artist; pressing it toggles play/pause. |
| **Add to playlist** | Adds the currently playing track to a playlist you pick in the key's settings. The key shows the playlist's cover. |
| **Volume up / down** | Changes Spotify's volume (step size configurable, default 5 %). |

Play/Pause, Next/Previous and Now playing work **without any account setup** (they use MPRIS over D-Bus).
*Add to playlist* and *Volume* use the Spotify Web API and need a one-time setup (see below).

## Requirements

- Linux, OpenDeck (native or Flatpak), the Spotify desktop client (native, Flatpak or Snap)
- `python3` and `gdbus` (both are part of the Flatpak runtime; on a normal system they are preinstalled)
- For *Add to playlist* and *Volume*: your own Spotify developer app (free to create)
  and a Spotify **Premium** account for the app owner – this is Spotify's rule for apps in development mode and may change.

## Installation

Download the release ZIP, unpack it and copy the folder `dev.placid.spotifycontrol.sdPlugin` into OpenDeck's plugin directory, then make sure `plugin.py` is executable and restart OpenDeck.

**Native OpenDeck**

```bash
mkdir -p ~/.config/opendeck/plugins
cp -r dev.placid.spotifycontrol.sdPlugin ~/.config/opendeck/plugins/
chmod +x ~/.config/opendeck/plugins/dev.placid.spotifycontrol.sdPlugin/plugin.py
```

**Flatpak OpenDeck**

```bash
P=~/.var/app/me.amankhanna.opendeck/config/opendeck/plugins
mkdir -p "$P"
cp -r dev.placid.spotifycontrol.sdPlugin "$P/"
chmod +x "$P/dev.placid.spotifycontrol.sdPlugin/plugin.py"
# allow the sandbox to talk to the media player over D-Bus (once):
flatpak override --user --talk-name='org.mpris.MediaPlayer2.*' me.amankhanna.opendeck
```

The Flatpak needs network access (default) for album covers and the Spotify Web API.

## Spotify setup (only for *Add to playlist* and *Volume*)

1. Open the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and create an app (API: *Web API*).
2. Add exactly this Redirect URI: `http://127.0.0.1:8898/callback`
3. In OpenDeck, open the settings of an *Add to playlist* or *Volume* key, paste the **Client ID** and click **Connect with Spotify**.
4. Approve the request in the browser. For *Add to playlist*, pick the target playlist in the key's settings.

The plugin uses the OAuth *PKCE* flow – no client secret is needed. Tokens are stored in
`~/.local/share/opendeck-spotifycontrol/config.json` (Flatpak: `~/.var/app/me.amankhanna.opendeck/data/opendeck-spotifycontrol/config.json`), file mode `600`.
Nothing is sent anywhere except to Spotify.

## Options

- **Play / Pause, Add to playlist:** *Show symbol over the cover* (experimental). Renders the green symbol on top of the cover using SVG. If a key stays blank, turn it off; the keys then show the plain cover with a text symbol.
- **Volume:** step size in percentage points.

## Troubleshooting

- Check that Spotify is running and reachable: `gdbus call --session --dest org.mpris.MediaPlayer2.spotify --object-path /org/mpris/MediaPlayer2 --method org.freedesktop.DBus.Properties.Get org.mpris.MediaPlayer2.Player PlaybackStatus`
  (inside the Flatpak: prefix with `flatpak run --command=sh me.amankhanna.opendeck -c '…'`).
- Plugin output ends up in OpenDeck's log directory (Flatpak: `~/.var/app/me.amankhanna.opendeck/data/opendeck/logs/`).
- A key flashes a warning: not connected to Spotify, no playlist chosen, no track playing, or no active Spotify device.
- Old key images after an update: reset the key image in OpenDeck.

## Limitations

- Spotify ignores volume changes via MPRIS, therefore volume goes through the Web API (Spotify Connect) and needs the setup above.
- Duplicate tracks in a playlist are not detected.
- The playlist cover is the one Spotify generates (or your custom cover); Spotify may take a moment to update it after adding a track.

## Disclaimer

This is an unofficial community project. It is not affiliated with, endorsed by or sponsored by Spotify AB or the OpenDeck project.
"Spotify" is a trademark of Spotify AB.

## License

[MIT](LICENSE)
