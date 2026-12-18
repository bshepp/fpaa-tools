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

There is a hard ceiling behind that. Capture keeps up with about **200k edge
events per second** on a pin (the kernel also clamps a line request's
edge-event buffer to ~1024 events no matter what `event_buffer_size` you ask
for). What that allows depends on which edges you record:

- **Both edges** — `GpiodBackend()`, the default: two events per cycle. Correct
  at 80 kHz. Already wrong at 150 kHz: about half the edges are lost and
  `period_stats` reads 166–180 kHz in most captures (69 kHz in one), with
  ~48% `contamination` as the only clue.
- **Rising edges only** — `GpiodBackend(edges="rising")`: one event per cycle.
  Correct at 150 kHz (149.55–149.87 kHz over 60 captures of 0.25 to 5 s,
  `contamination` at most 0.16%). Use it for frequency and jitter. `duty` needs both edges and refuses a rising-only capture.

Past the ceiling, readings fail in two ways. The 277 kHz channel reads 262 kHz
with ~28% contamination — flagged. The 493 kHz channel reads **a clean
200.0 kHz with 0% contamination** — not flagged at all. A reading near 200k
events/s is the ceiling, not your signal; those two channels need a scope.

**Use `period_stats` for jitter and frequency, not `std/mean`.**

```python
from fpaa.measure import GpiodBackend, period_stats

be = GpiodBackend(edges="rising")       # one event per cycle; see the ceiling above
st = period_stats(be.capture_edges([16], duration_s=1.0).pin(16))
print(st.f_mean_hz, st.jitter_mad, st.contamination)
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
