"""
hoot player: plays sets from the Hoot archive (hoot.joshw.info).

A set is a .zip of game data (PC-98, PC-88, X68000, MSX, FM-7, arcade ROMs,
...) that hoot emulates. hoot runs hidden under Wine (see hoot_backend.py);
this window lists the set's songs from hoot's game lists and drives hoot:
play, pause, stop, next/previous, random, loop forever, volume and
per-track length/fade overrides, like the other players.

hoot songs have no length information and most loop forever, so each song
plays for 3 minutes and fades out (or for its length override), unless
Loop forever is ticked. hoot can't seek: clicking the seek bar near the start
restarts the song.
"""
import os
import queue
import random
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import ttkbootstrap as tb
from PIL import Image, ImageTk

import hoot_backend
import library
from config import apply_global_font_scale, load_saved_font_size, resource_path
from player_launcher import attach_settings_sync, load_saved_theme, run_player
from players import (InteractiveProgressBar, _active_volume_players, get_saved_player_volume,
                     register_volume_player, set_player_volume)

DEFAULT_LENGTH = 180.0
DEFAULT_FADE = 8.0
FADE_STEPS_PER_SECOND = 3


def build_rows(zip_paths):
    """Playlist rows for these sets: one per song, in hoot's order. (The
    index already leaves out "stop" entries and sound-effect banks.)"""
    rows = []
    for zip_path in zip_paths:
        games = hoot_backend.games_for(zip_path)
        for gi, game in enumerate(games):
            prefix = f"{game['name']} - " if len(games) > 1 else ""
            for code, label in game["titles"]:
                rows.append({"file": os.path.abspath(zip_path), "game": gi, "code": code,
                             "title": prefix + (label or f"Song {code:02X}")})
    return rows


class HootPlayerWindow(tb.Window):
    core_handles_overrides = True  # length/fade are applied here (see player_core)

    def __init__(self, parent=None, audio_file=None, playlist=None, start_index=None):
        super().__init__(themename=load_saved_theme())
        self.parent = parent
        self.font_size = load_saved_font_size()
        apply_global_font_scale(self.font_size)

        sets = [p for p in (playlist or []) if isinstance(p, str)] or ([audio_file] if audio_file else [])
        self.sets = [os.path.abspath(p) for p in sets]
        self.audio_file = os.path.abspath(audio_file) if audio_file else (self.sets[0] if self.sets else "")
        self.playlist = []
        self.current_index = 0
        self._start_index = start_index

        self.server = None
        self.jobs = queue.Queue()
        self.ui_queue = queue.Queue()
        self.is_paused = False
        self.is_scrubbing = False
        self.current_position_seconds = 0.0
        self.total_duration_seconds = DEFAULT_LENGTH
        self.fade_seconds = DEFAULT_FADE
        self._play_started = None       # time.time() when the song started (pauses excluded)
        self._paused_at = None
        self._fading = False
        self._play_token = 0             # bumps on every play request; stale jobs skip
        self._volume_job_pending = False
        self._closed = False

        self.loop_forever_var = tk.BooleanVar(value=False)
        saved_volume = get_saved_player_volume()
        self.volume_var = tk.IntVar(value=saved_volume)
        self.volume_label_var = tk.StringVar(value=f"Volume: {saved_volume}%")
        register_volume_player(self)
        self.position_var = tk.StringVar(value="Position: 00:00:00")
        self.duration_var = tk.StringVar(value="Duration: 00:00:00")
        self.status_var = tk.StringVar(value="Starting hoot...")
        self.track_var = tk.StringVar(value="")
        self.seek_pct_var = tk.StringVar(value="0%")

        self.build_ui()
        try:
            icon_file = resource_path("assets/icons/hooticon.png")
            if icon_file.exists():
                self.iconphoto(False, tk.PhotoImage(file=str(icon_file)))
        except Exception:
            pass
        self.protocol("WM_DELETE_WINDOW", self.close)
        attach_settings_sync(self, on_font_changed=self.apply_live_font_size)

        threading.Thread(target=self._worker, daemon=True).start()
        self.after(50, self._poll)
        self._submit(self._job_prepare)

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        fs = self.font_size
        self.title("hoot Player")
        base_w = max(560, int(500 * (fs / 10)))
        base_h = max(560, int(660 * (fs / 10)))
        self.geometry(f"{base_w}x{base_h}")
        self.minsize(520, 520)

        pad = tb.Frame(self, padding=12)
        pad.pack(fill="both", expand=True)

        header = tb.Frame(pad)
        header.pack(side="top", fill="x", pady=(0, 6))
        tb.Button(header, text="📁", width=3, bootstyle="outline-primary",
                  command=self.on_browse_clicked).pack(side="left", anchor="center", padx=(0, 8))
        self.banner_canvas = tb.Canvas(header, height=85, highlightthickness=0)
        self.banner_canvas.pack(side="left", fill="x", expand=True)
        try:
            banner_path = resource_path("assets/icons/hootbanner.png")
            if banner_path.exists():
                self.raw_banner_img = Image.open(str(banner_path)).convert("RGBA")
                self.banner_image_item = self.banner_canvas.create_image(0, 0, anchor="nw")

                def resize_banner(event):
                    if event.width > 1 and event.height > 1:
                        img = self.raw_banner_img.resize((event.width, event.height), Image.Resampling.LANCZOS)
                        self.banner_photo = ImageTk.PhotoImage(img)
                        self.banner_canvas.itemconfig(self.banner_image_item, image=self.banner_photo)
                self.banner_canvas.bind("<Configure>", resize_banner)
        except Exception as e:
            print(f"[hoot] Could not load banner image: {e}")

        self.title_label = tb.Label(pad, text="Now Playing:\n" + os.path.basename(self.audio_file),
                                    font=("Arial", fs, "bold"), wraplength=460, justify="center")
        self.title_label.pack(pady=(0, 6))

        info = tb.Frame(pad)
        info.pack(fill="x", pady=(0, 4))
        status_sub = tb.Frame(info)
        status_sub.pack(side="left", padx=5)
        tb.Label(status_sub, textvariable=self.status_var, font=("Arial", fs)).pack(side="left")
        tb.Label(status_sub, text=" (", font=("Arial", fs)).pack(side="left")
        tb.Label(status_sub, textvariable=self.seek_pct_var, font=("Arial", fs, "bold")).pack(side="left")
        tb.Label(status_sub, text=")", font=("Arial", fs)).pack(side="left")
        tb.Label(info, textvariable=self.position_var, font=("Arial", fs)).pack(side="right", padx=5)

        progress = tb.Frame(pad)
        progress.pack(fill="x", pady=(2, 6))
        self.progress_bar_widget = InteractiveProgressBar(
            progress,
            get_duration_func=lambda: 0.0 if self.loop_forever_var.get() else self.total_duration_seconds,
            seek_func=self._on_seek_bar,
            seek_start_func=lambda: setattr(self, "is_scrubbing", True),
            seek_release_func=lambda: setattr(self, "is_scrubbing", False))
        self.progress_bar_widget.frame.pack(fill="x", expand=True)

        meta = tb.Frame(pad)
        meta.pack(fill="x", pady=(0, 8))
        tb.Label(meta, textvariable=self.track_var, font=("Arial", fs, "bold")).pack(side="left", padx=5)
        tb.Label(meta, textvariable=self.duration_var, font=("Arial", fs)).pack(side="right", padx=5)

        vol = tb.Frame(pad)
        vol.pack(fill="x", pady=(0, 8))
        tb.Label(vol, textvariable=self.volume_label_var, font=("Arial", fs)).pack(side="left", padx=5)
        self.volume_slider = tb.Scale(vol, from_=0, to=100, orient="horizontal", command=self.on_volume_slide)
        self.volume_slider.set(self.volume_var.get())
        self.volume_slider.pack(side="right", fill="x", expand=True, padx=5)

        self.list_frame = tb.LabelFrame(pad, text="Songs", padding=6)
        self.list_frame.pack(fill="both", expand=True, pady=(0, 10))
        self.playlist_listbox = tb.Listbox(self.list_frame, font=("Arial", fs), selectmode="single",
                                           exportselection=False)
        self.playlist_listbox.pack(side="left", fill="both", expand=True)
        sb = tb.Scrollbar(self.list_frame, orient="vertical", command=self.playlist_listbox.yview)
        sb.pack(side="right", fill="y")
        self.playlist_listbox.configure(yscrollcommand=sb.set)
        self.playlist_listbox.bind("<<ListboxSelect>>", self.on_playlist_select)
        self.playlist_listbox.bind("<Motion>", self.on_listbox_motion)
        self.playlist_listbox.bind("<Leave>", self.on_listbox_leave)

        controls = tb.Frame(pad)
        controls.pack(pady=4)
        tb.Button(controls, text="Stop", width=8, command=self.stop).grid(row=0, column=0, padx=2)
        tb.Button(controls, text="|<< Prev", width=8, command=self.prev_track).grid(row=0, column=1, padx=2)
        tb.Button(controls, text="Play/Pause", width=10, command=self.toggle_play_pause).grid(row=0, column=2, padx=2)
        tb.Button(controls, text="Next >>|", width=8, command=self.next_track).grid(row=0, column=3, padx=2)
        tb.Button(controls, text="Close", width=8, command=self.close).grid(row=0, column=4, padx=2)

        bottom = tb.Frame(pad)
        bottom.pack(fill="x", pady=(6, 0))
        tb.Button(bottom, text="Random", width=10, command=self.random_track).pack(side="left", expand=True)
        tb.Checkbutton(bottom, text="Loop forever", variable=self.loop_forever_var,
                       command=self._update_duration_label).pack(side="right")

    def apply_live_font_size(self, size):
        self.font_size = size
        apply_global_font_scale(size)
        try:
            self.title_label.configure(font=("Arial", size, "bold"))
            self.playlist_listbox.configure(font=("Arial", size))
        except tk.TclError:
            pass

    def get_dynamic_hover_color(self):
        try:
            if "dark" in self.style.theme_use().lower():
                return "#2a3b4c"
        except Exception:
            pass
        return "#e8f0fe"

    def on_listbox_motion(self, event):
        idx = self.playlist_listbox.nearest(event.y)
        color = self.get_dynamic_hover_color()
        for i in range(self.playlist_listbox.size()):
            self.playlist_listbox.itemconfig(i, background=color if i == idx else "")

    def on_listbox_leave(self, event):
        for i in range(self.playlist_listbox.size()):
            self.playlist_listbox.itemconfig(i, background="")

    def populate_playlist_listbox(self):
        self.playlist_listbox.delete(0, tk.END)
        for i, row in enumerate(self.playlist):
            self.playlist_listbox.insert(tk.END, f"{i + 1:02d}. {row['title']}")
        names = {self._game(r)["name"] for r in self.playlist if self._game(r)}
        self.list_frame.configure(text=f"Songs ({len(self.playlist)})" if len(names) != 1
                                  else f"Songs - {next(iter(names))} ({len(self.playlist)})")
        self.update_listbox_selection()

    def update_listbox_selection(self):
        try:
            self.playlist_listbox.selection_clear(0, tk.END)
            if 0 <= self.current_index < self.playlist_listbox.size():
                self.playlist_listbox.selection_set(self.current_index)
                self.playlist_listbox.see(self.current_index)
        except tk.TclError:
            pass

    def format_time(self, seconds):
        s = max(0, int(seconds or 0))
        return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"

    def _update_duration_label(self):
        if self.loop_forever_var.get():
            self.duration_var.set("Duration: Forever")
        else:
            self.duration_var.set(f"Duration: {self.format_time(self.total_duration_seconds)}")

    # ------------------------------------------------------------------ worker
    def _submit(self, fn, *args):
        self.jobs.put((fn, args))

    def _ui(self, fn, *args):
        self.ui_queue.put((fn, args))

    def _worker(self):
        while True:
            fn, args = self.jobs.get()
            if fn is None:
                return
            try:
                fn(*args)
            except hoot_backend.HootError as e:
                self._ui(self._set_error, str(e))
            except Exception as e:
                print(f"[hoot] {fn.__name__} failed: {e}")
                self._ui(self._set_error, f"{type(e).__name__}: {e}")

    def _poll(self):
        if self._closed:
            return
        try:
            while True:
                fn, args = self.ui_queue.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self._tick()
        self.after(250, self._poll)

    def _set_error(self, text):
        self.status_var.set("Error")
        self.title_label.configure(text=f"hoot problem:\n{text}")

    def _set_status(self, text):
        self.status_var.set(text)

    # ------------------------------------------------------------------ setup / start
    def _job_prepare(self):
        """Worker: set hoot up if needed, build the song list, start hoot."""
        if hoot_backend.IS_WINDOWS:
            raise hoot_backend.HootError("The hoot player currently runs on Linux only.")
        if not hoot_backend.is_installed():
            missing = hoot_backend.missing_requirements()
            if missing:
                self._ui(self._show_missing, missing)
                return
            self._ui(self._set_status, "Setting up hoot (first time, about 2 minutes)...")
            hoot_backend.setup_hoot(lambda msg: self._ui(self._set_status, msg))
        rows = build_rows(self.sets)
        self._ui(self._set_rows, rows)
        if not rows:
            raise hoot_backend.HootError(
                "hoot's game lists have no songs for " + ", ".join(os.path.basename(s) for s in self.sets))
        self._ui(self._set_status, "Starting hoot...")
        self.server = hoot_backend.HootServer()
        self.server.start(self.sets)
        self._ui(self._after_start)

    def _show_missing(self, missing):
        self.status_var.set("Error")
        text = ("The hoot player needs " + " and ".join(missing) + ".\n\n"
                "Install it with Options > Install Dependencies in the browser, or on "
                "Debian/Ubuntu/Mint:\n\n    sudo apt install wine p7zip-full\n\nthen open this set again.")
        self.title_label.configure(text="Missing: " + ", ".join(missing))
        messagebox.showerror("hoot Player", text, parent=self)

    def _set_rows(self, rows):
        self.playlist = rows
        self.current_index = 0
        if self._start_index is not None and 0 <= self._start_index < len(rows):
            self.current_index = self._start_index
        self.populate_playlist_listbox()
        self.track_var.set(f"Track: {self.current_index + 1} / {len(rows)}" if rows else "")

    def _after_start(self):
        self.apply_live_volume()
        if self.playlist:
            self.play_current_track()

    # ------------------------------------------------------------------ playback
    def _game(self, row):
        games = hoot_backend.games_for(row["file"])
        return games[row["game"]] if 0 <= row["game"] < len(games) else None

    def _track_key(self, i):
        if 0 <= i < len(self.playlist):
            return f"{self.playlist[i]['file']}#{i + 1}"
        return None

    def play_current_track(self):
        if not self.playlist or not self.server:
            return
        row = self.playlist[self.current_index]
        game = self._game(row)
        if not game:
            return
        self._play_token += 1
        override = library.get_override(self._track_key(self.current_index))
        if override:
            self.total_duration_seconds, self.fade_seconds = override
        else:
            self.total_duration_seconds, self.fade_seconds = DEFAULT_LENGTH, DEFAULT_FADE
        self.audio_file = row["file"]
        self._fading = False
        self.is_paused = False
        self._play_started = None
        self.current_position_seconds = 0.0
        self.position_var.set("Position: 00:00:00")
        self.seek_pct_var.set("0%")
        self._update_duration_label()
        self.title(f"hoot Player - {row['title']}")
        self.title_label.configure(text=f"Now Playing:\n{row['title']}\n{game['name']}")
        self.track_var.set(f"Track: {self.current_index + 1} / {len(self.playlist)}")
        self.update_listbox_selection()
        self.status_var.set("Loading...")
        self._submit(self._job_play, self._play_token, row, game)

    def _job_play(self, token, row, game):
        if token != self._play_token or not self.server:
            return
        if not self.server.is_running():
            self._ui(self._set_status, "Starting hoot...")
            self.server.start(self.sets)
            self.server.set_volume(self._volume_fraction())
        if self.server.paused:
            # Stopped/paused: wake hoot silently before switching songs
            self.server.resume()
            self.server.set_volume(0.0)
        if self.server.loaded != (hoot_backend.archive_name(row["file"]), game["name"]):
            self.server.load_game(row["file"], game)
        if token != self._play_token:
            return
        self.server.play_code(row["code"])
        # After the song request: loading a game resets hoot's mix level
        self.server.set_volume(self._volume_fraction())
        self._ui(self._started, token)

    def _started(self, token):
        if token != self._play_token:
            return
        self._play_started = time.time()
        self._paused_at = None
        self.status_var.set("Playing")

    def _tick(self):
        """Every 250 ms: position, end of song, hoot still alive."""
        if self._play_started is None or self.status_var.get() not in ("Playing", "Fading"):
            return
        if self.server and not self.server.is_running() and not self.server.paused:
            self._play_started = None
            self.status_var.set("Stopped")
            self.title_label.configure(text="hoot stopped.\n(Another hoot player window may have taken it over.)")
            return
        pos = time.time() - self._play_started
        self.current_position_seconds = pos
        length = self.total_duration_seconds
        forever = self.loop_forever_var.get()
        if not self.is_scrubbing:
            self.position_var.set(f"Position: {self.format_time(pos)}")
            if not forever and length > 0:
                self.seek_pct_var.set(f"{min(100, int(pos * 100 / length))}%")
            self.progress_bar_widget.update_progress(pos, 0.0 if forever else length)
        if forever:
            return
        if not self._fading and pos >= length:
            if self.fade_seconds > 0:
                self._fading = True
                self.status_var.set("Fading")
                self._submit(self._job_fade, self._play_token, self.fade_seconds)
            else:
                self._song_finished()
        elif self._fading and pos >= length + self.fade_seconds + 0.5:
            self._song_finished()

    def _job_fade(self, token, seconds):
        steps = max(1, int(seconds * FADE_STEPS_PER_SECOND))
        start = self._volume_fraction()
        t0 = time.time()
        for i in range(1, steps + 1):
            if token != self._play_token or not self.server:
                return
            self.server.set_volume(start * (1 - i / steps))
            delay = t0 + i * seconds / steps - time.time()
            if delay > 0:
                time.sleep(delay)

    def _song_finished(self):
        self._fading = False
        if self.current_index + 1 < len(self.playlist):
            self.current_index += 1
            self.play_current_track()
        else:
            self.stop()
            self.status_var.set("Finished")

    def toggle_play_pause(self):
        if not self.server:
            return
        if self.status_var.get() in ("Stopped", "Finished") or self._play_started is None:
            self.play_current_track()
            return
        if self.is_paused:
            self.is_paused = False
            if self._paused_at and self._play_started:
                self._play_started += time.time() - self._paused_at
            self._paused_at = None
            self.status_var.set("Fading" if self._fading else "Playing")
            self._submit(lambda: self.server and self.server.resume())
        else:
            self.is_paused = True
            self._paused_at = time.time()
            self.status_var.set("Paused")
            self._submit(lambda: self.server and self.server.pause())

    def stop(self):
        self._play_token += 1
        self._play_started = None
        self._fading = False
        self.is_paused = False
        self.status_var.set("Stopped")
        self.current_position_seconds = 0.0
        self.position_var.set("Position: 00:00:00")
        self.seek_pct_var.set("0%")
        try:
            self.progress_bar_widget.update_progress(0, self.total_duration_seconds)
        except Exception:
            pass
        # Most hoot drivers ignore "stop": silence hoot by suspending it
        self._submit(self._job_stop)

    def _job_stop(self):
        if self.server and self.server.is_running() and not self.server.paused:
            self.server.set_volume(0.0)
            self.server.pause()

    def prev_track(self):
        if self.playlist:
            self.current_index = (self.current_index - 1) % len(self.playlist)
            self.play_current_track()

    def next_track(self):
        if self.playlist:
            self.current_index = (self.current_index + 1) % len(self.playlist)
            self.play_current_track()

    def random_track(self):
        if len(self.playlist) > 1:
            choices = [i for i in range(len(self.playlist)) if i != self.current_index]
            self.current_index = random.choice(choices)
            self.play_current_track()

    def on_playlist_select(self, event):
        sel = self.playlist_listbox.curselection()
        if sel and sel[0] != self.current_index:
            self.current_index = sel[0]
            self.play_current_track()

    def _on_seek_bar(self, target):
        # hoot emulates in real time and can't jump: restart from the beginning
        if target < 5.0:
            self.play_current_track()
        else:
            self.status_var.set("Playing (hoot can't seek)")
            self.after(2000, lambda: self.status_var.get().startswith("Playing (")
                       and self.status_var.set("Playing"))

    # ------------------------------------------------------------------ volume
    def _volume_fraction(self):
        try:
            return max(0, min(150, int(self.volume_var.get()))) / 100.0
        except (tk.TclError, ValueError):
            return 1.0

    def on_volume_slide(self, val):
        set_player_volume(float(val), source_player=self)
        try:
            v = int(float(val))
            self.volume_var.set(v)
            self.volume_label_var.set(f"Volume: {v}%")
        except (tk.TclError, ValueError):
            pass
        self.apply_live_volume()

    def apply_live_volume(self):
        # Each change starts a Wine process: send only the latest value
        if self._volume_job_pending or self._fading:
            return
        self._volume_job_pending = True

        def job():
            self._volume_job_pending = False
            if self.server and not self._fading:
                self.server.set_volume(self._volume_fraction())
        self.after(150, lambda: self._submit(job))

    # ------------------------------------------------------------------ files
    def on_browse_clicked(self):
        start = os.path.dirname(self.audio_file) if self.audio_file else os.path.expanduser("~")
        path = filedialog.askopenfilename(parent=self, title="Open a hoot set", initialdir=start,
                                          filetypes=[("hoot sets", "*.zip"), ("All files", "*.*")])
        if not path:
            return
        rows = build_rows([path])
        if not rows:
            messagebox.showinfo("hoot Player", f"hoot's game lists don't know {os.path.basename(path)}.",
                                parent=self)
            return
        self.sets = [os.path.abspath(path)]
        self.playlist = rows
        self.current_index = 0
        self.populate_playlist_listbox()
        self.play_current_track()

    # ------------------------------------------------------------------ player_core hooks
    def core_current_track(self):
        return self._track_key(self.current_index) or self.audio_file

    def core_track_for_index(self, i):
        return self._track_key(i)

    def core_restart_current(self):
        self.play_current_track()

    def core_describe(self, track):
        """Title / game / publisher for Now Playing, history and MPRIS."""
        try:
            i = int(str(track).rsplit("#", 1)[1]) - 1
            row = self.playlist[i]
        except (IndexError, ValueError):
            return None
        game = self._game(row) or {}
        name = game.get("name", "")
        system = re.match(r"\[([^\]]+)\]", name)
        return {"title": row["title"], "artist": game.get("major", ""),
                "album": re.sub(r"^\[[^\]]+\]\s*", "", name) or name,
                "year": "", "system": None, "platform": system.group(1) if system else ""}

    # ------------------------------------------------------------------ close
    def close(self, event=None):
        if self._closed:
            return
        self._closed = True
        self._play_token += 1
        try:
            _active_volume_players.discard(self)
        except Exception:
            pass
        self.jobs.put((None, ()))
        server = self.server
        if server:
            server.shutdown()
        try:
            self.destroy()
        except Exception:
            pass


HootPlayer = HootPlayerWindow

if __name__ == "__main__":
    run_player(HootPlayerWindow)
