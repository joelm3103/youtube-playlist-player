# YouTube Player

A lightweight native Windows desktop player for **YouTube radios & playlists**.
Type a song name → it builds the YouTube "Mix" radio automatically and plays it
endlessly. No browser, no Electron, no 1 GB of RAM.

```
Browser tab  (YouTube)   ~500 MB - 2 GB RAM
Electron app             ~200 - 500 MB RAM
This app                 ~60 - 100 MB RAM  (audio-only even less)
```

## Why it's light

The heavy lifting is done by **mpv** — a native C media engine optimized for
20+ years. Python (tkinter) is just a thin remote control that draws a small
window and waits for clicks; it sits idle 99% of the time (~15 MB). Same
philosophy as zed.dev being native instead of Electron — lightweight by
construction.

## Features

- **Radio by song name** — type `we are young fun`, it searches YouTube,
  takes the top result and builds the `Mix - ...` radio for it (the same
  endless mix you get from `&list=RD...` links). No link needed.
- **Paste any link** — radio mixes (`watch?v=...&list=RD...`), regular
  playlists (`playlist?list=...`), or a single video.
- **Now Playing panel** — the full song list is shown while playing;
  double-click any song to jump to it, or use ⏮ / ⏭ / ⏸. Highlight follows
  the current song automatically (mpv JSON IPC).
- **Auto-advance** — mpv plays song after song without stopping.
- **🎵 Audio-only mode** (default) — lightest, perfect for music.
- **🔁 Loop** — repeats the playlist forever (endless radio), toggleable live.
- **🔀 Shuffle** — random order (applied when playback starts).
- **⏹ Stop** — kills playback instantly.
- **Library** — saved playlists persist in `playlists.json`.
- **🌐 Open in Browser** — fallback when you want the web player.

## Requirements

- Python 3.10+ (with tkinter — included in the standard Windows installer)
- [mpv](https://mpv.io) — the player engine
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) — reads YouTube playlists

Install on Windows (scoop):

```powershell
scoop install mpv
pip install yt-dlp
```

## Run

```powershell
python youtube_player.py
```

Or double-click `YouTube Player.bat` (the launcher places itself on the
Desktop after first setup).

## How it works

1. You type a song name (or paste a link) in the GUI.
2. `yt-dlp` resolves the full track list: `ytsearch1:<query>` → top video →
   radio URL `https://www.youtube.com/watch?v=<id>&list=RD<id>`, then the
   playlist is expanded to individual tracks (cached per session).
3. The tracks are handed to `mpv` (via a playlist file), which streams and
   auto-advances natively — gapless, no gaps between songs.
4. The GUI controls mpv over **JSON IPC** (Windows named pipe, pure ctypes —
   no extra dependencies): current-track highlight, jump-to-track, next/prev,
   pause, loop toggle. IPC runs on a worker thread so the UI never blocks.

mpv is located automatically (PATH first, then `~/scoop/apps/mpv/current/`).
yt-dlp is used via `python -m yt_dlp` when available, with the `yt-dlp`
binary as fallback.

## Project layout

```
youtube_player.py   ← the whole app (single file)
playlists.json      ← your saved library (auto-created, git-ignored)
now_playing.m3u     ← temp playlist for the current session (git-ignored)
YouTube Player.bat  ← launcher (copy to Desktop)
```

## License

MIT © 2026 Yafi Alhakim

## Player controls

Start Radio with a song, artist, or YouTube link. The timeline shows elapsed time
and duration; click or drag to seek, or use the arrow keys when the timeline is
focused. Double-click a track in Up Next to play it. Audio-only is the default.
Enable **Video next play** before starting a playlist if you want mpv video.

The main control shows **Play** when idle, **Pause** while playing, and
**Resume** when paused. **Shuffle** applies to the current playlist without
rearranging the Up Next list. Turn it off to return to the original play order.
