"""Bench GUI runtime: which serial port is the board, and that worker threads
never reach Tk. No serial port and no display needed."""

import queue
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import bench_gui as g
import usb_bridge as ub


def port(device, vid=None, pid=None, description="n/a", hwid="n/a"):
    """A list_ports.comports() entry, as pyserial reports it."""
    return SimpleNamespace(device=device, vid=vid, pid=pid, description=description, hwid=hwid,
                           name=device.rsplit("/", 1)[-1], product=None, manufacturer=None)


XIAO = port("COM5", 0x303A, 0x1001, "USB Serial Device (COM5)", "USB VID:PID=303A:1001 SER=F4:12")
XIAO2 = port("COM9", 0x303A, 0x1001, "USB Serial Device (COM9)", "USB VID:PID=303A:1001 SER=F4:99")
WROOM = port("COM7", 0x10C4, 0xEA60, "Silicon Labs CP210x USB to UART Bridge (COM7)",
             "USB VID:PID=10C4:EA60 SER=0001")
BT_WIN = port("COM3", None, None, "Standard Serial over Bluetooth link (COM3)",
              "BTHENUM\\{00001101-0000-1000-8000-00805F9B34FB}_LOCALMFG&0000\\7&1A2B")
COM1 = port("COM1", None, None, "Communications Port (COM1)", "ACPI\\PNP0501\\0")
MAC_BT = port("/dev/cu.Bluetooth-Incoming-Port")
MAC_DEBUG = port("/dev/cu.debug-console")
MAC_WLAN = port("/dev/cu.wlan-debug")
MAC_XIAO = port("/dev/cu.usbmodem1101", 0x303A, 0x1001, "USB JTAG/serial debug unit",
                "USB VID:PID=303A:1001 SER=F4:12 LOCATION=1-1")


def test_a_single_xiao_is_chosen():
    c = ub.choose_port([XIAO], platform="win32")
    assert c.device == "COM5" and not c.undecided


def test_the_xiao_wins_over_a_bridge_board_and_bluetooth():
    c = ub.choose_port([COM1, BT_WIN, WROOM, XIAO], platform="win32")
    assert c.device == "COM5"
    assert [p.device for p in c.candidates] == ["COM5", "COM7"]      # best tier first, for the chooser


def test_seeed_vid_and_any_pid_count_as_the_board():
    seeed = port("COM11", 0x2886, 0x0056, "XIAO ESP32S3")
    assert ub.choose_port([WROOM, seeed], platform="win32").device == "COM11"
    other_pid = port("COM12", 0x303A, 0x81AB, "USB Serial Device")
    assert ub.choose_port([WROOM, other_pid], platform="win32").device == "COM12"


def test_a_bridge_board_alone_is_chosen():
    assert ub.choose_port([COM1, WROOM], platform="win32").device == "COM7"
    ch340 = port("COM4", 0x1A86, 0x55D4, "USB-SERIAL CH9102")
    assert ub.choose_port([ch340], platform="win32").device == "COM4"


def test_mac_list_with_bluetooth_and_debug_console():
    ports = [MAC_BT, MAC_DEBUG, MAC_WLAN, MAC_XIAO]
    c = ub.choose_port(ports, platform="darwin")
    assert c.device == "/dev/cu.usbmodem1101"
    for p in (MAC_BT, MAC_DEBUG, MAC_WLAN):
        assert ub.port_tier(p) is None


def test_mac_without_a_board_finds_none_and_says_so():
    c = ub.choose_port([MAC_BT, MAC_DEBUG], platform="darwin")
    assert c.device is None and not c.undecided and not c.candidates
    assert c.short.startswith("no board found")
    assert "/dev/cu.Bluetooth-Incoming-Port" in c.detail and "ignored" in c.detail


def test_mac_tty_twin_is_dropped():
    tty = port("/dev/tty.usbmodem1101", 0x303A, 0x1001, "USB JTAG/serial debug unit")
    c = ub.choose_port([MAC_XIAO, tty], platform="darwin")
    assert c.device == "/dev/cu.usbmodem1101"


def test_two_xiaos_are_undecided_with_a_useful_message():
    c = ub.choose_port([XIAO, XIAO2, WROOM, BT_WIN], platform="win32")
    assert c.device is None and c.undecided
    assert [p.device for p in c.candidates][:2] == ["COM5", "COM9"]
    assert "COM5" in c.short and "COM9" in c.short and "\n" not in c.short    # fits the link label
    for text in ("COM5", "COM9", "COM7", "COM3", "303A:1001", "10C4:EA60", "USB Serial Device",
                 "Bluetooth", "--port"):
        assert text in c.detail, text


def test_explicit_port_always_wins():
    assert ub.choose_port([XIAO, XIAO2], "COM9").device == "COM9"
    assert ub.choose_port([], "/dev/cu.usbmodem2201").device == "/dev/cu.usbmodem2201"


def test_no_ports():
    c = ub.choose_port([], platform="win32")
    assert c.device is None and not c.undecided
    assert c.short.startswith("no board found") and "none" in c.detail


def test_ports_without_usb_ids_are_never_picked():
    c = ub.choose_port([COM1], platform="win32")
    assert c.device is None and "COM1" in c.detail


def test_serial_link_reports_why_once_and_keeps_retrying(monkeypatch):
    monkeypatch.setattr(ub, "list_serial_ports", lambda: [XIAO, XIAO2])
    monkeypatch.setattr(ub, "REOPEN_S", 0.01)
    link = ub.SerialLink(None)
    link.start()
    try:
        deadline = threading.Event()
        deadline.wait(0.3)                              # several retries
    finally:
        link.close()
    _, events = link.take()
    assert len(events) == 1 and events[0].startswith("fail 2 possible boards")
    assert "COM5" in events[0] and "303A:1001" in events[0]


def test_startup_asks_only_when_several_ports_could_be_the_board():
    asked = []

    def ask(candidates):
        asked.append([p.device for p in candidates])
        return candidates[1].device

    assert g.serial_startup("COM8", ports=[XIAO, XIAO2], ask=ask)[0] == "COM8"
    assert g.serial_startup(None, ports=[XIAO, WROOM], ask=ask)[0] is None    # SerialLink picks it
    assert g.serial_startup(None, ports=[], ask=ask)[0] is None              # retried, "no board found"
    assert not asked
    assert g.serial_startup(None, ports=[XIAO, XIAO2], ask=ask)[0] == "COM9"
    assert asked == [["COM5", "COM9"]]


def test_windows_fonts_are_unchanged():
    f = g.ui_fonts(mac=False)
    assert f["state"] == ("Segoe UI", 18, "bold") and f["pressure"] == ("Segoe UI", 26, "bold")
    assert f["dump"] == ("Segoe UI", 13, "bold") and f["log"] == ("Consolas", 8)
    m = g.ui_fonts(mac=True)
    assert set(m) == set(f) and all(m[k][0] in ("Helvetica Neue", "Menlo") for k in m)


# ---------------------------------------------------------------------------
# Worker threads never reach Tk
# ---------------------------------------------------------------------------

class TkOnly:
    """A widget, StringVar or Tk root stand-in: every call is checked to be on
    the Tk (test main) thread."""

    def __init__(self, calls, name):
        self._calls, self._name = calls, name

    def __getattr__(self, attr):
        def call(*a, **k):
            self._calls.append((self._name, attr, threading.current_thread() is threading.main_thread()))
            if attr == "index":
                return "1.0"
            return None
        return call


class FakeData:
    def __init__(self):
        self.workers, self.results, self.rec_file = [], {}, object()
        self.written = []
        self.lines = []

    def _thread(self, fn):
        t = threading.Thread(target=fn, daemon=True)
        self.workers.append(t)
        t.start()

    def result(self, n, res):
        self.written.append(("result", n, threading.current_thread() is threading.main_thread()))
        self.results[n] = res

    def keep(self, line):
        self.lines.append(line)

    def stop_recording(self, why=""):
        self.rec_file = None
        return Path("run_0003"), 120, 15.0

    def finish_recording(self, folder):
        self.written.append(("csv", folder.name, threading.current_thread() is threading.main_thread()))
        return {"pressure": 10}


def bare_app(calls):
    app = g.BenchApp.__new__(g.BenchApp)
    app.tk_thread = threading.main_thread()
    app.ui_calls = queue.Queue()
    app.closing = app.destroyed = False
    app.data_errors = []
    app.sig = g.Signals()
    app.data = FakeData()
    app.root = TkOnly(calls, "root")
    app.log = TkOnly(calls, "log")
    for name in ("v_result", "v_rec", "b_rec_start", "b_rec_stop"):
        setattr(app, name, TkOnly(calls, name))
    app._show_result = lambda n, res: calls.append(("show_result", n, threading.current_thread()
                                                    is threading.main_thread()))
    return app


def join(app):
    for t in app.data.workers:
        t.join(5)
        assert not t.is_alive()


def test_worker_threads_only_queue_and_the_tk_thread_runs_it(monkeypatch):
    calls = []
    app = bare_app(calls)
    res = SimpleNamespace(mmhg=101.5, flag="ok", reason="", markers={}, detail={})
    monkeypatch.setattr(g, "analyse", lambda run, n: res)

    app._analyse(SimpleNamespace(number=4))            # the analysis worker
    app.stop_recording()                               # the CSV export worker
    app.data._thread(lambda: app.log_any("from the data side", False))   # BenchData's log callback
    app.data._thread(lambda: app.log_any("A SAVE FAILED", True))
    join(app)

    off_main = [c for c in calls if not c[2]]
    assert not off_main, off_main                      # nothing touched Tk from a worker
    # the files came first, on the worker
    assert ("result", 4, False) in app.data.written and ("csv", "run_0003", False) in app.data.written
    assert app.data_errors == ["A SAVE FAILED"]
    n_before = len(calls)
    app.run_ui_calls()                                 # what poll does every 50 ms
    after = calls[n_before:]
    assert after and all(c[2] for c in after)
    assert ("show_result", 4, True) in after
    assert any(c[:2] == ("v_rec", "set") for c in after)
    assert sum(1 for c in after if c[:2] == ("log", "insert")) >= 3
    assert app.ui_calls.empty()


def test_a_failed_analysis_reaches_the_label_through_the_queue(monkeypatch):
    calls = []
    app = bare_app(calls)

    def boom(run, n):
        raise ValueError("bad run")
    monkeypatch.setattr(g, "analyse", boom)
    app._analyse(SimpleNamespace(number=5))
    join(app)
    assert all(c[2] for c in calls)
    assert any("analysis failed" in e for e in app.data_errors)
    app.run_ui_calls()
    assert all(c[2] for c in calls)


def test_a_queued_call_that_raises_is_reported_and_the_rest_still_run():
    calls, reported, ran = [], [], []
    app = bare_app(calls)
    app.root = SimpleNamespace(report_callback_exception=lambda *a: reported.append(a[1]))
    app.gui(lambda: 1 / 0)
    app.gui(lambda: ran.append(True))
    app.run_ui_calls()
    assert len(reported) == 1 and isinstance(reported[0], ZeroDivisionError) and ran == [True]


def test_log_any_on_the_tk_thread_writes_directly():
    calls = []
    app = bare_app(calls)
    app.log_any("hello")
    assert ("log", "insert", True) in calls and app.ui_calls.empty()


def test_after_the_window_is_gone_queued_calls_are_dropped():
    calls = []
    app = bare_app(calls)
    app.gui(lambda: app.v_rec.set("x"))
    app.destroyed = True
    app.run_ui_calls()
    app.log_any("late")                                # main thread, window gone: stdout only
    assert not calls


@pytest.mark.parametrize("argv", [["-psn_0_12345", "--export"], ["--export"]])
def test_mac_finder_argument_is_ignored(monkeypatch, tmp_path, argv):
    raw = tmp_path / "raw.txt"
    raw.write_text("# nothing\n", encoding="utf-8")
    monkeypatch.setattr(g, "MAC", True)
    assert g.main(argv + [str(raw)]) == 0
