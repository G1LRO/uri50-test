#!/usr/bin/env python3
"""URI50 confidence test.

Basic go/no-go test for the AllScan URI50 USB radio interface, using a
Raspberry Pi, a passive loopback adapter on the K1 leads, and the RLNZ2's
Adafruit Mini PiTFT 1.3" with two buttons.

Usage:
    uri50_test.py              run with the panel (normal use, systemd)
    uri50_test.py --console    run from a terminal, no panel
    uri50_test.py --calibrate  measure a known-good unit and save the
                               reference loopback level

Run on hardware on a Raspberry Pi 3.
"""

import argparse
import csv
import glob
import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import hid
import numpy as np
import serial
import serial.tools.list_ports
import sounddevice as sd
from gpiozero import DigitalInputDevice, DigitalOutputDevice

# ---------------------------------------------------------------- settings

CM108_VID, CM108_PID = 0x0D8C, 0x0012     # CM108B sound card + HID
CH343_VID, CH343_PID = 0x1A86, 0x55D3     # CH343P USB serial

GPIO_COS_BIAS = 26     # pin 37, via R1 10k (R4 4.7k to ground): ~1.0 V on the 2.5 mm tip
GPIO_PTT_SENSE = 19    # pin 35, via R2 1k: low when the URI50 keys PTT
GPIO_PULLUP = 13       # pin 33, held high: 3.3 V supply for R3 4.7k pull-up

# Serial PTT by board version: keyed or not at each (DTR, RTS), as measured.
PTT_TYPES = {
    "RTS": {(1, 0): False, (1, 1): True, (0, 0): False, (0, 1): True},
    "DTR only": {(1, 0): True, (1, 1): False, (0, 0): False, (0, 1): False},
}

FS = 48000
TONE_HZ = 1000
THDN_LIMIT_DB = -30.0  # about 3 %: catches gross faults only
LEVEL_WINDOW_DB = 6.0  # loopback level must be within this of the reference
SETTLE_S = 0.2

# USB stream check: a long two-way run that catches dropped or repeated audio.
# Not 1 kHz: a lost 1 ms USB packet is a whole cycle of it, so leaves no trace.
STREAM_S = 5
STREAM_TONE_HZ = 1370
STREAM_BLOCK = FS // 20       # 50 ms
# A good board's clock adjustment reaches 1.04 % and 2 degrees; a lost packet is 133 degrees.
STREAM_RESID_LIMIT = 0.05     # a block is disturbed above 5 % residual...
STREAM_PHASE_LIMIT = 10.0     # ...or if the tone's phase jumps this many degrees
STREAM_MIN_TONE = 0.001       # ...or if the tone has all but gone (normally about 0.02)
STREAM_BAD_PCT = 1.5          # fail above this share: of 90 blocks, 1 is allowed, 2 fail

DATA_DIR = Path(os.environ.get("URI50_DATA", Path.home() / "uri50-test-data"))
RESULTS_CSV = DATA_DIR / "results.csv"
REF_FILE = DATA_DIR / "reference.json"
SEQ_FILE = DATA_DIR / "sequence.txt"

# ------------------------------------------------------------ device finding


def find_alsa_card(timeout=5.0):
    """ALSA card number of the CM108B, found by its USB ID."""
    want = f"{CM108_VID:04x}:{CM108_PID:04x}"
    end = time.time() + timeout
    while time.time() < end:
        for usbid in glob.glob("/proc/asound/card*/usbid"):
            if Path(usbid).read_text().strip() == want:
                return int(Path(usbid).parent.name.replace("card", ""))
        time.sleep(0.2)
    return None


def find_audio_device(card):
    # PortAudio lists devices only when it starts, so restart it to see a board
    # plugged in since then. No stream is open at this point.
    sd._terminate()
    sd._initialize()
    for i, d in enumerate(sd.query_devices()):
        if f"(hw:{card}," in d["name"]:
            return i
    return None


def find_hid_path():
    devs = hid.enumerate(CM108_VID, CM108_PID)
    return devs[0]["path"] if devs else None


def find_serial_port():
    for p in serial.tools.list_ports.comports():
        if p.vid == CH343_VID and p.pid == CH343_PID:
            return p.device
    return None


def set_mixer(card):
    """Fixed levels so results compare from unit to unit.

    Control names are the usual CM108 ones; check with `amixer -c N` on the
    first unit and adjust the levels to suit the reference unit.
    """
    for args in (
        ["Speaker", "80%", "unmute"],
        ["Mic", "50%", "cap"],
        ["Auto Gain Control", "off"],
    ):
        subprocess.run(["amixer", "-q", "-c", str(card), "sset", *args], check=False)


# ------------------------------------------------------------- measurements


def thdn_db(x):
    """Everything except the tone (harmonics + noise) relative to the total."""
    p = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    band = (f > 50) & (f < 20000)            # ignore DC and hum below 50 Hz
    k0 = int(np.argmax(p * band))            # the tone
    resid = band.copy()
    resid[max(k0 - 10, 0):k0 + 11] = False   # notch it out
    return float(10 * np.log10(p[resid].sum() / p[band].sum()))


def measure_loopback(dev):
    t = np.arange(FS) / FS
    tone = (0.5 * np.sin(2 * np.pi * TONE_HZ * t)).astype(np.float32)
    rec = sd.playrec(tone, FS, channels=1, device=dev)
    sd.wait()
    x = rec[FS // 4:, 0].astype(np.float64)  # skip the first 250 ms
    peak_hz = float(np.argmax(np.abs(np.fft.rfft(x))) * FS / len(x))
    level_db = float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-12))
    return {
        "peak_hz": round(peak_hz, 1),
        "level_db": round(level_db, 1),
        "thdn_db": round(thdn_db(x), 1),
        "clipped": bool(np.max(np.abs(x)) > 0.99),
    }


class Aborted(Exception):
    pass


def disturbed_blocks(x, hz):
    """Fit a steady tone to each 50 ms block. Returns (disturbed, total)."""
    n = STREAM_BLOCK
    total = len(x) // n
    y = x[:total * n].reshape(total, n)
    w = 2 * np.pi * hz * np.arange(n) / FS
    a = np.column_stack([np.sin(w), np.cos(w), np.ones(n)])
    k = y @ np.linalg.pinv(a).T
    resid = np.sqrt(np.mean((y - k @ a.T) ** 2, axis=1))
    tone = np.hypot(k[:, 0], k[:, 1]) / np.sqrt(2)
    # Phase of each block, less the advance a steady tone makes per block.
    phase = np.degrees(np.arctan2(k[:, 1], k[:, 0])) - np.arange(total) * 360 * hz * n / FS
    step = np.abs((np.diff(phase, prepend=phase[:1]) + 180) % 360 - 180)
    bad = ((tone < STREAM_MIN_TONE) | (resid > STREAM_RESID_LIMIT * tone)
           | (step > STREAM_PHASE_LIMIT))
    return int(bad.sum()), total


def low_voltage():
    """True while the Pi reports under-voltage (False if it has no sensor)."""
    for name in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            if Path(name).read_text().strip() == "rpi_volt":
                return (Path(name).parent / "in0_lcrit_alarm").read_text().strip() == "1"
        except OSError:
            pass
    return False


def measure_stream(dev, abort=lambda: False):
    """Play and record a steady tone for STREAM_S and look for breaks in it."""
    t = np.arange(FS * STREAM_S) / FS
    tone = (0.5 * np.sin(2 * np.pi * STREAM_TONE_HZ * t)).astype(np.float32)
    low = low_voltage()
    rec = sd.playrec(tone, FS, channels=1, device=dev, dtype="float32", latency="high")
    end = time.time() + STREAM_S + 10
    try:
        while sd.get_stream().active:
            if abort():
                raise Aborted
            if time.time() > end:
                raise RuntimeError("USB audio stalled")
            low = low_voltage() or low
            time.sleep(0.1)
        status = sd.get_status()
    finally:
        sd.stop()
    bad, total = disturbed_blocks(rec[FS // 2:, 0].astype(np.float64), STREAM_TONE_HZ)
    pct = 100 * bad / total
    if pct > STREAM_BAD_PCT and not low:
        # The kernel only checks the supply every 2 s, so a dip can show up late.
        late = time.time() + 2.5
        while time.time() < late and not low:
            low = low_voltage()
            time.sleep(0.1)
    return {
        "stream_bad_pct": round(pct, 2),
        "stream_xrun": bool(status),
        "low_voltage": low,
    }


# ------------------------------------------------------------- the DUT


class Dut:
    def __init__(self):
        self.card = find_alsa_card()
        if self.card is None:
            raise RuntimeError("CM108B not found")
        self.audio = find_audio_device(self.card)
        hid_path = find_hid_path()
        tty_path = find_serial_port()
        if self.audio is None or hid_path is None or tty_path is None:
            raise RuntimeError("audio, HID or serial port missing")
        set_mixer(self.card)
        self.h = hid.device()
        self.h.open_path(hid_path)
        self.h.set_nonblocking(True)
        # Open with DTR and RTS low so PTT never blips on open.
        self.tty = serial.Serial()
        self.tty.port, self.tty.baudrate, self.tty.timeout = tty_path, 9600, 1
        self.tty.dtr = self.tty.rts = False
        self.tty.open()

    def close(self):
        for f in (self.h.close, self.tty.close):
            try:
                f()
            except Exception:
                pass

    def gpio(self, n, on):
        """Set CM108 GPIO n (1-based): GPIO3 = PTT, GPIO1 = clip LED."""
        bit = 1 << (n - 1)
        self.h.write([0x00, 0x00, bit if on else 0x00, bit, 0x00])

    def cos_bits(self):
        """Latest CM108 HID input report, byte 0. Bit 0 VOLUP, bit 1 VOLDN."""
        last = None
        while True:
            data = self.h.read(4)
            if not data:
                return last
            last = data[0]

    def serial_echo(self, baud):
        self.tty.baudrate = baud
        self.tty.dtr = self.tty.rts = False      # PTT unkeyed
        time.sleep(0.05)
        self.tty.reset_input_buffer()
        msg = bytes(range(64))
        self.tty.write(msg)
        self.tty.flush()
        return self.tty.read(len(msg)) == msg


# ------------------------------------------------------------- the test


class Rig:
    def __init__(self, ui):
        self.ui = ui
        self.cos_bias = DigitalOutputDevice(GPIO_COS_BIAS, initial_value=False)
        self.pullup = DigitalOutputDevice(GPIO_PULLUP, initial_value=True)
        self.ptt = DigitalInputDevice(GPIO_PTT_SENSE, pull_up=True)  # active = keyed
        DATA_DIR.mkdir(parents=True, exist_ok=True)

    def reference_db(self):
        try:
            return json.loads(REF_FILE.read_text())["level_db"]
        except Exception:
            return None

    def next_seq(self):
        n = int(SEQ_FILE.read_text()) + 1 if SEQ_FILE.exists() else 1
        SEQ_FILE.write_text(str(n))
        return n

    def run(self, abort=lambda: False):
        """Run all steps. Returns (passed, failed_step, record)."""
        self.abort = abort
        ref = self.reference_db()
        rec = {}
        dut = None
        steps = [
            ("Enumerate", None),
            ("Audio loopback", self.step_audio),
            ("PTT via CM108", self.step_ptt_cm108),
            ("PTT via serial", self.step_ptt_serial),
            ("COS", self.step_cos),
            ("Serial echo", self.step_serial),
            ("USB stream", self.step_stream),
            ("LEDs", self.step_leds),    # last: the only step that needs the operator
        ]
        names = [s[0] for s in steps]
        done = []
        try:
            for name, fn in steps:
                if abort():
                    return False, "Aborted", rec
                self.ui.progress(names, done, name)
                if fn is None:
                    dut = Dut()
                    ok = True
                else:
                    ok = fn(dut, rec, ref)
                done.append((name, ok))
                rec[name] = ok
                if not ok:
                    self.ui.progress(names, done, None)
                    return False, name, rec
            self.ui.progress(names, done, None)
            return True, "", rec
        except Aborted:
            return False, "Aborted", rec
        except Exception as e:
            rec["error"] = str(e)
            name = names[len(done)] if len(done) < len(names) else "?"
            return False, name, rec
        finally:
            self.safe_state(dut)
            if dut:
                dut.close()

    def safe_state(self, dut):
        self.cos_bias.off()
        if dut:
            try:
                dut.gpio(3, False)
                dut.gpio(1, False)
                dut.tty.dtr = dut.tty.rts = False
            except Exception:
                pass

    # Each step returns True for a pass and adds its readings to rec.

    def step_audio(self, dut, rec, ref):
        m = measure_loopback(dut.audio)
        rec.update(m)
        level_ok = ref is None or abs(m["level_db"] - ref) < LEVEL_WINDOW_DB
        return (abs(m["peak_hz"] - TONE_HZ) < 20 and level_ok
                and m["thdn_db"] < THDN_LIMIT_DB and not m["clipped"])

    def step_ptt_cm108(self, dut, rec, ref):
        dut.gpio(3, True)
        time.sleep(SETTLE_S)
        keyed = self.ptt.is_active
        dut.gpio(3, False)
        time.sleep(SETTLE_S)
        return keyed and not self.ptt.is_active

    def step_ptt_serial(self, dut, rec, ref):
        # Older boards key whenever RTS is on. Newer ones (first seen: serial
        # 5D33062321) key only with DTR on and RTS off.
        results = {}
        for dtr, rts in ((1, 0), (1, 1), (0, 0), (0, 1)):
            dut.tty.dtr, dut.tty.rts = bool(dtr), bool(rts)
            time.sleep(SETTLE_S)
            results[(dtr, rts)] = self.ptt.is_active
        dut.tty.dtr = dut.tty.rts = False
        time.sleep(SETTLE_S)
        for name, expected in PTT_TYPES.items():
            if results == expected:
                rec["ptt_type"] = name
                return not self.ptt.is_active        # and released afterwards
        keyed = [f"{d}{r}" for (d, r), on in results.items() if on]
        rec["error"] = "Keyed DTR/RTS " + (",".join(keyed) or "never")
        return False

    def step_cos(self, dut, rec, ref):
        dut.cos_bits()                       # flush old reports
        self.cos_bias.on()
        time.sleep(SETTLE_S)
        on_bits, on_dcd = dut.cos_bits(), dut.tty.cd
        self.cos_bias.off()
        time.sleep(SETTLE_S)
        off_bits, off_dcd = dut.cos_bits(), dut.tty.cd
        rec["cos_on_bits"], rec["cos_off_bits"] = on_bits, off_bits
        # COS shows on VOLDN (bit 1) and DCD. VOLUP (bit 0) is ignored: it did
        # not respond to COS on the unit measured.
        return (on_bits is not None and bool(on_bits & 0x02) and on_dcd
                and (off_bits is None or not off_bits & 0x02) and not off_dcd)

    def step_serial(self, dut, rec, ref):
        return dut.serial_echo(9600) and dut.serial_echo(38400)

    def step_leds(self, dut, rec, ref):
        # Serial data can't pass while PTT is keyed (they share a contact), so
        # alternate the two until the operator answers, however long that takes.
        stop = threading.Event()
        errors = []

        def blink():
            try:
                while not stop.is_set():
                    dut.gpio(3, True)
                    stop.wait(1.0)
                    dut.gpio(3, False)
                    for _ in range(4):
                        if stop.is_set():
                            break
                        dut.serial_echo(9600)
            except Exception as e:      # e.g. the board was unplugged
                errors.append(e)

        self.cos_bias.on()
        dut.gpio(1, True)
        t = threading.Thread(target=blink, daemon=True)
        t.start()
        try:
            ok = self.ui.ask("Data LEDs and PTT\ntaking turns? Status,\nCOS and clip lit?")
        finally:
            stop.set()
            t.join()
            self.safe_state(dut)
        if errors:
            raise errors[0]
        return ok

    def step_stream(self, dut, rec, ref):
        m = measure_stream(dut.audio, self.abort)
        rec.update(m)
        if m["stream_bad_pct"] <= STREAM_BAD_PCT:
            return True
        if m["low_voltage"]:      # can't tell the board from the Pi's supply
            raise RuntimeError("Low Pi voltage: retest")
        return False

    def log(self, seq, passed, failed, rec):
        fields = ["seq", "time", "result", "failed_step", "peak_hz", "level_db",
                  "thdn_db", "clipped", "error", "stream_bad_pct", "stream_xrun",
                  "low_voltage", "ptt_type"]
        new = not RESULTS_CSV.exists()
        if not new:
            self.update_header(fields)
        with RESULTS_CSV.open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({"seq": seq, "time": datetime.now().isoformat(timespec="seconds"),
                        "result": "PASS" if passed else "FAIL",
                        "failed_step": failed, **rec})

    @staticmethod
    def update_header(fields):
        """Add any new columns to an older results file, keeping its rows."""
        with RESULTS_CSV.open(newline="") as f:
            r = csv.DictReader(f)
            if r.fieldnames == fields:
                return
            rows = list(r)
        tmp = RESULTS_CSV.with_suffix(".tmp")
        with tmp.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(rows)
        tmp.replace(RESULTS_CSV)

    def calibrate(self):
        dut = Dut()
        try:
            m = measure_loopback(dut.audio)
        finally:
            dut.close()
        REF_FILE.write_text(json.dumps(m, indent=2))
        return m


# ------------------------------------------------------------- user interfaces


class ConsoleUI:
    def progress(self, names, done, current):
        if current:
            print(f"  {current} ...", flush=True)
        elif done:
            name, ok = done[-1]
            print(f"  {name}: {'ok' if ok else 'FAIL'}")

    def ask(self, question):
        return input(question.replace("\n", " ") + " [y/n] ").strip().lower() == "y"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--console", action="store_true", help="run without the panel")
    ap.add_argument("--calibrate", action="store_true", help="save the reference level")
    args = ap.parse_args()

    if args.calibrate:
        rig = Rig(ConsoleUI())
        print("Reference saved:", rig.calibrate())
        return

    if args.console:
        rig = Rig(ConsoleUI())
        if rig.reference_db() is None:
            print("No reference yet: run --calibrate on a known-good unit.")
        while True:
            input("Plug in a URI50 and press Enter to test (Ctrl+C to quit) ")
            passed, failed, rec = rig.run()
            seq = rig.next_seq()
            rig.log(seq, passed, failed, rec)
            print(f"#{seq}: {'PASS' if passed else 'FAIL at ' + failed}  {rec}")

    from panel import Panel                      # needs the PiTFT libraries
    panel = Panel()
    rig = Rig(panel)
    passes = fails = 0
    while True:
        if panel.ready(passes, fails, rig.reference_db() is None) == "shutdown":
            panel.message("Shutting down", "Wait for the\ngreen LED to stop")
            subprocess.run(["sudo", "shutdown", "-h", "now"], check=False)
            return
        while True:
            passed, failed, rec = rig.run(abort=panel.b_pressed)
            seq = rig.next_seq()
            rig.log(seq, passed, failed, rec)
            passes, fails = passes + passed, fails + (not passed)
            if panel.result(seq, passed, failed, rec) != "repeat":
                break


if __name__ == "__main__":
    main()
