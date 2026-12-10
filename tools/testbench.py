#!/usr/bin/env python3
"""
Paintbrush test bench: a tiny "press a key, see what the keyboard sent" tool.

How it works
------------
The DEBUG firmware (paintbrush_left_DEBUG / paintbrush_right_DEBUG) prints a
very verbose log on a USB serial port. This script reads that log, throws away
the noise, and groups what is left into "bursts": everything that happened
between the moment you start pressing keys and the moment you stop for a
moment. For every burst it prints ONE short line:

    which physical keys went down, which HID keys the keyboard actually sent,
    which layer changes happened, and whether anything could not be sent.

That tells you (and Claude) what the KEYBOARD sent, independent of what the
host (PC, Draftling, phone) does with it.

Usage
-----
    pip install pyserial                 (one time, live mode only)
    python testbench.py                  live, auto-detects the keyboard port
    python testbench.py --port COM7      live, port chosen by hand
    python testbench.py --replay x.txt   no keyboard needed: replay a saved log

While it runs you can type a short note + Enter at any time (e.g. "A+E"),
it is written into the report so it is clear what a burst was meant to be.
Press Ctrl+C to stop. A report file is written to testbench_out/.

Needs only Python 3 (pyserial is imported lazily, replay works without it).
"""

import argparse
import datetime
import os
import pathlib
import queue
import re
import sys
import threading
import time

# ---------------------------------------------------------------------------
# Static knowledge about the Paintbrush
# ---------------------------------------------------------------------------

# Letters per matrix position (position 0..7), see the_paintbrush_*.keymap.
# Both halves wire the same pin to the same letter; only the numbering differs.
HALF_LETTERS = {"left": "STRAOIYE", "right": "ARTSEYIO"}

# Layer ids, see LAYER_ID_* in the keymaps.
LAYER_NAMES = {0: "Base", 1: "Number", 2: "Symbol", 3: "Paren",
               4: "Nav", 5: "BT", 6: "Mouse", 7: "Custom"}

# USB VID/PID that ZMK uses by default, used to find the serial port.
ZMK_VID, ZMK_PID = 0x1D50, 0x615E

# ---------------------------------------------------------------------------
# HID usage names (keyboard page 0x07 and consumer page 0x0C)
# ---------------------------------------------------------------------------

# On a Belgian AZERTY host, the key with US usage 'X' prints this character.
# (Only the letters that differ from QWERTY are listed, plus the odd ones.)
AZERTY_LETTER = {"A": "q", "Q": "a", "W": "z", "Z": "w", "M": ",", ";": "m"}

KEY_NAMES = {
    0x28: "Enter", 0x29: "Esc", 0x2A: "Backspace", 0x2B: "Tab", 0x2C: "Space",
    0x39: "CapsLock", 0x46: "PrintScr", 0x49: "Insert", 0x4A: "Home",
    0x4B: "PgUp", 0x4C: "Delete", 0x4D: "End", 0x4E: "PgDn",
    0x4F: "Right", 0x50: "Left", 0x51: "Down", 0x52: "Up",
    0x33: ";", 0x36: ",", 0x37: ".", 0x38: "/", 0x2D: "-", 0x2E: "=",
    0xE0: "LCtrl", 0xE1: "LShift", 0xE2: "LAlt", 0xE3: "LGui",
    0xE4: "RCtrl", 0xE5: "RShift", 0xE6: "RAlt", 0xE7: "RGui",
}

CONSUMER_NAMES = {0xE9: "VolUp", 0xEA: "VolDown", 0xE2: "Mute",
                  0xCD: "Play/Pause", 0xB5: "NextTrack", 0xB6: "PrevTrack"}

MOD_BITS = [(0x01, "Ctrl"), (0x02, "Shift"), (0x04, "Alt"), (0x08, "Gui"),
            (0x10, "RCtrl"), (0x20, "RShift"), (0x40, "RAlt"), (0x80, "RGui")]


def mods_text(mods):
    """Turn a modifier bitmask into text, e.g. 0x02 -> 'Shift'."""
    return "+".join(n for bit, n in MOD_BITS if mods & bit)


def hid_name(page, usage, mods):
    """Human-readable name for one HID key the keyboard sent.

    Example: page 7, usage 0x14, no mods -> "HID-Q (AZERTY: a)"
    """
    if page == 0x0C:                                   # consumer (volume...)
        return "Consumer " + CONSUMER_NAMES.get(usage, "0x%X" % usage)
    if page != 0x07:                                   # something unexpected
        return "page 0x%02X usage 0x%X" % (page, usage)
    if 0x04 <= usage <= 0x1D:                          # letters A..Z (US names)
        us = chr(ord("A") + usage - 0x04)
        text = "HID-%s" % us
        shifted = bool(mods & 0x22)
        char = AZERTY_LETTER.get(us, us.lower())
        text += " (AZERTY: %s)" % (char.upper() if shifted else char)
    elif 0x1E <= usage <= 0x27:                        # number row
        digit = "1234567890"[usage - 0x1E]
        text = "HID-%s" % digit
        if mods & 0x22:
            text += " (AZERTY: %s)" % digit            # shifted = real digit
    else:
        text = KEY_NAMES.get(usage, "usage 0x%02X" % usage)
    if mods:
        text += " [mods %s]" % mods_text(mods)
    return text


# ---------------------------------------------------------------------------
# Parsing one log line
# ---------------------------------------------------------------------------

# Example: [00:01:18.163,665] <dbg> zmk: hid_listener_keycode_pressed: usage_page ...
LINE_RE = re.compile(
    r"^\[(\d+):(\d+):(\d+)\.(\d+),\d+\]\s+<(\w+)>\s+(\S+?):\s+(.*)$")

POS_RE = re.compile(r"position: (\d+), pressed: (true|false)")
HID_RE = re.compile(
    r"hid_listener_keycode_(pressed|released): usage_page 0x([0-9a-fA-F]+) "
    r"keycode 0x([0-9a-fA-F]+) implicit_mods 0x([0-9a-fA-F]+) "
    r"explicit_mods 0x([0-9a-fA-F]+)")
LAYER_RE = re.compile(r"layer_changed: layer (\d+) state (\d)")
PROFILE_RE = re.compile(r"zmk_ble_prof_select: profile (\d+)")
ENDPOINT_RE = re.compile(r"Endpoint changed: (\w+)")


def clean(line):
    """Undo terminal wrapping from copy/paste: it inserts long runs of spaces
    in the middle of words. Real serial data never has them."""
    # Live serial data also carries ANSI colour codes (ESC[1;33m ...). A
    # terminal program like PuTTY hides them, so strip them here as well.
    line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)
    return re.sub(r" {10,}", "", line.rstrip("\r\n"))


def parse(line, last_time):
    """Turn a log line into (time_in_seconds, kind, data) or None if boring."""
    m = LINE_RE.match(line)
    if not m:
        return None
    h, mi, s, frac, level, module, text = m.groups()
    t = int(h) * 3600 + int(mi) * 60 + int(s) + int(frac) / 1000.0

    p = POS_RE.search(text)
    if p:
        return t, "pos", (int(p.group(1)), p.group(2) == "true")
    p = HID_RE.search(text)
    if p:
        pressed, page, code, imp, exp = p.groups()
        return t, "hid", (pressed == "pressed", int(page, 16), int(code, 16),
                          int(imp, 16) | int(exp, 16))
    p = LAYER_RE.search(text)
    if p:
        return t, "layer", (int(p.group(1)), p.group(2) == "1")
    p = PROFILE_RE.search(text)
    if p:
        return t, "profile", int(p.group(1))
    p = ENDPOINT_RE.search(text)
    if p:
        return t, "endpoint", p.group(1)
    if "Not sending, no active address" in text:
        return t, "notsent", None
    if "zmk_ble_clear_bonds" in text:
        return t, "bonds", None
    if "get_selected_transport" in text:                # e.g. "Only USB is ready."
        return t, "transport", text.split("get_selected_transport:")[-1].strip()
    if "combo_timeout_handler: CLEANUP" in text:
        return t, "combo_timeout", None
    if level in ("err", "wrn"):
        return t, "problem", "<%s> %s" % (level, text.strip())
    # Bluetooth link lines are useful when diagnosing a host: keep a few.
    if re.search(r"\b(hog|conn|connected|disconnected|pairing|bond|adv)\w*", text,
                 re.I) and level in ("inf", "dbg") and not any(
                     noise in text for noise in ("update_advertising", "handle_key_user")):
        return t, "ble", text.strip()
    return None


# ---------------------------------------------------------------------------
# Grouping events into bursts and printing them
# ---------------------------------------------------------------------------

class Burst:
    """Everything that happened between 'first key down' and 'quiet again'."""

    def __init__(self, start):
        self.start = start
        self.pos_events = []     # (position, down?)
        self.sent = []           # names of HID keys pressed, in order
        self.layers = []         # "Number on" ...
        self.notes = []          # misc lines (BLE, problems, endpoint)
        self.notsent = 0
        self.combo_timeouts = 0
        self.reports = 0

    def add(self, kind, data, letters):
        if kind == "pos":
            self.pos_events.append(data)
        elif kind == "hid":
            pressed, page, code, mods = data
            if pressed:
                self.sent.append(hid_name(page, code, mods))
                self.reports += 1
        elif kind == "layer":
            n, on = data
            self.layers.append("%s %s" % (LAYER_NAMES.get(n, "layer%d" % n),
                                          "on" if on else "off"))
        elif kind == "notsent":
            self.notsent += 1
        elif kind == "combo_timeout":
            self.combo_timeouts += 1
        elif kind == "endpoint":
            self.add_note("endpoint -> %s" % data)
        elif kind == "profile":
            self.add_note("BT profile %d selected" % data)
        elif kind == "bonds":
            self.add_note("BT bonds cleared")
        elif kind == "transport":
            self.add_note("transport: %s" % data)
        else:                                          # problem / ble
            self.add_note(str(data))

    def add_note(self, text):
        """Keep a note once per burst, at most 8 of them."""
        if text not in self.notes and len(self.notes) < 8:
            self.notes.append(text)

    def summary(self, number, letters):
        def letter(p):
            return letters[p] if 0 <= p < len(letters) else "?"
        downs = [letter(p) for p, down in self.pos_events if down]
        text = "#%-3d keys down: %-14s" % (number, "+".join(downs) or "-")
        text += " | sent: %s" % (", ".join(self.sent) or "NOTHING")
        if self.layers:
            text += " | layers: %s" % ", ".join(self.layers)
        flags = []
        if self.notsent:
            flags.append("NOT SENT x%d (no BLE device to send to)" % self.notsent)
        if self.combo_timeouts:
            flags.append("combo timed out x%d" % self.combo_timeouts)
        flags += self.notes
        if flags:
            text += " | " + "; ".join(flags)
        return text


class Bench:
    """Feeds parsed events to bursts, prints and records the report."""

    def __init__(self, half, idle, out_path):
        self.letters = HALF_LETTERS[half]
        self.idle = idle                 # seconds of silence that end a burst
        self.burst = None
        self.count = 0
        self.last_activity = 0.0
        self.path = out_path
        self.out = open(out_path, "w", encoding="utf-8")
        self.say("# Paintbrush test bench, half=%s, started %s" % (
            half, datetime.datetime.now().isoformat(timespec="seconds")))

    def say(self, text):
        print(text)
        self.out.write(text + "\n")
        self.out.flush()

    def event(self, t, kind, data):
        # A new key going down after silence starts a new burst.
        if self.burst is None:
            if kind == "pos" and data[1]:
                self.burst = Burst(t)
            elif kind in ("endpoint", "profile", "layer", "problem"):
                self.say("   (%s: %s)" % (kind, data))   # state change, no keys
                return
            else:
                return
        self.burst.add(kind, data, self.letters)
        self.last_activity = t

    def tick(self, now):
        """Call regularly; closes the burst once things have been quiet."""
        if self.burst and now - self.last_activity >= self.idle:
            self.flush()

    def flush(self):
        if self.burst:
            self.count += 1
            self.say(self.burst.summary(self.count, self.letters))
            self.burst = None

    def note(self, text):
        self.flush()
        self.say("NOTE: " + text)

    def close(self):
        self.flush()
        self.say("# done, %d bursts" % self.count)
        self.out.close()


# ---------------------------------------------------------------------------
# Input sources: a saved log (replay) or the live serial port
# ---------------------------------------------------------------------------

def run_replay(path, bench):
    """Replay a saved log. Time comes from the timestamps inside the log."""
    last_t = 0.0
    for raw in open(path, encoding="utf-8", errors="replace"):
        ev = parse(clean(raw), last_t)
        if ev:
            t, kind, data = ev
            bench.tick(t)                # close an old burst if time jumped
            bench.event(t, kind, data)
            last_t = t
    bench.tick(last_t + 999)             # flush whatever is left


def find_port():
    """Find the keyboard's serial port by USB id; ask if it is not clear."""
    from serial.tools import list_ports  # pip install pyserial
    ports = list(list_ports.comports())
    zmk = [p for p in ports if p.vid == ZMK_VID and p.pid == ZMK_PID]
    if len(zmk) == 1:
        return zmk[0].device
    print("Could not pick the port automatically. Ports found:")
    for p in ports:
        print("  %-8s %s" % (p.device, p.description))
    print("Run again with --port COMx")
    sys.exit(1)


def run_live(port, bench):
    """Read the keyboard's serial port until Ctrl+C.

    If the keyboard is unplugged, reset or reflashed, the port disappears. We
    say so and keep trying to reopen it, so you never have to restart the bench.
    """
    import serial                       # pip install pyserial
    notes = queue.Queue()

    def read_notes():                   # type a note + Enter at any time
        for line in sys.stdin:
            notes.put(line.strip())

    threading.Thread(target=read_notes, daemon=True).start()
    print("Using %s. Press keys. Type a note + Enter to label a step. "
          "Ctrl+C to stop." % port)

    ser = None
    buf = b""
    # Everything received, byte for byte, next to the report (for debugging).
    raw_dump = open(str(bench.path) + ".raw", "wb") if hasattr(bench, "path") else open(os.devnull, "wb")
    try:
        while True:
            # (Re)open the port if we do not have it.
            if ser is None:
                try:
                    ser = serial.Serial(port, 115200, timeout=0.2)
                    # The keyboard's USB log only talks while the host
                    # asserts DTR/RTS (like a terminal program does).
                    try:
                        ser.dtr = True
                        ser.rts = True
                    except (OSError, ValueError, serial.SerialException):
                        pass            # some ports cannot do this; harmless
                    bench.say("# connected to %s" % port)
                    buf = b""
                    t_open = time.monotonic()
                    got_data = False
                    warned = False
                except (serial.SerialException, OSError):
                    time.sleep(0.5)     # not there yet, try again
                    continue
            try:
                chunk = ser.read(4096)
            except (serial.SerialException, OSError):
                bench.flush()
                bench.say("# port lost (unplugged, reset or reflashed?), waiting...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
                continue
            now = time.monotonic()
            if chunk and not got_data:
                got_data = True
                bench.say("# log data is flowing (first bytes after %.1f s)"
                          % (now - t_open))
            elif not got_data and not warned and now - t_open > 4:
                warned = True
                bench.say("# WARNING: 4 s and no log text at all from %s. "
                          "Wrong port, or the log is not streaming." % port)
            if chunk:
                raw_dump.write(chunk)
                raw_dump.flush()
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                ev = parse(clean(line.decode("utf-8", "replace")), 0)
                if ev:
                    # Use our own clock so idle detection works while live.
                    bench.event(now, ev[1], ev[2])
            while not notes.empty():
                bench.note(notes.get())
            bench.tick(time.monotonic())
    except KeyboardInterrupt:
        pass
    finally:
        if ser is not None:
            ser.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", help="serial port, e.g. COM7 (default: auto)")
    ap.add_argument("--replay", help="replay a saved log file instead of live")
    ap.add_argument("--half", choices=HALF_LETTERS, default="left",
                    help="which half is plugged in (default: left)")
    ap.add_argument("--idle", type=float, default=1.2,
                    help="seconds of quiet that end a burst (default 1.2)")
    args = ap.parse_args()

    out_dir = pathlib.Path(__file__).with_name("testbench_out")
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bench = Bench(args.half, args.idle, out_dir / ("session-%s.txt" % stamp))
    try:
        if args.replay:
            run_replay(args.replay, bench)
        else:
            run_live(args.port or find_port(), bench)
    finally:
        bench.close()
        print("Report saved in %s" % out_dir)


if __name__ == "__main__":
    main()
