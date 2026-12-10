#!/usr/bin/env python3
"""YouTube Player — lightweight native YouTube radio & playlist player for Windows.

Stack: tkinter (GUI) + mpv (media engine, C) + yt-dlp (playlist resolver).
No browser, no Electron: ~60-100 MB RAM, instant start.

v2: Now Playing panel — daftar lagu lengkap, ganti lagu di tengah (klik 2x /
next/prev), pause, loop toggle live. Kontrol mpv via JSON IPC (named pipe,
ctypes murni — tanpa dependency baru).

Usage:
    python youtube_player.py
"""

import ctypes
import io
import math
import re
import urllib.request
import uuid
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

try:
    from PIL import Image, ImageOps, ImageTk
except ImportError:
    Image = ImageOps = ImageTk = None

APP_DIR = Path(__file__).resolve().parent
LIBRARY_FILE = APP_DIR / "playlists.json"

# --- theme ----------------------------------------------------------------
BG = "#080e19"
BG2 = "#141f32"
FG = "#edf4ff"
MUT = "#a1b2c9"
ACC = "#50c9ee"


# --- tool discovery -------------------------------------------------------
def _find_mpv():
    p = shutil.which("mpv")
    if p:
        return p
    for cand in (
        Path.home() / "scoop/apps/mpv/current/mpv.exe",
        Path.home() / "scoop/apps/mpv/current/mpv.com",
    ):
        if cand.exists():
            return str(cand)
    return None


def _ytdlp_cmd():
    # Prefer the python module: works regardless of shims/PATH quirks.
    try:
        import yt_dlp  # noqa: F401

        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        pass
    p = shutil.which("yt-dlp")
    if p:
        return [p]
    return None


MPV = _find_mpv()
YTDLP = _ytdlp_cmd()


# --- yt-dlp helpers -------------------------------------------------------
def ytdlp_json(args):
    if not YTDLP:
        raise RuntimeError("yt-dlp could not be found. Start the app using its launcher.")
    cmd = YTDLP + ["-J", "--flat-playlist", "--no-warnings", "--no-colors"] + args
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        raise RuntimeError(err[-400:] or "Could not load results from YouTube.")
    return json.loads(r.stdout)


def search_radio(query):
    """Cari lagu pertama, bangun URL radio (Mix - ...) dari video tsb."""
    data = ytdlp_json(["ytsearch1:" + query])
    entries = data.get("entries") or []
    if not entries:
        raise RuntimeError(f"No YouTube results found for: {query}")
    vid = entries[0].get("id")
    title = entries[0].get("title") or query
    url = f"https://www.youtube.com/watch?v={vid}&list=RD{vid}"
    return url, title


def resolve_link(url):
    data = ytdlp_json([url])
    title = data.get("title") or url
    return url, title


_ENTRY_CACHE = {}  # url -> entries (memory cache, per sesi)


def playlist_entries(url):
    """Daftar lagu lengkap (title + url) untuk satu link YouTube."""
    cached = _ENTRY_CACHE.get(url)
    if cached is not None:
        return cached
    data = ytdlp_json([url])
    if not isinstance(data, dict):
        entries = [{"title": "Track 1", "url": url}]
    else:
        ents = data.get("entries")
        if ents:
            out = []
            for i, e in enumerate(ents):
                if not isinstance(e, dict):
                    continue
                u = e.get("url") or (
                    f"https://www.youtube.com/watch?v={e.get('id')}" if e.get("id") else None
                )
                if not u:
                    continue
                out.append({"title": e.get("title") or f"Track {i+1}", "url": u,
                            "id": e.get("id"), "artist": e.get("artist") or e.get("channel")
                            or e.get("uploader")})
            entries = out if out else [{"title": data.get("title") or "Video", "url": url}]
        else:
            entries = [{"title": data.get("title") or "Video", "url": url,
                        "id": data.get("id"), "artist": data.get("artist") or
                        data.get("channel") or data.get("uploader")}]
    _ENTRY_CACHE[url] = entries
    return entries


def classify(url):
    if "list=RD" in url:
        return "Radio"
    if "list=" in url:
        return "Playlist"
    return "Video"


def is_url(s):
    return "youtube.com/" in s or "youtu.be/" in s or s.startswith("http")


# --- library persistence --------------------------------------------------
def load_lib():
    if LIBRARY_FILE.exists():
        try:
            return json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def save_lib(items):
    LIBRARY_FILE.write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# --- mpv JSON IPC (Windows named pipe, ctypes only) -----------------------
class Mpc:
    """Minimal mpv JSON-IPC client over a Windows named pipe."""

    def __init__(self, pipe_name):
        self._pipe = "\\\\.\\pipe\\" + pipe_name
        self._h = None
        self._rid = 0
        self._lock = threading.Lock()
        self._events = queue.Queue()
        self._state_lock = threading.Lock()
        self._state = {}
        self._buf = b""
        self._k32 = None
        self.connected = False

    @staticmethod
    def _win():
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            wintypes.LPDWORD, ctypes.c_void_p,
        ]
        k32.WriteFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            wintypes.LPDWORD, ctypes.c_void_p,
        ]
        k32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.LPDWORD,
            wintypes.LPDWORD, wintypes.LPDWORD,
        ]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        return k32

    def connect(self, timeout=12.0):
        try:
            k32 = self._win()
            invalid = ctypes.c_void_p(-1).value
            deadline = time.time() + timeout
            while time.time() < deadline:
                h = k32.CreateFileW(self._pipe, 0xC0000000, 0, None, 3, 0, None)
                if h and h != invalid:
                    self._h = h
                    self._k32 = k32
                    self.connected = True
                    threading.Thread(target=self._reader, daemon=True).start()
                    return True
                time.sleep(0.3)
        except Exception:
            pass
        self.connected = False
        return False

    def _reader(self):
        try:
            buf = ctypes.create_string_buffer(16384)
            while self.connected:
                read, available = wintypes.DWORD(0), wintypes.DWORD(0)
                # Do not leave a synchronous read pending on the handle used for writes.
                with self._lock:
                    if not self._h or not self._k32.PeekNamedPipe(
                        self._h, None, 0, None, ctypes.byref(available), None
                    ):
                        break
                    if available.value and not self._k32.ReadFile(
                        self._h, buf, min(len(buf), available.value), ctypes.byref(read), None
                    ):
                        break
                if not read.value:
                    time.sleep(0.03)
                    continue
                self._buf += buf.raw[: read.value]
                while b"\n" in self._buf:
                    line, self._buf = self._buf.split(b"\n", 1)
                    try:
                        message = json.loads(line.decode("utf-8", "replace"))
                        if message.get("event") == "property-change":
                            with self._state_lock:
                                self._state[message["name"]] = message.get("data")
                        elif message.get("request_id"):
                            self._events.put(message)
                    except Exception:
                        pass
                if len(self._buf) > 200000:
                    self._buf = b""
        except Exception:
            pass
        finally:
            self.connected = False

    def cmd(self, command, timeout=6.0):
        if not self.connected or self._h is None:
            return None
        with self._lock:
            self._rid += 1
            rid = self._rid
            payload = (json.dumps({"command": command, "request_id": rid}) + "\n").encode(
                "utf-8"
            )
            written = wintypes.DWORD(0)
            try:
                ok = self._k32.WriteFile(
                    self._h, payload, len(payload), ctypes.byref(written), None
                )
            except Exception:
                return None
            if not ok:
                return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                ev = self._events.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                continue
            if ev.get("request_id") == rid:
                return ev.get("data"), ev.get("error")
        return None

    def send(self, command):
        """Fire-and-forget: tulis perintah, tidak menunggu respons.
        mpv tetap mengeksekusinya begitu main-loop-nya bebas (setelah resolve
        lagu berjalan selesai) — tanpa membuat UI/worker menunggu."""
        if not self.connected or self._h is None:
            return False
        with self._lock:
            payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
            written = wintypes.DWORD(0)
            try:
                ok = self._k32.WriteFile(
                    self._h, payload, len(payload), ctypes.byref(written), None
                )
            except Exception:
                return False
            return bool(ok)

    def watch_playback(self):
        for index, name in enumerate(("playlist", "time-pos", "duration",
                                       "seekable", "pause", "media-title")):
            self.send(["observe_property", index, name])

    def snapshot(self):
        with self._state_lock:
            return self._state.copy()

    def get_playlist(self):
        res = self.cmd(["get_property", "playlist"])
        if not res or (res[1] is not None and res[1] != "success"):
            return None
        data = res[0]
        if not isinstance(data, list):
            return None
        pos_res = self.cmd(["get_property", "playlist-pos"])
        pos = None
        if pos_res and (pos_res[1] is None or pos_res[1] == "success"):
            pos = pos_res[0]
        return data, pos

    def close(self):
        self.connected = False
        with self._lock:
            if self._h is not None:
                self._k32.CloseHandle(self._h)
                self._h = None


# --- app ------------------------------------------------------------------
class SeekBar(tk.Canvas):
    """Small audio timeline. The parent binds pointer and keyboard seeking."""

    def __init__(self, parent):
        super().__init__(parent, height=20, bg=parent["bg"], highlightthickness=0,
                         takefocus=True)
        self._position = 0
        self._maximum = 1
        self.bind("<Configure>", lambda event: self._draw())
        self.bind("<FocusIn>", lambda event: self._draw())
        self.bind("<FocusOut>", lambda event: self._draw())

    def set_range(self, maximum, enabled):
        self._maximum = maximum
        self.configure(state="normal" if enabled else "disabled",
                       cursor="hand2" if enabled else "")
        self._draw()

    def endpoints(self):
        return 8, max(9, self.winfo_width() - 8)

    def get(self):
        return self._position

    def set(self, value):
        self._position = value
        self._draw()

    def _draw(self):
        self.delete("timeline")
        left, right = self.endpoints()
        center = 10
        ratio = max(0, min(1, self._position / self._maximum))
        pos = left + (right - left) * ratio
        self.create_line(left, center, right, center, width=4, fill="#26364e",
                         capstyle="round", tags="timeline")
        if str(self["state"]) == "normal":
            self.create_line(left, center, pos, center, width=4, fill=ACC,
                             capstyle="round", tags="timeline")
            self.create_oval(pos-5, center-5, pos+5, center+5, fill=ACC,
                             outline=FG if self.focus_get() == self else ACC, tags="timeline")


class PlayerApp:
    def __init__(self, root):
        self.root = root
        self.items = load_lib()
        self.proc = None
        self.mpc = None
        self.stopping = False
        self.paused = False
        self.now_playing = []
        self._gen = 0
        self._play_gen = 0
        self._polling = False
        self._track_pos = None
        self._queue_ids = ()
        self._shuffle_sent = False
        self._duration = 0
        self._seekable = self._dragging = False
        self._seek_pending_until = 0
        self._cover_image = None
        self._ipc_jobs = queue.Queue()
        threading.Thread(target=self._ipc_worker, daemon=True).start()
        self.audio = tk.BooleanVar(value=True)
        self.loop = tk.BooleanVar(value=False)
        self.shuffle = tk.BooleanVar(value=False)
        self.msg_q = queue.Queue()

        root.title("YouTube Player")
        root.configure(bg=BG)
        root.geometry("900x635")
        root.minsize(740, 550)
        root.protocol("WM_DELETE_WINDOW", self._close)

        self._build_ui()
        self.refresh_list()
        self.entry.focus_set()
        self._set_status("Ready. Enter a song or artist, or paste a YouTube link.")
        self.root.after(200, self._drain)

    # --- UI ---------------------------------------------------------------
    def _build_ui(self):
        def label(parent, text="", size=10, color=FG, bold=False, **kwargs):
            return tk.Label(parent, text=text, bg=parent["bg"], fg=color,
                            font=("Segoe UI", size, "bold" if bold else "normal"), **kwargs)

        def button(parent, text, command, primary=False):
            return tk.Button(parent, text=text, command=command, bg=ACC if primary else BG2,
                             fg="#061321" if primary else FG, disabledforeground=MUT,
                             activebackground="#83ddf7" if primary else "#263952",
                             activeforeground="#061321" if primary else FG, relief="flat",
                             bd=0, padx=11, pady=5, cursor="hand2",
                             font=("Segoe UI", 11, "bold" if primary else "normal"))

        def toggle(parent, text, var, command=None):
            return tk.Checkbutton(parent, text=text, variable=var, command=command,
                                  bg=parent["bg"], fg=MUT, activebackground=parent["bg"],
                                  activeforeground=FG, selectcolor=BG2, font=("Segoe UI", 9),
                                  cursor="hand2")

        def list_panel(parent):
            box = tk.Listbox(parent, bg=BG2, fg=FG, selectbackground="#203653",
                             selectforeground="white", exportselection=False, relief="flat",
                             font=("Segoe UI", 10), activestyle="none", highlightthickness=0,
                             bd=0, height=5)
            scroll = ttk.Scrollbar(parent, orient="vertical", command=box.yview)
            box.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            box.pack(side="left", fill="both", expand=True)
            return box

        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 8))
        label(top, "YouTube Radio", 14, bold=True).pack(anchor="w", pady=(0, 5))
        search = tk.Frame(top, bg=BG)
        search.pack(fill="x")
        self.entry = tk.Entry(search, bg=BG2, fg=FG, insertbackground=FG,
                              relief="flat", font=("Segoe UI", 11))
        self.entry.pack(side="left", fill="x", expand=True, ipady=6)
        self.entry.bind("<Return>", lambda e: self.start_radio())
        button(search, "Radio", self.start_radio, True).pack(side="left", padx=(8, 0))

        card = tk.Frame(self.root, bg="#0b1322", highlightbackground="#27364c",
                        highlightthickness=1)
        card.pack(fill="both", expand=True, padx=16)
        card.grid_columnconfigure(0, weight=3, minsize=390)
        card.grid_columnconfigure(2, weight=2, minsize=200)
        card.grid_rowconfigure(0, weight=1)

        player = tk.Frame(card, bg="#0b1322")
        player.grid(row=0, column=0, sticky="nsew", padx=16, pady=14)
        player_head = tk.Frame(player, bg=player["bg"])
        player_head.pack(fill="x")
        label(player_head, "NOW PLAYING", 9, ACC, True).pack(side="left")
        self.volume = tk.DoubleVar(value=100)
        ttk.Scale(player_head, from_=0, to=100, variable=self.volume, length=75,
                  command=self._on_volume).pack(side="right")
        label(player_head, "Volume", 8, MUT).pack(side="right", padx=(0, 5))
        info = tk.Frame(player, bg=player["bg"])
        info.pack(fill="x", pady=(9, 13))
        cover = tk.Frame(info, bg=BG2, width=104, height=104)
        cover.pack(side="left")
        cover.pack_propagate(False)
        self.cover = label(cover, "\u266b", 32, ACC)
        self.cover.configure(bg=BG2)
        self.cover.pack(fill="both", expand=True)
        track = tk.Frame(info, bg=player["bg"])
        track.pack(side="left", fill="both", expand=True, padx=(13, 0))
        self.track_title = label(track, "Nothing playing", 18, bold=True,
                                 anchor="w", justify="left", wraplength=245)
        self.track_title.pack(anchor="w")
        self.track_detail = label(track, "Search for a song or pick a playlist", 10, MUT,
                                  anchor="w", justify="left", wraplength=245)
        self.track_detail.pack(anchor="w", pady=(3, 0))
        self.mode_badge = label(track, "AUDIO ONLY", 8, ACC, True)
        self.mode_badge.pack(anchor="w", pady=(7, 0))
        track.bind("<Configure>", lambda e: (
            self.track_title.configure(wraplength=max(100, e.width - 4)),
            self.track_detail.configure(wraplength=max(100, e.width - 4))))

        self.seek = SeekBar(player)
        self.seek.set_range(1, False)
        self.seek.pack(fill="x")
        self.seek.bind("<ButtonPress-1>", self._seek_press)
        self.seek.bind("<B1-Motion>", self._seek_drag)
        self.seek.bind("<ButtonRelease-1>", self._seek_release)
        self.seek.bind("<Left>", lambda e: self._seek_step(-5))
        self.seek.bind("<Right>", lambda e: self._seek_step(5))
        timing = tk.Frame(player, bg=player["bg"])
        timing.pack(fill="x", pady=(3, 8))
        self.elapsed = label(timing, "0:00", 9, MUT)
        self.elapsed.pack(side="left")
        self.duration = label(timing, "–:––", 9, MUT)
        self.duration.pack(side="right")

        controls = tk.Frame(player, bg=player["bg"])
        controls.pack(pady=(0, 8))
        for caption, cmd in (("Prev", self.prev_track), ("Play", self._play_pause),
                             ("Next", self.next_track), ("Stop", self.stop)):
            control = button(controls, caption, cmd, caption == "Play")
            control.pack(side="left", padx=3)
            if caption == "Play":
                self.pause_btn = control
                control.configure(width=8)

        options = tk.Frame(player, bg=player["bg"])
        options.pack(fill="x", pady=(0, 2))
        toggle(options, "Shuffle", self.shuffle, self._on_shuffle_toggle).pack(side="left")
        toggle(options, "Repeat", self.loop, self._on_loop_toggle).pack(side="left")
        self.video = tk.BooleanVar(value=False)
        toggle(options, "Video next play", self.video, self._on_video_toggle).pack(side="left")
        self.speed = tk.StringVar(value="1.0×")
        speeds = ttk.Combobox(options, textvariable=self.speed, width=5, state="readonly",
                              values=("0.75×", "1.0×", "1.25×", "1.5×", "2.0×"))
        speeds.pack(side="right")
        speeds.bind("<<ComboboxSelected>>", self._on_speed)

        tk.Frame(card, bg="#27364c", width=1).grid(row=0, column=1, sticky="ns")
        sidebar = tk.Frame(card, bg=player["bg"])
        sidebar.grid(row=0, column=2, sticky="nsew", padx=12, pady=14)
        queue_head = tk.Frame(sidebar, bg=sidebar["bg"])
        queue_head.pack(fill="x", pady=(0, 8))
        label(queue_head, "Up Next", 12, bold=True).pack(side="left")
        self.queue_count = label(queue_head, "0 tracks", 9, MUT)
        self.queue_count.pack(side="right")
        tracks = tk.Frame(sidebar, bg=sidebar["bg"])
        tracks.pack(fill="both", expand=True)
        self.npbox = list_panel(tracks)
        self.npbox.bind("<Double-Button-1>", lambda e: self._on_np_dblclick())
        self.npbox.bind("<Return>", lambda e: self._on_np_dblclick())

        library = tk.Frame(self.root, bg=BG)
        library.pack(fill="both", padx=16, pady=(8, 0))
        lib_head = tk.Frame(library, bg=BG)
        lib_head.pack(fill="x", pady=(0, 4))
        label(lib_head, "Library", 11, bold=True).pack(side="left")
        for caption, cmd in (("Open in browser", self.open_browser),
                             ("Remove", self.remove_selected), ("Play selected", self.play_selected)):
            button(lib_head, caption, cmd).pack(side="right", padx=(4, 0))
        lib_list = tk.Frame(library, bg=BG, height=90)
        lib_list.pack(fill="both")
        lib_list.pack_propagate(False)
        self.listbox = list_panel(lib_list)
        self.listbox.bind("<Double-Button-1>", lambda e: self.play_selected())
        self.listbox.bind("<Return>", lambda e: self.play_selected())

        self.status = label(self.root, "", 9, MUT, anchor="w")
        self.status.pack(fill="x", padx=16, pady=(4, 10))
        self._update_np_list()

    @staticmethod
    def _clock(seconds):
        seconds = max(0, int(seconds))
        h, rest = divmod(seconds, 3600)
        m, s = divmod(rest, 60)
        return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"

    def _seek_press(self, event):
        if self._seekable:
            self.seek.focus_set()
            self._dragging = True
            self._seek_drag(event)
        return "break"

    def _seek_drag(self, event):
        if self._dragging and self._seekable:
            left, right = self.seek.endpoints()
            fraction = min(1, max(0, (event.x - left) / max(1, right - left)))
            self.seek.set(fraction * self._duration)
            self.elapsed.config(text=self._clock(self.seek.get()))
        return "break"

    def _seek_release(self, event):
        if self._dragging and self._seekable:
            self._seek_drag(event)
            self._seek_to(self.seek.get())
        self._dragging = False
        return "break"

    def _seek_step(self, offset):
        if self._seekable:
            self._seek_to(max(0, min(self._duration, self.seek.get() + offset)))
        return "break"

    def _seek_to(self, seconds):
        self.seek.set(seconds)
        self.elapsed.config(text=self._clock(seconds))
        self._seek_pending_until = time.monotonic() + 0.65
        self._ipc(lambda m: m.send(["seek", seconds, "absolute+exact"]))

    def _play_pause(self):
        if self.proc is None:
            self.play_selected()
        else:
            self.toggle_pause()

    def _on_volume(self, value):
        volume = float(value)
        self._ipc(lambda m: m.send(["set_property", "volume", volume]))

    def _on_speed(self, event=None):
        speed = float(self.speed.get().rstrip("×"))
        self._ipc(lambda m: m.send(["set_property", "speed", speed]))

    def _on_video_toggle(self):
        self.audio.set(not self.video.get())
        if self.proc is not None:
            self._set_status("Video setting applies the next time you start a playlist.")

    def _on_shuffle_toggle(self):
        if not self._queue_ids:
            return
        enabled = bool(self.shuffle.get())
        if enabled != self._shuffle_sent and self.mpc and self.mpc.connected:
            self._shuffle_sent = enabled
            self._ipc(lambda m: self._apply_shuffle(m, enabled))

    @staticmethod
    def _apply_shuffle(mpc, enabled):
        if not enabled:
            mpc.send(["playlist-unshuffle"])
            return
        result = mpc.cmd(["playlist-shuffle"])
        if not result or result[1] != "success":
            return
        # Keep the playing item first so no shuffled tracks are stranded before it.
        result = mpc.cmd(["get_property", "playlist"])
        if result and result[1] == "success":
            for index, entry in enumerate(result[0] or []):
                if entry.get("current"):
                    if index:
                        mpc.send(["playlist-move", index, 0])
                    break

    def _load_cover(self, gen, pos, video_id):
        if Image is None or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or ""):
            return
        try:
            request = urllib.request.Request(f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg")
            with urllib.request.urlopen(request, timeout=4) as response:
                data = response.read(512 * 1024 + 1)
            if len(data) <= 512 * 1024:
                with Image.open(io.BytesIO(data)) as img:
                    if img.width <= 1920 and img.height <= 1080:
                        cover = ImageOps.fit(img.convert("RGB"), (104, 104))
                        self.msg_q.put(("cover", (gen, pos, cover)))
        except (OSError, ValueError):
            pass

    def _show_track(self, pos, state):
        if not isinstance(pos, int) or not 0 <= pos < len(self.now_playing):
            return
        track = self.now_playing[pos]
        if self._track_pos != pos:
            self._track_pos = pos
            self._seek_pending_until = 0
            self._dragging = False
            self._cover_image = None
            self.cover.config(image="", text="\u266b")
            self._update_np_list()
            self.npbox.selection_clear(0, "end")
            self.npbox.selection_set(pos)
            self.npbox.see(pos)
            generation = self._gen
            self._bg(lambda: self._load_cover(generation, pos, track.get("id")))
        title = track.get("title") or state.get("media-title") or f"Track {pos+1}"
        self.track_title.config(text=title if len(title) <= 110 else title[:107] + "...")
        self.track_detail.config(text=track.get("artist") or f"Track {pos+1} of {len(self.now_playing)}")

    def _sync_player(self, state):
        playlist = state.get("playlist") or []
        if not self._queue_ids and playlist and len(playlist) == len(self.now_playing):
            ids = tuple(entry.get("id") for entry in playlist)
            if None not in ids and len(set(ids)) == len(ids):
                # Bind each display row to its original mpv entry before any shuffle.
                self._queue_ids = ids
                self._on_shuffle_toggle()
        active = next((entry for entry in playlist if entry.get("playing")), None)
        if active is None:
            active = next((entry for entry in playlist if entry.get("current")), None)
        if active and active.get("id") in self._queue_ids:
            self._show_track(self._queue_ids.index(active["id"]), state)

        paused = state.get("pause")
        if isinstance(paused, bool):
            self.paused = paused
            self.pause_btn.config(text="Resume" if paused else "Pause", state="normal")
        duration, elapsed = state.get("duration"), state.get("time-pos")
        available = isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0
        self._duration = duration if available else 0
        self._seekable = bool(available and state.get("seekable"))
        self.duration.config(text=self._clock(duration) if available else "–:––")
        if not self._dragging and time.monotonic() >= self._seek_pending_until:
            position = elapsed if isinstance(elapsed, (int, float)) and math.isfinite(elapsed) else 0
            self.seek.set_range(self._duration or 1, self._seekable)
            self.seek.set(min(self._duration, position))
            self.elapsed.config(text=self._clock(position))

    def _reset_player(self):
        self._duration = 0
        self._seekable = self._dragging = False
        self._seek_pending_until = 0
        self._track_pos = None
        self._queue_ids = ()
        self._shuffle_sent = False
        self._cover_image = None
        self.cover.config(image="", text="\u266b")
        self.track_title.config(text="Nothing playing")
        self.track_detail.config(text="Search for a song or pick a playlist")
        self.seek.set_range(1, False)
        self.seek.set(0)
        self.elapsed.config(text="0:00")
        self.duration.config(text="–:––")
        self.pause_btn.config(text="Play", state="normal")
        self._update_np_list()


    # --- library ----------------------------------------------------------
    def refresh_list(self):
        self.listbox.delete(0, "end")
        if not self.items:
            self.listbox.insert("end", "  (No saved playlists. Use Radio to get started.)")
        for it in self.items:
            self.listbox.insert("end", f"{it['name']}   ({it['kind']})")

    def _save(self):
        save_lib(self.items)

    def _add_item(self, name, url, kind):
        for it in self.items:
            if it["url"] == url:
                it["name"] = name
                it["kind"] = kind
                self._save()
                self.refresh_list()
                return
        self.items.append({
            "name": name, "url": url, "kind": kind,
            "added": datetime.now().isoformat(timespec="seconds"),
        })
        self._save()
        self.refresh_list()

    # --- actions ----------------------------------------------------------
    def start_radio(self):
        raw = self.entry.get().strip()
        if not raw:
            return
        self._set_status("Searching YouTube\u2026")
        self._bg(lambda: self._resolve(raw))

    def _resolve(self, raw):
        try:
            if is_url(raw):
                url, title = resolve_link(raw)
            else:
                url, title = search_radio(raw)
            kind = classify(url)
            name = f"{kind}: {title}"
            self.msg_q.put(("addplay", (url, name, kind)))
        except Exception as e:
            self.msg_q.put(("error", str(e)))

    def play_selected(self):
        sel = self.listbox.curselection()
        if not sel or not self.items:
            return
        idx = sel[0]
        if idx >= len(self.items):
            return
        it = self.items[idx]
        self.play_url(it["url"], it["name"])

    def play_url(self, url, name=None):
        self.stop()
        self.stopping = False
        self._play_gen += 1
        gen = self._play_gen
        self._set_status("Building the queue\u2026 Large mixes can take a moment.")
        self._bg(lambda: self._prepare_play(url, name, gen))

    def _prepare_play(self, url, name, gen):
        try:
            entries = list(playlist_entries(url))
            if gen == self._play_gen:
                self.msg_q.put(("ready", (entries, name, gen)))
        except Exception as e:
            if gen == self._play_gen:
                self.msg_q.put(("error", str(e)))

    def _launch_play(self, entries, name):
        self.now_playing = entries
        m3u = APP_DIR / "now_playing.m3u"
        lines = ["#EXTM3U"]
        for e in entries:
            lines.append(f"#EXTINF:-1,{e['title']}")
            lines.append(e["url"])
        m3u.write_text("\n".join(lines), encoding="utf-8")

        cmd = [MPV]
        if self.audio.get():
            cmd += ["--no-video", "--ytdl-format=bestaudio[ext=m4a]/bestaudio/best"]
        if self.loop.get():
            cmd += ["--loop-playlist=inf"]
        extra = os.environ.get("YT_TEST_ARGS", "")
        if extra:
            cmd += extra.split()
        self.mode_badge.config(text="AUDIO ONLY" if self.audio.get() else "VIDEO ON")
        cmd += [f"--speed={float(self.speed.get().rstrip('×'))}", f"--volume={self.volume.get()}"]
        pipe = f"ytplayer{os.getpid()}-{uuid.uuid4().hex}"
        cmd += [
            f"--input-ipc-server={pipe}",
            f"--playlist={m3u}",
            "--no-resume-playback",
            "--no-shuffle",
            "--quiet",
            "--term-playing-msg=now-playing:${media-title}",
        ]
        self._gen += 1
        gen = self._gen
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.proc = None
            self._set_status(f"Could not start the audio player: {e}")
            return
        self.stopping = False
        self.paused = False
        self.pause_btn.config(text="Loading...", state="disabled")
        self._update_np_list()
        self._set_status(f"Playing: {name} ({len(entries)} tracks)")
        threading.Thread(target=self._connect_ipc, args=(pipe, gen), daemon=True).start()
        threading.Thread(target=self._read_proc, args=(self.proc, gen), daemon=True).start()
        self._schedule_poll()

    def _connect_ipc(self, pipe, gen):
        mpc = Mpc(pipe)
        ok = mpc.connect(timeout=12)
        if ok and gen == self._gen and not self.stopping:
            mpc.watch_playback()
            self.mpc = mpc
        elif not ok and gen == self._gen and not self.stopping:
            self.msg_q.put((
                "status",
                "Playback is still running, but track controls are unavailable.",
            ))
        else:
            mpc.close()

    def _on_loop_toggle(self):
        mode = "inf" if self.loop.get() else "no"
        self._ipc(lambda m: m.send(["set_property", "loop-playlist", mode]))

    def toggle_pause(self):
        self._ipc(lambda m: m.send(["cycle", "pause"]))

    def prev_track(self):
        self._ipc(lambda m: m and m.connected and m.send(["playlist-prev"]))

    def next_track(self):
        self._ipc(lambda m: m and m.connected and m.send(["playlist-next"]))

    def _on_np_dblclick(self):
        sel = self.npbox.curselection()
        if sel and self.mpc and self.mpc.connected:
            self.jump_to(sel[0])

    def jump_to(self, idx):
        if not 0 <= idx < len(self._queue_ids):
            return
        entry_id = self._queue_ids[idx]

        def play_entry(mpc):
            # Resolve the selected ID after any queued shuffle command has run.
            result = mpc.cmd(["get_property", "playlist"])
            if result and result[1] == "success":
                for index, entry in enumerate(result[0] or []):
                    if entry.get("id") == entry_id:
                        mpc.send(["set_property", "playlist-pos", index])
                        break

        self._ipc(play_entry)

    # --- ipc worker: semua perintah mpv lewat thread ini (UI tidak pernah block)
    def _ipc_worker(self):
        while True:
            job = self._ipc_jobs.get()
            if job is None:
                return
            try:
                job()
            except Exception:
                traceback.print_exc()

    def _ipc(self, job):
        mpc, gen = self.mpc, self._gen
        if mpc and mpc.connected:
            self._ipc_jobs.put(lambda: job(mpc) if gen == self._gen and mpc.connected else None)

    def stop(self):
        self.stopping = True
        self._gen += 1
        self._play_gen += 1
        proc, mpc = self.proc, self.mpc
        self.proc = None
        self.mpc = None
        # taskkill DULU: mpv mati -> pipe putus -> reader thread selesai.
        # CloseHandle dengan pending ReadFile akan BLOCK (saat itu stop jadi lambat).
        if proc is not None and proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
            )
        if mpc is not None:
            mpc.close()
        self.paused = False
        self.now_playing = []
        self._reset_player()
        self._set_status("Stopped.")

    def _close(self):
        self.stop()
        self._ipc_jobs.put(None)
        self.root.destroy()

    def remove_selected(self):
        sel = self.listbox.curselection()
        if not sel or not self.items:
            return
        idx = sel[0]
        if idx >= len(self.items):
            return
        it = self.items[idx]
        if not messagebox.askyesno(
            "YouTube Player", f"Remove '{it['name']}' from your library?",
            parent=self.root,
        ):
            return
        del self.items[idx]
        self._save()
        self.refresh_list()

    def open_browser(self):
        sel = self.listbox.curselection()
        if not sel or not self.items:
            return
        idx = sel[0]
        if idx >= len(self.items):
            return
        webbrowser.open(self.items[idx]["url"])

    # --- now playing list / poll -----------------------------------------
    def _update_np_list(self):
        self.queue_count.config(text=f"{len(self.now_playing)} tracks")
        self.npbox.delete(0, "end")
        if not self.now_playing:
            self.npbox.insert("end", "  No tracks queued")
        for i, track in enumerate(self.now_playing):
            active = i == self._track_pos
            prefix = "▶" if active else f"{i+1}."
            self.npbox.insert("end", f"{prefix}  {track['title']}")
            if active:
                self.npbox.itemconfig(i, foreground=ACC)

    def _schedule_poll(self):
        if not self._polling:
            self._polling = True
            self.root.after(250, self._poll)

    def _poll(self):
        self._polling = False
        if self.stopping or self.proc is None:
            return
        if self.proc.poll() is not None:
            self._playback_ended()
            return
        if self.mpc and self.mpc.connected:
            self._sync_player(self.mpc.snapshot())
        self._schedule_poll()

    def _playback_ended(self):
        self._gen += 1
        self.proc = None
        mpc, self.mpc = self.mpc, None
        if mpc:
            mpc.close()
        self.now_playing = []
        self.paused = False
        self._reset_player()
        self._set_status("Playback finished.")

    # --- mpv reader / queue ----------------------------------------------
    def _read_proc(self, proc, gen):
        try:
            debug_f = None
            if os.environ.get("YT_DEBUG_LOG"):
                debug_f = open(APP_DIR / "_mpv_stderr.log", "a", encoding="utf-8", errors="replace")
            for line in proc.stderr:
                if debug_f is not None:
                    debug_f.write(line)
                    debug_f.flush()
                line = line.strip()
                if line.startswith("now-playing:"):
                    title = line[len("now-playing:"):].strip()
                    self.msg_q.put(("play_status", (gen, "Playing: " + title)))
            if debug_f is not None:
                debug_f.close()
        except Exception:
            pass
        if gen == self._gen:
            self.msg_q.put(("proc_done", gen))

    def _drain(self):
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                if kind == "status":
                    self._set_status(payload)
                elif kind == "addplay":
                    url, name, kind = payload
                    self._add_item(name, url, kind)
                    self.play_url(url, name)
                elif kind == "ready":
                    entries, name, gen = payload
                    if gen == self._play_gen:
                        self._launch_play(entries, name)
                elif kind == "cover":
                    gen, pos, cover = payload
                    if gen == self._gen and pos == self._track_pos:
                        self._cover_image = ImageTk.PhotoImage(cover)
                        self.cover.config(image=self._cover_image, text="")
                elif kind == "play_status":
                    gen, status = payload
                    if gen == self._gen:
                        self._set_status(status)
                elif kind == "error":
                    self._set_status("\u26a0 " + payload)
                elif kind == "proc_done":
                    if not self.stopping and payload == self._gen:
                        self._playback_ended()
        except queue.Empty:
            pass
        except Exception:
            traceback.print_exc()
        try:
            if self.root.winfo_exists():
                self.root.after(200, self._drain)
        except Exception:
            pass

    def _set_status(self, text):
        self.status.config(text=text)

    def _bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()


def main():
    root = tk.Tk()
    if MPV is None:
        messagebox.showwarning(
            "YouTube Player",
            "mpv could not be found.\nStart the app using its launcher.\n"
            "If this continues, check that the setup is complete.",
            parent=root,
        )
    if YTDLP is None:
        messagebox.showwarning(
            "YouTube Player",
            "yt-dlp could not be found.\nStart the app using its launcher.",
            parent=root,
        )
    PlayerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
