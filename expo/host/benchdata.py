"""The bench GUI's data side: where captures go, how runs are numbered, and the
files that make each run folder readable on its own. No Tk here, so pytest and
the command-line tools (--manifest, --index, --bundle) use it directly.

Layout of the data folder (expo/BENCH.md):

    <data root>/
        machine.json          this laptop's machine id (one per host name)
        bench_results.csv     the GUI's reading per run (run, time, mmhg, flag, reason)
        references.csv        the reference cuff's readings, by run
        index.csv             one row per run (--index)
        run_0008/             a recording that held run 8 (run_0008-0009: two runs)
            raw.txt           every line from the board and every button, replayable
            pressure.csv ...  one CSV per stream (CSV_STREAMS)
            run.json          what the folder holds: board, results, references
        no_run_<time>/        a recording in which no run reached DEFLATE

Captures are irreplaceable: every write failure goes to ``log(text, err=True)``
(the GUI shows it in red); nothing here swallows one.
"""

from __future__ import annotations

import csv
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import zipfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from expotool.results import (IMU_LSB_PER_DPS, PRE_ROLL_S, ResultsLog, RunRecorder,  # noqa: E402
                              analyse)

EXPO = Path(__file__).resolve().parent.parent
RESULTS = EXPO / "results"
SOURCE_ROOT = RESULTS / "bench"              # from source, as before: expo/results/bench
ENV_VAR = "MAPQUEST_BENCH_DIR"
FROZEN_NAME = "MAPQuest-bench"
RUN_DIR = re.compile(r"run_(\d{4})(?:-(\d{4}))?")   # run_0008, or run_0008-0009 for two runs
# <root>/archive/<set>/run_NNNN: recordings moved aside. Their numbers are
# still counted (never reused); the index and bundles leave them out.
ARCHIVE = "archive"
SCHEMA = 1
LOCK = threading.RLock()                     # run.json and the shared CSVs: GUI and worker threads

OUT_MIN, OUT_MAX, PSI_MAX, MMHG_PER_PSI = 1677722, 15099494, 25.0, 51.71493
TIME_BASE = ("Marker and window times (result.markers, result.detail.windows) are the analysis's "
             "sample time in seconds, t = idx / fs: idx is the S line's sample index (column idx of "
             "ppg_distal.csv), fs the board's sample rate (board.ppg.fs, 100 Hz). Row for a time: "
             "idx = round(t * fs). Marker values are [t_s, cuff mmHg].")


# ---------------------------------------------------------------------------
# Where the data goes
# ---------------------------------------------------------------------------

def data_root(cli: str | os.PathLike | None = None, env: dict | None = None,
              frozen: bool | None = None, home: Path | None = None) -> Path:
    """--data-dir, then $MAPQUEST_BENCH_DIR, then (a packaged app)
    ~/Documents/MAPQuest-bench (~/MAPQuest-bench without Documents), else
    (from source) expo/results/bench. Never inside a packaged app's bundle."""
    env = os.environ if env is None else env
    if cli:
        return Path(cli).expanduser().resolve()
    if env.get(ENV_VAR):
        return Path(env[ENV_VAR]).expanduser().resolve()
    if getattr(sys, "frozen", False) if frozen is None else frozen:
        home = Path.home() if home is None else Path(home)
        docs = home / "Documents"
        return (docs if docs.is_dir() else home) / FROZEN_NAME
    return SOURCE_ROOT


def results_dir_for(root: Path) -> Path | None:
    """Only the source tree's default root shares numbering with the expo
    results (expo_results.csv, results/raw); any other root counts alone."""
    try:
        same = Path(root).resolve() == SOURCE_ROOT.resolve()
    except OSError:
        same = False
    return RESULTS if same else None


def machine_id(root: Path) -> str:
    """This laptop's id, made once and kept in <root>/machine.json by host
    name, so a data folder copied (or committed) from another laptop never
    lends it that laptop's id."""
    host = socket.gethostname() or "host"
    path = Path(root) / "machine.json"
    with LOCK:
        known = {}
        if path.exists():
            try:
                known = json.loads(path.read_text(encoding="utf-8")).get("hosts", {})
            except (ValueError, AttributeError):          # hand-edited or cut short: keep it, start anew
                os.replace(path, path.with_name(f"machine.json.bad_{time.strftime('%Y%m%d_%H%M%S')}"))
        if host in known:
            return known[host]
        slug = re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:24] or "host"
        known[host] = f"{slug}-{secrets.token_hex(2)}"
        write_json(path, {"hosts": known, "about": "machine id per host name; used in run ids and bundles"})
        return known[host]


# ---------------------------------------------------------------------------
# Run numbers
# ---------------------------------------------------------------------------

def highest_run(save_dir: Path = SOURCE_ROOT, results: Path | None = RESULTS, exclude=()) -> int:
    """The highest run number used: run_NNNN folders in ``save_dir`` and, when
    ``results`` is given, expo_results.csv and results/raw there, so the bench
    and the expo share one numbering. ``exclude``: folder names not to count
    (the open recording, named for the run it is waiting for)."""
    hi = 0
    if results is not None:
        hi = ResultsLog(Path(results) / "expo_results.csv").last_run
        for p in (Path(results) / "raw").glob("run_*.txt"):
            m = re.fullmatch(r"run_(\d{4})\.txt", p.name)
            if m:
                hi = max(hi, int(m.group(1)))
    if Path(save_dir).exists():
        dirs = list(Path(save_dir).iterdir())
        archive = Path(save_dir) / ARCHIVE
        if archive.is_dir():
            dirs += [q for s in archive.iterdir() if s.is_dir() for q in s.iterdir()]
        for p in dirs:
            m = RUN_DIR.fullmatch(p.name)
            if m and p.is_dir() and p.name not in exclude:
                hi = max(hi, int(m.group(2) or m.group(1)))
    return hi


def run_folder_name(first: int, runs: list[int]) -> str:
    """Where a finished recording ends up: by the runs it holds."""
    if not runs:
        return f"no_run_{time.strftime('%Y%m%d_%H%M%S')}"
    lo, hi = min(runs), max(runs)
    return f"run_{lo:04d}" if lo == hi else f"run_{lo:04d}-{hi:04d}"


def run_numbers(name: str) -> list[int]:
    """The runs a folder name says it holds (run_0008_141500 too: a renamed duplicate)."""
    m = RUN_DIR.match(name)
    if not m:
        return []
    lo = int(m.group(1))
    return list(range(lo, int(m.group(2) or lo) + 1))


def find_run_folder(root: Path, n: int) -> Path | None:
    """The folder holding run ``n`` (a reference typed in a later session)."""
    if not Path(root).exists():
        return None
    hits = [p for p in sorted(Path(root).iterdir()) if p.is_dir() and n in run_numbers(p.name)]
    return hits[-1] if hits else None


def free_folder(root: Path, name: str) -> Path:
    """``root/name``, or ``name_HHMMSS`` beside it: never write into an old folder."""
    p = Path(root) / name
    return p if not p.exists() else Path(root) / f"{name}_{time.strftime('%H%M%S')}"


# ---------------------------------------------------------------------------
# References and readings (the shared CSVs)
# ---------------------------------------------------------------------------

REF_FIELDS = ("run", "entered", "when", "ref_sbp", "ref_dbp", "ref_hr", "note")
RESULT_FIELDS = ("run", "time", "mmhg", "flag", "reason")
REF_WHEN = ("before run", "after run")


def append_row(path: Path, fields: tuple, row: dict) -> None:
    with LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in fields})


def read_rows(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    with Path(path).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def parse_reference(sbp: str, dbp: str, hr: str = "") -> tuple[tuple | None, str]:
    """(sbp, dbp, hr or None) from the text fields, or None and what's wrong."""
    try:
        s, d = float(sbp), float(dbp)
    except ValueError:
        return None, "enter systolic and diastolic as numbers"
    h = None
    if hr.strip():
        try:
            h = float(hr)
        except ValueError:
            return None, "heart rate must be a number (or leave it empty)"
        if not 30 <= h <= 220:
            return None, "heart rate should be 30-220"
    if not 60 <= s <= 260:
        return None, "systolic should be 60-260 mmHg"
    if not 30 <= d <= 160:
        return None, "diastolic should be 30-160 mmHg"
    if d >= s:
        return None, "diastolic must be below systolic"
    return (s, d, h), ""


def reference_summary(results: Path, refs: Path) -> dict:
    """Per run: our reading (latest row) against the mean of its references,
    as reading - SBP and reading - MAP (MAP = DBP + (SBP - DBP) / 3)."""
    ours = {}                                    # the latest row per run wins
    for r in read_rows(results):
        if not str(r.get("run", "")).isdigit():
            continue
        try:
            ours[int(r["run"])] = float(r["mmhg"])
        except (TypeError, ValueError):          # no number (no onset, stopped): no comparison
            ours.pop(int(r["run"]), None)
    per_run: dict[int, list] = {}
    for r in read_rows(refs):
        try:
            per_run.setdefault(int(r["run"]), []).append((float(r["ref_sbp"]), float(r["ref_dbp"])))
        except (KeyError, ValueError, TypeError):
            pass
    out = []
    for n in sorted(set(ours) & set(per_run)):
        s = float(np.mean([a for a, _ in per_run[n]]))
        d = float(np.mean([b for _, b in per_run[n]]))
        mp = d + (s - d) / 3.0
        out.append({"run": n, "mmhg": ours[n], "sbp": s, "dbp": d, "map": mp,
                    "err_sbp": ours[n] - s, "err_map": ours[n] - mp, "n_refs": len(per_run[n])})
    summ = {"runs": out, "n": len(out)}
    if out:
        e, em = np.array([r["err_sbp"] for r in out]), np.array([r["err_map"] for r in out])
        summ.update(mean_sbp=float(e.mean()), sd_sbp=float(e.std(ddof=1)) if len(e) > 1 else 0.0,
                    mean_map=float(em.mean()), sd_map=float(em.std(ddof=1)) if len(em) > 1 else 0.0)
    return summ


def references_for(refs_file: Path, n: int) -> list[dict]:
    """Every reference typed for run ``n``, numbers as numbers, MAP added."""
    out = []
    for r in read_rows(refs_file):
        try:
            if int(r["run"]) != n:
                continue
            s, d = float(r["ref_sbp"]), float(r["ref_dbp"])
        except (KeyError, ValueError, TypeError):
            continue
        hr = (r.get("ref_hr") or "").strip()
        out.append({"entered": r.get("entered", ""), "when": r.get("when", ""), "sbp": s, "dbp": d,
                    "map": round(d + (s - d) / 3.0, 2), "hr": float(hr) if hr else None,
                    "note": r.get("note", "")})
    return out


# ---------------------------------------------------------------------------
# A recording, split into one CSV per data stream
# ---------------------------------------------------------------------------

# file name: (line kind, header). The columns are the firmware's (INFO columns_*).
CSV_STREAMS = {
    "ppg_distal.csv": ("S", ["idx", "t_us", "ir", "red"]),
    "pressure.csv": ("S", ["t_us", "p_idx", "p_raw", "p_status", "p_abs_mmhg", "p_cuff_mmhg"]),
    "ppg_proximal.csv": ("SP", ["idx", "t_us", "ir", "red"]),
    "imu.csv": ("M", ["m_idx", "t_us", "band", "ax", "ay", "az", "gx", "gy", "gz", "gyro_dps"]),
    "valve_control.csv": ("C", ["c_idx", "t_us", "state", "p_mmhg", "pref_mmhg", "rate_mmhg_s", "valve_open_pct"]),
    "status.csv": ("ST", ["t_us", "state", "sensors", "zeroed", "controller", "clients", "p_run_min", "hold_s",
                          "rate", "p_max", "ws_dropped_bytes", "loop_max_us", "view", "analyser"]),
    "events.csv": ("EV", ["t_us", "name", "detail"]),
    "buttons.csv": ("# gui", ["wall_time", "board_t", "what"]),
}


def export_csv(raw: Path) -> dict[str, int]:
    """Write one CSV per stream next to ``raw`` (a recording's raw.txt).
    Returns rows per file. Pressure rows are the fresh MPRLS readings only
    (each S line repeats the latest), in mmHg once the cuff zero is known;
    errors (E lines) go into events.csv as name "error"."""
    import math
    rows = {name: [] for name in CSV_STREAMS}
    zero = None
    last_p_idx = None
    for ln in Path(raw).read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.startswith("# gui "):
            parts = ln[6:].split(" ", 3)               # wall, "board_t", value, what
            if len(parts) == 4:
                rows["buttons.csv"].append([parts[0], parts[2], parts[3]])
            continue
        if ln.startswith("#"):
            if "cuff_zero_abs_mmhg=" in ln:
                try:
                    zero = float(ln.split("cuff_zero_abs_mmhg=")[1].split()[0])
                except ValueError:
                    pass
            continue
        f = ln.split(",")
        kind = f[0]
        try:
            if kind == "S" and len(f) >= 8:
                rows["ppg_distal.csv"].append(f[1:5])
                if f[5] != last_p_idx:
                    last_p_idx = f[5]
                    absm = (int(f[6]) - OUT_MIN) * PSI_MAX / (OUT_MAX - OUT_MIN) * MMHG_PER_PSI
                    good = int(f[7]) & 0x40 and not int(f[7]) & 0x01
                    rows["pressure.csv"].append([f[2], f[5], f[6], f[7], f"{absm:.3f}" if good else "",
                                                 f"{absm - zero:.3f}" if good and zero is not None else ""])
            elif kind == "SP" and len(f) >= 5:
                rows["ppg_proximal.csv"].append(f[1:5])
            elif kind == "M" and len(f) >= 10:
                g = math.sqrt(sum(int(x) ** 2 for x in f[7:10])) / IMU_LSB_PER_DPS
                rows["imu.csv"].append(f[1:10] + [f"{g:.2f}"])
            elif kind == "C" and len(f) >= 8:
                rows["valve_control.csv"].append(f[1:8])
            elif kind == "ST" and len(f) >= 15:
                rows["status.csv"].append(f[1:15])
            elif kind == "EV" and len(f) >= 3:
                rows["events.csv"].append([f[1], f[2], ",".join(f[3:])])
            elif kind == "E":
                rows["events.csv"].append(["", "error", ln[2:]])
        except (ValueError, IndexError):
            continue                                   # a garbled line (USB noise) is skipped
    counts = {}
    for name, (_kind, header) in CSV_STREAMS.items():
        with open(Path(raw).parent / name, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(rows[name])
        counts[name.removesuffix(".csv")] = len(rows[name])
    return counts


def count_csv_rows(folder: Path) -> dict[str, int | None]:
    """Data rows per stream CSV in ``folder`` (None: the file is missing)."""
    out = {}
    for name in CSV_STREAMS:
        p = Path(folder) / name
        if not p.exists():
            out[name.removesuffix(".csv")] = None
            continue
        with p.open(newline="", encoding="utf-8", errors="replace") as fh:
            out[name.removesuffix(".csv")] = max(0, sum(1 for _ in csv.reader(fh)) - 1)
    return out


# ---------------------------------------------------------------------------
# The board, from its INFO lines
# ---------------------------------------------------------------------------

def _value(v: str):
    """INFO values: numbers as numbers, the rest (hex, names, lists) as text."""
    if re.fullmatch(r"[-+]?\d+", v):
        return int(v)
    try:
        f = float(v)
    except ValueError:
        return v
    return f if np.isfinite(f) else v


def _pairs(body: str) -> dict:
    return {k: _value(v) for k, v in (t.split("=", 1) for t in body.split() if "=" in t)}


def info_key(line: str) -> str | None:
    """Which INFO fact a ``# `` line states (the last one of each is kept), or
    None for lines that aren't board facts: button presses, recording marks,
    the cuff zero and darks (kept apart: the analysis reads them)."""
    if not line.startswith("# ") or line.startswith(("# gui ", "# recording", "# pre-roll", "# auto-saved")):
        return None
    body = line[2:]
    first = body.split(" ", 1)[0]
    if "cuff_zero_abs_mmhg=" in body or "dark_ir=" in body:
        return None
    if first in ("set", "limits"):
        return first
    if "=" not in first:
        return None
    k, v = first.split("=", 1)
    return f"band={v}" if k == "band" else k


def parse_board(lines) -> dict:
    """The board's settings from INFO lines (the last of each wins): firmware,
    ``# set`` and ``# limits``, each band's sensors, IMU, pressure gauge and
    PPG config, the cuff zero and the darks."""
    b: dict = {"firmware": None, "board": None, "set": {}, "limits": {}, "bands": {}, "ppg": {},
               "imu": {}, "pressure": {}, "cuff_zero_abs_mmhg": None, "darks": {}, "columns": {}}
    for ln in lines:
        if not ln.startswith("# ") or ln.startswith("# gui "):
            continue
        body = ln[2:]
        p = _pairs(body)
        first = body.split(" ", 1)[0]
        if "cuff_zero_abs_mmhg" in p:
            b["cuff_zero_abs_mmhg"] = p["cuff_zero_abs_mmhg"]
        if "band" in p and "dark_ir" in p:
            b["darks"][str(p["band"])] = {"ir": p.get("dark_ir"), "red": p.get("dark_red")}
            continue
        if first == "set":
            b["set"] = p
        elif first == "limits":
            b["limits"] = p
        elif "firmware" in p:
            b["firmware"] = p["firmware"]
        elif first.startswith("board="):
            b["board"] = p
        elif first.startswith("band="):
            b["bands"][str(p["band"])] = p
        elif first.startswith("mode="):
            b["ppg"] = p
        elif first.startswith("imu="):
            b["imu"] = p
        elif first.startswith("pressure="):
            b["pressure"] = p
        elif first.startswith("columns_"):
            b["columns"][first.split("=")[0][8:]] = first.split("=", 1)[1]
    return b


_STARTED = re.compile(r"# recording started (\S+ \S+)(?: link (.*))?")
_STOPPED = re.compile(r"# recording stopped (\S+ \S+)")


def scan_raw(raw: Path) -> dict:
    """What a raw.txt says about itself: start/stop times, link, line count, board."""
    info, lines, out = [], 0, {}
    with Path(raw).open(encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            lines += 1
            if ln.startswith("#"):
                ln = ln.rstrip("\n")
                info.append(ln)
                m = _STARTED.match(ln)
                if m and "started" not in out:
                    out["started"] = m.group(1)
                    if m.group(2):
                        out["link"] = m.group(2).removeprefix("link: ").strip()
                m = _STOPPED.match(ln)
                if m:
                    out["stopped"] = m.group(1)
    out["lines"] = lines
    out["board"] = parse_board(info)
    return out


# ---------------------------------------------------------------------------
# run.json
# ---------------------------------------------------------------------------

def jsonable(x):
    """JSON-safe: no NaN or infinity, no numpy scalars, tuples as lists."""
    if isinstance(x, dict):
        return {str(k): jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return float(x) if np.isfinite(x) else None
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def result_dict(res, source: str = "live") -> dict:
    """The whole live result for run.json, without the bulky display traces."""
    return jsonable({"mmhg": res.mmhg, "flag": res.flag, "reason": res.reason, "flags": list(res.flags),
                     "markers": res.markers, "detail": {k: v for k, v in res.detail.items() if k != "traces"},
                     "analysis_seconds": round(res.seconds, 3), "source": source,
                     "analysed": time.strftime("%Y-%m-%dT%H:%M:%S")})


def write_json(path: Path, data: dict) -> None:
    """Atomically: a temp file beside it, then os.replace (retried: on Windows
    a virus scanner can hold the target for a moment)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(jsonable(data), indent=1), encoding="utf-8", newline="\n")
    for i in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 9:
                raise
            time.sleep(0.05)


def load_manifest(folder: Path) -> dict:
    p = Path(folder) / "run.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _stamp(started: str | None) -> str:
    """'2026-11-21 14:34:15' -> '20261121T143415' (for ids)."""
    d = re.sub(r"[^0-9]", "", started or "")
    return f"{d[:8]}T{d[8:14]}" if len(d) >= 14 else "unknown"


def update_manifest(folder: Path, *, machine: str | None = None, runs=None, result=None, run_extra=None,
                    recording: dict | None = None, board: dict | None = None, csv_rows: dict | None = None,
                    auto_saved: bool | None = None, note: str | None = None, rescan: bool = False) -> dict:
    """Merge what's new into ``folder/run.json`` and write it atomically.

    ``runs``: run numbers the folder holds; ``result``: (n, result_dict);
    ``run_extra``: (n, dict) merged into that run's entry; ``recording`` merged
    into the recording section; ``rescan`` re-reads raw.txt (board, times,
    lines) and counts the CSV rows. References are re-read from the data
    root's references.csv on every write, so the folder carries its labels."""
    folder = Path(folder)
    with LOCK:
        m = load_manifest(folder)
        m["schema_version"] = SCHEMA
        m["written_by"] = "expo/host/bench_gui.py"
        m["folder"] = folder.name
        if machine and not m.get("machine_id"):
            m["machine_id"] = machine
        m.setdefault("auto_saved", False)
        if auto_saved is not None:
            m["auto_saved"] = auto_saved
        m["time_base"] = TIME_BASE
        rec = m.setdefault("recording", {})
        if rescan and (folder / "raw.txt").exists():
            s = scan_raw(folder / "raw.txt")
            for k in ("started", "stopped", "link"):
                if s.get(k) and not rec.get(k):
                    rec[k] = s[k]
            rec["lines"] = s["lines"]
            m["board"] = s["board"]
            m["csv_rows"] = count_csv_rows(folder)
        if recording:
            rec.update(recording)
        if board is not None:
            m["board"] = board
        m.setdefault("board", {})
        if csv_rows is not None:
            m["csv_rows"] = csv_rows
        m.setdefault("csv_rows", {})
        notes = m.setdefault("notes", [])
        if note and note not in notes:
            notes.append(note)
        entries = {e["run"]: e for e in m.get("runs", [])}
        for n in list(runs or []) + ([result[0]] if result else []) + ([run_extra[0]] if run_extra else []):
            entries.setdefault(int(n), {"run": int(n), "result": None})
        if result:
            entries[int(result[0])]["result"] = result[1]
        if run_extra:
            entries[int(run_extra[0])].update(run_extra[1])
        mach = m.get("machine_id") or "unknown"
        m["folder_id"] = f"{mach}_{_stamp(rec.get('started'))}_{folder.name}"
        refs_file = folder.parent / "references.csv"
        for n, e in entries.items():
            e["run_id"] = f"{mach}_{_stamp(rec.get('started'))}_run{n:04d}"
            e["references"] = references_for(refs_file, n)
        m["runs"] = [entries[n] for n in sorted(entries)]
        m["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        write_json(folder / "run.json", m)
        return m


def replay_runs(raw: Path) -> list:
    """Every run in a saved stream that reached DEFLATE and finished, as the
    live GUI's RunRecorder cut it."""
    rec, out = RunRecorder(), []
    with Path(raw).open(encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            for kind, run in rec.line(ln):
                if kind == "complete":
                    out.append(run)
    return out


def rebuild_manifest(folder: Path, machine: str | None = None) -> dict:
    """run.json for an existing folder: board and times from raw.txt, CSVs
    redone if missing, and for each run without a stored live result, raw.txt
    replayed through RunRecorder + analyse (marked "replayed")."""
    folder = Path(folder)
    raw = folder / "raw.txt"
    if not raw.exists():
        raise FileNotFoundError(f"{raw} not found")
    old = load_manifest(folder)
    numbers = sorted({e["run"] for e in old.get("runs", [])} | set(run_numbers(folder.name)))
    if any(v is None for v in count_csv_rows(folder).values()):
        export_csv(raw)
    m = update_manifest(folder, machine=old.get("machine_id") or machine, runs=numbers, rescan=True)
    todo = [e for e in m["runs"] if not e.get("result")]
    if not todo:
        return m
    by_file: dict[Path, list[int]] = {}
    for e in m["runs"]:                                    # a run finished after its recording stopped
        by_file.setdefault(folder / e.get("full_run_file", "raw.txt"), []).append(e["run"])
    for path, nums in by_file.items():
        if not path.exists():
            continue
        replayed = replay_runs(path)
        if path.name != "raw.txt" and len(nums) == 1:
            pairs = list(zip(nums, replayed[-1:]))
        else:
            pairs = list(zip(sorted(nums), replayed))
            if len(replayed) != len(nums):
                update_manifest(folder, note=f"{path.name} replays to {len(replayed)} finished run(s) for "
                                             f"{len(nums)} numbered; matched in order")
        for n, run in pairs:
            if any(e["run"] == n and not e.get("result") for e in todo):
                update_manifest(folder, result=(n, result_dict(analyse(run, n), "replayed")))
    return load_manifest(folder)


# ---------------------------------------------------------------------------
# index.csv and the bundle
# ---------------------------------------------------------------------------

INDEX_FIELDS = ("run_id", "machine", "run", "folder", "started", "mmhg", "flag", "ref_sbp", "ref_dbp", "ref_map",
                "n_refs", "heart_rate_bpm", "onset_hinge_mmhg", "onset_intersect_mmhg", "pulse_return_mmhg",
                "p_deflate_start", "firmware", "auto_saved", "result_source", "notes")
MARKER_COLS = {"onset_hinge_mmhg": "refill onset (hinge)", "onset_intersect_mmhg": "refill onset (intersect)",
               "pulse_return_mmhg": "pulse return"}


def index_rows(root: Path) -> list[dict]:
    """One row per run from every run.json under ``root`` (a merged bundle's
    <machine>/run_x too); folders with no run.json get a row saying so."""
    root = Path(root)
    rows, seen = [], set()
    for mf in sorted(root.rglob("run.json")):
        if _archived(mf, root):
            continue
        m = json.loads(mf.read_text(encoding="utf-8"))
        seen.add(mf.parent)
        folder = mf.parent.relative_to(root).as_posix()
        base = {"machine": m.get("machine_id", ""), "folder": folder,
                "started": m.get("recording", {}).get("started", ""),
                "firmware": (m.get("board") or {}).get("firmware") or "",
                "auto_saved": int(bool(m.get("auto_saved")))}
        for e in m.get("runs") or [{"run": "", "result": None, "references": [], "run_id": m.get("folder_id")}]:
            res = e.get("result") or {}
            det = res.get("detail") or {}
            refs = e.get("references") or []
            row = dict(base, run_id=e.get("run_id", ""), run=e.get("run", ""), mmhg=res.get("mmhg", ""),
                       flag=res.get("flag", ""), result_source=res.get("source", ""), n_refs=len(refs),
                       heart_rate_bpm=_r(det.get("heart_rate_bpm")), p_deflate_start=_r(det.get("p_deflate_start")))
            if refs:
                row.update(ref_sbp=_r(np.mean([r["sbp"] for r in refs])), ref_dbp=_r(np.mean([r["dbp"] for r in refs])),
                           ref_map=_r(np.mean([r["map"] for r in refs])))
            for col, name in MARKER_COLS.items():
                mk = (res.get("markers") or {}).get(name)
                row[col] = _r(mk[1]) if mk else ""
            row["notes"] = "; ".join(list(m.get("notes", [])) + [r["note"] for r in refs if r.get("note")])
            rows.append(row)
    for p in sorted(root.iterdir()) if root.exists() else []:
        if p.is_dir() and p not in seen and (RUN_DIR.match(p.name) or p.name.startswith("no_run_")):
            rows.append({"folder": p.name, "run": ",".join(map(str, run_numbers(p.name))),
                         "notes": "no run.json: run bench_gui.py --manifest on this folder"})
    return rows


def _archived(p: Path, root: Path) -> bool:
    """Under <root>/archive (or a merged bundle's <machine>/archive)."""
    parts = Path(p).relative_to(root).parts
    return ARCHIVE in parts[:2]


def _r(v, nd=1):
    return "" if v is None else round(float(v), nd)


def write_index(root: Path) -> Path:
    path = Path(root) / "index.csv"
    rows = index_rows(root)
    tmp = path.with_name("index.csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=INDEX_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in INDEX_FIELDS})
    os.replace(tmp, path)
    return path


def bundle(root: Path, out: Path | None = None, machine: str | None = None) -> Path:
    """Zip the data root under a top-level <machine id>/ folder, so bundles
    from two laptops unzip side by side without a clash."""
    root = Path(root).resolve()
    machine = machine or machine_id(root)
    out = Path(out) if out else Path.cwd() / f"MAPQuest-bench_{machine}_{time.strftime('%Y%m%d')}.zip"
    out = out.resolve()
    tmp = out.with_name(out.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            if (p.is_file() and p.resolve() not in (out, tmp) and not p.name.endswith(".tmp")
                    and not _archived(p, root)):
                z.write(p, f"{machine}/{p.relative_to(root).as_posix()}")
    os.replace(tmp, out)
    return out


# ---------------------------------------------------------------------------
# The session: every line, the recording, the runs (the GUI's data side)
# ---------------------------------------------------------------------------

def pre_roll_start(lines: list, end: int, floor: int, fs: float, seconds: float = PRE_ROLL_S + 1.0) -> int:
    """Index in ``lines`` from which ``lines[:end]`` holds ``seconds`` of S
    samples, but not before ``floor`` (where the recorder last cleared its
    pre-roll), so a replay keeps exactly the pre-roll the live analysis had."""
    floor = max(floor, 0)
    need, i = int(seconds * fs), end
    while i > floor and need > 0:
        i -= 1
        if lines[i].startswith("S,"):
            need -= 1
    return max(i, floor)


class BenchData:
    """Every line kept in memory, cut into runs, and saved: recordings with
    their pre-roll, runs outside a recording auto-saved, results and references
    into run.json. ``log(text, err)`` must be callable from any thread."""

    KEEP_MAX, KEEP_TRIM = 2_000_000, 500_000

    def __init__(self, root: Path, results_dir: Path | None = None, log=None) -> None:
        self.root = Path(root)
        self.results_dir = results_dir
        self.log = log or (lambda text, err=False: print(text, file=sys.stderr if err else sys.stdout))
        self.root.mkdir(parents=True, exist_ok=True)
        self.machine = machine_id(self.root)
        self.ref_file = self.root / "references.csv"
        self.results_file = self.root / "bench_results.csv"
        self.rec = RunRecorder()
        self.lines: list[str] = []
        self.base = 0                     # lines trimmed off the front (absolute index = base + i)
        self.info: dict[str, str] = {}    # the last INFO line of each kind
        self.zero_abs = None
        self.dark: dict = {}
        self.last_finish = 0              # absolute index after the last finished run
        self.last_run = self.highest()
        self.run_folders: dict[int, Path] = {}
        self.results: dict[int, object] = {}
        self.rec_file = None
        self.rec_dir: Path | None = None
        self.rec_n, self.rec_t0, self.rec_runs, self.rec_pre = 0, 0.0, [], 0
        self.workers: list[threading.Thread] = []

    # -- numbering ---------------------------------------------------------

    def highest(self) -> int:
        open_dir = (self.rec_dir.name,) if getattr(self, "rec_file", None) is not None else ()
        try:
            return highest_run(self.root, self.results_dir, exclude=open_dir)
        except OSError as e:                          # the folder went away (a USB drive): count on in memory
            self.log(f"can't read the data folder {self.root} to number runs: {e}", True)
            return getattr(self, "last_run", 0)

    def next_number(self) -> int:
        """The next run number. The open recording's folder is named for the
        run it waits for, so it isn't counted (that was the skip by two)."""
        return max(self.last_run, self.highest()) + 1

    # -- lines -------------------------------------------------------------

    def keep(self, line: str) -> None:
        """Every line, from the board or a button: into memory, and into the
        recording when one is running. A failed write stops the recording
        loudly; the lines stay in memory (Save everything so far)."""
        self.lines.append(line)
        if self.rec_file is not None:
            try:
                self.rec_file.write(line + "\n")
                self.rec_n += 1
            except (OSError, ValueError) as e:
                self._recording_failed(e)

    def _recording_failed(self, e: Exception) -> None:
        f, self.rec_file = self.rec_file, None
        try:
            f.close()
        except Exception:                             # already broken: the error below is the news
            pass
        self.log(f"RECORDING FAILED ({self.rec_dir}): {type(e).__name__}: {e}. Lines are still in "
                 "memory: fix the disk and press 'Save everything so far'", True)

    def flush(self) -> None:
        if self.rec_file is not None:
            try:
                self.rec_file.flush()                 # on disk within ~50 ms, even if the app dies
            except (OSError, ValueError) as e:
                self._recording_failed(e)
        if len(self.lines) > self.KEEP_MAX:
            del self.lines[:self.KEEP_TRIM]
            self.base += self.KEEP_TRIM

    def board_line(self, line: str) -> list:
        """A line from the board: kept, cut into runs, numbered. Returns the
        RunRecorder's (kind, run) events for the GUI."""
        i = self.base + len(self.lines)               # this line's absolute index
        self.keep(line)
        k = info_key(line)
        if k:
            self.info[k] = line
        elif line.startswith("# "):
            p = _pairs(line[2:])
            if "cuff_zero_abs_mmhg" in p:
                self.zero_abs = p["cuff_zero_abs_mmhg"]
            if "band" in p and "dark_ir" in p:
                self.dark[str(p["band"])] = (p["dark_ir"], p.get("dark_red"))
        before = self.rec.run
        events = self.rec.line(line)
        for kind, run in events:
            if kind == "deflate":                     # a run gets its number here, as in expo_results
                self.last_run = run.number = self.next_number()
                if self.rec_file is not None:
                    self.rec_runs.append(run.number)
                    self.run_folders[run.number] = self.rec_dir
                    self._manifest(self.rec_dir, runs=[run.number])
            elif kind == "complete":
                self.last_finish = i + 1
                self._run_complete(run, i + 1)
        now = self.rec.run
        if now is not None and now is not before:     # INFLATE: where this run's pre-roll begins
            if any(k == "complete" for k, _ in events):
                now.bench_start = i                   # the recorder cleared its pre-roll on this line
            else:
                now.bench_start = pre_roll_start(self.lines, i - self.base, self.last_finish - self.base,
                                                 self.rec.fs) + self.base
            now.bench_wall = time.strftime("%Y-%m-%d %H:%M:%S")
        return events

    def board_info(self) -> dict:
        lines = list(self.info.values())
        if self.zero_abs is not None:
            lines.append(f"# cuff_zero_abs_mmhg={self.zero_abs}")
        lines += [f"# band={b} dark_ir={d[0]} dark_red={d[1]}" for b, d in self.dark.items()]
        return parse_board(lines)

    def _slice(self, start: int, end: int) -> list[str]:
        if start < self.base:
            self.log(f"pre-roll trimmed: {self.base - start} lines were no longer in memory", True)
        return self.lines[max(start, self.base) - self.base:end - self.base]

    def _manifest(self, folder: Path | None, **kw) -> bool:
        """update_manifest, with any failure shown in red and never raised."""
        if folder is None:
            return False
        try:
            update_manifest(folder, machine=self.machine, **kw)
            return True
        except Exception as e:
            self.log(f"couldn't write {folder.name}/run.json: {type(e).__name__}: {e}", True)
            return False

    def _thread(self, fn) -> None:
        t = threading.Thread(target=fn, daemon=True)
        self.workers = [w for w in self.workers if w.is_alive()] + [t]
        t.start()

    # -- recording ---------------------------------------------------------

    def start_recording(self, link: str) -> Path | None:
        """Open run_<next>/raw.txt and start it with the ~15 s of lines already
        in memory (or the whole run so far, when one is in progress)."""
        if self.rec_file is not None:
            return self.rec_dir
        cur = self.rec.run
        held = [cur.number] if cur is not None and cur.number is not None else []
        n = held[0] if held else self.next_number()
        folder = free_folder(self.root, f"run_{n:04d}")
        end = len(self.lines)
        if cur is not None:
            start = getattr(cur, "bench_start", self.base)
        else:
            start = pre_roll_start(self.lines, end, self.last_finish - self.base, self.rec.fs) + self.base
        pre = self._slice(start, end + self.base)
        started = time.strftime("%Y-%m-%d %H:%M:%S")
        # What the lines need to be read on their own: the cuff zero and the
        # darks known so far, the last INFO seen, then the pre-roll.
        head = [f"# recording started {started} link {link}"]
        if self.zero_abs is not None:
            head.append(f"# cuff_zero_abs_mmhg={self.zero_abs} (known at start)")
        head += [f"# band={b} dark_ir={d[0]} dark_red={d[1]} (known at start)" for b, d in self.dark.items()]
        head += list(self.info.values())
        head.append(f"# pre-roll: the {len(pre)} lines below were already in memory when recording started"
                    + (" (the run in progress, from its pre-roll)" if cur is not None else ""))
        out = head + pre + ["# pre-roll end: live lines from here"]
        try:
            folder.mkdir(parents=True, exist_ok=True)
            f = open(folder / "raw.txt", "w", encoding="utf-8", newline="\n")
            f.writelines(ln + "\n" for ln in out)
            f.flush()
        except OSError as e:
            self.log(f"COULDN'T START RECORDING in {folder}: {type(e).__name__}: {e}", True)
            return None
        self.rec_file, self.rec_dir, self.rec_t0 = f, folder, time.monotonic()
        self.rec_n, self.rec_runs, self.rec_pre = len(out), list(held), len(pre)
        for r in held:
            self.run_folders[r] = folder
        self._manifest(folder, runs=held, auto_saved=False, board=self.board_info(),
                       recording={"started": started, "link": link, "pre_roll_lines": len(pre),
                                  "stopped": None, "lines": None})
        return folder

    def stop_recording(self, why: str = "") -> tuple[Path, int, float] | None:
        """Close and rename the recording by its runs (run_0008, run_0008-0009,
        or no_run_<time>: a recording that held no run gives its number back).
        Call finish_recording(folder) afterwards (it may run on a thread)."""
        if self.rec_file is None:
            return None
        self.keep(f"# recording stopped {time.strftime('%Y-%m-%d %H:%M:%S')}{why}")
        f, self.rec_file = self.rec_file, None
        try:
            f.close()
        except OSError as e:
            self.log(f"closing {self.rec_dir.name}/raw.txt failed: {e}", True)
        name = run_folder_name(self.rec_runs[0] if self.rec_runs else 0, self.rec_runs)
        if name != self.rec_dir.name:
            target = free_folder(self.root, name)
            with LOCK:                                # no run.json write while it moves
                try:
                    self.rec_dir = self.rec_dir.rename(target)
                except OSError as e:
                    self.log(f"could not rename {self.rec_dir.name} to {target.name}: {e}", True)
        for r in self.rec_runs:
            self.run_folders[r] = self.rec_dir
        return self.rec_dir, self.rec_n, time.monotonic() - self.rec_t0

    def finish_recording(self, folder: Path) -> dict | None:
        """The CSVs and the final run.json for a stopped recording."""
        try:
            counts = export_csv(folder / "raw.txt")
        except Exception as e:
            self.log(f"{folder.name}: CSV export failed ({type(e).__name__}: {e}); raw.txt is complete, "
                     f"bench_gui.py --export redoes them", True)
            counts = None
        self._manifest(folder, rescan=True, recording={"stopped": time.strftime("%Y-%m-%d %H:%M:%S")})
        return counts

    # -- runs ----------------------------------------------------------------

    def save_unfinished(self) -> None:
        """At close: a run still in progress that no recording holds is saved
        as far as it got (it will never vent here, so never auto-saves)."""
        if self.rec.run is not None and self.rec_file is None:
            self._run_complete(self.rec.run, self.base + len(self.lines),
                               why="the window was closed before the run vented: not analysed")

    def _run_complete(self, run, end: int, why: str | None = None) -> None:
        """A run has vented. Inside the open recording: nothing to do. Otherwise
        its lines (pre-roll included) are saved now: as its own run_NNNN when no
        recording holds it, or as run_NNNN_full.txt beside a recording that
        stopped before the run finished."""
        n = run.number
        if self.rec_file is not None and n in self.rec_runs:
            return
        start = getattr(run, "bench_start", None)
        lines = self._slice(start if start is not None else max(self.base, end - 20000), end)
        old = self.run_folders.get(n) if n is not None else None
        if old is not None and old.exists():
            target, auto = old / f"run_{n:04d}_full.txt", False
        else:
            folder = free_folder(self.root, run_folder_name(0, [n] if n is not None else []))
            try:
                folder.mkdir(parents=True)
            except OSError as e:
                self.log(f"AUTO-SAVE OF RUN {n} FAILED: {e}. Lines are still in memory: "
                         "press 'Save everything so far'", True)
                return
            if n is not None:
                self.run_folders[n] = folder
            target, auto = folder / "raw.txt", True
        saved = time.strftime("%Y-%m-%d %H:%M:%S")
        began = getattr(run, "bench_wall", saved)
        head = [f"# recording started {began} link auto-saved",
                f"# auto-saved run {n} on {saved} by bench_gui: {why or 'it finished outside a recording'}. "
                "Below: the last INFO seen, the cuff zero and darks the run used, then its lines with their "
                "pre-roll"]
        head += list(self.info.values())
        if run.zero_abs is not None:
            head.append(f"# cuff_zero_abs_mmhg={run.zero_abs} (used by the run)")
        if run.dark:
            head.append(f"# band=D dark_ir={run.dark['ir']} dark_red={run.dark['red']} (used by the run)")
        if "P" in self.dark:
            head.append(f"# band=P dark_ir={self.dark['P'][0]} dark_red={self.dark['P'][1]}")
        head.append(f"# pre-roll: {len(lines)} lines from memory follow, the run's pre-roll first")
        tail = [f"# recording stopped {saved}"]
        board = self.board_info()

        def work():
            try:
                target.write_text("\n".join(head + lines + tail) + "\n", encoding="utf-8", newline="\n")
            except OSError as e:
                self.log(f"AUTO-SAVE OF RUN {n} FAILED writing {target}: {e}. Lines are still in memory: "
                         "press 'Save everything so far'", True)
                return
            if auto:
                try:
                    counts = export_csv(target)
                except Exception as e:
                    self.log(f"run {n}: CSV export failed ({e}); raw.txt is saved", True)
                    counts = None
                ok = self._manifest(target.parent, runs=[n] if n is not None else [], auto_saved=True,
                                    board=board, csv_rows=counts,
                                    recording={"started": began, "stopped": saved, "link": "auto-saved",
                                               "lines": len(head) + len(lines) + len(tail),
                                               "pre_roll_lines": None},
                                    note=f"auto-saved: {why or 'the run finished outside a recording'}")
                if ok:
                    self.log(f"auto-saved run {n} (not recorded) to {target.parent.name}")
            elif self._manifest(target.parent, run_extra=(n, {"full_run_file": target.name}),
                                note=f"the recording stopped before run {n} finished; the whole run is "
                                     f"in {target.name}"):
                self.log(f"run {n} finished after its recording stopped: whole run saved to "
                         f"{target.parent.name}/{target.name}")

        self._thread(work)

    def result(self, n: int, res) -> None:
        """A live result: one row in bench_results.csv, the whole result in the
        run's run.json. Safe from the analysis thread."""
        self.results[n] = res
        try:
            append_row(self.results_file, RESULT_FIELDS,
                       {"run": n, "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "mmhg": "" if res.mmhg is None else f"{res.mmhg:.1f}", "flag": res.flag,
                        "reason": res.reason})
        except OSError as e:
            self.log(f"COULDN'T WRITE {self.results_file.name} (run {n}): {e}", True)
        with LOCK:                                    # the folder can't move while we look it up
            folder = self.run_folders.get(n)
            if folder is not None:
                self._manifest(folder, result=(n, result_dict(res)))

    def reference(self, row: dict) -> Path | None:
        """A reference: into references.csv, then into its run's run.json if
        that folder exists (this session's, or an older one on disk).
        Raises OSError when references.csv can't be written."""
        append_row(self.ref_file, REF_FIELDS, row)
        n = int(row["run"])
        with LOCK:
            folder = self.run_folders.get(n) or find_run_folder(self.root, n)
            if folder is not None and folder.exists():
                self._manifest(folder, runs=[n])
                return folder
        return None

    def save_everything(self) -> Path:
        path = self.root / time.strftime("bench_%Y%m%d_%H%M%S.txt")
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8", newline="\n")
        return path

    def wait(self, timeout: float = 30.0) -> None:
        """Let pending saves finish (at close)."""
        end = time.monotonic() + timeout
        for t in list(self.workers):
            t.join(max(0.0, end - time.monotonic()))
