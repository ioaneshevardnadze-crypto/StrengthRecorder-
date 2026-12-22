"""StrengthRecorder: GPU screen/app recorder with instant clips (Windows 10/11).
Needs Python 3 and FFmpeg 8.1+ (ffmpeg.exe next to this file, or on PATH)."""
import ctypes, os, queue, shutil, subprocess, threading, time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import ttk, messagebox

HERE = Path(__file__).resolve().parent
FFMPEG = str(HERE / "ffmpeg.exe") if (HERE / "ffmpeg.exe").exists() else "ffmpeg"
OUT = Path.home() / "Videos" / "StrengthRecorder"
BUF = OUT / ".buffer"
SEG = 2  # seconds per buffer piece
NOWIN = 0x08000000
user32 = ctypes.windll.user32

def run(args):
    return subprocess.run([FFMPEG, "-hide_banner", *args], capture_output=True,
                          text=True, errors="ignore", creationflags=NOWIN)

def windows():
    found = {}
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd):
            text = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, text, n + 1)
            found[f"App: {text.value[:60]}  [{hwnd}]"] = hwnd
        return True
    user32.EnumWindows(proto(each), 0)
    return found

def audio_devices():
    log = run(["-list_devices", "true", "-f", "dshow", "-i", "dummy"]).stderr
    return [l.split('"')[1] for l in log.splitlines() if l.rstrip().endswith("(audio)")]

def best_encoder():
    for enc in ("h264_nvenc", "h264_amf", "h264_qsv"):
        test = run(["-f", "lavfi", "-i", "color=s=640x360", "-frames:v", "1",
                    "-c:v", enc, "-f", "null", "-"])
        if test.returncode == 0:
            return enc
    return "libx264"

class App:
    def __init__(self, root):
        self.root, self.proc, self.rec_from = root, None, None
        self.msgs, self.down = queue.Queue(), {}
        self.encoder = best_encoder()
        root.title("StrengthRecorder")
        root.geometry("1180x720")
        root.minsize(1100, 680)
        bg, panel, fg, blue = "#1d1f26", "#2b2e38", "#e8e8e8", "#2c4bc4"
        root.configure(bg=bg)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", background=panel, foreground=fg, fieldbackground=bg)
        style.configure("TButton", background="#3c404d", padding=7)
        style.map("TButton", background=[("active", blue)])
        style.map("TCombobox", fieldbackground=[("readonly", bg)],
                  foreground=[("readonly", fg)])

        bottom = ttk.Frame(root, padding=10)
        bottom.pack(side="bottom", fill="x")
        left = ttk.Frame(root, padding=8)
        left.pack(side="left", fill="y", padx=(6, 0), pady=6)
        ttk.Label(left, text="Sources (click to choose)").pack(anchor="w")
        self.list = tk.Listbox(left, width=34, bg=bg, fg=fg, selectbackground=blue,
                               borderwidth=0, highlightthickness=0,
                               activestyle="none", exportselection=False)
        self.list.pack(fill="y", expand=True, pady=6)
        self.list.bind("<<ListboxSelect>>", self.pick)
        ttk.Button(left, text="Refresh list", command=self.refresh).pack(fill="x")
        self.view = tk.Label(root, bg="black", fg=fg, text="Loading preview...")
        self.view.pack(side="left", fill="both", expand=True, padx=6, pady=6)

        settings = ttk.Frame(bottom)
        settings.pack(side="left")
        def row(i, label, values, default, editable=False):
            col = 0 if i < 3 else 2
            ttk.Label(settings, text=label).grid(row=i % 3, column=col, sticky="w", padx=6)
            c = ttk.Combobox(settings, values=values, width=22,
                             state="normal" if editable else "readonly")
            c.set(default)
            c.grid(row=i % 3, column=col + 1, pady=3)
            return c

        self.fps = row(0, "FPS", [30, 60, 80, 100, 120, 144, 165, 240], "60", True)
        self.size = row(1, "Resolution", ["1280x720", "1920x1080", "2560x1440"], "1920x1080")
        self.rate = row(2, "Quality (Mbps)", [10, 20, 35, 50, 80], "20", True)
        self.audio = row(3, "Audio", ["None", *audio_devices()], "None")
        self.length = row(4, "Clip length (s)", [15, 30, 60, 120, 300], "30", True)

        controls = ttk.Frame(bottom)
        controls.pack(side="right")
        def button(text, command):
            b = ttk.Button(controls, text=text, command=command, width=26)
            b.pack(pady=2)
            return b
        self.start_btn = button("Start clipping", self.toggle)
        button("Save clip (F8)", self.clip)
        self.rec_btn = button("Record (F9)", self.record)
        button("Open videos folder", lambda: os.startfile(OUT))
        self.status = ttk.Label(bottom, text=f"Ready. Encoder: {self.encoder}", wraplength=220)
        self.status.pack(side="left", padx=14)

        self.source = tk.StringVar(value="Screen 1")
        self.preview, self.frame = None, None
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()
        self.show_preview()
        self.poll_keys()
        self.tick()

    def refresh(self):
        self.apps = windows()
        screens = [f"Screen {i + 1}" for i in range(user32.GetSystemMetrics(80))]
        self.names = screens + list(self.apps)
        self.list.delete(0, "end")
        for name in self.names:
            self.list.insert("end", name.rsplit("  [", 1)[0])
        if self.source.get() in self.names:
            self.list.selection_set(self.names.index(self.source.get()))

    def pick(self, _):
        chosen = self.list.curselection()
        if not chosen:
            return
        if self.proc:
            self.status["text"] = "Press Stop before changing the source"
            return
        self.source.set(self.names[chosen[0]])
        self.stop_preview()

    def stop_preview(self):
        if self.preview:
            self.preview.kill()
        self.preview, self.frame, self.shown = None, None, None
        self.view.configure(image="", text="Loading preview...")

    def start_preview(self):
        src = self.source.get()
        target = (f"monitor_idx={int(src.split()[1]) - 1}" if src.startswith("Screen ")
                  else f"hwnd={self.apps.get(src, 0)}")
        chain = (f"gfxcapture={target}:max_framerate=10:width=640:height=360"
                 ":resize_mode=scale_aspect,hwdownload,format=bgra,format=rgb24[v]")
        proc = self.preview = subprocess.Popen(
            [FFMPEG, "-loglevel", "quiet", "-filter_complex", chain, "-map", "[v]",
             "-c:v", "ppm", "-f", "image2pipe", "-flush_packets", "1", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=NOWIN)

        def read():
            size = len(b"P6\n640 360\n255\n") + 640 * 360 * 3
            while len(data := proc.stdout.read(size)) == size:
                if proc is self.preview:
                    self.frame = data
        threading.Thread(target=read, daemon=True).start()

    def show_preview(self):
        if self.root.state() == "iconic":  # minimised: no preview, saves performance
            if self.preview:
                self.stop_preview()
        elif not self.preview:
            self.start_preview()
        elif self.frame and self.frame is not self.shown:
            self.shown = self.frame
            self.image = tk.PhotoImage(data=self.shown, format="PPM")
            self.view.configure(image=self.image, text="")
        elif self.preview.poll() is not None:
            self.view.configure(image="", text="No preview. Pick another source\nor press Refresh list.")
        self.root.after(100, self.show_preview)

    def command(self):
        fps, mbps = int(self.fps.get()), int(self.rate.get())
        w, h = self.size.get().split("x")
        src = self.source.get()
        target = (f"monitor_idx={int(src.split()[1]) - 1}" if src.startswith("Screen ")
                  else f"hwnd={self.apps[src]}")
        chain = (f"gfxcapture={target}:max_framerate={fps}:width={w}:height={h}"
                 f":resize_mode=scale_aspect,fps={fps}")
        if self.encoder == "h264_qsv":
            chain += ",hwmap=derive_device=qsv,format=qsv"
        elif self.encoder == "libx264":
            chain += ",hwdownload,format=bgra,format=yuv420p"
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning"]
        sound = self.audio.get()
        if sound != "None":
            cmd += ["-thread_queue_size", "1024", "-f", "dshow", "-i", f"audio={sound}"]
        cmd += ["-filter_complex", chain + "[v]", "-map", "[v]"]
        if sound != "None":
            cmd += ["-map", "0:a", "-c:a", "aac", "-b:a", "192k"]
        cmd += ["-c:v", self.encoder, "-b:v", f"{mbps}M", "-g", str(fps * SEG)]
        if self.encoder == "libx264":
            cmd += ["-preset", "ultrafast"]
        return cmd + ["-f", "segment", "-segment_time", str(SEG),
                      "-reset_timestamps", "1", str(BUF / "s%07d.ts")]

    def toggle(self):
        if self.proc:
            self.stop()
            return
        if "Unknown filter" in (r := run(["-h", "filter=gfxcapture"])).stdout + r.stderr:
            messagebox.showerror("StrengthRecorder", "Your FFmpeg is too old. Get 8.1 or newer.")
            return
        try:
            int(self.length.get())
            cmd = self.command()
        except (ValueError, KeyError):
            messagebox.showerror("StrengthRecorder", "Check your settings and pick the app again.")
            return
        shutil.rmtree(BUF, ignore_errors=True)
        BUF.mkdir(parents=True, exist_ok=True)
        self.log = open(OUT / "ffmpeg.log", "w")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=self.log,
                                     creationflags=NOWIN)
        self.start_btn["text"] = "Stop"
        self.status["text"] = "Clipping is on"

    def segments(self):
        return sorted(BUF.glob("s*.ts"))

    def save(self, files, kind):
        if not files:
            self.status["text"] = "Nothing captured yet"
            return
        job = OUT / f".job{time.time_ns()}"
        job.mkdir()
        for f in files:  # hard links are instant and use no extra space
            os.link(f, job / f.name)
        dest = OUT / f"{kind}_{time.strftime('%Y-%m-%d_%H-%M-%S')}.mp4"

        def work():
            listing = job / "list.txt"
            listing.write_text("".join(f"file '{f.name}'\n" for f in files))
            r = run(["-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                     "-c", "copy", str(dest)])  # copy = no re-encoding
            if r.returncode == 0:
                shutil.rmtree(job, ignore_errors=True)
                self.msgs.put(f"Saved {dest.name}")
            else:
                self.msgs.put(f"Save failed, footage kept in {job.name}")
        threading.Thread(target=work).start()

    def clip(self):
        if self.proc:
            count = -(-int(self.length.get()) // SEG) + 1
            self.save(self.segments()[-count:], "Clip")

    def record(self):
        if not self.proc:
            self.toggle()
            if not self.proc:
                return
        if self.rec_from is None:
            files = self.segments()
            self.rec_from = files[-1].name if files else ""
            self.rec_btn["text"] = "Stop recording (F9)"
            self.status["text"] = "Recording..."
        else:
            self.save([f for f in self.segments() if f.name >= self.rec_from], "Recording")
            self.rec_from = None
            self.rec_btn["text"] = "Record (F9)"

    def stop(self):
        proc, self.proc = self.proc, None
        try:
            proc.communicate(b"q", timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
        self.log.close()
        if self.rec_from is not None:
            self.save([f for f in self.segments() if f.name >= self.rec_from], "Recording")
            self.rec_from = None
        self.start_btn["text"] = "Start clipping"
        self.rec_btn["text"] = "Record (F9)"

    def poll_keys(self):
        for key, action in ((0x77, self.clip), (0x78, self.record)):  # F8, F9
            pressed = bool(user32.GetAsyncKeyState(key) & 0x8000)
            if pressed and not self.down.get(key):
                action()
            self.down[key] = pressed
        self.root.after(40, self.poll_keys)

    def tick(self):
        while not self.msgs.empty():
            self.status["text"] = self.msgs.get()
        if self.proc and self.proc.poll() is not None:
            self.stop()
            self.status["text"] = "Capture stopped. See ffmpeg.log in the videos folder."
        elif self.proc:  # delete buffer pieces that are too old to be needed
            keep = int(self.length.get() or 30) // SEG + 5
            for f in self.segments()[:-keep]:
                if self.rec_from is None or f.name < self.rec_from:
                    f.unlink(missing_ok=True)
        self.root.after(1000, self.tick)

    def close(self):
        if self.proc:
            self.stop()
        if self.preview:
            self.preview.kill()
        self.root.destroy()

if __name__ == "__main__":
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    OUT.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    App(root)
    root.mainloop()
