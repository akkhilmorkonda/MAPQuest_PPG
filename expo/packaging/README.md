# Packaging the bench GUI

The bench GUI (`expo/host/bench_gui.py`) ships as a stand-alone app, so a
teammate can run it without installing Python:

| Download | For |
|---|---|
| `MAPQuest-bench-windows-x64.zip` | Windows 10/11, 64-bit (Intel/AMD) |
| `MAPQuest-bench-macos-arm64.zip` | Macs with Apple silicon (M1 and later) |
| `MAPQuest-bench-macos-x64.zip` | Intel Macs (also runs on Apple silicon under Rosetta 2, slower) |

To tell which Mac you have: Apple menu > About This Mac. "Chip: Apple M..." is
arm64; "Processor: ... Intel ..." is x64.

The apps are built with PyInstaller by `.github/workflows/bench-gui-build.yml`.
PyInstaller cannot cross-compile: the Windows app is built on Windows, and each
Mac app on a Mac of that architecture. They are **not code-signed** (Windows) and
**not notarized** (macOS; PyInstaller gives them only an ad-hoc signature), so
each OS warns the first time; see [First launch](#first-launch) below.

## Files here

| File | What |
|---|---|
| `bench_gui.spec` | The PyInstaller build: one folder, windowed; on macOS also `MAPQuest-bench.app` |
| `rthook_expotool.py` | Runtime hook: keeps `expotool`'s repo-path setup inside the app (see the file) |
| `requirements-bench.txt` | Every package for the build and the bench tests, pinned |
| `.gitignore` | Local build output (`build/`, `dist/`) |

## Build it yourself

Use Python 3.12, what CI uses. Any Python from 3.12 to 3.14 works with the same
pins (numpy 2.5 and scipy 1.18 need 3.12 or later). From the repo root:

**Windows** (PowerShell):

```powershell
py -3.12 -m venv .venv-bench
.venv-bench\Scripts\python -m pip install --only-binary=:all: -r expo/packaging/requirements-bench.txt
.venv-bench\Scripts\python -m pytest expo/tests/test_bench_gui.py expo/tests/test_bench_data.py -q
.venv-bench\Scripts\python -m PyInstaller --noconfirm --clean --distpath expo/packaging/dist --workpath expo/packaging/build expo/packaging/bench_gui.spec
```

The app is `expo/packaging/dist/MAPQuest-bench/MAPQuest-bench.exe`. The whole
`MAPQuest-bench` folder is the app (the exe needs `_internal/` beside it).

**macOS** (Terminal; Python 3.12 from python.org or Homebrew, with Tk):

```bash
python3.12 -m venv .venv-bench
.venv-bench/bin/python -m pip install --only-binary=:all: -r expo/packaging/requirements-bench.txt
.venv-bench/bin/python -m pytest expo/tests/test_bench_gui.py expo/tests/test_bench_data.py -q
.venv-bench/bin/python -m PyInstaller --noconfirm --clean --distpath expo/packaging/dist --workpath expo/packaging/build expo/packaging/bench_gui.spec
```

The app is `expo/packaging/dist/MAPQuest-bench.app`. It is built for the
architecture of the Python that ran PyInstaller (`python -c "import platform;
print(platform.machine())"`): an arm64 Python makes an arm64 app.

Pass `--distpath`/`--workpath` as above, or PyInstaller writes `build/` and
`dist/` into whatever folder you run it from.

### Checking a build

```text
MAPQuest-bench --mock                                   opens the window on the simulated board
MAPQuest-bench --selftest --data-dir <empty folder>     three simulated cycles, writes <folder>/selftest.log, exit code 0 = pass
MAPQuest-bench --export <copy of a raw.txt>             writes the CSVs next to it
```

On macOS run these as `MAPQuest-bench.app/Contents/MacOS/MAPQuest-bench ...`.
The app is windowed, so it prints nothing; read `selftest.log`, the CSVs, or the
window. If it will not start at all, build a console version to see the
traceback:

```bash
MAPQUEST_BENCH_CONSOLE=1 python -m PyInstaller ... expo/packaging/bench_gui.spec   # PowerShell: $env:MAPQUEST_BENCH_CONSOLE=1
```

### Where the app keeps its data

Not inside the app (that would break the Mac app's signature, and the app folder
may be read-only). By default it is `Documents/MAPQuest-bench` in your home
folder; `--data-dir <folder>` or the `MAPQUEST_BENCH_DIR` environment variable
overrides it (`expo/host/benchdata.py`, `data_root`). Run from source, it keeps
using `expo/results/bench`.

## CI and releases

The workflow runs only when asked, not on every push (macOS runner minutes cost
more on a private repo):

- **By hand:** GitHub > Actions > *Bench GUI build* > *Run workflow*, pick the
  branch. When it finishes, the three zips are under the run's *Artifacts*
  (kept 30 days), with `selftest-<target>` holding each smoke test's log.
- **A release:** tag the commit and push the tag:

  ```bash
  git tag -a bench-v1.2.0 -m "Bench GUI 1.2.0"
  git push origin bench-v1.2.0
  ```

  The same build runs, and if all three builds pass, a GitHub Release named
  after the tag is created with the three zips attached (re-running the
  workflow for the same tag replaces the zips). The number after `bench-v` goes
  into the Mac app's version (`CFBundleShortVersionString`), so use plain
  `X.Y.Z`.

Each build job: installs `requirements-bench.txt` on Python 3.12, runs the bench
tests, builds with the spec, runs `--selftest` on the built app (fails after
240 s; the app gives up on its own at 170 s), prints `selftest.log`, on macOS checks the app's signature is still
intact afterwards, zips it (`ditto -c -k --keepParent` on macOS, so the `.app`
survives), and uploads the zip.

Runners: `windows-2025`, `macos-15` (Apple silicon), `macos-15-intel`. GitHub
retires runner images; if a job stops starting, check the current labels in
GitHub's [runner reference](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).

To update a pin: change it in `requirements-bench.txt`, build and run the
checks above on at least one OS, then run the workflow by hand before tagging.

## First launch

### macOS

Download the zip for your Mac and double-click it in Finder; that gives
`MAPQuest-bench.app`. Drag it to Applications if you like. Then:

1. Double-click the app. macOS refuses: it says Apple could not verify the app
   is free of malware. Click **Done** (not *Move to Trash*).
2. Open **System Settings > Privacy & Security** and scroll down to
   **Security**. There is a line saying MAPQuest-bench was blocked, with an
   **Open Anyway** button. It appears only for about an hour after step 1; if it
   is gone, repeat step 1.
3. Click **Open Anyway**, enter your login password, then click **Open** in
   the dialog that follows.

From then on the app opens with a normal double-click. A new download (a new
version) needs this once more.

Since **macOS 15 Sequoia**, Control-click (right-click) > **Open** no longer
gets past this check; System Settings is the only way through the Finder
(Apple Developer news, "Updates to runtime protection in macOS Sequoia",
6 Aug 2024; Apple's Mac User Guide, "Open a Mac app from an unknown
developer"). On macOS 14 and earlier, Control-click > Open > Open also works.

If you are comfortable in Terminal and trust the download (it came from this
repo's Actions or Releases), removing the quarantine flag does the same:

```bash
xattr -dr com.apple.quarantine /Applications/MAPQuest-bench.app
```

If macOS instead says the app **"is damaged and can't be opened"**, the files
were changed after the build (for example unzipped with a tool that dropped
parts of the bundle). Download it again and unzip it by double-clicking in
Finder.

The first launch takes a little longer than later ones while macOS checks the
app.

### Windows

Unzip the whole folder (right-click > *Extract All*), then run
`MAPQuest-bench.exe` inside it. Do not run it from inside the zip. Windows
SmartScreen may say "Windows protected your PC": click **More info** >
**Run anyway**. Some antivirus tools are wary of unsigned PyInstaller apps; if
yours quarantines the exe, restore it or build it yourself as above.
