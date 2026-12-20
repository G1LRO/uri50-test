"""Operator panel: Adafruit Mini PiTFT 1.3" (240x240, ST7789) and its two buttons.

Same hardware as the RLNZ2. Pins per Adafruit: SPI with CE0, DC on GPIO25,
backlight on GPIO22, buttons on GPIO23 (A) and GPIO24 (B), low when pressed.

The screen is redrawn only when its content changes, and buttons are handled
by gpiozero callbacks, so CPU stays low on a Pi Zero 2 W.
"""

import queue
import time

import board
import digitalio
from adafruit_rgb_display import st7789
from gpiozero import Button, DigitalOutputDevice
from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GREY = (150, 150, 150)
GREEN = (0, 170, 60)
RED = (200, 30, 30)
AMBER = (230, 160, 0)


class Panel:
    W = H = 240

    def __init__(self, rotation=180):
        self.disp = st7789.ST7789(
            board.SPI(),
            cs=None,  # CE0 is driven by the kernel SPI driver
            dc=digitalio.DigitalInOut(board.D25),
            rst=None,
            baudrate=64_000_000,
            width=240,
            height=240,
            x_offset=0,
            y_offset=80,
        )
        self.rotation = rotation
        self.backlight = DigitalOutputDevice(22, initial_value=True)
        self.small = ImageFont.truetype(FONT, 17)
        self.mid = ImageFont.truetype(FONT_BOLD, 22)
        self.big = ImageFont.truetype(FONT_BOLD, 56)

        self.events = queue.Queue()
        self.a = Button(23)
        self.b = Button(24, hold_time=3)
        self._b_held = False
        self.a.when_pressed = lambda: self.events.put("a")
        self.b.when_held = self._on_b_held
        self.b.when_released = self._on_b_released

    # ------------------------------------------------------------ buttons

    def _on_b_held(self):
        self._b_held = True
        self.events.put("hold_b")

    def _on_b_released(self):
        if not self._b_held:
            self.events.put("b")
        self._b_held = False

    def _clear_events(self):
        while not self.events.empty():
            self.events.get_nowait()

    def wait(self, allowed):
        self._clear_events()
        while True:
            e = self.events.get()
            if e in allowed:
                return e

    def b_pressed(self):
        """Non-blocking: True if B was pressed (used to abort a run)."""
        try:
            while True:
                if self.events.get_nowait() == "b":
                    return True
        except queue.Empty:
            return False

    # ------------------------------------------------------------ drawing

    def _draw(self, paint):
        img = Image.new("RGB", (self.W, self.H), BLACK)
        paint(ImageDraw.Draw(img))
        self.disp.image(img, rotation=self.rotation)

    def _footer(self, d, left, right):
        d.text((8, 212), left, font=self.small, fill=GREY)
        d.text((232, 212), right, font=self.small, fill=GREY, anchor="ra")

    def message(self, title, body=""):
        def paint(d):
            d.text((8, 10), title, font=self.mid, fill=WHITE)
            d.multiline_text((8, 50), body, font=self.small, fill=WHITE, spacing=6)
        self._draw(paint)

    def ready(self, passes, fails, no_reference):
        def paint(d):
            d.text((8, 10), "URI50 test", font=self.mid, fill=WHITE)
            d.multiline_text((8, 56), "Plug in a URI50\nand press A", font=self.small,
                             fill=WHITE, spacing=6)
            d.text((8, 130), f"Pass {passes}   Fail {fails}", font=self.small, fill=GREY)
            if no_reference:
                d.multiline_text((8, 158), "No reference level:\nrun --calibrate", font=self.small,
                                 fill=AMBER, spacing=4)
            self._footer(d, "A: test", "hold B: off")
        self._draw(paint)
        return "shutdown" if self.wait({"a", "hold_b"}) == "hold_b" else "test"

    def progress(self, names, done, current):
        results = dict(done)

        def paint(d):
            d.text((8, 6), "Testing", font=self.mid, fill=WHITE)
            for i, name in enumerate(names):
                y = 40 + i * 21
                if name in results:
                    mark, colour = ("\u2713", GREEN) if results[name] else ("\u2717", RED)
                elif name == current:
                    mark, colour = ("\u2026", AMBER)
                else:
                    mark, colour = (" ", GREY)
                d.text((8, y), mark, font=self.small, fill=colour)
                d.text((32, y), name, font=self.small, fill=WHITE if name == current else GREY)
            self._footer(d, "", "B: abort")
        self._draw(paint)

    def ask(self, question):
        def paint(d):
            d.text((8, 10), "Check LEDs", font=self.mid, fill=AMBER)
            d.multiline_text((8, 56), question, font=self.small, fill=WHITE, spacing=6)
            self._footer(d, "A: yes", "B: no")
        self._draw(paint)
        return self.wait({"a", "b"}) == "a"

    def result(self, seq, passed, failed, rec):
        def paint(d):
            colour = GREEN if passed else RED
            d.rectangle((0, 0, self.W, 92), fill=colour)
            d.text((120, 46), "PASS" if passed else "FAIL", font=self.big, fill=WHITE,
                   anchor="mm")
            d.text((8, 94), f"Unit #{seq}", font=self.mid, fill=WHITE)
            lines = []
            if not passed:
                lines.append(f"Failed: {failed}")
            if "thdn_db" in rec:
                lines.append(f"THD+N {rec['thdn_db']} dB")
                lines.append(f"Level {rec['level_db']} dBFS")
            if "ptt_type" in rec and "error" not in rec:    # only five lines fit
                lines.append(f"Serial PTT: {rec['ptt_type']}")
            if "stream_bad_pct" in rec:
                lines.append(f"USB breaks {rec['stream_bad_pct']} %")
            if "error" in rec:
                lines.append(rec["error"][:24])
            d.multiline_text((8, 120), "\n".join(lines), font=self.small, fill=WHITE, spacing=0)
            self._footer(d, "A: next", "B: repeat")
        self._draw(paint)
        return "repeat" if self.wait({"a", "b"}) == "b" else "next"
