"""Edge-capture backends and their shared output type.

Hardware libraries are imported lazily inside methods so this module imports
on a plain host with only numpy present.
"""
from dataclasses import dataclass
from typing import Dict, Protocol, Sequence, Tuple

import numpy as np

from .errors import BackendUnavailableError


@dataclass
class EdgeSeries:
    """Captured transitions for one or more pins.

    transitions[pin] is an (N,2) int64 array of rows [timestamp_ns, level],
    each row a genuine transition (level in {0,1}), in time order. A rising-only
    capture (``GpiodBackend(edges="rising")``) holds level 1 on every row.
    """
    pins: Tuple[int, ...]
    duration_s: float
    backend: str
    transitions: Dict[int, np.ndarray]

    def pin(self, p: int) -> np.ndarray:
        return self.transitions[p]


class EdgeCaptureBackend(Protocol):
    name: str

    def capture_edges(self, pins: Sequence[int],
                      duration_s: float) -> EdgeSeries:
        ...


import contextlib
import gc
import time


@contextlib.contextmanager
def _gc_paused():
    """Keep Python's cyclic garbage collector out of a capture loop.

    A collection stops the loop, and the edges that arrive meanwhile are lost.
    On a Pi 5 a full collection took 11 ms, which cost a 200 kHz capture about
    2200 edges in one gap. The collector's previous state is put back on exit;
    this is process-wide, so other threads go uncollected for the duration.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class PollBackend:
    """Busy-poll edge capture via RPi.GPIO (consolidates a2/b0 pollers).

    ~305 kS/s single-pin; records a transition row whenever a pin's level
    changes. gpio_module is injectable for tests.
    """
    name = "poll"

    def __init__(self, gpio_module=None):
        self._gpio = gpio_module

    def _mod(self):
        if self._gpio is not None:
            return self._gpio
        try:
            import RPi.GPIO as G
        except ImportError as e:
            raise BackendUnavailableError("RPi.GPIO not importable") from e
        G.setmode(G.BCM)
        return G

    def capture_edges(self, pins, duration_s):
        G = self._mod()
        pins = list(pins)
        rows = {p: [] for p in pins}
        for p in pins:
            G.setup(p, G.IN)
        try:
            read = G.input
            perf = time.perf_counter_ns
            last = {p: read(p) for p in pins}
            deadline = perf() + int(duration_s * 1e9)
            while perf() < deadline:
                now = perf()
                for p in pins:
                    lv = read(p)
                    if lv != last[p]:
                        rows[p].append((now, lv))
                        last[p] = lv
        finally:
            # Release the lines so a later GpiodBackend (or reuse) can claim
            # them — RPi.GPIO otherwise holds them for the process lifetime,
            # which blocks gpiod with "Device or resource busy".
            G.cleanup(pins)
        trans = {p: np.array(rows[p], dtype=np.int64).reshape(-1, 2) for p in pins}
        return EdgeSeries(tuple(pins), duration_s, self.name, trans)


class GpiodBackend:
    """Kernel-timestamped edge capture via libgpiod v2 (consolidates
    b1 capture_events / b2 / c0 measure_v). All pins in one request.

    ``edges="both"`` (default) records rising and falling edges, which duty
    and amplitude readback need. ``edges="rising"`` records rising edges only,
    halving the event rate. Use it for frequency and period work: on a Pi 5,
    one pin read correctly up to about 85 kHz with both edges and up to about
    245 kHz rising-only. Past those limits a reading can be wrong with no
    ``contamination`` to show it (a 100 kHz signal captured with both edges
    reads 200 kHz). Measured limits: docs/PIKA_HARDWARE.md, "Measurement
    notes".

    Python's cyclic garbage collector is paused while a capture runs and put
    back afterwards, because a collection stops the loop and loses edges.
    """
    name = "gpiod"
    EDGES = ("both", "rising")

    def __init__(self, chip_dev="/dev/gpiochip0", gpiod_module=None,
                 edges="both"):
        if edges not in self.EDGES:
            raise ValueError(f"edges must be one of {self.EDGES}, not {edges!r}")
        self.chip_dev = chip_dev
        self._gpiod = gpiod_module
        self.edges = edges

    def _mod(self):
        if self._gpiod is not None:
            return self._gpiod
        try:
            import gpiod
            return gpiod
        except ImportError as e:
            raise BackendUnavailableError("gpiod (libgpiod v2) not importable") from e

    def capture_edges(self, pins, duration_s):
        gpiod = self._mod()
        # Taken from the module in use (not re-imported), so an injected
        # gpiod_module is honoured for these too.
        Edge = gpiod.line.Edge
        EdgeEvent = gpiod.EdgeEvent
        pins = list(pins)
        detection = Edge.RISING if self.edges == "rising" else Edge.BOTH
        settings = gpiod.LineSettings(edge_detection=detection)
        config = {p: settings for p in pins}
        rows = {p: [] for p in pins}
        with gpiod.request_lines(self.chip_dev, consumer="fpaa-measure",
                                 config=config) as req, _gc_paused():
            t_end = time.monotonic() + duration_s
            while True:
                remaining = t_end - time.monotonic()
                if remaining <= 0:
                    break
                if req.wait_edge_events(timeout=min(0.5, remaining)):
                    for ev in req.read_edge_events():
                        lv = 1 if ev.event_type == EdgeEvent.Type.RISING_EDGE else 0
                        rows[ev.line_offset].append((ev.timestamp_ns, lv))
        trans = {p: np.array(rows[p], dtype=np.int64).reshape(-1, 2) for p in pins}
        return EdgeSeries(tuple(pins), duration_s, self.name, trans)
