# PIKA HAT hardware reference

Okika **OTC2310K04-PIKA** Raspberry Pi HAT: 4× Anadigm **AN231E04** dpASP,
daisy-chained, driven over SPI from the Pi's GPIO header.

```
Raspberry Pi
    | SPI (GPIO 10/11/8) @ 32 MHz
AN231E04 x4  (daisy-chained on the PIKA HAT)
    | analog I/O
sensors / outputs
```

- **20 CABs per chip** (configurable analog blocks) → 80 across the chain
- **4 I/O cells per chip** (16 total), each configurable as input or output
- **16 MHz** on-board analog clock (40 MHz alternative available)
- CAB resources: op-amps, capacitors, switches, comparators

## GPIO pin map

Direction is from the **host (Raspberry Pi)** perspective. This map is taken from
Okika's `spitest.py` reference, not inferred.

| Signal | GPIO | Dir | Purpose |
|--------|------|-----|---------|
| CE0 | 8 | OUT | SPI chip select — held **LOW for the whole session** (`no_cs=True`) |
| RESET_B | 26 | OUT | FPAA reset; drive LOW to reset, HIGH to release |
| ACTIVATE | 24 | IN | Open-drain; FPAA holds LOW until the last chip in the chain is primary-configured |
| CFGFLG_B | 23 | IN | Open-drain; configuration flag, active LOW |
| ERR_B | 25 | IN | Open-drain; FPAA drives LOW on a configuration error |
| LCL_ACLK_EN | 14 | OUT | Drive HIGH to enable the on-board 16 MHz oscillator |
| ACLK_SEL0 | 5 | OUT | Clock select bit 0 |
| ACLK_SEL1 | 6 | OUT | Clock select bit 1 |
| FPAA0_IO5P / IO5N | 16 / 17 | — | FPAA0 I/O cell 5 |
| FPAA1_IO5P / IO5N | 18 / 19 | — | FPAA1 I/O cell 5 |
| FPAA2_IO5P / IO5N | 20 / 21 | — | FPAA2 I/O cell 5 |
| FPAA3_IO5P / IO5N | 12 / 13 | — | FPAA3 I/O cell 5 |

### Clock select (ACLK_SEL[1:0])

| Value | Source |
|-------|--------|
| `00` | Local 16 MHz oscillator (default) |
| `01` | J11 reference from a stacked PIKA |
| `10` | External via TP1 |
| `11` | GPIO4 GPCLK0 |

## Configuration sequence

- Reset is a **RESET_B pulse** — 20 ms low, 100 ms high. (Not an ERR_B wiggle.)
- SPI: **32 MHz, mode 0, MSB-first**.
- The on-board 16 MHz oscillator is enabled at init (`LCL_ACLK_EN` high).
- CE0 is held low manually across the entire primary-configuration burst, per
  ANU002 timing. This is why the `spi0-0cs` overlay is mandatory (below).

## Raspberry Pi 5 requirements

`/boot/firmware/config.txt` must contain **both**:

```
dtparam=spi=on        # binds RP1 SPI0 to header GPIO 9/10/11 (MISO/MOSI/SCLK)
dtoverlay=spi0-0cs    # zero hardware chip-selects, freeing GPIO 8 (CE0) for the
                      # driver to hold low across the whole config burst
```

The Imager's "enable SPI" toggle adds neither. Without them GPIO 9/10/11 remain
floating inputs and SPI activity never reaches the chips.

**The failure mode is misleading.** `ERR_B` stuck low after configuration reads,
per the PIKA Quick Start, as *"ACLK not reaching the FPAAs"* — but ACLK is
typically fine. The missing signal is **SCLK**.

### Other Pi 5 notes

- **SPI writes are chunked to ≤64 bytes per `xfer2`** to work around an open Pi 5
  DMA timeout bug ([raspberrypi/linux#6020](https://github.com/raspberrypi/linux/issues/6020)).
- The driver uses **SPI bus 0 only** (`/dev/spidev0.0`). On a Pi 5 a second node,
  `/dev/spidev10.0`, may exist: that is the BCM2712 SoC's own SPI controller, wired to the
  **boot EEPROM** — not the header's SPI0 renumbered. The driver refuses it, and raises a
  clear error if `spidev0.0` is absent instead of trying another bus. (Raspberry Pi OS ships
  `dtoverlay=nospi10` under `[pi5]` in recent images for the same reason.)
- **`import RPi.GPIO` is served by `rpi-lgpio`**, a drop-in replacement that routes to
  lgpio and works on every Pi. Raspberry Pi OS ships it as `python3-rpi-lgpio`, and it
  reports `RPi.GPIO.VERSION == "0.7.2"`. That version string is a compatibility label:
  the original RPi.GPIO stops at 0.7.1 on PyPI and does not work on a Pi 5. (Before
  0.5.2 this project asked pip for `RPi.GPIO>=0.7.2`, which no index can satisfy.)

## Measurement notes

Settling time after reconfiguration is roughly **100 µs**.

For timing-sensitive capture use **`GpiodBackend`** (kernel edge timestamps).
`PollBackend` timestamps every pin from a single clock read per loop iteration,
placing all channels on a common grid — which fabricates cross-channel
correlation. Never use it to measure a relationship *between* channels.

Keep high-rate signals in their own `gpiod` request. A pin emitting ~240k edges/s
will flood the shared kernel event buffer and silently drop edges from the pins
you care about.

More limits, measured on the bench (one Pi 5; kernel 6.12 on 2026-07-21; for
the figures below kernel 6.18.50 with gpiod 2.2.0 on 2026-12-17/19, repeated
on kernel 6.18.65 on 2026-12-19):

- **Edge capture has a hard limit: the Pi 5 needs about 4 µs to service each
  edge event.** (The kernel also clamps each line request's edge-event buffer
  to ~1024 events, regardless of the `event_buffer_size` requested.) What that
  means in signal frequency depends on the edges recorded. Readings of sine
  oscillators stepped from 40 to 450 kHz (one per chip, 2 or 4 MHz clock), one
  pin per request, 0.4–0.5 s captures, the capturing process kept off CPU 0
  in all but the first pass:

  | Signal | Both edges (default) | Rising only (`edges="rising"`) |
  |---|---|---|
  | 40–85 kHz | right: within 0.2% of rising-only, contamination ≤ 0.4% (about 500 captures) | right, 0.0% |
  | 90–93 kHz | right to 1.7% high from run to run, 0.1–4%; one capture at 90 kHz read 6% high, 9.5% | right, 0.0% |
  | 94–96 kHz | **up to 9% high**, up to 16% | right, 0.0% |
  | 97.5–98.5 kHz | **104–199 kHz**, 20–50% | right, 0.0% |
  | 100 kHz | **198.6–200.7 kHz** in 135 of 144 captures, 0.1–30% (once 48%); 6 captures read right | 100.00 kHz, 0.0% |
  | 102.5–160 kHz | erratic: **62–210 kHz**, right only at 110, 125 and 160 kHz | right, ≤ 0.1% |
  | 170–245 kHz | erratic: right at 170–200 and 220 kHz, **108–123 or ~219 kHz** elsewhere | right, ≤ 0.25% |
  | 250 kHz | **213 kHz**, 32–33% | 247.0–250.0 kHz, 0.04–5.7% (marginal) |
  | 255–285 kHz | **81–218 kHz**, 25–50% | **236–265 kHz**, 2–50% |
  | 290–450 kHz | **75–229 kHz**, 6–50% | **171–222 kHz, ≤ 0.25%** |
  | 493 kHz (4osc) | **141–219 kHz**, 12–45% | **193–228 kHz, ≤ 0.1%** |

  Bold readings are wrong; percentages are `contamination`. "Right" for
  rising-only means: contamination as shown, at least 99.3% of the expected
  events present (99.6% since 0.6.0 pauses the garbage collector, logins
  aside), and the reading within 0.8% of twice the reading of the same
  capacitor values on half the clock (that offset is already 0.1–0.2% at 100–150 kHz and is
  larger on one chip than the other, so it is most likely the circuit, not
  the capture). The 150 kHz channel of 4osc read 149.45–149.87 kHz over 135
  rising-only captures of 0.25 to 5 s across 45 fresh configurations, on gpiod
  2.2.0 and 2.6.0; a 10 s capture at 240 kHz held 0.11% contamination. At low
  frequency (0.5–5 kHz) the two modes agree to within 0.01%. Accuracy figures
  come from the two chips whose oscillators repeated to 0.2% between loads.
  The other two wandered by up to several percent, in both modes alike (on
  2026-12-19 by up to 6% within seconds, and one failed to start once); they
  count only towards contamination. Both-edge readings are compared with a
  rising-only reading taken on the same load just before.

  What goes wrong, and what shows it:

  - *Both edges, from about 90 kHz.* The kernel does not know which edge
    fired; it reads the pin afterwards, and once it is half a period late the
    rising/falling labels are wrong. At 100 kHz most events get the same
    label and `period_stats` reads double. Every edge is still captured
    (200k events/s); only the labels are wrong. How clean the doubled
    reading looks varies from one capture to the next: `level_repeat_frac`
    anywhere from 0.35 to 1.0 and `contamination` from 0.1% to 30%. In one
    test 10 of 96 captures at 100–102.5 kHz were labelled correctly and read
    right. What selects the state was not found. It is not the kernel
    version: clean and noisy doubled readings both turned up on 6.18.65
    within minutes of each other, as they had on 6.18.50, and again after a
    bootloader update.
    `level_repeat_frac` is the tell in every case: at most 0.003 up to
    85 kHz, up to 0.012
    in the captures at 90–93 kHz that read within 0.5%, and 0.012 to 1.0 in
    every both-edge capture that read further off (and in the ones above
    100 kHz that happened to read right). Treat a both-edge capture with
    `level_repeat_frac` above about 0.01 as overrun. The test
    signals had a duty cycle of 0.51–0.52, so the limit corresponds to a
    shortest high or low phase of about 5.3 µs; a signal with a lopsided duty
    cycle will reach it at a lower frequency (not tested separately).
  - *Rising only, 250–285 kHz.* Edges are dropped; the reading stays between
    236 and 265 kHz and `contamination` runs from 2% to 50%. At 250 kHz
    itself it can still be under 0.5%, with a right reading.
  - *Rising only, from 290 kHz.* The reading comes back clean and wrong:
    290 → 190 kHz (most captures), 300 → 199, 320 → 171–178,
    350 → 172, 400 → 199.99, 450 → 217–222, all with contamination under 0.25%. Nothing in `period_stats` says
    so. A clean rising-only reading above about 170 kHz therefore cannot rule
    out a faster signal. To check one, load the same circuit with its clock
    divider doubled: a true reading halves.

  (Earlier notes here said 150 kHz "verifies exactly" with the default
  backend. That was most likely a raw median falling between two artifact
  peaks: the both-edge data has peaks near 5.5 and 14 µs and a raw median of
  153 kHz.)
- **Where the capturing process runs matters above about 150 kHz.** GPIO edge
  interrupts are serviced on CPU 0 (Raspberry Pi OS default; 80,095
  interrupts on CPU 0 and none elsewhere during 1 s of an 80 kHz capture).
  Rising-only captures, one pin, by where the process was pinned:

  | Signal | Process on CPU 0 | Process on another core |
  |---|---|---|
  | 45–120 kHz | 97–100% of events, contamination ≤ 0.02% | 99.9–100%, ≤ 0.02% |
  | 150–180 kHz | 82–99%, 0.05–1.9% | 99.7–100%, ≤ 0.05% |
  | 195–245 kHz | 3–86%, 5.9–6.4% | 99.3–100%, ≤ 0.25% |

  Unpinned, the scheduler usually keeps the process off CPU 0 but not always
  (2 of 3 captures at 200 kHz lost about 20% in one run). Use
  `taskset -c 1-3 python ...`. Sharing a core with another busy process cost
  about half the events at 85, 150, 200 and 240 kHz. In both cases
  `f_mean_hz` stayed within 0.15% in nearly every capture, because a burst of
  lost edges is a single long gap that `period_stats` sets aside; the few
  readings that moved further carried 3–6% contamination. The period sequence
  has holes, though: check `n_periods` against `f_mean_hz` times the duration
  before using such a capture for spectra or entropy. Asking for a larger
  kernel buffer (`event_buffer_size` 1024 or 16384) did not cure the CPU 0
  losses and added up to 12% contamination at 220–240 kHz on the other cores.
- **Python's garbage collector costs edges, so `GpiodBackend` pauses it
  (since 0.6.0).** A collection stops the capture loop and the edges that
  arrive meanwhile are lost. Rising-only at 200 kHz with the collector
  running: a full collection of 10.8–10.9 ms cost about 2,250 edges in one
  gap, in the same capture of 3 runs out of 3; a 3.5 ms collection cost about
  750, so the default kernel buffer absorbs next to nothing. Young
  collections left gaps of up to 0.9 ms (99.6–99.8% of events present at
  200–250 kHz). With the collector paused for the capture, 0 of 72 captures
  lost a burst, the largest gap was 0.08 ms and at least 99.9% of events were
  present; readings did not change. The collector's previous state is put
  back when the capture returns or fails.
- **Other activity on the Pi costs edges too.** An SSH login cost a 200 kHz
  rising-only capture that overlapped it up to about 3% of its events, with
  up to 2% contamination. The end of the login session costs as much again:
  when the user has no other session open, systemd starts a user manager at
  login and stops it about 10 s after logout. In a 70 s run of 120 captures
  with one login in the middle, the only 3 captures that lost more than 0.7%
  (1.2–2.4%) sat on those start and stop events; the other 117 kept at least
  99.7%. With the capturing process inside a session that stayed open, a
  login cost at most 1.3%. A monitoring probe that logs in every few minutes
  is enough to put outliers into a long run. `f_mean_hz` moved by at most
  0.1%.
- **Pins in one request share the limit.** Rising-only: three pins totalling
  255k events/s (80 + 85 + 90 kHz) all read right with ≤ 0.07% contamination;
  two totalling 328k (160 + 170 kHz) did not (one read 4% high, 7%
  contamination). Both edges: three pins totalling 300k events/s
  (45 + 50 + 55 kHz) read within 0.3% with up to 1.1% contamination; 325k
  (47.5 + 52.5 + 65 kHz) put one pin 6% high. Even when the means hold,
  `jitter_mad` rises from under 1% to 3–19%: interrupts from different pins
  delay each other's timestamps.
- **A capture is held in memory until it returns**, at roughly 150 MB per
  million events (10 s at 240 kHz: 2.4M events, 374 MB peak).
- **Analog outputs read through a digital GPIO produce threshold chatter** —
  bursts of extra edges at each level crossing. Estimate frequency with
  **`period_stats(...).f_mean_hz`**: the mean of the rise-to-rise periods
  that lie within 50% of the median. The short periods chatter makes and the
  long ones dropped edges make are set aside and reported as `contamination`.
  Do not use the raw mean edge rate, which lies in both directions (up under
  chatter, down under dropped events). Do not use the median period by itself
  either: on a switched-capacitor signal every period is a whole number of
  clock cycles, so the median snaps to that grid.

## Analog gotchas

- FPAAs are sensitive to power-supply noise.
- A solid ground plane matters for precision.
- Temperature drift affects capacitor values.
- Practical precision: capacitor matching ~0.1% (≈10 bits); op-amp offset ~1 mV;
  usable weight precision ~8 bits; output precision ~10 bits.
