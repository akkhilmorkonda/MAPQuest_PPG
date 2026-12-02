"""The bench GUI's data side (benchdata.py), without Tk: where data goes, run
numbers, run.json, auto-saved runs, the recording's pre-roll, index and bundle.

A session is driven with the simulated board (expotool.hub) in simulated time,
through BenchData exactly as the GUI's poll() feeds it."""
import json
import zipfile

import pytest

import benchdata as bd
from expotool.hub import LinkSimHub
from expotool.results import PRE_ROLL_S, analyse


class Session:
    """The simulated board feeding a BenchData, as BenchApp.poll does; each run
    is analysed when it completes and its result handed to data.result."""

    def __init__(self, root, results_dir=None):
        self.errors, self.info = [], []
        self.data = bd.BenchData(root, results_dir,
                                 log=lambda text, err=False: (self.errors if err else self.info).append(text))
        self.hub = LinkSimHub()
        self.t = 0.0
        self.cid = self.hub.connect(0.0)
        self.hub.receive(self.cid, "CLAIM", 0.0)
        self.hub.receive(self.cid, "INFO", 0.0)
        self.state, self.live, self.p = "?", {}, 0.0

    def run(self, secs=None, until=None, limit=200.0):
        end = self.t + (secs if secs is not None else limit)
        while self.t < end:
            self.t += 0.05
            self.hub.receive(self.cid, "PING", self.t)
            lines, _ = self.hub.tick(self.t)
            for ln in lines:
                for kind, run in self.data.board_line(ln):
                    if kind == "complete":
                        res = analyse(run, run.number)
                        self.live[run.number] = res
                        self.data.result(run.number, res)
                f = ln.split(",")
                if f[0] == "EV" and len(f) >= 4 and f[2] == "state":
                    self.state = f[3]
                elif f[0] == "C" and len(f) >= 5:
                    self.p = float(f[4])
            self.data.flush()
            if until is not None and until():
                return True
        assert until is None, f"timed out in state {self.state}"
        return True

    def send(self, cmd):
        self.data.keep(f"# gui 00:00:00.000 board_t ? button {cmd}")
        self.hub.receive(self.cid, cmd, self.t)

    def cycle(self, record_before=False, record_mid=False, stop_mid=False, ref=None):
        """START -> RUN -> vented and analysed. Returns the run number."""
        if record_before:
            self.data.start_recording("sim")
            self.run(2.0)
        self.send("START")
        self.run(until=lambda: self.state == "INFLATE")
        self.run(1.0)
        if record_mid:                                 # joined a run in progress
            self.data.start_recording("sim")
        self.run(until=lambda: self.p > 155)           # RUN is refused below p_run_min
        self.send("RUN")
        self.run(until=lambda: self.state == "DEFLATE")
        n = self.data.last_run
        if stop_mid:
            self.stop()
        self.run(until=lambda: self.state == "IDLE" and n in self.live)
        if ref:
            self.ref(n, *ref)
        return n

    def ref(self, n, s, d, hr=""):
        self.data.reference({"run": n, "entered": "2026-11-29T10:00:00", "when": "after run",
                             "ref_sbp": s, "ref_dbp": d, "ref_hr": hr, "note": f"cuff {n}"})

    def stop(self):
        folder, _n, _secs = self.data.stop_recording()
        self.data.finish_recording(folder)
        return folder

    def finish(self):
        self.data.wait()
        assert not self.errors, self.errors


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    """One bench session: an empty recording, two recorded runs, a run with no
    recording, a recording joined mid-run, one stopped mid-run, a reference
    typed in a later session."""
    root = tmp_path_factory.mktemp("bench")
    s = Session(root)
    s.run(20.0)                                       # resting signal
    s.data.start_recording("sim")                     # a recording that holds no run
    s.run(3.0)
    s.empty = s.stop()
    s.run(5.0)
    s.ref(1, 120, 80)                                 # "before run": its folder doesn't exist yet
    s.n1 = s.cycle(record_before=True, ref=(118, 76, 64))
    s.stop()
    s.run(20.0)
    s.n2 = s.cycle(record_before=True)
    s.ref(s.n2, 116, 74)                              # entered while still recording
    s.stop()
    s.run(20.0)
    s.n3 = s.cycle()                                  # not recorded: auto-saved
    s.run(20.0)
    s.n4 = s.cycle(record_mid=True)                   # recording started after INFLATE
    s.stop()
    s.run(20.0)
    s.data.start_recording("sim")
    s.run(2.0)
    s.n5 = s.cycle(stop_mid=True)                     # recording stopped before the run vented
    s.run(5.0)
    s.finish()
    later = bd.BenchData(root, None, log=lambda text, err=False: s.errors.append(text) if err else None)
    later.reference({"run": s.n3, "entered": "2026-11-30T09:00:00", "when": "after run", "ref_sbp": 110,
                     "ref_dbp": 70})                  # a later session, after the folder was written
    s.later = later
    return s


def _folder(s, n):
    return s.data.run_folders[n]


# -- where the data goes ----------------------------------------------------------

def test_data_root_precedence(tmp_path):
    env = {bd.ENV_VAR: str(tmp_path / "env")}
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    assert bd.data_root(tmp_path / "cli", env, frozen=True, home=home) == (tmp_path / "cli").resolve()
    assert bd.data_root(None, env, frozen=True, home=home) == (tmp_path / "env").resolve()
    assert bd.data_root(None, {}, frozen=True, home=home) == home / "Documents" / "MAPQuest-bench"
    bare = tmp_path / "bare"
    bare.mkdir()
    assert bd.data_root(None, {}, frozen=True, home=bare) == bare / "MAPQuest-bench"   # no Documents
    assert bd.data_root(None, {}, frozen=False) == bd.SOURCE_ROOT                         # from source, as before
    assert bd.results_dir_for(bd.SOURCE_ROOT) == bd.RESULTS
    assert bd.results_dir_for(tmp_path) is None             # any other root counts only itself


def test_machine_id_is_kept_per_host(tmp_path, monkeypatch):
    a = bd.machine_id(tmp_path)
    assert a == bd.machine_id(tmp_path) and len(a.rsplit("-", 1)[1]) == 4
    monkeypatch.setattr(bd.socket, "gethostname", lambda: "Other Laptop")
    b = bd.machine_id(tmp_path)                       # the folder copied to another laptop
    assert b != a and b.startswith("other-laptop-")
    (tmp_path / "machine.json").write_text("{not json", encoding="utf-8")
    assert bd.machine_id(tmp_path).startswith("other-laptop-")      # a broken file is set aside, not fatal
    assert list(tmp_path.glob("machine.json.bad_*"))


# -- run numbers ----------------------------------------------------------------------

def test_the_open_recording_is_not_counted(tmp_path):
    (tmp_path / "run_0004").mkdir()
    (tmp_path / "run_0005").mkdir()                   # the open recording, waiting for run 5
    assert bd.highest_run(tmp_path, None) == 5        # what used to make run 6: the skip by two
    assert bd.highest_run(tmp_path, None, exclude=("run_0005",)) == 4
    assert bd.run_numbers("run_0008-0009") == [8, 9] and bd.run_numbers("run_0008_141500") == [8]
    assert bd.run_numbers("no_run_20261121_140000") == []


def test_archived_runs_keep_their_numbers_but_leave_the_dataset(tmp_path):
    pilot = tmp_path / bd.ARCHIVE / "pilot_2026-12-01"
    for name in ("run_0021", "run_0022-0023", "no_run_20261201_212647"):
        (pilot / name).mkdir(parents=True)
        (pilot / name / "raw.txt").write_text("x", encoding="utf-8")
    (pilot / "run_0021" / "run.json").write_text('{"runs": [{"run": 21}]}', encoding="utf-8")
    assert bd.highest_run(tmp_path, None) == 23                    # never reused
    (tmp_path / "run_0024").mkdir()
    (tmp_path / "run_0024" / "run.json").write_text('{"runs": [{"run": 24}]}', encoding="utf-8")
    assert bd.highest_run(tmp_path, None) == 24
    assert [r["run"] for r in bd.index_rows(tmp_path)] == [24]     # the pilot set stays out
    import zipfile
    out = bd.bundle(tmp_path, tmp_path.parent / "b.zip", machine="m")
    names = zipfile.ZipFile(out).namelist()
    assert "m/run_0024/run.json" in names and not any("/archive/" in n for n in names)


def test_runs_are_numbered_consecutively_with_or_without_recording(session):
    s = session
    assert [s.n1, s.n2, s.n3, s.n4, s.n5] == [1, 2, 3, 4, 5]
    names = sorted(p.name for p in s.data.root.iterdir() if p.is_dir())
    assert [n for n in names if n.startswith("run_")] == ["run_0001", "run_0002", "run_0003", "run_0004",
                                                          "run_0005"]
    assert [n for n in names if n.startswith("no_run_")] == [s.empty.name]   # gave its number back
    assert len(names) == 6
    assert bd.highest_run(s.data.root, None) == 5


# -- run.json ---------------------------------------------------------------------------

def test_run_json_carries_result_board_and_references(session):
    s = session
    m = bd.load_manifest(_folder(s, s.n1))
    assert m["schema_version"] == bd.SCHEMA and m["machine_id"] == s.data.machine and not m["auto_saved"]
    assert "idx / fs" in m["time_base"]
    assert m["recording"]["started"] and m["recording"]["stopped"] and m["recording"]["lines"] > 1000
    assert m["recording"]["link"] == "sim" and m["recording"]["pre_roll_lines"] > 0
    b = m["board"]
    assert b["firmware"] and b["set"]["p_stop"] == 40 and b["limits"]["p_max_hard"] == 280
    assert set(b["bands"]) == {"D", "P"} and b["ppg"]["fs"] == 100 and b["imu"]["imu_odr_hz"]
    assert b["pressure"]["pressure_integrity"] == "ok" and b["cuff_zero_abs_mmhg"] == 760
    assert set(m["csv_rows"]) == {k.removesuffix(".csv") for k in bd.CSV_STREAMS}
    assert m["csv_rows"]["ppg_distal"] > 1000
    (e,) = m["runs"]
    live = s.live[s.n1]
    assert e["run"] == 1 and e["result"]["mmhg"] == live.mmhg and e["result"]["flag"] == live.flag
    assert e["result"]["source"] == "live" and "traces" not in e["result"]["detail"]
    assert e["result"]["detail"]["windows"]["deflate"] > 0 and "heart_rate_bpm" in e["result"]["detail"]
    assert e["result"]["markers"]["refill onset (hinge)"][1] == pytest.approx(live.mmhg, abs=0.05)
    # entered before the run, and after it: both, with MAP
    assert [(r["sbp"], r["dbp"], r["hr"]) for r in e["references"]] == [(120, 80, None), (118, 76, 64)]
    assert e["references"][1]["map"] == pytest.approx(76 + 42 / 3, abs=0.01)
    assert e["run_id"].startswith(s.data.machine) and e["run_id"].endswith("run0001")


def test_run_json_follows_references_and_results_after_the_stop(session):
    s = session
    m2 = bd.load_manifest(_folder(s, s.n2))           # reference typed while recording
    assert [r["sbp"] for r in m2["runs"][0]["references"]] == [116]
    m3 = bd.load_manifest(_folder(s, s.n3))           # reference typed in a later session
    assert [r["sbp"] for r in m3["runs"][0]["references"]] == [110]
    m5 = bd.load_manifest(_folder(s, s.n5))           # vented after its recording stopped
    assert m5["runs"][0]["result"]["flag"] == s.live[s.n5].flag
    assert m5["runs"][0]["full_run_file"] == "run_0005_full.txt"
    ids = [bd.load_manifest(_folder(s, n))["runs"][0]["run_id"] for n in (1, 2, 3, 4, 5)]
    assert len(set(ids)) == 5
    rows = bd.read_rows(s.data.results_file)
    assert [int(r["run"]) for r in rows] == [1, 2, 3, 4, 5]
    assert not list(s.data.root.rglob("*.tmp"))       # every run.json write landed


# -- the saved lines give the live result again ---------------------------------------

@pytest.mark.parametrize("which,file", [("n1", "raw.txt"), ("n3", "raw.txt"), ("n4", "raw.txt"),
                                        ("n5", "run_0005_full.txt")])
def test_saved_lines_replay_to_the_live_result(session, which, file):
    """Recorded with pre-roll, auto-saved, joined mid-run, finished after the
    stop: replaying the file gives the live result exactly."""
    s = session
    n = getattr(s, which)
    (run,) = bd.replay_runs(_folder(s, n) / file)
    again, live = analyse(run, n), s.live[n]
    assert (again.mmhg, again.flag, again.reason) == (live.mmhg, live.flag, live.reason)
    assert again.detail["windows"] == live.detail["windows"]


def test_a_recording_starts_with_the_pre_roll(session):
    s = session
    lines = (_folder(s, s.n1) / "raw.txt").read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("# pre-roll:"))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("# pre-roll end"))
    infl = next(i for i, ln in enumerate(lines) if ",state,INFLATE" in ln)
    assert start < end < infl
    s_lines = sum(1 for ln in lines[:infl] if ln.startswith("S,"))
    assert s_lines >= PRE_ROLL_S * 100               # the analysis's 15 s, though START came 2 s in
    assert any(ln.startswith("# cuff_zero_abs_mmhg=") for ln in lines[:start])
    assert any(ln.startswith("# mode=") for ln in lines[:start])


def test_an_auto_saved_run_describes_itself(session):
    s = session
    folder = _folder(s, s.n3)
    m = bd.load_manifest(folder)
    assert m["auto_saved"] and folder.name == "run_0003"
    assert all(m["csv_rows"][k] is not None for k in m["csv_rows"]) and m["csv_rows"]["pressure"] > 100
    head = (folder / "raw.txt").read_text(encoding="utf-8").splitlines()[:40]
    assert any(ln.startswith("# auto-saved run 3") for ln in head)
    assert any(ln.startswith("# firmware=") for ln in head) and any("cuff_zero_abs_mmhg" in ln for ln in head)
    assert any(f"auto-saved run {s.n3}" in t for t in s.info)          # a log line, no dialog


def test_rebuilding_run_json_from_disk(session, tmp_path):
    import shutil
    s = session
    copy = tmp_path / "root"
    copy.mkdir()
    for n in (s.n1, s.n5):
        shutil.copytree(_folder(s, n), copy / _folder(s, n).name)
        (copy / _folder(s, n).name / "run.json").unlink()
    (copy / "run_0001" / "pressure.csv").unlink()     # redone when missing
    shutil.copy(s.data.ref_file, copy / "references.csv")
    m = bd.rebuild_manifest(copy / "run_0001", "bench-1234")
    (e,) = m["runs"]
    assert e["result"]["source"] == "replayed" and e["result"]["mmhg"] == s.live[s.n1].mmhg
    assert len(e["references"]) == 2 and m["board"]["firmware"] and m["csv_rows"]["pressure"] > 100
    assert m["recording"]["started"] and m["machine_id"] == "bench-1234"
    # a live result is kept, not replaced by a replay
    bd.update_manifest(copy / "run_0001", result=(1, dict(e["result"], source="live", mmhg=1.0)))
    assert bd.rebuild_manifest(copy / "run_0001")["runs"][0]["result"]["mmhg"] == 1.0
    m5 = bd.rebuild_manifest(copy / "run_0005", "bench-1234")   # no full_run_file known: raw.txt stops early
    assert m5["runs"][0]["result"] is None and m5["notes"]


def test_closing_mid_run_saves_the_lines_so_far(tmp_path):
    s = Session(tmp_path)
    s.run(20.0)
    s.send("START")
    s.run(until=lambda: s.p > 155)
    s.send("RUN")
    s.run(until=lambda: s.state == "DEFLATE")
    s.run(5.0)
    s.data.save_unfinished()                          # what BenchApp.on_close does without a recording
    s.finish()
    m = bd.load_manifest(tmp_path / "run_0001")
    assert m["auto_saved"] and m["runs"][0]["result"] is None and "window was closed" in m["notes"][0]
    raw = (tmp_path / "run_0001" / "raw.txt").read_text(encoding="utf-8")
    assert ",state,INFLATE" in raw and ",state,DEFLATE" in raw


# -- loud failures ------------------------------------------------------------------------

def test_a_failed_recording_write_is_loud_and_keeps_the_lines(tmp_path):
    errors = []
    data = bd.BenchData(tmp_path, None, log=lambda text, err=False: errors.append(text) if err else None)
    data.board_line("S,0,1000,1,1,0,9567549,64")
    data.start_recording("sim")

    class Broken:
        def write(self, _):
            raise OSError(28, "No space left on device")

        def close(self):
            pass
    data.rec_file.close()
    data.rec_file = Broken()
    data.board_line("S,1,2000,1,1,0,9567549,64")
    assert data.rec_file is None and errors and "RECORDING FAILED" in errors[0]
    assert data.lines[-1].startswith("S,1,")         # still in memory
    bad = tmp_path / "file"
    bad.write_text("x")
    errors.clear()
    data2 = bd.BenchData(tmp_path / "r2", None, log=lambda text, err=False: errors.append(text) if err else None)
    data2.root = bad                                  # the data folder became unwritable
    assert data2.start_recording("sim") is None and any("COULDN'T START RECORDING" in e for e in errors)


# -- index and bundle -----------------------------------------------------------------------

def test_index_has_a_row_per_run(session):
    s = session
    path = bd.write_index(s.data.root)
    rows = {r["run"]: r for r in bd.read_rows(path)}
    assert set(rows) >= {"1", "2", "3", "4", "5"}
    r1 = rows["1"]
    assert r1["machine"] == s.data.machine and r1["folder"] == "run_0001" and r1["n_refs"] == "2"
    assert float(r1["ref_sbp"]) == 119 and float(r1["mmhg"]) == s.live[1].mmhg and r1["auto_saved"] == "0"
    assert r1["firmware"] and r1["heart_rate_bpm"] and r1["onset_hinge_mmhg"]
    assert rows["3"]["auto_saved"] == "1" and r1["run_id"] != rows["2"]["run_id"]
    assert list(bd.INDEX_FIELDS) == list(bd.read_rows(path)[0].keys())


def test_bundle_is_rooted_at_the_machine_id(session, tmp_path, monkeypatch):
    s = session
    monkeypatch.chdir(tmp_path)
    out = bd.bundle(s.data.root, tmp_path / "b.zip")
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert names and all(n.startswith(f"{s.data.machine}/") for n in names)
        assert f"{s.data.machine}/run_0001/run.json" in names and f"{s.data.machine}/references.csv" in names
        json.loads(z.read(f"{s.data.machine}/run_0003/run.json"))
    default = bd.bundle(s.data.root, None)            # MAPQuest-bench_<machine>_<date>.zip here
    try:
        assert default.name.startswith(f"MAPQuest-bench_{s.data.machine}_")
    finally:
        default.unlink()
