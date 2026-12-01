"""The board's USB serial link, for the bench GUI (host/bench_gui.py).

``SerialLink`` reads the board's serial stream on a background thread, sends
command lines, and reopens the port if the board goes away. Opening the port
resets the XIAO, so it waits a moment and then sends ``STREAM 1``.

Which port: ``choose_port`` (no I/O, testable) over pyserial's
``list_ports.comports()``. An explicit port always wins; otherwise the board's
own USB IDs (Espressif 303A, Seeed 2886: the XIAO ESP32-S3 on native USB), then
the common USB-UART bridges (CP210x, CH340/CH9102, FTDI: an ESP32 dev board),
then any other USB serial device. Bluetooth and the Mac's debug-console style
pseudo-ports are ignored, and so are ports with no USB ID (a PC's built-in
COM1, a paired Bluetooth speaker on a Mac): they are never the board. A port is
taken only when it is alone in the best tier that has any; otherwise the
message lists every port seen and says how to choose.

expo 2026-11-23: this file used to also serve the phone page over USB
(BridgeServer, expotool/usbhub.py). The phone is retired: the iPad loads its
page from the board over Wi-Fi. The name stays because bench_gui.py imports
SerialLink from here.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field

BAUD = 921600
REOPEN_S = 1.0

# USB vendor IDs of the board itself (native USB on the ESP32-S3). No product
# ID is assumed: the XIAO shows 303A:1001 (USB-Serial-JTAG) or another PID
# depending on the core and USB mode, and Seeed's own VID on some builds.
BOARD_VIDS = {0x303A: "Espressif", 0x2886: "Seeed"}
# USB-UART bridges on ESP32 dev boards: (VID, PID or None for any PID).
BRIDGES = {(0x10C4, 0xEA60): "CP210x", (0x1A86, None): "WCH CH340/CH9102", (0x0403, None): "FTDI"}
TIER_NAMES = ("board (Espressif/Seeed USB)", "USB-UART bridge", "other USB serial")
# Never the board: Bluetooth serial links and macOS's built-in pseudo-ports.
IGNORE_WORDS = ("bluetooth", "debug-console", "wlan-debug", "bthenum")
IGNORE_MAC_NAMES = ("MALS", "SOC")          # /dev/cu.MALS, /dev/cu.SOC on Apple silicon


def _get(p, name, default=None):
    return getattr(p, name, default)


def port_label(p) -> str:
    """'COM5  USB Serial Device (COM5)  303A:1001', for messages and the chooser."""
    vid, pid = _get(p, "vid"), _get(p, "pid")
    ids = f"{vid:04X}:{pid:04X}" if vid is not None and pid is not None else "no USB ID"
    desc = _get(p, "description") or ""
    if not desc or desc == "n/a":
        desc = _get(p, "product") or _get(p, "manufacturer") or "no description"
    return f"{_get(p, 'device', '?')}  {desc}  {ids}"


def port_tier(p) -> int | None:
    """0 the board's USB IDs, 1 a known USB-UART bridge, 2 other USB serial,
    None: not a candidate (Bluetooth, a pseudo-port, or no USB ID)."""
    dev = str(_get(p, "device", "") or "")
    text = " ".join(str(_get(p, k, "") or "") for k in ("device", "description", "hwid", "name")).lower()
    if any(w in text for w in IGNORE_WORDS):
        return None
    base = dev.rsplit("/", 1)[-1]
    if base.startswith(("cu.", "tty.")) and base.split(".", 1)[1] in IGNORE_MAC_NAMES:
        return None
    vid, pid = _get(p, "vid"), _get(p, "pid")
    if vid is None:
        return None
    if vid in BOARD_VIDS:
        return 0
    if (vid, pid) in BRIDGES or (vid, None) in BRIDGES:
        return 1
    return 2


@dataclass
class PortChoice:
    """What choose_port decided. ``device`` is None when it could not;
    ``short`` fits the GUI's one-line link label, ``detail`` lists every port seen."""
    device: str | None
    candidates: list = field(default_factory=list)   # the ports worth offering, best tier first
    short: str = ""
    detail: str = ""

    @property
    def undecided(self) -> bool:
        return self.device is None and len(self.candidates) > 1


def describe_ports(ports) -> str:
    if not ports:
        return "serial ports seen: none"
    rows = []
    for p in ports:
        t = port_tier(p)
        rows.append(f"  {port_label(p)}  [{TIER_NAMES[t] if t is not None else 'ignored'}]")
    return "serial ports seen:\n" + "\n".join(rows)


def choose_port(ports, explicit: str | None = None, platform: str = sys.platform) -> PortChoice:
    """The port to open, from ``list_ports.comports()`` entries (anything with
    device / description / hwid / vid / pid). No I/O."""
    ports = list(ports)
    if explicit:
        return PortChoice(explicit, [], f"port {explicit}", "")
    if platform == "darwin":
        # pyserial reports the call-out devices (/dev/cu.*), which open without
        # waiting for carrier; drop a /dev/tty.* twin if one is ever listed.
        cu = {str(_get(p, "device", "")).replace("/dev/cu.", "/dev/tty.", 1) for p in ports
              if str(_get(p, "device", "")).startswith("/dev/cu.")}
        ports = [p for p in ports if not (str(_get(p, "device", "")).startswith("/dev/tty.")
                                           and str(_get(p, "device", "")) in cu)]
    tiers: dict[int, list] = {}
    for p in ports:
        t = port_tier(p)
        if t is not None:
            tiers.setdefault(t, []).append(p)
    candidates = [p for t in sorted(tiers) for p in tiers[t]]
    detail = describe_ports(ports)
    how = "choose with --port DEVICE (e.g. --port " + (
        "/dev/cu.usbmodem1101" if platform == "darwin" else "COM5") + ") or unplug the other boards"
    if not tiers:
        return PortChoice(None, [], "no board found (plug in the board's USB cable)",
                          f"no board found: no USB serial port that could be the board.\n{detail}")
    best = tiers[min(tiers)]
    if len(best) == 1:
        return PortChoice(best[0].device, candidates, f"port {best[0].device}", detail)
    names = ", ".join(str(p.device) for p in best)
    return PortChoice(None, candidates, f"{len(best)} possible boards ({names}): restart and pick one",
                      f"can't tell which port is the board: {len(best)} {TIER_NAMES[min(tiers)]} ports "
                      f"({names}); {how}.\n{detail}")


def list_serial_ports() -> list:
    from serial.tools import list_ports
    return list(list_ports.comports())


class SerialLink:
    """The serial port on a reader thread; reconnects if the board goes away."""

    def __init__(self, port: str | None, baud: int = BAUD, wifi_off: bool = False) -> None:
        self.port, self.baud, self.wifi_off = port, baud, wifi_off
        self.ser = None
        self.lines: list[str] = []
        self.events: list[str] = []        # "up <port>" / "down" / "fail <why>[\n<ports seen>]"
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self._last_fail = None             # a failure is reported once, not every retry
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def take(self) -> tuple[list[str], list[str]]:
        with self.lock:
            lines, events, self.lines, self.events = self.lines, self.events, [], []
        return lines, events

    def write(self, lines: list[str]) -> None:
        ser = self.ser
        if ser is None or not lines:
            return
        try:
            ser.write("".join(ln + "\n" for ln in lines).encode())
        except Exception:                   # the reader notices and reconnects
            pass

    def _pick(self) -> str:
        """The port to open, or OSError whose text is "<short>\\n<detail>"."""
        choice = choose_port([] if self.port else list_serial_ports(), self.port)
        if choice.device is None:
            raise OSError(choice.short + ("\n" + choice.detail if choice.detail else ""))
        return choice.device

    def _open(self, port: str):
        import serial
        kw = {} if sys.platform == "win32" else {"exclusive": True}   # Windows ports are exclusive anyway
        return serial.Serial(port, self.baud, timeout=0.05, **kw)

    def _fail(self, text: str) -> None:
        if text != self._last_fail:
            self._last_fail = text
            with self.lock:
                self.events.append(f"fail {text}")

    def _run(self) -> None:
        buf = b""
        while not self.stop.is_set():
            if self.ser is None:
                try:
                    port = self._pick()
                    try:
                        self.ser = self._open(port)
                    except Exception as e:
                        seen = ""
                        if self.port:                       # an explicit port: show what is there
                            try:
                                seen = "\n" + describe_ports(list_serial_ports())
                            except Exception:
                                pass
                        raise OSError(f"{e}{seen}") from e
                    time.sleep(2.5)                         # opening the port resets the XIAO
                    # (the boot lines are kept: they say why a sensor was missed)
                    self.write(["STREAM 1"] + (["RADIO 0"] if self.wifi_off else []))
                    self._last_fail = None
                    with self.lock:
                        self.events.append(f"up {port}")
                except Exception as e:
                    self.ser = None
                    self._fail(str(e))
                    self.stop.wait(REOPEN_S)
                    continue
            try:
                data = self.ser.read(65536)
            except Exception:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
                with self.lock:
                    self.events.append("down")
                continue
            if not data:
                continue
            buf += data
            *done, buf = buf.split(b"\n")
            if done:
                with self.lock:
                    self.lines.extend(d.decode("ascii", "replace") for d in done)

    def close(self) -> None:
        self.stop.set()
        self._thread.join(1)
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
