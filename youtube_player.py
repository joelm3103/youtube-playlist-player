#!/usr/bin/env python3
"""YouTube Player — lightweight native YouTube radio & playlist player for Windows.

Stack: tkinter (GUI) + mpv (media engine, C) + yt-dlp (playlist resolver).
No browser, no Electron: ~60-100 MB RAM, instant start.

Usage:
    python youtube_player.py

Tidak butuh link: ketik nama lagu/artis -> radio otomatis (Mix - ...) dibangun
dari hasil pencarian YouTube. Atau tempel link playlist / radio / video.
"""

import json
import queue
import shutil
import subprocess
import sys
import threading
import webbrowser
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
        raise RuntimeError("yt-dlp tidak ditemukan. Install dulu: pip install yt-dlp")
    cmd = YTDLP + ["-J", "--flat-playlist", "--no-warnings", "--no-colors"] + args
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        raise RuntimeError(err[-400:] or "yt-dlp gagal")
    return json.loads(r.stdout)


def search_radio(query):
    """Cari lagu pertama, bangun URL radio (Mix - ...) dari video tsb."""
    data = ytdlp_json(["ytsearch1:" + query])
    entries = data.get("entries") or []
    if not entries:
        raise RuntimeError(f"Tidak ada hasil untuk: {query}")
    vid = entries[0].get("id")
    title = entries[0].get("title") or query
    url = f"https://www.youtube.com/watch?v={vid}&list=RD{vid}"
    return url, title


def resolve_link(url):
    data = ytdlp_json([url])
    title = data.get("title") or url
    return url, title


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


# --- app ------------------------------------------------------------------
class PlayerApp:
    def __init__(self, root):
        self.root = root
        self.items = load_lib()
        self.proc = None
        self.stopping = False
        self.audio = tk.BooleanVar(value=True)
        self.loop = tk.BooleanVar(value=False)
        self.shuffle = tk.BooleanVar(value=False)
        self.msg_q = queue.Queue()

        root.title("YouTube Player")
        root.configure(bg=BG)
        root.geometry("580x580")
        root.minsize(480, 480)

        self._build_ui()
        self.refresh_list()
        self.entry.focus_set()
        self._set_status("Siap. Ketik lagu/artis, atau tempel link YouTube.")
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
            text="Ketik nama lagu/artis \u2192 radio otomatis. Atau tempel link YouTube.",
        )
        hint.pack(fill="x", padx=14, pady=(0, 8))

        # library
        lib = tk.LabelFrame(
            self.root, text=" Library ", bg=BG, fg=MUT, font=("Segoe UI", 9),
            bd=0, highlightthickness=0,
        )
        lib.pack(fill="both", expand=True, padx=14)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "YT.Vertical.TScrollbar", background=BG2, troughcolor=BG,
            bordercolor=BG, arrowcolor=MUT, lightcolor=BG2, darkcolor=BG2,
        )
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

        # controls
        ctl = tk.Frame(self.root, bg=BG)
        ctl.pack(fill="x", padx=14, pady=(8, 2))

        def mk_btn(text, cmd, w):
            return tk.Button(
                ctl, text=text, command=cmd, bg=BG2, fg=FG,
                activebackground=ACC, activeforeground="white", relief="flat",
                width=w, font=("Segoe UI", 10), cursor="hand2",
            )

        mk_btn("\u25b6 Putar", self.play_selected, 8).pack(side="left", padx=(0, 4))
        mk_btn("\u23f9 Stop", self.stop, 8).pack(side="left", padx=4)
        mk_btn("\u274c Hapus", self.remove_selected, 8).pack(side="left", padx=4)
        mk_btn("\U0001f310 Browser", self.open_browser, 9).pack(side="left", padx=4)

        tk.Checkbutton(
            ctl, text="\U0001f3b5 Audio", variable=self.audio, bg=BG, fg=FG,
            selectcolor=BG2, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="right", padx=2)
        tk.Checkbutton(
            ctl, text="\u21ba Ulang", variable=self.loop, bg=BG, fg=FG,
            selectcolor=BG2, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="right", padx=2)
        tk.Checkbutton(
            ctl, text="\U0001f500 Acak", variable=self.shuffle, bg=BG, fg=FG,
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
            self.listbox.insert("end", "  (kosong - ketik lagu di atas untuk mulai)")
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
        self._set_status("Mencari…")
        self._bg(lambda: self._resolve(raw))

    def _resolve(self, raw):
        try:
            if is_url(raw):
                url, title = resolve_link(raw)
            else:
                url, title = search_radio(raw)
            kind = classify(url)
            name = f"{kind}: {title}"
            self._add_item(name, url, kind)
            self.msg_q.put(("play", (url, name)))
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
        if not MPV:
            self._set_status("mpv tidak ditemukan. Install: scoop install mpv")
            return
        cmd = [MPV]
        if self.audio.get():
            cmd += ["--no-video", "--ytdl-format=bestaudio[ext=m4a]/bestaudio/best"]
        if self.loop.get():
            cmd += ["--loop-playlist=inf"]
        if self.shuffle.get():
            cmd += ["--shuffle"]
        cmd += [
            "--no-resume-playback",
            "--term-playing-msg=now-playing:${media-title}",
            url,
        ]
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.proc = None
            self._set_status(f"Gagal menjalankan mpv: {e}")
            return
        self.stopping = False
        self._set_status(f"Memutar: {name or url}")
        threading.Thread(target=self._read_proc, args=(self.proc,), daemon=True).start()

    def stop(self):
        self.stopping = True
        if self.proc is not None:
            pid = self.proc.pid
            if self.proc.poll() is None:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                )
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    pass
            self.proc = None
        self._set_status("Berhenti.")

    def remove_selected(self):
        sel = self.listbox.curselection()
        if not sel or not self.items:
            return
        idx = sel[0]
        if idx >= len(self.items):
            return
        it = self.items[idx]
        if not messagebox.askyesno(
            "YouTube Player", f"Hapus '{it['name']}' dari library?",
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

    # --- mpv reader / queue ----------------------------------------------
    def _read_proc(self, proc):
        for line in proc.stderr:
            line = line.strip()
            if line.startswith("now-playing:"):
                title = line[len("now-playing:"):].strip()
                self.msg_q.put(("status", "Memutar: " + title))
        self.msg_q.put(("proc_done", None))

    def _drain(self):
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                if kind == "status":
                    self._set_status(payload)
                elif kind == "play":
                    self.play_url(payload[0], payload[1])
                elif kind == "error":
                    self._set_status("\u26a0 " + payload)
                    messagebox.showerror("YouTube Player", payload, parent=self.root)
                elif kind == "proc_done":
                    if not self.stopping:
                        self.proc = None
                        self._set_status("Playback selesai.")
        except queue.Empty:
            pass
        self.root.after(200, self._drain)

    def _set_status(self, text):
        self.status.config(text=text)

    def _bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()


def main():
    root = tk.Tk()
    if MPV is None:
        messagebox.showwarning(
            "YouTube Player",
            "mpv tidak ditemukan.\nInstall: scoop install mpv\n"
            "Lalu jalankan ulang aplikasi.",
            parent=root,
        )
    if YTDLP is None:
        messagebox.showwarning(
            "YouTube Player",
            "yt-dlp tidak ditemukan.\nInstall: pip install yt-dlp",
            parent=root,
        )
    PlayerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
