"""Bench GUI for the expo board over USB: three graphs and the controls.

For benchtop testing of the electronics and the software logic, not visitors.
The board stays plugged into this laptop; no Wi-Fi, no phone, no browser.

    python expo/host/bench_gui.py                 # the board's USB port (asked if several)
    python expo/host/bench_gui.py --port COM8     # or /dev/cu.usbmodem1101 on a Mac
    python expo/host/bench_gui.py --mock          # the simulated board: no hardware

Three graphs, stacked on one time axis (the last N seconds):
  1. cuff pressure, mmHg (pressure glitches dropped and smoothed, as the
     results analysis does);
  2. relative blood volume, dV*L in um = 229 dOD_red + 1555 dOD_IR, distal
     (solid; the band the result uses) and proximal (dashed, from the SP
     lines; shown only), each against its own reference.
     dOD = ln(reference / light): host/mapquest's pipeline steps 2 and 3,
     dark offsets included. The reference is the light over the 2 s before
     deflation, as the analysis uses; "Zero volume" sets both to now;
  3. accelerometer, raw counts: X, Y, Z of each band's IMU (distal solid,
     proximal dashed), to see what the IMU picks up around the return of
     flow. The counts per g come from the board's INFO (imu_acc_lsb_per_g):
     16384 at expo_fw's +-2 g (200 Hz since 2026-11-23), 8192 at +-4 g.

Data folder (expo/BENCH.md): --data-dir, else $MAPQUEST_BENCH_DIR, else
~/Documents/MAPQuest-bench in a packaged build, else expo/results/bench. The
log box shows it at startup. Data logic lives in benchdata.py (no Tk).

Reference cuff (ground truth): type an automated cuff's SYS / DIA (and HR) for a
run, before or after it, and "Save reference" appends it to references.csv in
the data folder (several per run are averaged) and to that run's run.json. The
GUI's own readings go to bench_results.csv beside it; the box shows each run's
reading minus the cuff's SYS and MAP (DIA + (SYS - DIA) / 3), and the mean and
SD over every run that has both.

Left: the connected parts, START / RUN / DUMP (Esc always dumps), Zero cuff,
Refresh sensors (R), VALVE TEST, and the result of each run from the results
manager (expotool/results.py).

Recording: "Start recording" streams every line from the board (pressure
gauge, both PPGs, both IMUs, the valve controller, status, events, errors) and
every button press to <data>/run_<NNNN>/raw.txt as it arrives, starting with
the ~15 s already in memory (the pre-roll the analysis uses). Runs are
numbered consecutively on from the highest in the data folder (from source's
default folder, also expo_results.csv and results/raw); on stop the folder is
renamed for the runs it holds (run_0008, run_0008-0009, or no_run_<time> if
none reached DEFLATE); "Stop recording" closes it and writes one CSV per
stream beside it (pressure, ppg_distal, ppg_proximal, imu, valve_control,
status, events, buttons). A run finished without a recording is auto-saved as
its own run_<NNNN> folder. Every run folder has a run.json (board, result,
references). raw.txt also replays with ``expo_results.py --replay``, and
``bench_gui.py --export <raw.txt>`` redoes the CSVs; --manifest, --index,
--bundle and --selftest are in --help. "Save everything so far" writes what's
in memory (the last ~2 million lines). Closing the window during a run sends DUMP.
"""

from __future__ import annotations

import argparse
import math
import queue
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from expotool.results import (FLAG_TEXT, GLITCH_HALF, GLITCH_MMHG,  # noqa: E402
                              PRESSURE_SMOOTH_S, analyse)
from mapquest.pipeline import COEFF_IR_880, COEFF_RED_660  # noqa: E402
from usb_bridge import SerialLink, choose_port, list_serial_ports, port_label  # noqa: E402
# The data side (where files go, run numbers, run.json) lives in benchdata;
# these names stay importable from here for the tests and older scripts.
import benchdata  # noqa: E402
from benchdata import (CSV_STREAMS, REF_FIELDS, REF_WHEN, RESULT_FIELDS, RUN_DIR, SOURCE_ROOT,  # noqa: E402,F401
                       BenchData, append_row, export_csv, highest_run, parse_reference, reference_summary,
                       results_dir_for, run_folder_name)

EXPO = benchdata.EXPO
SAVE_DIR = SOURCE_ROOT                   # the default from source; see benchdata.data_root
REF_FILE = SAVE_DIR / "references.csv"
BENCH_RESULTS = SAVE_DIR / "bench_results.csv"
OUT_MIN, OUT_MAX, PSI_MAX, MMHG_PER_PSI = 1677722, 15099494, 25.0, 51.71493
ACTIVE = ("INFLATE", "HOLD", "DEFLATE")
PAUSE_STREAM = ("ZERO", "R", "VALVE")       # refused while streaming on serial
KEEP_S = 600.0
STATE_COLOURS = {"IDLE": "#5f6b7a", "INFLATE": "#b26b00", "HOLD": "#8a5a00",
                 "DEFLATE": "#1f5fa8", "DUMP": "#c62828"}
PARTS = ("gauge", "valve", "mux", "ppg_D", "imu_D", "ppg_P", "imu_P")
PART_NAMES = {"gauge": "Pressure gauge", "valve": "Valve", "mux": "Mux",
              "ppg_D": "Distal PPG", "imu_D": "Distal IMU", "ppg_P": "Prox PPG", "imu_P": "Prox IMU"}
ST_BITS = {"gauge": 0, "ppg_D": 1, "ppg_P": 2, "imu_D": 3, "imu_P": 4}   # the ST sensor bits
GOOD, BAD, NOTE, UNKNOWN = "#2e7d32", "#c62828", "#1f5fa8", "#8a8a8a"

# macOS only: the window was designed on Windows and looks exactly as before
# there. Everything Mac-specific is behind this flag (a module name, so a test
# can force it).
MAC = sys.platform == "darwin"


def ui_fonts(mac: bool | None = None) -> dict:
    """The font of each text role. Windows (and anything not a Mac): exactly
    the fonts the window was designed with. macOS has neither Segoe UI nor
    Consolas, and Tk there draws 1 pixel per point where Windows at 100 % draws
    1.33, so the same number is about a quarter smaller: the Mac sizes are about
    1.2x (a little under the Windows pixel size, as Aqua's widgets are taller
    and the left panel must still fit)."""
    if not (MAC if mac is None else mac):
        return {"state": ("Segoe UI", 18, "bold"), "pressure": ("Segoe UI", 26, "bold"),
                "part": ("Segoe UI", 9), "dump": ("Segoe UI", 13, "bold"), "rec": ("Segoe UI", 10, "bold"),
                "small": ("Segoe UI", 8), "result": ("Segoe UI", 10, "bold"), "log": ("Consolas", 8)}
    ui = "Helvetica Neue"                    # on every macOS since 10.7; Tk falls back if not
    return {"state": (ui, 22, "bold"), "pressure": (ui, 30, "bold"), "part": (ui, 11),
            "dump": (ui, 16, "bold"), "rec": (ui, 12, "bold"), "small": (ui, 10), "result": (ui, 12, "bold"),
            "log": ("Menlo", 10)}


class MockLink:
    """The simulated board (expotool.hub over the IRB mock), with SerialLink's interface."""

    pause_stream = False             # the simulator pauses its own stream for ZERO

    def __init__(self, speed: float = 1.0) -> None:
        from expotool.hub import LinkSimHub
        self.hub = LinkSimHub()
        self.speed = speed
        self.t0 = time.monotonic()
        self.cid = self.hub.connect(0.0)
        self.hub.receive(self.cid, "CLAIM", 0.0)
        self.lock = threading.Lock()
        self.first = True

    def start(self) -> None:
        pass

    def now(self) -> float:
        return (time.monotonic() - self.t0) * self.speed

    def take(self):
        with self.lock:
            self.hub.receive(self.cid, "PING", self.now())
            lines, _ = self.hub.tick(self.now())
        ev, self.first = (["up mock"] if self.first else []), False
        return lines, ev

    def write(self, lines) -> None:
        with self.lock:
            for ln in lines:
                if not ln.startswith("STREAM"):
                    self.hub.receive(self.cid, ln, self.now())

    def close(self) -> None:
        pass


class Signals:
    """The three series, from the stream (seconds on the board's clock)."""

    def __init__(self) -> None:
        self.zero_abs = None
        self.acc_lsb_per_g = 16384.0  # expo_fw's +-2 g until INFO says otherwise
        self.dark = {"D": {"ir": 0.0, "red": 0.0}, "P": {"ir": 0.0, "red": 0.0}}
        self.clear()

    def clear(self) -> None:
        self.wrap = 0
        self.last_us = None
        self.t_first = None
        self.pressure = deque()       # (t, mmHg): glitches dropped, smoothed
        self.light = {"D": deque(), "P": deque()}   # (t, ir, red) 10 Hz means per band, dark-subtracted
        self.accel = {"D": deque(), "P": deque()}  # (t, ax, ay, az) raw counts per band, at the IMU rate
        self.states = deque()         # (t, state)
        self.last_p_idx = None
        self._med = deque(maxlen=2 * GLITCH_HALF + 1)
        self._avg = deque(maxlen=max(3, int(PRESSURE_SMOOTH_S * 100) | 1))
        self._acc = {"D": [], "P": []}
        self.ref = {"D": None, "P": None}   # (ir, red) light reference per band
        self.onset = None             # (t, mmHg) from the analysis

    def t(self, us_text: str) -> float:
        us = int(us_text)
        if self.last_us is not None and us < self.last_us - (1 << 31):
            self.wrap += 1 << 32
        self.last_us = us
        t = (us + self.wrap) / 1e6
        if self.t_first is None:
            self.t_first = t
        return t - self.t_first

    def latest_t(self) -> float:
        for q in (self.light["D"], self.light["P"], self.pressure):
            if q:
                return q[-1][0]
        return 0.0

    def line(self, ln: str) -> None:
        f = ln.split(",")
        try:
            if f[0] == "S" and len(f) >= 8:
                t = self.t(f[2])
                ir, red, p_idx, p_raw, st = (int(x) for x in f[3:8])
                self._light("D", t, ir, red)
                if p_idx != self.last_p_idx and self.zero_abs is not None and st & 0x40 and not st & 0x01:
                    self.last_p_idx = p_idx
                    self._pressure(t, (p_raw - OUT_MIN) * PSI_MAX / (OUT_MAX - OUT_MIN) * MMHG_PER_PSI
                                   - self.zero_abs)
            elif f[0] == "SP" and len(f) >= 5:          # the proximal band: SP,idx,t_us,ir,red
                self._light("P", self.t(f[2]), int(f[3]), int(f[4]))
            elif f[0] == "M" and len(f) >= 10 and f[3] in self.accel:
                self.accel[f[3]].append((self.t(f[2]), int(f[4]), int(f[5]), int(f[6])))
            elif f[0] == "C" and len(f) >= 8 and self.zero_abs is None:
                p = float(f[4])                     # no zero yet: the board's own 10 Hz pressure
                if not math.isnan(p):
                    self.pressure.append((self.t(f[2]), p))
            elif f[0] == "EV" and len(f) >= 4 and f[2] == "state":
                t = self.t(f[1])
                self.states.append((t, f[3]))
                if f[3] == "INFLATE":
                    self.onset, self.ref = None, {"D": None, "P": None}
                elif f[3] == "DEFLATE":
                    self.set_ref(t)                 # the analysis's reference: the end of the hold
            elif ln.startswith("# "):
                pairs = dict(tok.split("=", 1) for tok in ln[2:].split() if "=" in tok)
                if "cuff_zero_abs_mmhg" in pairs:
                    self.zero_abs = float(pairs["cuff_zero_abs_mmhg"])
                if "imu_acc_lsb_per_g" in pairs:
                    self.acc_lsb_per_g = float(pairs["imu_acc_lsb_per_g"])
                if pairs.get("band") in self.dark and "dark_ir" in pairs:
                    self.dark[pairs["band"]] = {"ir": float(pairs["dark_ir"]), "red": float(pairs["dark_red"])}
        except (ValueError, IndexError):
            pass
        cut = self.latest_t() - KEEP_S
        for q in (self.pressure, self.light["D"], self.light["P"], self.accel["D"], self.accel["P"]):
            while q and q[0][0] < cut:
                q.popleft()

    def _pressure(self, t: float, p: float) -> None:
        self._med.append(p)
        if len(self._med) == self._med.maxlen and abs(p - float(np.median(self._med))) > GLITCH_MMHG:
            return                                  # a glitch, as results.pressure_glitches
        self._avg.append(p)
        self.pressure.append((t, sum(self._avg) / len(self._avg)))

    def _light(self, band: str, t: float, ir: int, red: int) -> None:
        d = self.dark[band]
        acc = self._acc[band]
        acc.append((ir - d["ir"], red - d["red"]))
        if len(acc) >= 10:
            a = np.mean(acc, axis=0)
            self.light[band].append((t, float(a[0]), float(a[1])))
            acc.clear()

    def set_ref(self, t_end: float | None = None) -> None:
        """Light reference per band: the mean over the 2 s before ``t_end`` (default: now)."""
        for band, light in self.light.items():
            if not light:
                continue
            end = light[-1][0] if t_end is None else t_end
            sel = [(ir, red) for t, ir, red in light if end - 2.0 <= t <= end]
            if sel:
                a = np.mean(sel, axis=0)
                self.ref[band] = (float(a[0]), float(a[1]))


class BenchApp:
    def __init__(self, link, title: str, data_dir: Path | None = None, root=None) -> None:
        """``root``: a Tk already made (main's port chooser used it), else a new one."""
        import tkinter as tk
        from tkinter import ttk
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        self.link = link
        self.sig = Signals()
        self.state, self.sensors, self.zeroed = "?", "?????", False
        self.mux_ok, self.gauge_status, self.gauge_integrity, self.duty = None, None, "?", None
        self.paused = False
        self.auto_refreshed = False
        self.closing = False
        self.destroyed = False
        self.data_errors: list[str] = []     # every failed save this session (the selftest checks it)
        self.log = None
        # Tk is not thread-safe (on macOS a call from another thread can crash
        # the app): worker threads only put callables here, and poll() runs
        # them on the Tk thread every 50 ms. See gui() and log_any().
        self.tk_thread = threading.current_thread()
        self.ui_calls: queue.Queue = queue.Queue()
        root_dir = Path(data_dir) if data_dir is not None else benchdata.data_root()
        # Lines, runs, recordings and run.json; numbering shares the expo results'
        # only from the source tree's default folder.
        self.data = BenchData(root_dir, results_dir_for(root_dir), log=self.log_any)
        F = ui_fonts()

        self.root = tk.Tk() if root is None else root
        self.root.title(title)
        if MAC:                                       # a 13" MacBook is 1440x900 points, menu bar included
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            self.root.geometry(f"{min(1400, max(800, sw - 40))}x{min(900, max(600, sh - 90))}+10+30")
            # Cmd-Q and the app menu's Quit would otherwise end Tk at once:
            # no DUMP, no finished recording, no wait for pending saves.
            self.root.createcommand("tk::mac::Quit", self.on_close)
        else:
            self.root.geometry("1400x900")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind_all("<Escape>", lambda e: self.send("DUMP", source="Esc key"))
        left = ttk.Frame(self.root, padding=8)
        left.pack(side="left", fill="y")

        self.v_link = tk.StringVar(value="link: starting")
        ttk.Label(left, textvariable=self.v_link).pack(anchor="w")
        self.l_state = tk.Label(left, text="?", font=F["state"], fg="white", bg="#5f6b7a")
        self.l_state.pack(fill="x", pady=(4, 0))
        self.v_p = tk.StringVar(value="-- mmHg")
        tk.Label(left, textvariable=self.v_p, font=F["pressure"]).pack(fill="x")

        box = ttk.LabelFrame(left, text="Connected parts", padding=3)
        box.pack(fill="x", pady=4)
        self.l_part = {}
        for i, key in enumerate(PARTS):
            lb = tk.Label(box, text=f"{PART_NAMES[key]}: ?", bg=UNKNOWN, fg="white", anchor="w",
                          font=F["part"], padx=4)
            lb.grid(row=i, column=0, sticky="ew", pady=1)
            self.l_part[key] = lb
        box.columnconfigure(0, weight=1)

        box = ttk.Frame(left)
        box.pack(fill="x", pady=4)
        buttons = (("START", "START"), ("RUN", "RUN"), ("Zero cuff", "ZERO"), ("Refresh sensors", "R"),
                   ("Valve test", "VALVE TEST"))
        for i, (text, cmd) in enumerate(buttons):
            ttk.Button(box, text=text, command=lambda c=cmd: self.send(c)).grid(
                row=i // 2, column=i % 2, sticky="ew", padx=1, pady=1)
        ttk.Button(box, text="Zero volume", command=self.zero_volume).grid(row=2, column=1, sticky="ew", padx=1)
        self.b_dump = self._dump_control(box, F["dump"], lambda: self.send("DUMP"))
        self.b_dump.grid(row=3, column=0, columnspan=2, sticky="ew", pady=4)
        self.b_pause = ttk.Button(box, text="Pause graphs", command=self.toggle_pause)
        self.b_pause.grid(row=4, column=0, sticky="ew", padx=1)
        ttk.Button(box, text="Save everything so far", command=self.save).grid(row=4, column=1, sticky="ew", padx=1)
        self.b_rec_start = tk.Button(box, text="●  Start recording", fg="#c62828", font=F["rec"],
                                     command=self.start_recording)
        self.b_rec_start.grid(row=5, column=0, sticky="ew", padx=1, pady=(6, 1))
        self.b_rec_stop = tk.Button(box, text="■  Stop recording", font=F["rec"],
                                    command=self.stop_recording, state="disabled")
        self.b_rec_stop.grid(row=5, column=1, sticky="ew", padx=1, pady=(6, 1))
        self.v_rec = tk.StringVar(value="Not recording")
        tk.Label(box, textvariable=self.v_rec, wraplength=250, justify="left", font=F["small"]).grid(
            row=6, column=0, columnspan=2, sticky="w")
        box.columnconfigure((0, 1), weight=1)
        row = ttk.Frame(left)
        row.pack(fill="x")
        ttk.Label(row, text="Show last").pack(side="left")
        self.v_win = tk.StringVar(value="120")
        ttk.Combobox(row, textvariable=self.v_win, values=("30", "60", "120", "300", "600"), width=5,
                     state="readonly").pack(side="left", padx=4)
        ttk.Label(row, text="s").pack(side="left")
        self.v_detrend = tk.BooleanVar(value=False)
        ttk.Checkbutton(left, text="Accelerometer: remove offsets (each channel minus its\n"
                                   "mean over the window, to see small changes)",
                        variable=self.v_detrend).pack(anchor="w", pady=(4, 0))

        self.v_result = tk.StringVar(value="No run analysed yet")
        tk.Label(left, textvariable=self.v_result, wraplength=250, justify="left",
                 font=F["result"], fg="#1f5fa8").pack(anchor="w", pady=6)

        box = ttk.LabelFrame(left, text="Reference cuff (ground truth)", padding=3)
        box.pack(fill="x", pady=(0, 4))
        self.v_ref = {k: tk.StringVar() for k in ("run", "sbp", "dbp", "hr", "note")}
        self.v_ref["run"].set(str(self.data.last_run))
        self.v_ref_when = tk.StringVar(value=REF_WHEN[1])
        ttk.Label(box, text="Run").grid(row=0, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.v_ref["run"], width=6).grid(row=0, column=1, sticky="w")
        ttk.Combobox(box, textvariable=self.v_ref_when, values=REF_WHEN, width=10,
                     state="readonly").grid(row=0, column=2, columnspan=2, sticky="ew", padx=(4, 0))
        ttk.Label(box, text="SYS").grid(row=1, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.v_ref["sbp"], width=6).grid(row=1, column=1, sticky="w")
        ttk.Label(box, text="DIA").grid(row=1, column=2, sticky="e", padx=(4, 2))
        ttk.Entry(box, textvariable=self.v_ref["dbp"], width=6).grid(row=1, column=3, sticky="w")
        ttk.Label(box, text="HR").grid(row=2, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.v_ref["hr"], width=6).grid(row=2, column=1, sticky="w")
        ttk.Label(box, text="(optional)", font=F["small"]).grid(row=2, column=2, columnspan=2, sticky="w", padx=(4, 0))
        ttk.Label(box, text="Note").grid(row=3, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.v_ref["note"]).grid(row=3, column=1, columnspan=3, sticky="ew")
        ttk.Button(box, text="Save reference", command=self.save_reference).grid(
            row=4, column=0, columnspan=4, sticky="ew", pady=(3, 0))
        self.v_ref_status = tk.StringVar(value="")
        tk.Label(box, textvariable=self.v_ref_status, wraplength=250, justify="left",
                 font=F["small"]).grid(row=5, column=0, columnspan=4, sticky="w")
        box.columnconfigure(3, weight=1)
        self._show_ref_summary()

        # The log box fills what is left (expand); on a Mac, with Aqua's taller
        # buttons, ask for fewer lines so the panel above it is never cut off.
        self.log = tk.Text(left, width=36, height=6 if MAC else 10, font=F["log"], wrap="none")
        self.log.pack(fill="both", expand=True)
        self.log.tag_configure("err", foreground="#c62828")
        self.logline(f"data folder: {self.data.root}")
        self.logline(f"machine {self.data.machine}, next run {self.data.last_run + 1}")

        self.fig = Figure(figsize=(10, 9), dpi=90, constrained_layout=True)
        self.ax_p, self.ax_v, self.ax_m = self.fig.subplots(3, 1, sharex=True)
        self.h_p, = self.ax_p.plot([], [], color="#1a1f3d", lw=1.4)
        self.ax_p.set_ylabel("cuff pressure, mmHg")
        self.h_v = {"D": self.ax_v.plot([], [], color="#c1203b", lw=1.4, label="distal (forearm)")[0],
                    "P": self.ax_v.plot([], [], color="#6a3d9a", lw=1.2, ls="--", label="proximal (upper arm)")[0]}
        self.ax_v.set_ylabel("relative blood volume\ndV*L, um")
        self.ax_v.legend(loc="upper left", fontsize=7)
        self.h_acc = {}                    # (band, axis) -> line
        for band, style, name in (("D", "-", "distal"), ("P", "--", "prox")):
            for k, (axis, colour) in enumerate((("X", "#c62828"), ("Y", "#2e7d32"), ("Z", "#1f5fa8"))):
                self.h_acc[(band, k)], = self.ax_m.plot([], [], ls=style, color=colour, lw=0.8,
                                                        label=f"{name} {axis}")
        self.ax_m.set_ylabel("accelerometer, raw counts")
        self.ax_m.set_xlabel("time, s")
        self.ax_m.legend(loc="upper left", fontsize=7, ncol=6)
        for ax in (self.ax_p, self.ax_v, self.ax_m):
            ax.grid(alpha=0.3)
        self.marks = []
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.root)
        self.canvas.get_tk_widget().pack(side="right", fill="both", expand=True)

        self.root.after(50, self.poll)
        self.root.after(300, self.redraw)

    def _dump_control(self, parent, font, command):
        """The red DUMP button. macOS's Aqua buttons ignore ``bg`` (it would be
        grey), so there it is a red label that acts as a button: it fires on
        the press (no drag-off cancel for the emergency control), and on
        Space/Return when focused with Tab. Esc stays bound to the window."""
        import tkinter as tk
        if not MAC:
            return tk.Button(parent, text="DUMP  (Esc)", bg="#c62828", fg="white", font=font, command=command)
        red, dark = "#c62828", "#8e1b1b"
        b = tk.Label(parent, text="DUMP  (Esc)", bg=red, fg="white", font=font, relief="raised", bd=2,
                     padx=6, pady=5, cursor="hand2", takefocus=1, highlightthickness=1,
                     highlightbackground=red, highlightcolor="white")

        def release():
            try:
                if b.winfo_exists():
                    b.configure(relief="raised", bg=red)
            except tk.TclError:                       # the window closed meanwhile
                pass

        def fire(_event=None):
            b.configure(relief="sunken", bg=dark)
            b.after(150, release)
            command()
            return "break"

        for seq in ("<ButtonPress-1>", "<KeyPress-space>", "<KeyPress-Return>"):
            b.bind(seq, fire)
        b.invoke = fire                               # as tk.Button.invoke, for scripts and tests
        return b

    # -- commands ------------------------------------------------------------

    def link_up(self) -> bool:
        return getattr(self.link, "ser", True) is not None     # SerialLink: None while down

    def record(self, what: str) -> None:
        """A button press, into the saved lines among the board's own, so a
        saved file shows what was pressed, when, and what the board did next.
        ``# gui`` lines are comments to the results manager and --replay."""
        wall = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
        board = f"{self.sig.latest_t():.2f}s" if self.sig.t_first is not None else "?"
        self.keep(f"# gui {wall} board_t {board} {what}")

    def keep(self, line: str) -> None:
        """Every line, from the board or a button: into memory, and into the
        recording when one is running."""
        self.data.keep(line)

    # -- recording -----------------------------------------------------------

    def start_recording(self) -> None:
        """raw.txt starts with the ~15 s already in memory (the whole run so
        far if one is in progress), so a replay has the live pre-roll."""
        if self.data.rec_file is not None:
            return
        folder = self.data.start_recording(self.v_link.get().removeprefix("link: "))
        if folder is None:                             # the error is in the log, in red
            return
        self.record("button Start recording")
        self.send("INFO", source="recording start")
        self.b_rec_start.configure(state="disabled")
        self.b_rec_stop.configure(state="normal")
        self.logline(f"recording to {folder.name} ({self.data.rec_pre} lines of pre-roll)")

    def stop_recording(self, why: str = "") -> None:
        if self.data.rec_file is None:
            return
        self.record("button Stop recording")
        folder, n, secs = self.data.stop_recording(why)
        self.b_rec_start.configure(state="normal")
        self.b_rec_stop.configure(state="disabled")
        self.v_rec.set(f"Saved {n} lines, {secs:.0f} s: {folder.name} (writing CSVs…)")

        def work():
            counts = self.data.finish_recording(folder)
            if counts is None:
                text = f"Saved {folder.name}/raw.txt; CSV export failed (see log)"
            else:
                text = f"Saved {secs:.0f} s to {folder.name}: " + ", ".join(f"{k} {v}" for k, v in counts.items())
            self.gui(lambda: (self.v_rec.set(text), self.logline(text[:80])))

        self.data._thread(work)

    def send(self, cmd: str, source: str = "button") -> None:
        if not self.link_up():
            self.record(f"{source} {cmd}: NOT SENT (USB link down)")
            self.logline(f"> {cmd}: NOT SENT, USB link down", "err")
            return
        if cmd.split(" ")[0] in PAUSE_STREAM and getattr(self.link, "pause_stream", True):
            lines = ["STREAM 0", cmd, "STREAM 1"]
        else:
            lines = [cmd]
        self.link.write(lines)
        self.record(f"{source} {cmd}: sent {' | '.join(lines)}")
        self.logline(f"> {cmd}")

    def zero_volume(self) -> None:
        self.sig.set_ref()
        self.record("button Zero volume (local: blood volume reference set to now)")
        self.logline("> Zero volume")

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        self.b_pause.configure(text="Resume graphs" if self.paused else "Pause graphs")
        self.record(f"button {'Pause' if self.paused else 'Resume'} graphs (local)")

    def save(self) -> None:
        self.record("button Save lines (local)")
        try:
            path = self.data.save_everything()
        except OSError as e:
            self.log_any(f"COULDN'T SAVE the {len(self.data.lines)} lines in memory: {e}", True)
            return
        self.logline(f"saved {len(self.data.lines)} lines: {path.name}")

    def logline(self, text: str, tag: str = "") -> None:
        """Into the log box. Tk thread only (workers: log_any or gui)."""
        if self.log is None or self.destroyed:        # before the log box exists, or after the window
            if sys.stdout:                            # (None in a windowed build)
                print(text)
            return
        self.log.insert("end", text + "\n", tag)
        if int(self.log.index("end-1c").split(".")[0]) > 500:
            self.log.delete("1.0", "100.0")
        self.log.see("end")

    def gui(self, fn) -> None:
        """Run ``fn`` on the Tk thread, from any thread. It only queues: no Tk
        call happens here (Tk is not thread-safe; on macOS a call from a worker
        can crash the app). poll() runs the queue every 50 ms, and on_close's
        wait keeps poll running. Whatever ``fn`` shows must already be on disk."""
        self.ui_calls.put(fn)

    def run_ui_calls(self) -> None:
        """The queued gui() calls, on the Tk thread (from poll). One that
        raises is reported like any Tk callback and the rest still run."""
        while True:
            try:
                fn = self.ui_calls.get_nowait()
            except queue.Empty:
                return
            if self.destroyed:
                continue
            try:
                fn()
            except Exception:
                self.root.report_callback_exception(*sys.exc_info())

    def log_any(self, text: str, err: bool = False) -> None:
        """The data side's log, from any thread. Errors also go to stderr, so a
        failed save is seen even after the window closed."""
        if err:
            self.data_errors.append(text)
            if sys.stderr:
                print(f"ERROR: {text}", file=sys.stderr)
        if threading.current_thread() is self.tk_thread:
            self.logline(text, "err" if err else "")
        else:
            self.gui(lambda: self.logline(text, "err" if err else ""))

    # -- stream --------------------------------------------------------------

    def poll(self) -> None:
        try:
            self.run_ui_calls()                        # results and log lines from the worker threads
        except Exception:                              # never stop the stream for a display error
            pass
        lines, events = self.link.take()
        for ev in events:
            # the label gets the first line; the log box the rest (the ports seen)
            self.v_link.set(f"link: {ev.splitlines()[0] if ev else ev}")
            self.logline(f"link {ev}", "" if ev.startswith("up") else "err")
            if ev.startswith("up"):
                self.link.write(["INFO"])
                if not self.auto_refreshed:
                    # The board looks for its sensors at boot; after that only the
                    # pressure sensor is retried by itself (IDLE). Ask once.
                    self.auto_refreshed = True
                    self.send("R", source="auto (on connect)")
        for ln in lines:
            ln = ln.rstrip("\r")
            if not ln:
                continue
            try:
                # kept (and recorded), cut into runs and numbered at DEFLATE; a run
                # that finishes outside a recording is auto-saved (benchdata)
                for kind, run in self.data.board_line(ln):
                    if kind == "deflate":
                        self.v_ref["run"].set(str(run.number))   # the reference box follows the newest run
                    elif kind == "complete":
                        self._analyse(run)
                self.sig.line(ln)
                self._status(ln)
            except Exception as e:                     # one bad line must not drop the rest of the batch
                self.log_any(f"line not handled ({type(e).__name__}: {e}): {ln[:40]}", True)
        try:
            self.data.flush()                          # on disk within ~50 ms, even if the app dies
        finally:
            self.root.after(50, self.poll)

    def _bit(self, part: str, ok: bool) -> None:
        s = list(self.sensors.ljust(5, "?"))
        s[ST_BITS[part]] = "1" if ok else "0"
        self.sensors = "".join(s)

    def _status(self, ln: str) -> None:
        f = ln.split(",")
        if f[0] == "S" and len(f) >= 8 and f[7].isdigit():
            self.gauge_status = int(f[7])
        elif f[0] == "C" and len(f) >= 8:
            self.state = f[3]
            try:
                self.duty = float(f[7])
            except ValueError:
                pass
        elif f[0] == "ST" and len(f) >= 5:
            self.state, self.sensors, self.zeroed = f[2], f[3], f[4] == "1"
        elif f[0] == "EV" and len(f) >= 3:
            if f[2] != "slow_loop":
                self.logline(",".join(f[2:])[:80])
            if f[2] == "state" and len(f) >= 4:
                self.state = f[3]
        elif f[0] == "E":
            self.logline(ln[2:][:80], "err")
        elif ln.startswith("# "):
            pairs = dict(tok.split("=", 1) for tok in ln[2:].split() if "=" in tok)
            if "mux_ok" in pairs:
                self.mux_ok = pairs["mux_ok"] == "1"
            if "pressure_ok" in pairs:
                self._bit("gauge", pairs["pressure_ok"] == "1")
                self.gauge_integrity = pairs.get("pressure_integrity", "?")
                if pairs.get("pressure_status", "").startswith("0x"):
                    self.gauge_status = int(pairs["pressure_status"], 16)
            if pairs.get("band") in ("D", "P"):
                self._bit(f"ppg_{pairs['band']}", pairs.get("ppg_ok") == "1")
                self._bit(f"imu_{pairs['band']}", pairs.get("imu_ok") == "1")
            if "cuff_zero_abs_mmhg" in pairs:
                self.zeroed = True
            if ln.startswith(("# ready", "# NOT", "# mapquest")):
                self.logline(ln[2:][:80])

    def _analyse(self, run) -> None:
        n = getattr(run, "number", None) or self.data.last_run
        self.v_result.set(f"Run {n}: analysing…")

        def work():
            try:
                res = analyse(run, n)
            except Exception as e:
                msg = f"Run {n}: analysis failed ({type(e).__name__}: {e})"
                self.log_any(f"{msg}; its lines are saved, bench_gui.py --manifest replays them", True)
                self.gui(lambda: self.v_result.set(msg))
                return
            self.data.result(n, res)                   # the files first: they outlive the window
            self.gui(lambda: self._show_result(n, res))

        self.data._thread(work)

    # -- reference cuff ---------------------------------------------------------

    def save_reference(self) -> None:
        v = self.v_ref
        try:
            run = int(v["run"].get())
        except ValueError:
            self.v_ref_status.set("Run must be a number")
            return
        if run < 1:
            self.v_ref_status.set("Run must be 1 or more")
            return
        vals, why = parse_reference(v["sbp"].get(), v["dbp"].get(), v["hr"].get())
        if vals is None:
            self.v_ref_status.set(f"Not saved: {why}")
            return
        s, d, h = vals
        row = {"run": run, "entered": time.strftime("%Y-%m-%dT%H:%M:%S"), "when": self.v_ref_when.get(),
               "ref_sbp": f"{s:.0f}", "ref_dbp": f"{d:.0f}", "ref_hr": "" if h is None else f"{h:.0f}",
               "note": v["note"].get().strip()}
        try:
            folder = self.data.reference(row)          # references.csv, then the run's run.json
        except OSError as e:
            self.v_ref_status.set(f"Not saved: {e}")
            self.log_any(f"REFERENCE NOT SAVED (run {run} {s:.0f}/{d:.0f}): {e}", True)
            return
        self.record(f"reference run {run} ({row['when']}): {s:.0f}/{d:.0f}"
                    + ("" if h is None else f" HR {h:.0f}") + (f" note {row['note']}" if row["note"] else ""))
        self.logline(f"reference run {run}: {s:.0f}/{d:.0f} saved" + (f" (+ {folder.name})" if folder else ""))
        for k in ("sbp", "dbp", "hr", "note"):
            v[k].set("")
        self._show_ref_summary(f"Saved run {run}: {s:.0f}/{d:.0f}. ")

    def _show_ref_summary(self, prefix: str = "") -> None:
        try:
            summ = reference_summary(self.data.results_file, self.data.ref_file)
        except Exception as e:                     # a hand-edited CSV must not take the GUI down
            self.v_ref_status.set(f"{prefix}(couldn't read the reference files: {e})")
            return
        if not summ["n"]:
            self.v_ref_status.set(prefix + "No run has both a reading and a reference yet.")
            return
        last = summ["runs"][-1]
        text = (f"{prefix}Run {last['run']}: {last['mmhg']:.1f} vs cuff {last['sbp']:.0f}/{last['dbp']:.0f}"
                f" → {last['err_sbp']:+.1f} vs SYS, {last['err_map']:+.1f} vs MAP.\n"
                f"All {summ['n']} run(s): {summ['mean_sbp']:+.1f} ± {summ['sd_sbp']:.1f} vs SYS, "
                f"{summ['mean_map']:+.1f} ± {summ['sd_map']:.1f} vs MAP")
        self.v_ref_status.set(text)

    def _show_result(self, n: int, res) -> None:
        mm = "no reading" if res.mmhg is None else f"{res.mmhg:.1f} mmHg"
        flag = FLAG_TEXT.get(res.flag) or res.flag
        self.v_result.set(f"Run {n}: {mm} ({flag})" + (f"\n{res.reason}" if res.reason else ""))
        self.logline(f"result run {n}: {mm} {res.flag}")
        self._show_ref_summary()                      # bench_results.csv and run.json: data.result
        on = res.markers.get("refill onset (hinge)")
        if on and self.sig.states:
            # analysis time is from its own start; place it by the deflate event
            t_defl = next((t for t, s in reversed(self.sig.states) if s == "DEFLATE"), None)
            w = res.detail.get("windows", {})
            if t_defl is not None and "deflate" in w:
                self.sig.onset = (t_defl + on[0] - w["deflate"], on[1])

    # -- drawing -------------------------------------------------------------

    def _parts(self) -> None:
        bits = self.sensors.ljust(5, "?")

        def show(key, colour, text):
            self.l_part[key].configure(bg=colour, text=f"{PART_NAMES[key]}: {text}")

        g, st = bits[0], self.gauge_status
        if g == "?":
            show("gauge", UNKNOWN, "?")
        elif g == "0":
            show("gauge", BAD, "NOT FOUND (check wiring, Refresh)")
        # The fitted sensor raises its integrity flag (status 0x44), but its
        # readings matched a reference gauge (2026-11-30), so the firmware
        # accepts it (IGNORE_PRESSURE_INTEGRITY). Shown as a note, not a fault.
        elif not self.zeroed:
            show("gauge", "#d08700", "not zeroed (vent, Zero cuff)")
        elif self.gauge_integrity == "FAIL" or (st is not None and st & 0x04):
            show("gauge", GOOD, "OK (integrity flag accepted)")
        else:
            show("gauge", GOOD, "OK")
        d = self.duty
        if d is None or math.isnan(d):
            show("valve", UNKNOWN, "?")
        elif d <= 0:
            show("valve", NOTE, "closed (commanded)")
        elif d >= 100:
            show("valve", "#5f6b7a", "open (commanded)")
        else:
            show("valve", "#e08a00", f"{d:.0f}% open (commanded)")
        show("mux", UNKNOWN if self.mux_ok is None else GOOD if self.mux_ok else BAD,
             "?" if self.mux_ok is None else "OK" if self.mux_ok else "NOT FOUND")
        for key in ("ppg_D", "imu_D", "ppg_P", "imu_P"):
            b = bits[ST_BITS[key]]
            show(key, UNKNOWN if b == "?" else GOOD if b == "1" else BAD,
                 "?" if b == "?" else "OK" if b == "1" else "not found")

    def redraw(self) -> None:
        try:
            self._draw()
        finally:
            self.root.after(400, self.redraw)

    def _draw(self) -> None:
        s = self.sig
        self.l_state.configure(text=self.state, bg=STATE_COLOURS.get(self.state, "#5f6b7a"))
        self.v_p.set(f"{s.pressure[-1][1]:6.1f} mmHg" if s.pressure else "-- mmHg")
        if self.data.rec_file is not None:
            secs = time.monotonic() - self.data.rec_t0
            self.v_rec.set(f"● RECORDING {int(secs // 60)}:{int(secs % 60):02d} · {self.data.rec_n:,} lines\n"
                           f"→ {self.data.rec_dir.name}")
        self._parts()
        if self.paused:
            return
        t_end = s.latest_t()
        try:
            t0 = t_end - float(self.v_win.get())
        except ValueError:
            t0 = t_end - 120.0

        def window(q):
            a = np.asarray([r for r in q if r[0] >= t0], dtype=float)
            if len(a) > 3000:
                a = a[:: len(a) // 3000]
            return a

        p = window(s.pressure)
        self.h_p.set_data(p[:, 0] if len(p) else [], p[:, 1] if len(p) else [])
        for band, line in self.h_v.items():       # each band against its own reference
            lt = window(s.light[band])
            if len(lt) and s.ref[band] is None:
                s.ref[band] = (float(lt[0, 1]), float(lt[0, 2]))
            ref = s.ref[band]
            if len(lt) and ref:
                od_ir = np.log(max(ref[0], 1e-9) / np.maximum(lt[:, 1], 1e-9))
                od_red = np.log(max(ref[1], 1e-9) / np.maximum(lt[:, 2], 1e-9))
                dv = COEFF_RED_660 * od_red + COEFF_IR_880 * od_ir
                if len(dv) >= 10:
                    dv = np.convolve(dv, np.ones(10) / 10, mode="same")   # 1 s smoothing for display
                line.set_data(lt[:, 0], dv)
            else:
                line.set_data([], [])
        detrend = self.v_detrend.get()
        g1 = f"({s.acc_lsb_per_g:.0f} = 1 g)"
        self.ax_m.set_ylabel(f"accelerometer, counts minus mean\n{g1}" if detrend
                             else f"accelerometer, raw counts\n{g1}")
        for band in ("D", "P"):
            a = window(s.accel[band])
            for k in range(3):
                y = a[:, k + 1] if len(a) else np.array([])
                if detrend and len(y):
                    y = y - y.mean()
                self.h_acc[(band, k)].set_data(a[:, 0] if len(a) else [], y)

        for m in self.marks:
            m.remove()
        self.marks = []
        for t, st in s.states:
            if t >= t0:
                for ax in (self.ax_p, self.ax_v, self.ax_m):
                    self.marks.append(ax.axvline(t, color=STATE_COLOURS.get(st, "#888"), lw=0.8, alpha=0.5))
                self.marks.append(self.ax_p.text(t, 1.0, f" {st}", transform=self.ax_p.get_xaxis_transform(),
                                                 fontsize=8, color=STATE_COLOURS.get(st, "#888"), va="top"))
        if s.onset and s.onset[0] >= t0:
            for ax in (self.ax_p, self.ax_v, self.ax_m):
                self.marks.append(ax.axvline(s.onset[0], color="#c1203b", ls="--", lw=1.2))
            self.marks.append(self.ax_p.text(s.onset[0], s.onset[1], f"  onset {s.onset[1]:.1f}",
                                             color="#c1203b", fontsize=9, fontweight="bold"))
        self.ax_m.set_xlim(t0, max(t_end, t0 + 1))
        for ax in (self.ax_p, self.ax_v, self.ax_m):
            ax.relim()
            ax.autoscale_view(scalex=False)
        self.canvas.draw_idle()

    # -- lifecycle -----------------------------------------------------------

    def on_close(self) -> None:
        if self.closing:                              # a second close while we wait below
            return
        if self.state in ACTIVE:
            self.link.write(["DUMP"])                 # never leave a closed cuff behind
            self.record("window closed during a run: DUMP sent")
            time.sleep(0.2)
        self.closing = True
        if self.data.rec_file is not None:            # finish the recording before exiting
            stopped = self.data.stop_recording(" (window closed)")
            self.data.finish_recording(stopped[0])
        else:
            self.data.save_unfinished()               # a run in progress, not recorded: its lines so far
        # Auto-saves and results still being written: wait. The workers never
        # call Tk (they queue, see gui), so this can't deadlock; Tk is pumped
        # only so the window stays responsive and their messages still show.
        end = time.monotonic() + 30.0
        while any(t.is_alive() for t in self.data.workers) and time.monotonic() < end:
            self.root.update()
            time.sleep(0.02)
        if any(t.is_alive() for t in self.data.workers):
            self.data_errors.append("a save was still running when the window closed")
            if sys.stderr:
                print("ERROR: a save was still running when the window closed", file=sys.stderr)
        self.run_ui_calls()
        self.link.close()
        self.destroyed = True                         # from here log lines go to stdout, if any
        self.root.destroy()

    def run(self) -> None:
        self.link.start()
        self.root.mainloop()


# ---------------------------------------------------------------------------
# --selftest: the real window against the simulated board, end to end
# ---------------------------------------------------------------------------

SELFTEST_REF = ("118", "76", "64")


def selftest(data_dir: Path | None = None, speed: float = 8.0, limit_s: float = 170.0) -> int:
    """Drive the real BenchApp inside Tk's own mainloop against MockLink, as an
    operator would: two recorded runs with a reference each, one run without
    recording (auto-saved), then close. Check what landed on disk. The outcome
    goes to <dir>/selftest.log (a windowed build has no stdout) and stdout.
    0 on pass, 1 on fail."""
    import tempfile
    import traceback
    report: list[str] = []
    t_start = time.monotonic()

    def say(msg: str) -> None:
        report.append(f"[{time.monotonic() - t_start:6.1f} s] {msg}")

    def done(ok: bool, where: Path | None) -> int:
        report.append(f"SELFTEST {'PASS' if ok else 'FAIL'} in {time.monotonic() - t_start:.0f} s"
                      + (f" ({where})" if where else ""))
        text = "\n".join(report) + "\n"
        if where is not None:
            try:
                (where / "selftest.log").write_text(text, encoding="utf-8")
            except OSError as e:
                text += f"couldn't write selftest.log: {e}\n"
        if sys.stdout:
            print(text, end="")
        return 0 if ok else 1

    real = benchdata.data_root()
    d = Path(data_dir).expanduser().resolve() if data_dir else Path(tempfile.mkdtemp(prefix="mapquest-selftest-"))
    if d in (real.resolve(), SOURCE_ROOT.resolve()) or (d.exists() and (
            (d / "bench_results.csv").exists() or any(RUN_DIR.match(p.name) for p in d.iterdir()))):
        say(f"refused: {d} is the real data folder or already holds runs; give an empty --data-dir")
        return done(False, None)
    d.mkdir(parents=True, exist_ok=True)
    say(f"data folder {d}, simulated board at speed {speed:g}")

    tk_errors: list[str] = []
    app = BenchApp(MockLink(speed), "MAPQuest bench — selftest", d)
    app.root.report_callback_exception = lambda *a: tk_errors.append("".join(traceback.format_exception(*a)))
    app.link.start()
    numbers: list[int] = []

    def script():
        """Yields (timeout_s, predicate or None); gets back whether it came true."""
        for cycle in range(3):
            recorded = cycle < 2
            yield 3, None                             # resting signal: the pre-roll
            if recorded:
                app.start_recording()
                say(f"cycle {cycle + 1}: recording to {app.data.rec_dir.name}")
                yield 1, None
            app.send("START")
            if not (yield 60, lambda: app.state == "INFLATE"):
                raise AssertionError(f"cycle {cycle + 1}: START never reached INFLATE (state {app.state})")
            # RUN is refused below p_run_min: wait for the cuff to fill
            yield 60, lambda: bool(app.sig.pressure) and app.sig.pressure[-1][1] > 155
            app.send("RUN")
            if not (yield 90, lambda: app.state == "DEFLATE"):
                raise AssertionError(f"cycle {cycle + 1}: RUN never reached DEFLATE (state {app.state})")
            n = app.data.last_run
            numbers.append(n)
            if not (yield 120, lambda: app.state == "IDLE" and n in app.data.results):
                raise AssertionError(f"cycle {cycle + 1}: no result for run {n} (state {app.state})")
            res = app.data.results[n]
            say(f"cycle {cycle + 1}: run {n} -> {res.mmhg} {res.flag}"
                + (" (recorded)" if recorded else " (not recorded: auto-save)"))
            if recorded:
                app.v_ref["run"].set(str(n))
                for k, v in zip(("sbp", "dbp", "hr"), SELFTEST_REF):
                    app.v_ref[k].set(v)
                app.save_reference()
                say(f"cycle {cycle + 1}: reference: {app.v_ref_status.get().splitlines()[0]}")
                app.stop_recording()
                yield 2, None
        yield 1, None
        app.on_close()

    gen = script()
    wait = {"end": 0.0, "pred": None}

    def fail(text: str) -> None:
        say(f"FAILED while driving: {text}")
        tk_errors.append(text)
        app.on_close()

    def step(result=None) -> None:
        try:
            secs, pred = gen.send(result)
        except StopIteration:
            return
        except Exception:
            return fail(traceback.format_exc())
        wait["end"], wait["pred"] = time.monotonic() + secs, pred
        app.root.after(20, tick)

    def tick() -> None:
        if time.monotonic() - t_start > limit_s:
            return fail(f"over {limit_s:.0f} s")
        try:
            if wait["pred"] is not None and wait["pred"]():
                return step(True)
            if time.monotonic() >= wait["end"]:
                return step(False)
        except Exception:
            return fail(traceback.format_exc())
        app.root.after(20, tick)

    app.root.after(100, step)
    app.root.mainloop()
    return done(_selftest_check(d, numbers, tk_errors, app.data_errors, say), d)


def _selftest_check(d: Path, numbers: list[int], tk_errors: list, data_errors: list, say) -> bool:
    """What the selftest run should have left in ``d``."""
    problems: list[str] = []

    def check(ok, what):
        if not ok:
            problems.append(what)
        return ok

    folders = sorted(p for p in d.iterdir() if p.is_dir())
    say("folders: " + ", ".join(p.name for p in folders))
    check(len(numbers) == 3 and numbers == list(range(numbers[0], numbers[0] + 3)),
          f"three consecutive run numbers (got {numbers})")
    check([p.name for p in folders] == [f"run_{n:04d}" for n in numbers],
          f"one run_NNNN folder per run (got {[p.name for p in folders]})")
    for k, (n, folder) in enumerate(zip(numbers, folders)):
        raw = folder / "raw.txt"
        if not check(raw.exists() and raw.stat().st_size > 0, f"{folder.name}/raw.txt"):
            continue
        for name in CSV_STREAMS:
            check((folder / name).exists(), f"{folder.name}/{name}")
        try:
            m = benchdata.load_manifest(folder)
        except ValueError as e:
            check(False, f"{folder.name}/run.json reads: {e}")
            continue
        entry = next((e for e in m.get("runs", []) if e.get("run") == n), None)
        if not check(entry and entry.get("result"), f"{folder.name}/run.json holds run {n}'s result"):
            continue
        res = entry["result"]
        check(m.get("machine_id") and entry.get("run_id", "").startswith(m["machine_id"]), f"{folder.name} run id")
        check(m.get("auto_saved") is (k == 2), f"{folder.name} auto_saved is {k == 2}")
        check(len(m.get("csv_rows", {})) == 8 and all(isinstance(v, int) for v in m["csv_rows"].values()),
              f"{folder.name} rows per CSV")
        check(m.get("recording", {}).get("stopped"), f"{folder.name} stop time")
        check(m.get("board", {}).get("firmware"), f"{folder.name} board firmware")
        if k < 2:
            refs = entry.get("references", [])
            check(len(refs) == 1 and (refs[0]["sbp"], refs[0]["dbp"], refs[0]["hr"]) == (118, 76, 64),
                  f"{folder.name} reference 118/76/64 (got {refs})")
        # The saved lines must give the live result again (the pre-roll is all there).
        again = benchdata.replay_runs(raw)
        if check(len(again) == 1, f"{folder.name}/raw.txt replays to one run (got {len(again)})"):
            r = analyse(again[0], n)
            same = r.flag == res["flag"] and ((r.mmhg is None and res["mmhg"] is None)
                                              or (r.mmhg is not None and res["mmhg"] is not None
                                                  and abs(r.mmhg - res["mmhg"]) < 0.05))
            check(same, f"{folder.name} replays to {r.mmhg} {r.flag}, live was {res['mmhg']} {res['flag']}")
        say(f"{folder.name}: live {res['mmhg']} {res['flag']}, {m['recording'].get('lines')} lines, "
            f"auto_saved={m.get('auto_saved')}")
    rows = benchdata.read_rows(d / "bench_results.csv")
    check(sorted(int(r["run"]) for r in rows) == numbers, f"bench_results.csv rows (got {len(rows)})")
    refs = benchdata.read_rows(d / "references.csv")
    check(sorted(int(r["run"]) for r in refs) == numbers[:2], f"references.csv rows (got {len(refs)})")
    check(not tk_errors, f"{len(tk_errors)} Tk callback exception(s)")
    check(not data_errors, f"{len(data_errors)} data error(s)")
    for e in (tk_errors + data_errors)[:5]:
        say("error: " + e.strip())
    for p in problems:
        say("FAIL: " + p)
    return not problems


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def ask_port(root, candidates) -> str | None:
    """A one-off modal list of the ports that could be the board (several were
    found at startup and the packaged app has no command line). Returns the
    device chosen, or None (Cancel: start anyway; the link label says why it
    doesn't connect, and --port chooses next time)."""
    import tkinter as tk
    from tkinter import ttk
    win = tk.Toplevel(root)
    win.title("MAPQuest bench: which board?")
    win.resizable(False, False)
    frm = ttk.Frame(win, padding=10)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text="More than one serial port could be the board.\nChoose the expo board's port:",
              justify="left").pack(anchor="w")
    lb = tk.Listbox(frm, height=min(8, max(2, len(candidates))), width=60, exportselection=False)
    for p in candidates:
        lb.insert("end", port_label(p))
    lb.selection_set(0)
    lb.activate(0)
    lb.pack(fill="x", pady=6)
    out = {"port": None}

    def connect(_event=None):
        sel = lb.curselection()
        if sel:
            out["port"] = candidates[sel[0]].device
        win.destroy()

    row = ttk.Frame(frm)
    row.pack(fill="x")
    ttk.Button(row, text="Connect", command=connect).pack(side="right")
    ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 6))
    lb.bind("<Double-Button-1>", connect)
    win.bind("<Return>", connect)
    win.bind("<Escape>", lambda e: win.destroy())
    win.protocol("WM_DELETE_WINDOW", win.destroy)
    win.update_idletasks()
    x = (win.winfo_screenwidth() - win.winfo_reqwidth()) // 2
    y = (win.winfo_screenheight() - win.winfo_reqheight()) // 3
    win.geometry(f"+{max(0, x)}+{max(0, y)}")
    win.deiconify()
    win.lift()
    win.focus_force()
    lb.focus_set()
    try:
        win.grab_set()
    except Exception:                                 # not viewable yet on some window managers
        pass
    root.wait_window(win)
    return out["port"]


def serial_startup(port: str | None, ports=None, ask=None):
    """The port SerialLink starts with: ``port`` if given; else None (it picks
    by itself on every (re)connect) unless several ports could be the board,
    when ``ask(candidates)`` chooses (None: undecided, retried as today).
    Returns (port or None, the PortChoice)."""
    if port:
        return port, choose_port([], port)
    try:
        ports = list_serial_ports() if ports is None else ports
    except Exception:                                 # pyserial can't list: SerialLink retries and says why
        ports = []
    choice = choose_port(ports)
    if choice.undecided and ask is not None:
        return ask(choice.candidates), choice
    return None, choice


def _startup_error(text: str) -> None:
    """A fatal startup error where a windowed build can show it."""
    if sys.stderr:
        print(f"ERROR: {text}", file=sys.stderr)
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("MAPQuest bench", text, parent=r)
        r.destroy()
    except Exception:
        pass


def _safe_console() -> None:
    """Printing must never raise: a Windows console or pipe in cp1252 can't
    encode "→" or "±", and an ERROR line printed from a save worker must not
    take the worker down. Unencodable characters become "?" instead. (In a
    windowed build stdout/stderr are None, and print() then does nothing.)"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:                             # None, or not a text stream we can change
            pass


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    if argv is None:
        argv = sys.argv[1:]
    if MAC:                                           # Finder may add -psn_0_NNN to an app it starts
        argv = [a for a in argv if not a.startswith("-psn_")]
    ap = argparse.ArgumentParser(description="Bench GUI for the expo board over USB.")
    ap.add_argument("--port", help="serial port, e.g. COM8 or /dev/cu.usbmodem1101 "
                                   "(default: the board's USB port, asked if there are several)")
    ap.add_argument("--mock", action="store_true", help="the simulated board, no hardware")
    ap.add_argument("--speed", type=float, default=1.0, help="--mock only: run the simulation faster")
    ap.add_argument("--data-dir", type=Path, metavar="DIR",
                    help=f"where captures go (default: ${benchdata.ENV_VAR}, else ~/Documents/"
                         f"{benchdata.FROZEN_NAME} when packaged, else expo/results/bench)")
    ap.add_argument("--export", type=Path, metavar="RAW",
                    help="split a recording's raw.txt (or any saved lines) into CSVs, then exit")
    ap.add_argument("--manifest", type=Path, metavar="FOLDER",
                    help="(re)build run.json for a run folder (or every run folder in a data folder), "
                         "replaying raw.txt for runs with no stored result, then exit")
    ap.add_argument("--index", action="store_true", help="write index.csv in the data folder, then exit")
    ap.add_argument("--bundle", nargs="?", const="", metavar="OUT.zip",
                    help="zip the data folder under its machine id, then exit "
                         "(default MAPQuest-bench_<machine>_<date>.zip here)")
    ap.add_argument("--selftest", action="store_true",
                    help="drive the real window against the simulated board and check the saved files "
                         "(--data-dir: an empty folder; default a new temp folder); exit 0 on pass")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest(args.data_dir)
    if args.export:
        for name, n in export_csv(args.export).items():
            print(f"{name}.csv: {n} rows")
        return 0
    if args.manifest or args.index or args.bundle is not None:
        root = benchdata.data_root(args.data_dir)
        if args.manifest:
            target = args.manifest.resolve()
            folders = [target] if (target / "raw.txt").exists() else sorted(
                p for p in target.iterdir() if p.is_dir() and (p / "raw.txt").exists())
            for f in folders:
                m = benchdata.rebuild_manifest(f, benchdata.machine_id(f.parent))
                runs = "; ".join(f"run {e['run']}: "
                                 + (f"{e['result']['mmhg']} {e['result']['flag']} ({e['result']['source']})"
                                    if e.get("result") else "no result")
                                 + f", {len(e['references'])} reference(s)" for e in m["runs"]) or "no runs"
                print(f"{f.name}/run.json: {runs}")
        if args.index:
            path = benchdata.write_index(root)
            print(f"{path}: {len(benchdata.read_rows(path))} rows")
        if args.bundle is not None:
            print(benchdata.bundle(root, Path(args.bundle) if args.bundle else None))
        return 0
    root = None
    if args.mock:
        link, title = MockLink(args.speed), "MAPQuest bench — simulated board"
    else:
        port = args.port
        if not port:
            def ask(candidates):
                # The window's own Tk, hidden until the main window is built
                # (one Tk per process: a second one is fragile on macOS).
                nonlocal root
                import tkinter as tk
                root = tk.Tk()
                root.withdraw()
                return ask_port(root, candidates)
            port, _ = serial_startup(None, ask=ask)
        link, title = SerialLink(port), f"MAPQuest bench — {port or 'USB'}"
    try:
        app = BenchApp(link, title, args.data_dir, root=root)
    except OSError as e:                              # e.g. the data folder can't be made (macOS privacy)
        if root is not None:
            root.destroy()
        _startup_error(f"Couldn't start: {e}\n\nIf the data folder can't be made or read, choose "
                       f"another with --data-dir or ${benchdata.ENV_VAR}.")
        return 1
    if root is not None:
        root.deiconify()                              # hidden while the port was chosen
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
