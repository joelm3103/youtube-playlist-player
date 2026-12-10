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
import json
import os
import queue
import random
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

APP_DIR = Path(__file__).resolve().parent
LIBRARY_FILE = APP_DIR / "playlists.json"

# --- theme ----------------------------------------------------------------
BG = "#14181d"
BG2 = "#1d232b"
FG = "#e8eaed"
MUT = "#9aa4af"
ACC = "#f97316"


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
                out.append({"title": e.get("title") or f"Track {i+1}", "url": u})
            entries = out if out else [{"title": data.get("title") or "Video", "url": url}]
        else:
            entries = [{"title": data.get("title") or "Video", "url": url}]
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
            while True:
                buf = ctypes.create_string_buffer(16384)
                read = wintypes.DWORD(0)
                if not self._k32.ReadFile(self._h, buf, 16384, ctypes.byref(read), None):
                    break
                if read.value == 0:
                    break
                self._buf += buf.raw[: read.value]
                while b"\n" in self._buf:
                    line, self._buf = self._buf.split(b"\n", 1)
                    try:
                        self._events.put(json.loads(line.decode("utf-8", "replace")))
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
        if self._h is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(self._h)
            except Exception:
                pass
            self._h = None


# --- app ------------------------------------------------------------------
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
        self._ipc_jobs = queue.Queue()
        threading.Thread(target=self._ipc_worker, daemon=True).start()
        self.audio = tk.BooleanVar(value=True)
        self.loop = tk.BooleanVar(value=False)
        self.shuffle = tk.BooleanVar(value=False)
        self.msg_q = queue.Queue()

        root.title("YouTube Player")
        root.configure(bg=BG)
        root.geometry("780x600")
        root.minsize(640, 520)

        self._build_ui()
        self.refresh_list()
        self.entry.focus_set()
        self._set_status("Ready. Enter a song or artist, or paste a YouTube link.")
        self.root.after(200, self._drain)

    # --- UI ---------------------------------------------------------------
    def _build_ui(self):
        # input row
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", padx=14, pady=(14, 2))
        self.entry = tk.Entry(
            top, bg=BG2, fg=FG, insertbackground=FG, relief="flat",
            font=("Segoe UI", 11),
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=6)
        self.entry.bind("<Return>", lambda e: self.start_radio())
        btn = tk.Button(
            top, text="\u25b6 Radio", command=self.start_radio, bg=ACC, fg="white",
            relief="flat", font=("Segoe UI", 10, "bold"), padx=16, cursor="hand2",
            activebackground="#ff8a3d", activeforeground="white",
        )
        btn.pack(side="left", padx=(8, 0))

        hint = tk.Label(
            self.root, bg=BG, fg=MUT, font=("Segoe UI", 9), anchor="w",
            text="Enter a song or artist and click Radio, or paste a YouTube link.",
        )
        hint.pack(fill="x", padx=14, pady=(0, 8))

        # two panes: library | now playing
        mid = tk.Frame(self.root, bg=BG)
        mid.pack(fill="both", expand=True, padx=14)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "YT.Vertical.TScrollbar", background=BG2, troughcolor=BG,
            bordercolor=BG, arrowcolor=MUT, lightcolor=BG2, darkcolor=BG2,
        )

        lib = tk.LabelFrame(
            mid, text=" Library ", bg=BG, fg=MUT, font=("Segoe UI", 9),
            bd=0, highlightthickness=0,
        )
        lib.pack(side="left", fill="both", expand=True, padx=(0, 4))
        self.listbox = tk.Listbox(
            lib, bg=BG2, fg=FG, selectbackground=ACC, selectforeground="white",
            relief="flat", font=("Segoe UI", 10), activestyle="none",
            highlightthickness=0, bd=0,
        )
        sb = ttk.Scrollbar(lib, orient="vertical", command=self.listbox.yview,
                           style="YT.Vertical.TScrollbar")
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
        sb.pack(side="right", fill="y", pady=6, padx=(0, 6))
        self.listbox.bind("<Double-Button-1>", lambda e: self.play_selected())

        np = tk.LabelFrame(
            mid, text=" Now Playing ", bg=BG, fg=MUT, font=("Segoe UI", 9),
            bd=0, highlightthickness=0,
        )
        np.pack(side="left", fill="both", expand=True, padx=(4, 0))
        self.npbox = tk.Listbox(
            np, bg=BG2, fg=FG, selectbackground="#3b4a5c",
            selectforeground="white", relief="flat", font=("Segoe UI", 9),
            activestyle="none", highlightthickness=0, bd=0,
        )
        sb2 = ttk.Scrollbar(np, orient="vertical", command=self.npbox.yview,
                            style="YT.Vertical.TScrollbar")
        self.npbox.configure(yscrollcommand=sb2.set)
        self.npbox.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
        sb2.pack(side="right", fill="y", pady=6, padx=(0, 6))
        self.npbox.bind("<Double-Button-1>", lambda e: self._on_np_dblclick())

        # controls
        ctl = tk.Frame(self.root, bg=BG)
        ctl.pack(fill="x", padx=14, pady=(8, 2))

        def mk_btn(text, cmd, w):
            return tk.Button(
                ctl, text=text, command=cmd, bg=BG2, fg=FG,
                activebackground=ACC, activeforeground="white", relief="flat",
                width=w, font=("Segoe UI", 10), cursor="hand2",
            )

        mk_btn("\u25b6 Play", self.play_selected, 7).pack(side="left", padx=(0, 4))
        self.pause_btn = mk_btn("\u23f8 Pause", self.toggle_pause, 7)
        self.pause_btn.pack(side="left", padx=4)
        mk_btn("\u23ee Prev", self.prev_track, 7).pack(side="left", padx=4)
        mk_btn("\u23ed Next", self.next_track, 7).pack(side="left", padx=4)
        mk_btn("\u23f9 Stop", self.stop, 7).pack(side="left", padx=4)
        mk_btn("\u274c Remove", self.remove_selected, 7).pack(side="left", padx=4)
        mk_btn("\U0001f310 Browser", self.open_browser, 8).pack(side="left", padx=4)

        tk.Checkbutton(
            ctl, text="\U0001f3b5 Audio", variable=self.audio, bg=BG, fg=FG,
            selectcolor=BG2, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="right", padx=2)
        tk.Checkbutton(
            ctl, text="\u21ba Repeat", variable=self.loop, bg=BG, fg=FG,
            selectcolor=BG2, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2", command=self._on_loop_toggle,
        ).pack(side="right", padx=2)
        tk.Checkbutton(
            ctl, text="\U0001f500 Shuffle", variable=self.shuffle, bg=BG, fg=FG,
            selectcolor=BG2, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="right", padx=2)

        # status
        self.status = tk.Label(
            self.root, bg=BG, fg=MUT, anchor="w", font=("Segoe UI", 9),
        )
        self.status.pack(fill="x", padx=14, pady=(2, 12))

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
        shuffle = self.shuffle.get()
        self._set_status("Building the queue\u2026 Large mixes can take a moment.")
        self._bg(lambda: self._prepare_play(url, name, gen, shuffle))

    def _prepare_play(self, url, name, gen, shuffle):
        try:
            entries = playlist_entries(url)
            if shuffle:
                random.shuffle(entries)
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
        pipe = f"ytplayer{os.getpid()}"
        cmd += [
            f"--input-ipc-server={pipe}",
            f"--playlist={m3u}",
            "--no-resume-playback",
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
        self.pause_btn.config(text="\u23f8 Pause")
        self._update_np_list()
        self._set_status(f"Playing: {name} ({len(entries)} tracks)")
        threading.Thread(target=self._connect_ipc, args=(pipe, gen), daemon=True).start()
        threading.Thread(target=self._read_proc, args=(self.proc, gen), daemon=True).start()
        self._schedule_poll()

    def _connect_ipc(self, pipe, gen):
        mpc = Mpc(pipe)
        ok = mpc.connect(timeout=12)
        if ok and gen == self._gen and not self.stopping:
            self.mpc = mpc
        elif not ok:
            self.msg_q.put((
                "status",
                "Playback is still running, but track controls are unavailable.",
            ))
        else:
            mpc.close()

    def _on_loop_toggle(self):
        self._ipc(lambda m: m and m.connected and m.send(
            ["set_property", "loop-playlist", "inf" if self.loop.get() else "no"]))

    def toggle_pause(self):
        if not (self.mpc and self.mpc.connected) or self.proc is None:
            return
        self.paused = not self.paused
        self._ipc(lambda m: m and m.connected and m.send(["set_property", "pause", self.paused]))
        self.pause_btn.config(text="\u25b6 Resume" if self.paused else "\u23f8 Pause")

    def prev_track(self):
        self._ipc(lambda m: m and m.connected and m.send(["playlist-prev"]))

    def next_track(self):
        self._ipc(lambda m: m and m.connected and m.send(["playlist-next"]))

    def _on_np_dblclick(self):
        sel = self.npbox.curselection()
        if sel and self.mpc and self.mpc.connected:
            self.jump_to(sel[0])

    def jump_to(self, idx):
        if not (self.mpc and self.mpc.connected):
            return
        self._ipc(lambda m: m and m.connected and m.send(["set_property", "playlist-pos", idx]))
        self.npbox.selection_clear(0, "end")
        self.npbox.selection_set(idx)
        self.npbox.see(idx)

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
        self._ipc_jobs.put(lambda: job(self.mpc))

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
        self.pause_btn.config(text="\u23f8 Pause")
        self.now_playing = []
        self._update_np_list()
        self._set_status("Stopped.")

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
        self.npbox.delete(0, "end")
        if not self.now_playing:
            self.npbox.insert("end", "  (Nothing playing. Choose a library entry and click Play.)")
        for i, e in enumerate(self.now_playing):
            self.npbox.insert("end", f"{i+1}. {e['title']}")

    def _schedule_poll(self):
        if not self._polling:
            self._polling = True
            self.root.after(3000, self._poll)

    def _poll(self):
        self._polling = False
        try:
            if not self.root.winfo_exists():
                return
        except Exception:
            return
        if self.stopping or self.proc is None:
            return
        if self.proc.poll() is not None:
            self._playback_ended()
            return
        if self.mpc and self.mpc.connected:
            if self._ipc_jobs.qsize() <= 2:
                self._ipc(self._request_pos)
        self._schedule_poll()

    def _request_pos(self, m):
        if not m or not m.connected:
            return
        res = m.cmd(["get_property", "playlist-pos"])
        if res and (res[1] is None or res[1] == "success") and isinstance(res[0], int):
            self.msg_q.put(("posinfo", res[0]))

    def _playback_ended(self):
        self.proc = None
        self.mpc = None
        self.now_playing = []
        self._update_np_list()
        self.paused = False
        self.pause_btn.config(text="\u23f8 Pause")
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
                    self.msg_q.put(("status", "Playing: " + title))
            if debug_f is not None:
                debug_f.close()
        except Exception:
            pass
        if gen == self._gen:
            self.msg_q.put(("proc_done", None))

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
                elif kind == "posinfo":
                    pos = payload
                    if pos is not None and self.now_playing and 0 <= pos < len(self.now_playing):
                        title = self.now_playing[pos].get("title") or f"Track {pos+1}"
                        self._set_status(f"Playing: {title} ({pos+1}/{len(self.now_playing)})")
                        self.npbox.selection_clear(0, "end")
                        self.npbox.selection_set(pos)
                        self.npbox.see(pos)
                elif kind == "error":
                    self._set_status("\u26a0 " + payload)
                elif kind == "proc_done":
                    if not self.stopping:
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
