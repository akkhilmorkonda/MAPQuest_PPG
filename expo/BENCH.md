# Bench GUI data

`expo/host/bench_gui.py` collects cuff/PPG captures on the bench; `expo/host/benchdata.py`
is its data side (no Tk). Real captures can't be redone, so every run is saved, every
folder explains itself, and every failed write shows in red in the log box.

## Where the data goes

First match wins:

1. `--data-dir DIR`
2. the environment variable `MAPQUEST_BENCH_DIR`
3. a packaged (PyInstaller) build: `~/Documents/MAPQuest-bench` (`~/MAPQuest-bench` if there's no Documents)
4. from source: `expo/results/bench`, as before

The log box shows the full path at startup. Run numbers count on from the highest
`run_NNNN` folder in that folder; only from source with the default folder do they
also count `expo/results/expo_results.csv` and `expo/results/raw` (one numbering with the expo).

## Layout

```
<data folder>/
  machine.json         this laptop's machine id, per host name (e.g. xps15-095e)
  bench_results.csv    the GUI's reading per run: run, time, mmhg, flag, reason
  references.csv       reference cuff: run, entered, when, ref_sbp, ref_dbp, ref_hr, note
  index.csv            one row per run (--index)
  run_0008/            a recording holding run 8; run_0008-0009 holds two
  run_0010/            run 10, auto-saved: it ran without "Start recording"
  no_run_<time>/       a recording in which no run reached DEFLATE (its number is reused)
  bench_<time>.txt     "Save everything so far"
```

Each run folder has:

- `raw.txt`: every board line and button press. A recording starts with the ~15 s already
  in memory (`# pre-roll:` ... `# pre-roll end`), or the whole run so far if one was in
  progress, so a replay sees the pre-roll the live analysis had. An auto-saved run starts
  with the last INFO block, the cuff zero and darks the run used, then its lines.
  Replays with `expo_results.py --replay`.
- `run_NNNN_full.txt` (sometimes): the recording stopped before run NNNN vented; this is the whole run.
- eight CSVs: `pressure`, `ppg_distal`, `ppg_proximal`, `imu`, `valve_control`, `status`, `events`, `buttons`.
- `run.json`, written atomically and updated whenever a result arrives or a reference is
  saved for the run (also after the recording stopped, or in a later session):

```
schema_version  1
machine_id, folder, folder_id, auto_saved, written_by, updated, notes[]
time_base       marker and window times are t = idx / fs (idx: ppg_distal.csv's idx column)
recording       started, stopped, link, lines, pre_roll_lines
board           firmware, board, set{}, limits{}, bands{D,P}, ppg{fs,...}, imu{}, pressure{},
                cuff_zero_abs_mmhg, darks{}, columns{}
csv_rows        rows per CSV
runs[]          run, run_id (<machine>_<start>_runNNNN), full_run_file?,
                result{mmhg, flag, reason, flags, markers, detail (windows, p_deflate_start,
                       hinge_power, pressure_glitches, pressure_readings, rail_fraction,
                       imu_peak_dps, heart_rate_bpm, occluded_pulse_ratio),
                       analysis_seconds, source: live | replayed, analysed}
                references[]{entered, when, sbp, dbp, map, hr, note}
```

## Command line

```
python expo/host/bench_gui.py [--port COM8 | --mock [--speed 8]] [--data-dir DIR]
python expo/host/bench_gui.py --export run_0008/raw.txt        # redo the CSVs
python expo/host/bench_gui.py --manifest run_0008              # rebuild run.json (a data folder: every run folder)
python expo/host/bench_gui.py --index [--data-dir DIR]         # write index.csv
python expo/host/bench_gui.py --bundle [OUT.zip] [--data-dir DIR]
python expo/host/bench_gui.py --selftest [--data-dir EMPTY_DIR]
```

- `--manifest` replays `raw.txt` through RunRecorder + analyse for runs with no stored
  live result and marks them `"source": "replayed"`; a live result is never replaced.
- `--bundle` zips the data folder under `<machine id>/`, so bundles from two laptops unzip
  side by side. Default name `MAPQuest-bench_<machine>_<date>.zip` in the current folder.
- `--selftest` opens the real window on the simulated board (speed 8) and drives two recorded
  runs with a reference each and one unrecorded run, then checks the folders, CSVs, run.json,
  the shared CSVs, that each raw.txt replays to the live result, and that nothing raised.
  It refuses the real data folder or one that already holds runs; the default is a new temp
  folder. Writes `selftest.log` there, exits 0 on pass. About 50 s.
