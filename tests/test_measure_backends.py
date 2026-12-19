import gc
import sys

import numpy as np
import pytest
from conftest import make_transitions
from fpaa.measure.backends import PollBackend, GpiodBackend, EdgeSeries
from fpaa.measure.errors import BackendUnavailableError


def test_make_transitions_shape():
    tr = make_transitions(1000.0, duty=0.5, duration_s=0.01)
    assert tr.ndim == 2 and tr.shape[1] == 2
    assert tr.dtype == np.int64
    # first transition is a rising edge
    assert tr[0, 1] == 1
    # levels strictly alternate
    assert set(np.unique(tr[:, 1])) <= {0, 1}
    assert np.all(np.diff(tr[:, 1]) != 0)
    # ~10 periods in 10 ms at 1 kHz -> ~20 transitions
    assert 18 <= len(tr) <= 22


class _FakeGPIO:
    """Minimal RPi.GPIO stand-in whose input() toggles every call."""
    BCM = "BCM"
    IN = "IN"

    def __init__(self):
        self._state = {}
        self.cleaned = None

    def setmode(self, m):
        pass

    def setup(self, pin, mode):
        self._state.setdefault(pin, 0)

    def input(self, pin):
        self._state[pin] ^= 1
        return self._state[pin]

    def cleanup(self, pins=None):
        self.cleaned = pins


def test_pollbackend_records_transitions():
    fake = _FakeGPIO()
    be = PollBackend(gpio_module=fake)
    s = be.capture_edges([16], duration_s=0.005)
    assert isinstance(s, EdgeSeries)
    tr = s.pin(16)
    assert tr.ndim == 2 and tr.shape[1] == 2
    # a toggling input yields many alternating transitions
    assert len(tr) > 10
    assert np.all(np.diff(tr[:, 1]) != 0)
    # the backend releases the lines it claimed (so gpiod can reuse them)
    assert fake.cleaned == [16]


def test_pollbackend_missing_lib_raises(monkeypatch):
    # Force the import to fail even on a Pi where RPi.GPIO exists:
    # a None entry in sys.modules makes `import RPi.GPIO` raise ImportError.
    monkeypatch.setitem(sys.modules, "RPi", None)
    monkeypatch.setitem(sys.modules, "RPi.GPIO", None)
    be = PollBackend()  # no injected module
    with pytest.raises(BackendUnavailableError):
        be.capture_edges([16], duration_s=0.001)


def test_gpiodbackend_missing_lib_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "gpiod", None)
    be = GpiodBackend()  # no injected module
    with pytest.raises(BackendUnavailableError):
        be.capture_edges([16], duration_s=0.001)


class _FakeGpiod:
    """Stand-in for libgpiod v2 that honours the requested edge detection.

    Every requested line sees the same scripted square wave (rise at 0 ns,
    fall at 5000 ns, period 10000 ns, 4 periods) and delivers only the edges
    its LineSettings asked for -- so a backend that ignores its edge option
    gets falling edges back and the tests below see them.
    """

    class line:
        class Edge:
            BOTH = "both"
            RISING = "rising"

    class EdgeEvent:
        class Type:
            RISING_EDGE = "rise"
            FALLING_EDGE = "fall"

        def __init__(self, timestamp_ns, line_offset, event_type):
            self.timestamp_ns = timestamp_ns
            self.line_offset = line_offset
            self.event_type = event_type

    class LineSettings:
        def __init__(self, edge_detection=None):
            self.edge_detection = edge_detection

    class _Request:
        def __init__(self, outer, config):
            self._outer = outer
            self._config = config
            self._delivered = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wait_edge_events(self, timeout=None):
            return not self._delivered

        def read_edge_events(self):
            self._delivered = True
            o = self._outer
            events = []
            for pin, settings in self._config.items():
                for k in range(4):
                    events.append(o.EdgeEvent(k * 10000, pin, o.EdgeEvent.Type.RISING_EDGE))
                    if settings.edge_detection == o.line.Edge.BOTH:
                        events.append(o.EdgeEvent(k * 10000 + 5000, pin,
                                                  o.EdgeEvent.Type.FALLING_EDGE))
            return sorted(events, key=lambda e: e.timestamp_ns)

    def request_lines(self, path, consumer=None, config=None):
        return self._Request(self, config)


def test_gpiodbackend_captures_both_edges_by_default():
    be = GpiodBackend(gpiod_module=_FakeGpiod())
    tr = be.capture_edges([16], duration_s=0.005).pin(16)
    assert tr.tolist() == [[0, 1], [5000, 0], [10000, 1], [15000, 0],
                           [20000, 1], [25000, 0], [30000, 1], [35000, 0]]


def test_gpiodbackend_rising_only_returns_no_falling_edges():
    # Halving the event rate is the point: a 150 kHz signal is 300k events/s
    # with both edges, which is past what the capture path can keep up with.
    be = GpiodBackend(gpiod_module=_FakeGpiod(), edges="rising")
    tr = be.capture_edges([16], duration_s=0.005).pin(16)
    assert tr.tolist() == [[0, 1], [10000, 1], [20000, 1], [30000, 1]]


def test_gpiodbackend_rejects_unknown_edges_value():
    # A misspelt option must not silently fall back to both-edge capture.
    with pytest.raises(ValueError, match="falling"):
        GpiodBackend(gpiod_module=_FakeGpiod(), edges="falling")


@pytest.fixture
def gc_on():
    """Run a test with the garbage collector on, and put its state back after."""
    was_enabled = gc.isenabled()
    gc.enable()
    yield
    if was_enabled:
        gc.enable()
    else:
        gc.disable()


class _GcProbeGpiod(_FakeGpiod):
    """_FakeGpiod that notes whether the collector was on while events were read."""

    def __init__(self, fail=False):
        self.gc_enabled_during_read = None
        self.fail = fail

    class _Request(_FakeGpiod._Request):
        def read_edge_events(self):
            self._outer.gc_enabled_during_read = gc.isenabled()
            if self._outer.fail:
                raise OSError("read failed")
            return super().read_edge_events()


def test_gpiodbackend_pauses_the_garbage_collector_while_capturing(gc_on):
    # A full collection stopped the loop for 11 ms on a Pi 5, and the edges that
    # arrived meanwhile were lost: about 2200 of them at 200 kHz.
    fake = _GcProbeGpiod()
    GpiodBackend(gpiod_module=fake).capture_edges([16], duration_s=0.005)
    assert fake.gc_enabled_during_read is False


def test_gpiodbackend_turns_the_garbage_collector_back_on_after_capturing(gc_on):
    GpiodBackend(gpiod_module=_GcProbeGpiod()).capture_edges([16], duration_s=0.005)
    assert gc.isenabled()


def test_gpiodbackend_leaves_the_garbage_collector_off_if_the_caller_had_it_off(gc_on):
    gc.disable()
    GpiodBackend(gpiod_module=_GcProbeGpiod()).capture_edges([16], duration_s=0.005)
    assert not gc.isenabled()


def test_gpiodbackend_turns_the_garbage_collector_back_on_when_capture_fails(gc_on):
    with pytest.raises(OSError):
        GpiodBackend(gpiod_module=_GcProbeGpiod(fail=True)).capture_edges([16], duration_s=0.005)
    assert gc.isenabled()
