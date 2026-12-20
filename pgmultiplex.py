#!/usr/bin/env python3
"""pgmultiplex: share one Yaesu CAT port among several serial devices.

The radio (for example an FTDX101MP on its rear RS-232C jack) is connected to one
serial port. Each client device (Power Genius XL, Tuner Genius XL, logging
software through a virtual COM pair, ...) is connected to another serial port.
To every client, pgmultiplex looks like the radio:

* Commands from clients are queued and sent to the radio one at a time.
* A reply goes back only to the client that asked.
* Identical read commands that arrive close together (both boxes polling
  "FA;") are merged into one radio query, and a reply is reused for
  cache.max_age_ms.
* Any set command clears the cache, so a read after it sees fresh data.
* Anything the radio sends unprompted (Auto Information mode) goes to every
  client.

Yaesu CAT frames are ASCII and end with ';'. A read is the two-letter command
alone ("FA;") or with a fixed-length selector ("MD0;"). Anything longer is a
set, which the radio does not answer unless it is invalid ("?;").

Usage:
    python pgmultiplex.py --list-ports
    python pgmultiplex.py -c pgmultiplex.toml [-v]
"""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import serial
import serial.tools.list_ports

log = logging.getLogger("pgmultiplex")

TERMINATOR = b";"
MAX_FRAME = 128  # bytes without a terminator before the buffer is treated as noise
REOPEN_SECONDS = 2.0

# Read commands that take a selector, mapped to the selector's length, from the
# FTDX101MP/D CAT reference ("Read" rows). Every other command is a read only
# when it has no parameters at all.
READ_SELECTOR_LEN = {
    "AG": 1, "AN": 1, "BC": 1, "BP": 2, "CN": 2, "CO": 2, "CT": 1, "DT": 1,
    "EM": 2, "EX": 6, "GT": 1, "IS": 1, "KM": 1, "LM": 1, "MA": 1, "MD": 1,
    "ML": 1, "MR": 3, "MT": 3, "NB": 1, "NL": 1, "NR": 1, "OS": 1, "PA": 1,
    "PB": 1, "PR": 1, "RA": 1, "RF": 1, "RG": 1, "RI": 1, "RL": 1, "RM": 1,
    "SF": 1, "SH": 1, "SM": 1, "SQ": 1, "VT": 1,
}


def is_read(body: str) -> bool:
    """True if body (a command without its ';') is a Yaesu read command."""
    if len(body) < 2:
        return False
    params = len(body) - 2
    return params == 0 or READ_SELECTOR_LEN.get(body[:2]) == params


class FrameSplitter:
    """Turn a byte stream into ';'-terminated ASCII frames (without the ';')."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.overflow = False  # discarding up to the next ';'

    def feed(self, data: bytes) -> list[str]:
        frames = []
        for b in data:
            if b == 0x3B:  # ';'
                text = self.buf.decode("ascii", "replace").strip()
                self.buf.clear()
                if text and not self.overflow:
                    frames.append(text)
                self.overflow = False
            elif 0x20 <= b < 0x7F and not self.overflow:  # drop control bytes
                self.buf.append(b)
                if len(self.buf) > MAX_FRAME:
                    log.debug("dropping %d bytes with no terminator", len(self.buf))
                    self.buf.clear()
                    self.overflow = True
        return frames


@dataclass
class PortConfig:
    name: str
    port: str
    baud: int = 9600
    bytesize: int = 8
    parity: str = "N"
    # 2 stop bits is the safe default: a receiver set to 1 stop bit accepts it,
    # and a receiver set to 2 accepts frames sent with 1 on common UARTs.
    stopbits: float = 2
    rts: bool | None = None  # None leaves the line at pyserial's default
    dtr: bool | None = None
    read_only: bool = False  # clients only: drop their set commands

    @classmethod
    def from_dict(cls, name: str, d: dict) -> "PortConfig":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d and k != "name"}
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"{name}: unknown settings {sorted(unknown)}")
        if "port" not in known:
            raise ValueError(f"{name}: 'port' is required")
        return cls(name=d.get("name", name), **known)


class Port:
    """A serial port that reopens itself after errors (USB unplug, power cycle)."""

    def __init__(self, cfg: PortConfig, stop: threading.Event) -> None:
        self.cfg = cfg
        self.name = cfg.name
        self.stop = stop
        self.ser: serial.Serial | None = None
        self.write_lock = threading.Lock()
        self.splitter = FrameSplitter()
        self._warned = False

    def _open(self) -> bool:
        c = self.cfg
        try:
            ser = serial.serial_for_url(c.port, do_not_open=True)
            ser.baudrate = c.baud
            ser.bytesize = c.bytesize
            ser.parity = c.parity
            ser.stopbits = c.stopbits
            ser.timeout = 0.05
            ser.write_timeout = 1.0
            ser.rtscts = ser.dsrdtr = ser.xonxoff = False
            if c.rts is not None:
                ser.rts = c.rts
            if c.dtr is not None:
                ser.dtr = c.dtr
            ser.open()
        except (serial.SerialException, OSError, ValueError) as e:
            if not self._warned:
                log.warning("%s: cannot open %s (%s); retrying every %.0fs",
                            self.name, c.port, e, REOPEN_SECONDS)
                self._warned = True
            return False
        self.ser = ser
        self.splitter = FrameSplitter()
        self._warned = False
        log.info("%s: opened %s at %d %d%s%g", self.name, c.port, c.baud,
                 c.bytesize, c.parity, c.stopbits)
        return True

    def _close(self, why: Exception | None = None) -> None:
        if why is not None:
            log.warning("%s: port error (%s); reopening", self.name, why)
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    @property
    def is_open(self) -> bool:
        return self.ser is not None

    def frames(self):
        """Yield frames forever (until stop), reopening the port as needed."""
        while not self.stop.is_set():
            if self.ser is None and not self._open():
                self.stop.wait(REOPEN_SECONDS)
                continue
            try:
                ser = self.ser
                data = ser.read(ser.in_waiting or 1) if ser else b""
            except (serial.SerialException, OSError, TypeError, AttributeError) as e:
                self._close(e)
                continue
            if data:
                yield from self.splitter.feed(data)
        self._close()

    def write_frame(self, body: str) -> bool:
        ser = self.ser
        if ser is None:
            return False
        try:
            with self.write_lock:
                ser.write(body.encode("ascii", "replace") + TERMINATOR)
            return True
        except (serial.SerialException, OSError) as e:
            self._close(e)
            return False


class _Broadcast:
    name = "*all*"


BROADCAST = _Broadcast()


@dataclass
class Request:
    body: str
    read: bool
    waiters: list = field(default_factory=list)


@dataclass
class Settings:
    reply_timeout: float = 0.30
    set_timeout: float = 0.05
    min_gap: float = 0.005
    cache_max_age: float = 0.15
    forward_unsolicited: bool = True
    poll_commands: list[str] = field(default_factory=list)
    poll_interval: float = 0.25


class Mux:
    def __init__(self, radio: PortConfig, clients: list[PortConfig], settings: Settings) -> None:
        if not clients:
            raise ValueError("at least one client port is required")
        names = [radio.name] + [c.name for c in clients]
        if len(set(names)) != len(names):
            raise ValueError(f"port names must be unique: {names}")
        self.stop = threading.Event()
        self.s = settings
        self.radio = Port(radio, self.stop)
        self.clients = [Port(c, self.stop) for c in clients]
        self.requests: queue.Queue[Request] = queue.Queue()
        self.radio_rx: queue.Queue[str] = queue.Queue()
        self.lock = threading.Lock()
        self.cache: dict[str, tuple[str, float]] = {}
        self.inflight: dict[str, Request] = {}
        self.threads: list[threading.Thread] = []
        self.stats = {"radio_queries": 0, "cache_hits": 0, "merged": 0,
                      "timeouts": 0, "unsolicited": 0, "dropped_sets": 0}

    # ---- client side -------------------------------------------------

    def submit(self, client, body: str) -> None:
        body = body.upper()
        read = is_read(body)
        if not read and getattr(getattr(client, "cfg", None), "read_only", False):
            self.stats["dropped_sets"] += 1
            log.info("%s: read-only, dropped %s;", client.name, body)
            return
        now = time.monotonic()
        hit = None
        with self.lock:
            if read:
                hit = self.cache.get(body)
                if hit and now - hit[1] > self.s.cache_max_age:
                    hit = None
            if hit:
                self.stats["cache_hits"] += 1
            elif read:
                pending = self.inflight.get(body)
                if pending is not None:
                    # One entry per request: a client that asks twice gets two replies.
                    pending.waiters.append(client)
                    self.stats["merged"] += 1
                    return
                req = Request(body, True, [client])
                self.inflight[body] = req
            else:
                # Reads queued before this set may still be answered with
                # pre-set data; later reads must not join them.
                self.inflight.clear()
                req = Request(body, False, [client])
        if hit:
            log.debug("%s > %s; (cache) < %s;", client.name, body, hit[0])
            self._deliver([client], hit[0])
            return
        self.requests.put(req)

    def _client_loop(self, port: Port) -> None:
        for body in port.frames():
            log.debug("%s > %s;", port.name, body)
            self.submit(port, body)

    def _deliver(self, waiters, body: str) -> None:
        targets = self.clients if any(w is BROADCAST for w in waiters) else waiters
        for p in targets:
            p.write_frame(body)

    # ---- radio side --------------------------------------------------

    def _radio_reader(self) -> None:
        for body in self.radio.frames():
            self.radio_rx.put(body)

    def _unsolicited(self, body: str) -> None:
        self.stats["unsolicited"] += 1
        log.debug("radio (unsolicited) < %s;", body)
        if self.s.forward_unsolicited:
            self._deliver([BROADCAST], body)

    def _drain_unsolicited(self) -> None:
        while True:
            try:
                self._unsolicited(self.radio_rx.get_nowait())
            except queue.Empty:
                return

    def _await_reply(self, req: Request) -> str | None:
        deadline = time.monotonic() + (self.s.reply_timeout if req.read else self.s.set_timeout)
        code = req.body[:2]
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                body = self.radio_rx.get(timeout=left)
            except queue.Empty:
                return None
            if body[:2] == code or body == "?":
                return body
            self._unsolicited(body)

    def _radio_worker(self) -> None:
        last = 0.0
        while not self.stop.is_set():
            try:
                req = self.requests.get(timeout=0.05)
            except queue.Empty:
                self._drain_unsolicited()
                continue
            self._drain_unsolicited()
            gap = self.s.min_gap - (time.monotonic() - last)
            if gap > 0:
                time.sleep(gap)
            if not self.radio.write_frame(req.body):
                log.warning("radio port down, dropped %s;", req.body)
                self._finish(req, None)
                continue
            self.stats["radio_queries"] += 1
            t0 = time.monotonic()
            reply = self._await_reply(req)
            last = time.monotonic()
            if reply is None and req.read:
                self.stats["timeouts"] += 1
                log.warning("radio did not answer %s; within %.0f ms",
                            req.body, self.s.reply_timeout * 1000)
            who = ",".join(w.name for w in req.waiters)
            log.debug("%s > radio %s; < %s (%.0f ms)", who, req.body,
                      f"{reply};" if reply else "-", (last - t0) * 1000)
            self._finish(req, reply)

    def _finish(self, req: Request, reply: str | None) -> None:
        with self.lock:
            if req.read:
                if self.inflight.get(req.body) is req:
                    del self.inflight[req.body]
                if reply and reply != "?":
                    self.cache[req.body] = (reply, time.monotonic())
            else:
                self.cache.clear()
            waiters = list(req.waiters)
        if reply:
            self._deliver(waiters, reply)

    # ---- optional polling -------------------------------------------

    def _poller(self) -> None:
        cmds = [c.strip().rstrip(";").upper() for c in self.s.poll_commands if c.strip()]
        while not self.stop.wait(self.s.poll_interval):
            for body in cmds:
                if not is_read(body):
                    continue
                with self.lock:
                    pending = self.inflight.get(body)
                    if pending is not None:
                        if BROADCAST not in pending.waiters:
                            pending.waiters.append(BROADCAST)
                        continue
                    req = Request(body, True, [BROADCAST])
                    self.inflight[body] = req
                self.requests.put(req)

    def _stats_loop(self, every: float) -> None:
        while not self.stop.wait(every):
            log.info("stats: %s", " ".join(f"{k}={v}" for k, v in self.stats.items()))

    # ---- lifecycle ---------------------------------------------------

    def start(self, stats_every: float = 300.0) -> None:
        def spawn(target, *args, name):
            t = threading.Thread(target=target, args=args, name=name, daemon=True)
            t.start()
            self.threads.append(t)

        spawn(self._radio_reader, name="radio-rx")
        spawn(self._radio_worker, name="radio-tx")
        for p in self.clients:
            spawn(self._client_loop, p, name=f"client-{p.name}")
        if self.s.poll_commands:
            spawn(self._poller, name="poller")
        if stats_every > 0:
            spawn(self._stats_loop, stats_every, name="stats")

    def close(self) -> None:
        self.stop.set()
        for t in self.threads:
            t.join(timeout=2)


def load_config(path: Path) -> tuple[PortConfig, list[PortConfig], Settings]:
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    if "radio" not in cfg:
        raise ValueError("config needs a [radio] section")
    radio_d = dict(cfg["radio"])
    s = Settings()
    for key, attr in (("reply_timeout_ms", "reply_timeout"), ("set_timeout_ms", "set_timeout"),
                      ("min_gap_ms", "min_gap")):
        if key in radio_d:
            setattr(s, attr, float(radio_d.pop(key)) / 1000)
    if "forward_unsolicited" in radio_d:
        s.forward_unsolicited = bool(radio_d.pop("forward_unsolicited"))
    radio = PortConfig.from_dict("radio", radio_d)
    if "max_age_ms" in cfg.get("cache", {}):
        s.cache_max_age = float(cfg["cache"]["max_age_ms"]) / 1000
    poll = cfg.get("poll", {})
    s.poll_commands = list(poll.get("commands", []))
    if "interval_ms" in poll:
        s.poll_interval = float(poll["interval_ms"]) / 1000
    clients = [PortConfig.from_dict(f"client{i + 1}", d) for i, d in enumerate(cfg.get("client", []))]
    return radio, clients, s


def list_ports() -> None:
    ports = sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
    if not ports:
        print("No serial ports found.")
    for p in ports:
        print(f"{p.device:10} {p.description}  [{p.hwid}]"
              + (f"  location={p.location}" if p.location else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-c", "--config", type=Path, default=Path("pgmultiplex.toml"))
    ap.add_argument("-v", "--verbose", action="store_true", help="log every command and reply")
    ap.add_argument("--log-file", type=Path, help="also write the log to this file")
    ap.add_argument("--stats-every", type=float, default=300, help="seconds between stats lines (0 = off)")
    ap.add_argument("--list-ports", action="store_true", help="list serial ports and exit")
    a = ap.parse_args(argv)

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if a.log_file:
        handlers.append(logging.FileHandler(a.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")

    if a.list_ports:
        list_ports()
        return 0
    try:
        radio, clients, settings = load_config(a.config)
        mux = Mux(radio, clients, settings)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        log.error("config %s: %s", a.config, e)
        return 2
    log.info("radio on %s; clients: %s", radio.port,
             ", ".join(f"{c.name}={c.port}" for c in clients))
    mux.start(a.stats_every)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        mux.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
