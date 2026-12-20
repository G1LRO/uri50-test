# URI50 confidence test

A go/no-go test of under a minute for the AllScan URI50 USB radio interface. It uses a Raspberry Pi, a passive loopback adapter on the URI50's own K1 leads, and the RLNZ2's 1.3-inch screen and two buttons, so no monitor or keyboard is needed. It catches gross faults. It doesn't measure audio quality or exact thresholds.

> Status: in use on a Raspberry Pi 3. Tested on both serial PTT types (see step 4).

## What it checks

| # | Step | Pass when |
| --- | --- | --- |
| 1 | Enumerate | CM108B (0d8c:0012) and CH343P (1a86:55d3) appear within 5 s |
| 2 | Audio loopback: play 1 kHz for 1 s while recording | Peak within 20 Hz of 1 kHz; level within 6 dB of a known-good unit; THD+N better than -30 dB (about 3%); no clipped samples |
| 3 | PTT via CM108: set GPIO3, then clear it | PTT sense reads low, then high |
| 4 | PTT via serial: all four DTR/RTS combinations | Either known pattern: older boards (about v1.01) key whenever RTS is on; newer ones (v1.03 with the new PTT logic) key only with DTR on and RTS off. The type found is recorded |
| 5 | COS: bias the 2.5 mm tip to about 1.0 V, then 0 V | VOLDN and DCD assert, then clear (VOLUP is ignored) |
| 6 | Serial echo: 64 bytes at 9600 and 38400 baud through the jacks | Every byte comes back intact |
| 7 | USB stream: play 1370 Hz for 5 s while recording | No more than one of the 90 50 ms blocks (1.5% limit) has a break or noise burst (over 5% residual) or a phase jump (over 10°) |
| 8 | LEDs: hold COS, set GPIO1 for the clip LED, and alternate PTT with serial data until answered | Operator confirms the data LEDs and PTT take turns, and status, COS and clip are lit |

The LED check comes last because it is the only step that needs the operator: start a test, walk away, and answer it when you come back. The result is saved only once it is answered.

Step 7 looks for USB audio that breaks up on this Pi. **A pass does not clear a board that distorts on a node:** board 5B7A098885 distorts on a Pi Zero 2 W node but passed this step with 0% disturbed, even when it ran for 30 s. It uses 1370 Hz because a lost 1 ms USB packet is exactly one cycle of 1 kHz, which would hide it. If it fails while the Pi reports under-voltage, the result says "Low Pi voltage: retest", because a weak supply can cause the same breaks. Fix the supply and test again before rejecting the board.

## Hardware

- Raspberry Pi with a 40-pin header. A Pi Zero 2 W with a micro-USB OTG adapter, as in the RLNZ2, is enough.
- Adafruit Mini PiTFT 1.3" (240x240, ST7789) with two buttons, the same as the RLNZ2.
- One 2.5 mm and one 3.5 mm TRS lead for the rig, plus spares, since they wear.
- 10 µF electrolytic capacitor; 10 kΩ, two 4.7 kΩ and 1 kΩ resistors.
- A scrap of stripboard and four jumper wires to the exposed end of the Pi header (pins 33, 35, 37 and 39).

The PiTFT covers header pins 1 to 24, so the adapter uses the free end of the header. Both 3.3 V pins are under the panel, so GPIO13 is held high to feed the R3 pull-up (about 0.7 mA).

### Loopback adapter

![Loopback adapter schematic](hardware/loopback-adapter.svg)

| URI50 contact | Connects to | Why |
| --- | --- | --- |
| 2.5 mm sleeve (ground) | Pi GND (pin 39) | The URI50's only ground contact |
| 3.5 mm ring (Tx audio) | C1 10 µF, + side to the 2.5 mm tip | Loops audio back and stops the COS bias draining into the 51 Ω Tx output resistor |
| 2.5 mm tip (Rx audio) | C1, R1 10 kΩ to GPIO26 (pin 37) and R4 4.7 kΩ to ground | Audio in, plus about 1.0 V DC bias for COS |
| 3.5 mm tip and sleeve (PTT / Tx data) | R2 1 kΩ to GPIO19 (pin 35), R3 4.7 kΩ to GPIO13 (pin 33, held high) | PTT sense (low when keyed); also carries serial Tx data |
| 2.5 mm ring (Rx data) | Wired straight to the 3.5 mm sleeve | Loops serial Tx data back into Rx data |

R1 and R4 divide 3.3 V to about 1.05 V from a 3.2 kΩ source, close to a radio's own COS bias. The URI50's COS transistor draws about 16 µA, so the tip sits at about 1.0 V, roughly 0.4 V above the estimated 0.6 V switch point. The loopback runs about 23 dB down (17.5 dB Tx attenuator, 6 dB Rx divider), which is enough with the CM108 mic boost on. Add an MCP6001 gain stage of about 10 only if the level proves marginal.

Contact names come from the URI50 v1.03 schematic's K1 notes.

## Install

```bash
sudo apt install -y python3-venv python3-dev libhidapi-hidraw0 libasound2-dev libportaudio2 fonts-dejavu-core alsa-utils
sudo raspi-config nonint do_spi 0
git clone https://github.com/G1LRO/uri50-test.git ~/uri50-test
cd ~/uri50-test
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

The `pi` user needs access to the CM108 hidraw device and the serial port: add it to the `dialout` group, and add a udev rule giving it read/write access to `hidraw` for 0d8c:0012.

## Use

1. Calibrate once with a known-good unit plugged in: `.venv/bin/python uri50_test.py --calibrate`. This saves the reference loopback level.
2. Install the service so the panel starts at boot:
   ```bash
   sudo cp systemd/uri50-test.service /etc/systemd/system/
   sudo systemctl enable --now uri50-test
   ```
3. Plug in a URI50 and its leads, then press A.

| Screen | Shows | Button A (GPIO23) | Button B (GPIO24) |
| --- | --- | --- | --- |
| Ready | "Plug in a URI50", passes and fails this session | Start test | Hold 3 s to shut down |
| Running | Each step with a tick or cross | | Abort |
| LED check | "Data LEDs and PTT taking turns? Status, COS and clip lit?" | Yes | No |
| Result | PASS or FAIL, unit number, failing step, THD+N, level, serial PTT type and USB breaks | Next unit | Repeat test |

For bench work over SSH, `uri50_test.py --console` runs the same test with terminal prompts.

Each run gets the next sequence number, shown on the result screen to write on the unit. Results go to `~/uri50-test-data/results.csv` with the time and measurements. The `ptt_type` column shows the serial PTT type: `RTS` (older boards, about v1.01) or `DTR only` (v1.03 with the new PTT logic).

## Open questions

- Confirm the CM108B and CH343P USB IDs, and the HID bit positions for VOLUP and VOLDN, on a production unit.
- Confirm the ALSA mixer control names (`amixer -c N`) and set levels that suit the reference unit.
- The URI50 blog post says COS on the 2.5 mm ring is supported, but on v1.03 that contact only reaches the CH343P RXD. Check with AllScan.
