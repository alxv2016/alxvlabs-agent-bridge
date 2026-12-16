"""The bridge's side of the USB cable to the agent deck: records out, the deck's answers in (DESIGN.md §10.6).

    link = SerialLink(on_line, on_open)      # a thread keeps the port open while a deck is attached
    link.start()
    link.send({"type": "agent", ...})        # one record, framed
    link.release(60)                          # let go of the port for a tool that does not lock it

A flasher or a monitor that locks the port as it opens it — esptool and the ESP-IDF monitor do, through pyserial's
`exclusive=True` — has it to itself with no release: the link sees the lock before it reads again, steps aside with
the port still open and its lines untouched, and takes the port back once the lock has been free RESUME_S.

A line is `@deck <crc32 hex> <json>`, both ways (link.py). The board's console log shares the cable: a
line that is not a frame is the board's log, handed to `on_log`, and a frame may sit at the end of a log line a
write split, so the prefix is looked for anywhere in a line. A damaged frame of a Wi-Fi record goes to `on_log`
without its body: a scan names the neighbours' networks (DESIGN.md §9). Nothing sent is logged.

The port is the ESP32-S3's USB Serial/JTAG (`/dev/cu.usbmodem*` on macOS, `/dev/ttyACM*` on Linux), or a WCH CH340
USB-serial chip on the board (`/dev/cu.wchusbserial*` on macOS, with WCH's driver). DTR
and RTS can reset the chip on either, so the port is opened with both lines kept low (FIRMWARE_CONFIG §8). Standard
library only: termios and fcntl.
"""

from __future__ import annotations

import errno
import fcntl
import glob
import os
import queue
import select
import struct
import termios
import threading
import time

from link import PREFIX, USB, Link, decode, encode  # noqa: F401 — encode and decode are the link's, kept here too

WIFI_MARK = b'"wifi'  # Every Wi-Fi record's type starts so, wherever a torn frame's JSON keeps it
# macOS USB Serial/JTAG, macOS CH340 (WCH's driver), Linux USB Serial/JTAG. find() takes a port only when it is the one
# match, so a second USB serial device plugged in leaves the deck to --serial.
PORT_GLOBS = ("/dev/cu.usbmodem*", "/dev/cu.wchusbserial*", "/dev/ttyACM*")
REOPEN_S = 1.0
PROBE_S = 0.1  # how often the port's lock is looked at: the longest a read waits, and every turn while stepped aside
# The lock free this long before the link takes the port back: `idf.py flash monitor` closes esptool's port and opens
# the monitor's about a second apart, and the chip's boot log in between is the monitor's (DESIGN.md §10.6).
RESUME_S = 3.0
# send() only queues a line; the writer thread waits on the port. The bridge sends under its own lock, so a deck
# that stops reading — booting, hung, or a firmware that never reads the line — must not hold up Claude Code's
# hooks behind it: each waited WRITE_WAIT_S a line with the lock held, past hook.py's 2 s (DESIGN.md §2).
WRITE_WAIT_S = 1.0  # a line the deck does not take in this long is dropped, the port kept
OUT_LINES = 256  # lines waiting for the deck; past it a line is dropped, as one the deck does not read is


def log_text(line: bytes) -> str:
    """A line that is not a frame, as the board's log shows it: a damaged frame of a Wi-Fi record is cut at its
    prefix, as a scan names the neighbours' networks (DESIGN.md §9)."""
    at = line.find(PREFIX)
    if at >= 0 and WIFI_MARK in line[at:]:
        line = line[:at] + PREFIX + b"(a damaged Wi-Fi record, withheld)"
    return line.decode(errors="replace").rstrip("\r")


def open_raw(path: str) -> int:
    """The port opened and nothing else: no line, speed or mode touched, as another program may have it."""
    return os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)


def set_up(fd: int) -> None:
    """The port made raw 8N1, DTR and RTS low before anything else (FIRMWARE_CONFIG §8); an OSError if it is gone."""
    lines = struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS)

    def lower_lines():
        try:
            fcntl.ioctl(fd, termios.TIOCMBIC, lines)
        except OSError:
            pass  # No modem lines to lower: a pseudo-terminal, as the tests use

    lower_lines()
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0                                                  # iflag: no translation
    attrs[1] = 0                                                  # oflag: raw out
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL       # cflag: 8N1, no modem hang-up
    attrs[3] = 0                                                  # lflag: no echo, no canonical lines
    attrs[4] = attrs[5] = termios.B115200                         # speed: ignored on USB Serial/JTAG; a CH340 runs at it
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    lower_lines()


def open_without_reset(path: str) -> int:
    """The port opened raw, DTR and RTS low before anything else (FIRMWARE_CONFIG §8)."""
    fd = open_raw(path)
    try:
        set_up(fd)
    except OSError:
        os.close(fd)
        raise
    return fd


def locked_elsewhere(fd: int) -> bool:
    """Whether another program holds the port's lock — esptool and the ESP-IDF monitor take `flock` LOCK_EX as they
    open it (pyserial's `exclusive=True`). Looked at by taking a shared lock and letting it go at once: the link never
    holds one, so a flasher opening the port is refused only if it locks within those few microseconds. A port that
    takes no locks says no one has it."""
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as e:
        return e.errno in (errno.EWOULDBLOCK, errno.EAGAIN)
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


class SerialLink(Link):
    kind = USB
    grace_s = 0.0  # A pulled cable: the developer has gone to the terminal, so what is held goes back at once

    def __init__(self, on_record, on_open, on_log=None, on_lost=None, port: str | None = None, on_note=None):
        self.on_record, self.on_open, self.on_log, self.on_lost = on_record, on_open, on_log, on_lost
        self.on_note = on_note  # The link's own lines, not the board's
        self.port = port
        self.fd: int | None = None
        self.path: str | None = None  # the port open now
        self.lock = threading.Lock()          # the port's fd: opened, written and closed one at a time
        self.out: queue.Queue[bytes] = queue.Queue(OUT_LINES)
        self.released_until = 0.0
        self.yielded = False  # Another program has the port's lock: open here, but neither read nor written
        self.free_since: float | None = None  # Stepped aside: since when the lock has been free
        self.stopping = False

    # Port -------------------------------------------------------------------------------------------------------

    def find(self) -> str | None:
        if self.port:
            return self.port if os.path.exists(self.port) else None
        ports = sorted(p for pattern in PORT_GLOBS for p in glob.glob(pattern))
        return ports[0] if len(ports) == 1 else None

    def close(self) -> None:
        with self.lock:
            was_connected = self.fd is not None and not self.yielded  # Stepped aside, its loss was told already
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None
            self.yielded = False
        self.clear()
        if was_connected and self.on_lost:
            self.on_lost()

    def note(self, line: str) -> None:
        if self.on_note:
            self.on_note(line)

    def step_aside(self) -> None:
        """Another program has locked the port: the deck lost to the bridge, as a pulled cable is, the port kept open
        with its lines and mode as that program set them, and neither read nor written until the lock has been free
        RESUME_S (run())."""
        with self.lock:
            if self.fd is None or self.yielded:
                return
            self.yielded, self.free_since = True, None
        self.clear()
        self.note(f"{self.path} is in use by another program, a flasher or a monitor: the bridge lets it be until "
                  "the port is free again")
        if self.on_lost:
            self.on_lost()

    def waited_out(self) -> bool:
        """Stepped aside: whether the lock has now been free RESUME_S. The port gone meanwhile — the chip reset over
        its own USB — is closed, to be found again."""
        fd = self.fd
        if fd is None:
            return False  # Closed meanwhile: a release
        if self.path is None or not os.path.exists(self.path):
            self.close()
            return False
        if locked_elsewhere(fd):
            self.free_since = None
        else:
            now = time.monotonic()
            if self.free_since is None:
                self.free_since = now
            if now - self.free_since >= RESUME_S:
                return True
        time.sleep(PROBE_S)
        return False

    def take(self) -> bool:
        """The port set up for the deck and the deck told it is open; False, the port closed, if it is gone."""
        try:
            set_up(self.fd)
        except OSError:
            self.close()
            time.sleep(REOPEN_S)
            return False
        with self.lock:
            was_yielded, self.yielded = self.yielded, False
        self.clear()
        if was_yielded:
            self.note(f"{self.path} is free again: the bridge takes it back")
        self.on_open()
        return True

    def clear(self) -> None:
        """Drops the lines still waiting: they were for a deck that is gone, or for one that has just booted and will
        say hello for everything again."""
        try:
            while True:
                self.out.get_nowait()
        except queue.Empty:
            pass

    @property
    def connected(self) -> bool:
        return self.fd is not None and not self.yielded

    def release(self, seconds: float) -> None:
        """Lets go of the port for `seconds`, or until release(0)."""
        self.released_until = time.time() + max(0.0, seconds)
        self.close()

    # Lines ------------------------------------------------------------------------------------------------------

    def send(self, record: dict) -> bool:
        """Queues one record for the deck and returns at once: False with no deck attached, or OUT_LINES behind."""
        if not self.connected:
            return False
        try:
            self.out.put_nowait(encode(record))
        except queue.Full:
            return False  # The deck not reading: this line is dropped, as one it does not take is
        return True

    def write(self, data: bytes) -> None:
        """One line to the port, on the writer thread."""
        failed = taken = False
        with self.lock:
            if self.fd is None or self.yielded:
                return
            taken = locked_elsewhere(self.fd)  # Nothing of the bridge's goes to a chip a flasher talks to
            try:
                while data and not taken:
                    _, ready, _ = select.select([], [self.fd], [], WRITE_WAIT_S)
                    if not ready:
                        return  # The deck not reading yet — booting: this line is dropped, the port kept
                    data = data[os.write(self.fd, data):]
            except BlockingIOError:
                return
            except OSError:
                failed = True  # The port gone: unplugged or reset
        if taken:
            self.step_aside()
        elif failed:
            self.close()

    def writer(self) -> None:
        while not self.stopping:
            try:
                data = self.out.get(timeout=0.5)
            except queue.Empty:
                continue
            self.write(data)

    def run(self) -> None:
        buf = b""
        while not self.stopping:
            if self.fd is None:
                path = None if time.time() < self.released_until else self.find()
                if path is None:
                    time.sleep(REOPEN_S)
                    continue
                try:
                    fd = open_raw(path)
                except OSError:
                    time.sleep(REOPEN_S)
                    continue
                # A flasher or a monitor already on it — the port found again after the chip's reset: nothing touched,
                # not even DTR and RTS, until it lets go
                held = locked_elsewhere(fd)
                if not held:
                    try:
                        set_up(fd)
                    except OSError:
                        os.close(fd)
                        time.sleep(REOPEN_S)
                        continue
                with self.lock:
                    self.fd, self.path, self.yielded, self.free_since = fd, path, held, None
                buf = b""
                self.clear()
                if held:
                    self.note(f"{path} is in use by another program, a flasher or a monitor: the bridge lets it be "
                              "until the port is free again")
                    continue
                self.on_open()
            if self.yielded:
                if self.waited_out() and self.take():
                    buf = b""
                continue
            fd = self.fd
            try:
                ready, _, _ = select.select([fd], [], [], PROBE_S)
                if locked_elsewhere(fd):
                    self.step_aside()  # Looked at before reading: what the chip says to a flasher is never the bridge's
                    continue
                chunk = os.read(fd, 4096) if ready else b""
                if ready and not chunk:
                    raise OSError("the port closed")
            except (OSError, ValueError, TypeError):
                self.close()
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                record = decode(raw)
                if record is not None:
                    self.on_record(record)
                elif self.on_log and raw.strip():
                    self.on_log(log_text(raw))

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True).start()
        threading.Thread(target=self.writer, daemon=True).start()
