# fpaa-tools

[![tests](https://github.com/bshepp/fpaa-tools/actions/workflows/tests.yml/badge.svg)](https://github.com/bshepp/fpaa-tools/actions/workflows/tests.yml)

Python tooling for **Anadigm AN231E04** field-programmable analog arrays on the
**Okika OTC2310K04-PIKA** Raspberry Pi HAT (4 chips, daisy-chained over SPI).

Configure the chain from `.ahf` files, reconfigure parameters at runtime in ~1 ms
without a reset, and measure what the analog side actually does.

```python
from fpaa import FPAAChain

with FPAAChain() as chain:                          # SPI bus 0 (the header)
    ok = chain.configure_from_ahf("circuit.ahf")    # reset + stream + verify
    print(f"active={chain.activate_status} err_clear={chain.err_status}")
```

## Read this first if you are on a Raspberry Pi 5

**`/boot/firmware/config.txt` must contain BOTH of these lines:**

```
dtparam=spi=on        # binds RP1 SPI0 to header GPIO 9/10/11 (MISO/MOSI/SCLK)
dtoverlay=spi0-0cs    # declares zero hardware chip-selects, freeing GPIO 8 (CE0)
                      # so the driver can hold it low across the whole primary
                      # configuration burst, as ANU002 timing requires
```

The Raspberry Pi Imager's "enable SPI" toggle adds **neither**. Without them,
GPIO 9/10/11 stay floating inputs and SPI never reaches the chips.

The symptom is actively misleading: `ERR_B` sits low after configuration, which
the PIKA Quick Start attributes to *"ACLK not reaching the FPAAs."* The ACLK is
usually fine — **SCLK is the missing signal.** This cost us a day; it should
cost you nothing.

Two more Pi 5 notes baked into the driver:

- **SPI writes are chunked to ≤64 bytes per `xfer2`**, working around an open Pi 5
  DMA timeout bug ([raspberrypi/linux#6020](https://github.com/raspberrypi/linux/issues/6020)).
  This is deliberate — don't "simplify" it back to a single transfer.
- The driver uses **SPI bus 0 only** (`/dev/spidev0.0`, the 40-pin header). If that node is
  missing it stops and tells you to fix `config.txt`. It will not use `/dev/spidev10.0`:
  on a Pi 5 that is the **boot-EEPROM bus**, not the header. (Versions before 0.5.1 fell
  back to bus 10 — upgrade if you run this on a Pi 5.)

## Install

**On a Raspberry Pi (drives real hardware):**

```bash
sudo apt install python3-venv python3-spidev python3-rpi-lgpio
python3 -m venv --system-site-packages venv
venv/bin/pip install "fpaa-tools[hardware]"
```

The apt packages and `--system-site-packages` matter: `spidev` has no prebuilt wheels on
PyPI, and `lgpio` (used by `rpi-lgpio`) has none for Python 3.13, so without them pip has
to compile both — which for `lgpio` also needs SWIG and the lgpio C library.

**On any host (no Pi, no hardware)** — the pure-logic layers (AHF parsing, reconfig
diffing, measurement analysis) install and run anywhere:

```bash
pip install fpaa-tools               # numpy only
```

**From source** — for development, or to get `examples/` (including the `4osc.ahf`
first-light configuration), which the PyPI package does not install:

```bash
git clone https://github.com/bshepp/fpaa-tools
cd fpaa-tools
pip install -e ".[dev]"              # on a Pi: ".[hardware,dev]"
pytest                               # no hardware needed
```

> `requirements.txt` is the **Pi runtime** dependency set and expects Pi-only wheels
> (`spidev`, `rpi-lgpio`); it will not install on a non-Pi host. Use the extras above.

## What's here

### Chain configuration

```python
from fpaa import load_ahf_bytes, split_ahf_by_chip

data = load_ahf_bytes("circuit.ahf")        # raw byte stream
for cfg in split_ahf_by_chip(data):         # per-chip frames
    print(f"chip {cfg.chip_id:02X}: {cfg.total_bytes} B, {len(cfg.blocks)} blocks")
```

AnadigmDesigner2 exports one AHF per chip. `assemble_chain` builds the
daisy-chain stream from them (5 NULLs, then each frame re-addressed 1..N by
position):

```python
from fpaa import assemble_chain

assemble_chain(["c0.ahf", "c1.ahf", "c2.ahf", "c3.ahf"], "chain.ahf")
assemble_chain("osc.ahf", "chain.ahf")      # one design replicated to all 4 chips
```

Use it rather than `split_ahf_by_chip` for this: the splitter is an inspection
tool that breaks on every `0xD5` byte, including ones inside configuration data.

### Runtime reconfiguration (~1 ms, no reset)

`fpaa.reconfig` builds AN231E04 update frames directly. The trick is that you
need no parameter→address math: export two same-layout configurations from
AnadigmDesigner2 that differ in one parameter, diff them, and send the result.
The chain stays live.

```python
from fpaa import make_update_from_configs

upd = make_update_from_configs(frame_before, frame_after)   # ~15 bytes
chain.send_update(upd)                                      # ~1 ms, no reset
```

Validated on hardware: ~1 ms per update, versus ~180 ms for a full reconfigure.

### Measurement (`fpaa.measure`)

Edge capture, channel analysis, entropy, dynamics, and synchronization metrics.

**Use `GpiodBackend` for anything timing-sensitive.** It uses kernel edge
timestamps. `PollBackend` reads the clock once per loop iteration and stamps
*every* pin with that same value — which snaps independent channels onto a
common sampling grid and **manufactures correlation between them**. We measured
a phase-locking value of 0.435 that way; the honest number was 0.068. If you are
measuring a correlation *between channels*, `PollBackend` will lie to you.

Also keep high-rate signals out of a shared `gpiod` request: a pin emitting
~240k edges/s floods the kernel event buffer and silently drops ~1.3% of the
other pins' edges. Sharing costs timing even when nothing is dropped: in one
run with the 80 and 150 kHz channels in a single rising-only request, the mean
frequencies held but `jitter_mad` went from under 1% to about 5% and 19%.
Pins in one request share one budget: three rising-only pins totalling 255k
events/s all read right, two totalling 328k did not (one read 4% high). With
both edges, three pins totalling 300k events/s read right and 325k did not.

There is a hard limit behind that: a Pi 5 needs about 4 µs to service each edge
event. Where that bites depends on which edges you record. Measured on one
Pi 5 (kernels 6.18.50 and 6.18.65) with sine oscillators stepped from 40 to
450 kHz, one pin per request
(full table in [docs/PIKA_HARDWARE.md](https://github.com/bshepp/fpaa-tools/blob/main/docs/PIKA_HARDWARE.md)):

- **Both edges** — `GpiodBackend()`, the default: two events per cycle. Right
  up to about **85 kHz**: none of about 500 captures from 40 to 85 kHz read
  more than 0.2% away from the rising-only reading (counting the channels
  whose oscillators held steady). At 90 kHz it is already unreliable: readings ran from right to 1.7% high from one run to the next,
  with up to 4% `contamination`, and one capture read 6% high. At 94–96 kHz
  it reads up to 9% high. At 100 kHz it usually reads **double**:
  198.6–200.7 kHz in 114 of 122 captures. `contamination` does not reliably
  flag that. With a doubled reading it ranged from 0.1% to 30% from one
  capture and one run to the next, on both kernels, so it can pass for a
  clean reading; a few captures read right. Above 100 kHz it is erratic —
  right at some frequencies, far off at others, and `contamination` can be
  0.1% either way.
  The kernel does not know which edge fired; it reads the pin afterwards, and
  once it gets there half a period late the labels are wrong. The edges
  themselves are all there (200k events/s at 100 kHz); it is their
  rising/falling labels that go wrong.
  `level_repeat_frac` shows it on both kernels: at most 0.003 up to 85 kHz,
  up to 0.012 in the 90 kHz captures that read within 0.5%, and 0.012 to 1.0
  in every both-edge capture that read more than 0.5% off. Check it whenever
  you use both edges.
  These signals had a duty cycle near 52%; what the capture needs is every
  high and low phase longer than about 5.3 µs, so a lopsided duty cycle will
  hit the limit at a lower frequency (not tested separately).
- **Rising edges only** — `GpiodBackend(edges="rising")`: one event per cycle.
  Right up to about **245 kHz**, with `contamination` at most 0.25% on an
  otherwise quiet Pi (150 kHz read 149.45–149.87 kHz over 135 captures of
  0.25 to 5 s). Between 250 and 285 kHz it reads somewhere from 236 to
  265 kHz whatever the signal; from 255 kHz the contamination is 2% to 50%,
  which flags it. From 290 kHz up it reads **a clean, wrong 170–225 kHz with
  contamination under 0.25%**: 300 kHz reads 199 kHz, 400 kHz reads
  199.99 kHz. All of this was the same on both kernels. Use rising-only for
  frequency and jitter. `duty` needs both edges and refuses a rising-only
  capture.

So a clean rising-only reading above about 170 kHz cannot rule out a faster
signal by itself. On a switched-capacitor circuit there is a cheap check: load
the same circuit with its clock divider doubled. A true reading halves.

Above about 150 kHz it also matters where the capturing process runs. GPIO
interrupts are serviced on CPU 0 (the Raspberry Pi OS default). Pinned to
CPU 0, a rising-only capture at 195–245 kHz lost 14–97% of its events in
bursts, about 40% on average; on any other core it kept at least 99.6%
(`taskset -c 1-3 python ...`). Sharing a core with another busy process cost
about half the events at every frequency tried (85 to 240 kHz). Even an SSH
login cost a capture that overlapped it up to about 3% of its events, and
the end of the login session about 10 s after logout cost as much again.
`f_mean_hz` survived all three in nearly every capture,
because a burst of lost edges is one long gap that `period_stats` sets
aside: on CPU 0 it stayed within 0.15% of the other-core reading, and the
few readings under load that moved by more than 0.1% carried 3–6%
contamination. The period sequence still has holes in it, so compare
`n_periods` with `f_mean_hz` times the duration before using such a capture
for spectra or entropy.

Since 0.6.0 `GpiodBackend` pauses Python's garbage collector while it
captures and puts it back afterwards. A collection stops the capture loop
and the edges that arrive meanwhile are lost: a full collection took 11 ms
on the Pi 5, which is about 2,200 edges at 200 kHz.

**Use `period_stats` for jitter and frequency, not `std/mean`.**

```python
from fpaa.measure import GpiodBackend, period_stats

be = GpiodBackend(edges="rising")       # one event per cycle; see the limits above
st = period_stats(be.capture_edges([16], duration_s=1.0).pin(16))
print(st.f_mean_hz, st.jitter_mad, st.contamination, st.level_repeat_frac)
```

It separates the oscillator from the readout. Periods outside 0.5–1.5× the
median are comparator chatter or dropped edges; they are reported as
`contamination` instead of being folded into a spread. A few percent of chatter
is enough to make a 0.1%-jitter oscillator read as 27% by `std/mean`. And on a
switched-capacitor oscillator the period is an integer number of clock cycles,
so the *median* snaps to that grid — `f_mean_hz` does not. `ldi_dewarp` removes
the sampling warp of an SC two-integrator loop when comparing across clocks.

### Headless circuit generation

AnadigmDesigner2 is fully scriptable over COM — no GUI needed. You can build
circuits, set CAM parameters, wire contacts, and export AHF-compatible hex that
this library streams unchanged. See **[docs/AD2_COM_AUTOMATION.md](https://github.com/bshepp/fpaa-tools/blob/main/docs/AD2_COM_AUTOMATION.md)**.

The essentials: `Workspace.Chips.Add(9, name)` — chip type **9** is the AN231E04;
the CAM library string is `AnadigmApex\<CamName>`; and `chip.WriteConfigData(path, 0)`
(format 0) exports per-chip hex that `fpaa.config` parses directly.

## Hardware reference

Pin map, clock-select modes, and the Pi 5 SPI requirements:
**[docs/PIKA_HARDWARE.md](https://github.com/bshepp/fpaa-tools/blob/main/docs/PIKA_HARDWARE.md)**.

## Scope, honestly

- `fpaa.neural` is **capacity modeling only** — it estimates what fits (CABs,
  weights, precision). It does **not** synthesize bitstreams. Circuit design
  happens in AnadigmDesigner2; see the COM automation above.
- The Pi 5 findings come from one bench (Pi 5 / Debian Trixie / PIKA HAT).
  They are reported as measured, not as universal truths.
- Tested against the PIKA HAT. The QuadApex/USB-serial path is not supported here.

## Credit

The GPIO pin map and the primary-configuration sequence were derived from Okika's
own [`pikapy`](https://github.com/okikajre) reference (`spitest.py`), which is
released under MIT-0. `examples/4osc.ahf` is that reference's four-oscillator
test configuration, included unchanged — it is the known-good first-light test
for the chain (sine outputs at 80 / 150 / 277 / 493 kHz). This library is licensed **MIT No Attribution** to match it —
take it, use it, no credit required.

## License

MIT No Attribution. See [LICENSE](https://github.com/bshepp/fpaa-tools/blob/main/LICENSE).
