"""End-to-end tests: a simulated radio and simulated clients on pseudo-terminals.

POSIX only (they use os.openpty); the program itself also runs on Windows.
"""

import os
import select
import sys
import threading
import time
import tty
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pgmultiplex as pm  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs pseudo-terminals")


class Pty:
    """One end held by the test (master fd); the mux opens the slave path."""

    def __init__(self):
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.splitter = pm.FrameSplitter()
        self.pending: list[str] = []

    def send(self, text: str):
        os.write(self.master, text.encode())

    def recv(self, n=1, timeout=1.0) -> list[str]:
        deadline = time.monotonic() + timeout
        while len(self.pending) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            r, _, _ = select.select([self.master], [], [], left)
            if r:
                self.pending += self.splitter.feed(os.read(self.master, 1024))
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def quiet(self, timeout=0.3) -> bool:
        return self.recv(1, timeout) == []

    def close(self):
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


class FakeRadio(threading.Thread):
    """Answers a few FTDX101 reads, applies FA sets, answers '?;' otherwise."""

    def __init__(self, pty: Pty, delay=0.01):
        super().__init__(daemon=True)
        self.pty, self.delay = pty, delay
        self.freq = 14250000
        self.silent = False
        self.received: list[str] = []
        self.stop = threading.Event()

    def answer(self, cmd: str) -> str | None:
        if cmd == "FA":
            return f"FA{self.freq:09d}"
        if cmd.startswith("FA") and len(cmd) == 11:
            self.freq = int(cmd[2:])
            return None
        return {"MD0": "MD02", "TX": "TX0", "ID": "ID0682"}.get(cmd, "?")

    def run(self):
        sp = pm.FrameSplitter()
        while not self.stop.is_set():
            r, _, _ = select.select([self.pty.master], [], [], 0.05)
            if not r:
                continue
            try:
                data = os.read(self.pty.master, 1024)
            except OSError:
                return
            for cmd in sp.feed(data):
                self.received.append(cmd)
                if self.silent:
                    continue
                reply = self.answer(cmd)
                if reply:
                    time.sleep(self.delay)
                    self.pty.send(reply + ";")


@pytest.fixture
def rig():
    radio_pty, a, b = Pty(), Pty(), Pty()
    radio = FakeRadio(radio_pty)
    radio.start()
    mux = None

    def make(read_only_b=False, **settings):
        nonlocal mux
        s = pm.Settings(reply_timeout=0.2, set_timeout=0.03, min_gap=0, **settings)
        mux = pm.Mux(
            pm.PortConfig("radio", radio_pty.path),
            [pm.PortConfig("PGXL", a.path), pm.PortConfig("TGXL", b.path, read_only=read_only_b)],
            s,
        )
        mux.start(stats_every=0)
        deadline = time.monotonic() + 2
        while not all(p.is_open for p in [mux.radio, *mux.clients]):
            assert time.monotonic() < deadline, "ports did not open"
            time.sleep(0.01)
        return mux, radio, a, b

    yield make
    if mux:
        mux.close()
    radio.stop.set()
    radio.join(timeout=1)
    for p in (radio_pty, a, b):
        p.close()


def test_is_read():
    for body in ["FA", "IF", "TX", "MD0", "MD1", "ID", "EX010101", "AG0"]:
        assert pm.is_read(body), body
    for body in ["FA014250000", "MD03", "TX1", "AI1", "AG0100", "F", ""]:
        assert not pm.is_read(body), body


def test_splitter_drops_noise_and_joins_partials():
    sp = pm.FrameSplitter()
    assert sp.feed(b"\x00\xffF") == []
    assert sp.feed(b"A;\r\nMD0;;") == ["FA", "MD0"]
    assert sp.feed(b"X" * 200 + b"TX;MD0;") == ["MD0"]


def test_each_client_gets_its_own_reply(rig):
    mux, radio, a, b = rig()
    a.send("FA;")
    b.send("MD0;")
    assert a.recv() == ["FA014250000"]
    assert b.recv() == ["MD02"]
    assert a.quiet() and b.quiet()


def test_simultaneous_identical_reads_hit_the_radio_once(rig):
    mux, radio, a, b = rig(cache_max_age=0.5)
    a.send("FA;")
    b.send("FA;")
    assert a.recv() == ["FA014250000"]
    assert b.recv() == ["FA014250000"]
    a.send("FA;")  # within max age: from cache
    assert a.recv() == ["FA014250000"]
    assert radio.received.count("FA") == 1


def test_set_invalidates_cache(rig):
    mux, radio, a, b = rig(cache_max_age=5)
    a.send("FA;")
    assert a.recv() == ["FA014250000"]
    b.send("FA007074000;")
    assert b.quiet(0.1)
    a.send("FA;")
    assert a.recv() == ["FA007074000"]


def test_error_reply_goes_only_to_requester(rig):
    mux, radio, a, b = rig()
    b.send("ZZ;")
    assert b.recv() == ["?"]
    assert a.quiet()


def test_unsolicited_radio_data_goes_to_everyone(rig):
    mux, radio, a, b = rig()
    radio.pty.send("FA003573000;")
    assert a.recv() == ["FA003573000"]
    assert b.recv() == ["FA003573000"]


def test_radio_timeout_does_not_wedge_the_mux(rig):
    mux, radio, a, b = rig()
    radio.silent = True
    a.send("FA;")
    assert a.quiet(0.4)
    radio.silent = False
    a.send("FA;")
    assert a.recv() == ["FA014250000"]
    assert mux.stats["timeouts"] == 1


def test_read_only_client_cannot_set(rig):
    mux, radio, a, b = rig(read_only_b=True)
    b.send("FA007074000;")
    b.send("FA;")
    assert b.recv() == ["FA014250000"]
    assert "FA007074000" not in radio.received


def test_many_interleaved_requests_stay_matched(rig):
    mux, radio, a, b = rig(cache_max_age=0)
    for _ in range(20):
        a.send("FA;TX;")
        b.send("MD0;ID;")
    got_a = a.recv(40, timeout=5)
    got_b = b.recv(40, timeout=5)
    assert sorted(set(got_a)) == ["FA014250000", "TX0"] and len(got_a) == 40
    assert sorted(set(got_b)) == ["ID0682", "MD02"] and len(got_b) == 40


def test_same_client_asking_twice_gets_two_replies(rig):
    mux, radio, a, b = rig(cache_max_age=0)
    radio.delay = 0.05
    a.send("FA;FA;FA;")
    assert a.recv(3) == ["FA014250000"] * 3


def test_poller_broadcasts(rig):
    mux, radio, a, b = rig(poll_commands=["FA;"], poll_interval=0.05)
    assert a.recv() == ["FA014250000"]
    assert b.recv() == ["FA014250000"]


def test_example_config_loads():
    path = Path(__file__).resolve().parents[1] / "pgmultiplex.example.toml"
    radio, clients, s = pm.load_config(path)
    assert radio.baud == 9600 and [c.name for c in clients] == ["PGXL", "TGXL"]
    assert s.reply_timeout == pytest.approx(0.3)


def test_bad_config_is_rejected(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text('[radio]\nport = "COM3"\nbuad = 9600\n')
    with pytest.raises(ValueError, match="buad"):
        pm.load_config(p)
