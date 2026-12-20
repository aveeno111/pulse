<div align="center">

<img src="static/icon.png" width="96" alt="Pulse icon" />

# Pulse

**A sleek, local YouTube & YouTube Music downloader with suggestions from the YouTube Music algorithm.**

Paste a link, pick MP3 / M4A / MP4, done. Pulse also shows trending charts for 69 countries,
builds "because you downloaded…" radios, and (if you connect your account) your own Quick Picks and playlists.

<img src="docs/screenshots/download-dark.jpg" alt="Pulse: the Download page with the downloads dashboard" width="100%" />

</div>

## Features

- **Download anything**: YouTube, YouTube Music, Shorts and playlist links, saved as MP3 (192k or 320k), M4A or MP4 (up to 4K). Audio files get cover art and tags built in.
- **Song links copied from a playlist** (like your Liked Music) get just that song, with an option to open the whole playlist instead.
- **10-second previews**: tap the play button on any suggestion, search result, chart song or playlist song to hear its most replayed part (usually the chorus). Songs get ready while you point at them, so most previews start instantly. Set how loud they play with the volume slider in the sidebar.
- **Saved for later**: star any song to keep it on the Saved page, then preview it, download it, or download everything you saved at once.
- **Paste many links at once**, or drag a link from your browser onto the page.
- **Downloads dashboard**: total downloads, library size, listening time, free space, a 14-day chart, formats and top artists.
- **Search** YouTube Music and download in one click, with **trending charts** (Trending 20, today's Top 100 and trending artists) for 69 countries, plus your recent searches.
- **For You**: YouTube Music radios built from what you've downloaded. Connect your account to get your real Quick Picks, mixes and "because you played…" radios.
- **Several YouTube Music accounts**: add more with **+** and switch between them in one click, without signing in again.
- **Your playlists**: once connected, open any YouTube Music playlist (Liked Music included) and download single songs or the whole thing. Songs you already have are skipped.
- **Library**: play downloads in the app, show them in Finder, and choose where new downloads are saved.
- **Light and dark mode**, or match your Mac.

## Screenshots

> These use a demo library and no connected account.

| | |
|:-:|:-:|
| **For You**: radios from what you've downloaded | **Search**: trending charts for 69 countries |
| <img src="docs/screenshots/foryou-dark.jpg" alt="For You page" /> | <img src="docs/screenshots/search-light.jpg" alt="Search page with trending charts" /> |
| **A song link copied from a playlist** | **Playlists**: pick songs or download them all |
| <img src="docs/screenshots/song-from-playlist.jpg" alt="Song picked out of a playlist link" /> | <img src="docs/screenshots/playlist-light.jpg" alt="Playlist page" /> |
| **Library** | **Light mode** |
| <img src="docs/screenshots/library-dark.jpg" alt="Library page" /> | <img src="docs/screenshots/download-light.jpg" alt="Download page in light mode" /> |

<details>
<summary>More screenshots (each page in the other theme)</summary>

| Dark | Light |
|:-:|:-:|
| <img src="docs/screenshots/search-dark.jpg" alt="Search, dark" /> | <img src="docs/screenshots/foryou-light.jpg" alt="For You, light" /> |
| <img src="docs/screenshots/playlist-dark.jpg" alt="Playlist, dark" /> | <img src="docs/screenshots/library-light.jpg" alt="Library, light" /> |

</details>

## Download

**[⬇ Download Pulse.zip](https://github.com/aveeno111/pulse/releases/latest/download/Pulse.zip)** (macOS) · [all releases](https://github.com/aveeno111/pulse/releases)

**You need:** Python 3.10+ and [ffmpeg](https://ffmpeg.org). With [Homebrew](https://brew.sh): `brew install python ffmpeg node` (Node.js is optional but helps yt-dlp with some videos).

1. Unzip it and move the **Pulse** folder into your home folder, so it's at `~/Pulse`.
2. Pulse isn't signed with an Apple developer ID, so macOS blocks it the first time. Run this once in Terminal to allow it:
   ```bash
   xattr -dr com.apple.quarantine ~/Pulse
   ```
   Or right-click **Pulse.app**, choose **Open**, then click **Open** again.
3. Double-click **Pulse.app**. The first time, a Terminal window sets Pulse up (about a minute), then Pulse opens.

## Getting started from source

Pulse is built for macOS (the server is plain Python, so it also runs elsewhere with `python server.py`).

```bash
git clone https://github.com/aveeno111/pulse.git ~/Pulse
```

```bash
cd ~/Pulse && ./run.sh
```

The first run sets everything up (about a minute) and opens Pulse at <http://localhost:8765>. After that:

- **Pulse.app** (in the folder; drag a copy to your Desktop or Dock) starts Pulse quietly in the background and opens it in its own window. It expects the folder at `~/Pulse`.
- **Start Pulse.command** does the same in a Terminal window.
- **⏻ Quit Pulse** in the sidebar closes the window and stops Pulse.

Run Pulse from the Mac's own Terminal or Pulse.app, not from a terminal inside another app (VS Code, etc.): macOS then blocks reading your browser's sign-in.

## Connecting YouTube Music (optional)

Click **Connect**, then the browser you're signed in to YouTube with (Chrome, Safari, Firefox, Edge, Brave…).

- **Chrome / Edge / Brave:** macOS asks once to let Pulse use "Chrome Safe Storage". Enter your Mac password and click **Always Allow**. The first time Pulse refreshes the sign-in, macOS may also ask whether Pulse can access data from other apps. Click **Allow**.
- **Safari:** macOS protects Safari's cookies. Give your Terminal app Full Disk Access, or use another browser.
- **Several Google accounts?** Pick which one in the "Google account" menu.

Pulse keeps only your YouTube cookies, in `data/browser.json` on your computer, and refreshes them from your browser every hour so the login doesn't expire. Treat that file like a password. **Disconnect** deletes it. Nothing is sent anywhere except to YouTube.

## Where files go

Downloads are saved to `~/Downloads/Pulse` by default. Change it in **Library → Change folder**, and Pulse can move your existing downloads too.

## If downloads start failing

YouTube changes often. Pulse updates yt-dlp every time it starts. You can also run:

```bash
.venv/bin/python -m pip install -U "yt-dlp[default]"
```

## Built with

[yt-dlp](https://github.com/yt-dlp/yt-dlp) · [ytmusicapi](https://github.com/sigma67/ytmusicapi) · [Flask](https://flask.palletsprojects.com) · [mutagen](https://github.com/quodlibet/mutagen) · [ffmpeg](https://ffmpeg.org)

## Please note

Pulse is a personal project for downloading media you have the right to download. Respect copyright and YouTube's Terms of Service. It isn't affiliated with or endorsed by YouTube or Google.

## License

[MIT](LICENSE)
