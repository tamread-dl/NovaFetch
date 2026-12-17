"""Unit tests for the connection-count auto-tuner (pure decision logic)."""

from __future__ import annotations

from novafetch.engine.tuning import ConnectionTuner

MIB = 1024 * 1024


def test_starts_low_and_clamps_to_max():
    assert ConnectionTuner(16).limit == 4
    assert ConnectionTuner(32).limit == 4
    assert ConnectionTuner(3).limit == 3
    assert ConnectionTuner(1).limit == 1
    assert ConnectionTuner(16, start_connections=2).limit == 2
    assert ConnectionTuner(4, start_connections=99).limit == 4


def test_scales_up_while_throughput_gains():
    tuner = ConnectionTuner(16)
    # Per-connection throttling: aggregate grows with connection count.
    assert tuner.evaluate(4 * MIB, active_connections=4) == 6
    assert tuner.evaluate(6 * MIB, active_connections=6) == 9
    assert tuner.evaluate(9 * MIB, active_connections=9) == 13
    assert tuner.evaluate(13 * MIB, active_connections=13) == 16
    # At the maximum with continued gain: settle there.
    assert tuner.evaluate(16 * MIB, active_connections=16) == 16
    assert tuner.converged
    assert tuner.best_limit == 16


def test_scales_down_when_probe_gains_nothing():
    tuner = ConnectionTuner(8)
    assert tuner.evaluate(8 * MIB, active_connections=4) == 6  # probe
    # Global cap: 6 connections deliver the same aggregate (within noise).
    assert tuner.evaluate(8.1 * MIB, active_connections=6) == 4
    assert tuner.converged
    assert tuner.best_limit == 4


def test_scales_down_when_probe_is_worse():
    tuner = ConnectionTuner(8)
    assert tuner.evaluate(8 * MIB, active_connections=4) == 6
    assert tuner.evaluate(7 * MIB, active_connections=6) == 4
    assert tuner.converged


def test_no_oscillation_on_flat_samples():
    tuner = ConnectionTuner(8)
    tuner.evaluate(8 * MIB, active_connections=4)
    tuner.evaluate(8 * MIB, active_connections=6)  # settles back to 4
    for _ in range(10):
        assert tuner.evaluate(8 * MIB, active_connections=4) == 4
    assert tuner.converged


def test_small_gain_below_threshold_does_not_scale_up():
    tuner = ConnectionTuner(8)
    tuner.evaluate(10 * MIB, active_connections=4)  # probe to 6
    # +3% aggregate for +50% connections is not worth it.
    assert tuner.evaluate(10.3 * MIB, active_connections=6) == 4


def test_ceiling_is_a_hard_cap():
    tuner = ConnectionTuner(16)
    assert tuner.evaluate(4 * MIB, active_connections=4) == 6
    assert tuner.evaluate(6 * MIB, active_connections=6) == 9
    # 429 backoff: ceiling drops below the current limit.
    assert tuner.set_ceiling(4) == 4
    assert tuner.limit == 4
    assert tuner.ceiling == 4
    # Even spectacular throughput never re-exceeds the ceiling.
    for _ in range(5):
        assert tuner.evaluate(100 * MIB, active_connections=4) <= 4


def test_ceiling_limits_scale_up():
    tuner = ConnectionTuner(16)
    tuner.set_ceiling(6)
    assert tuner.evaluate(4 * MIB, active_connections=4) == 6
    assert tuner.evaluate(6 * MIB, active_connections=6) == 6
    assert tuner.converged


def test_unrepresentative_samples_are_ignored():
    tuner = ConnectionTuner(8)
    # Fewer active than the limit (download tail / host-slot waits):
    # the sample says nothing about the limit and must not set the best.
    assert tuner.evaluate(1 * MIB, active_connections=2) == 4
    assert tuner.evaluate(0, active_connections=4) == 4
    # First representative sample still triggers the initial probe.
    assert tuner.evaluate(4 * MIB, active_connections=4) == 6


def test_drop_after_convergence_reprobes():
    tuner = ConnectionTuner(8)
    tuner.evaluate(8 * MIB, active_connections=4)
    tuner.evaluate(8 * MIB, active_connections=6)  # converged at 4, best 8
    # Conditions worsen sharply: re-baseline and test more connections.
    assert tuner.evaluate(4 * MIB, active_connections=4) == 6
    # More connections help under the new conditions: keep climbing.
    assert tuner.evaluate(7.5 * MIB, active_connections=6) == 8


def test_noisy_samples_do_not_trigger_reprobe():
    # Real per-interval throughput is lumpy (chunk coalescing, bursts);
    # smoothing must keep a converged tuner settled through the noise.
    tuner = ConnectionTuner(8)
    tuner.evaluate(8 * MIB, active_connections=4)
    tuner.evaluate(8 * MIB, active_connections=6)  # converged at 4
    for sample in (10, 6, 9, 6.5, 10, 7, 8, 6, 9.5, 8):
        assert tuner.evaluate(sample * MIB, active_connections=4) == 4
    assert tuner.converged


def test_reprobe_after_long_quiet_period():
    tuner = ConnectionTuner(8, reprobe_after=3)
    tuner.evaluate(8 * MIB, active_connections=4)
    tuner.evaluate(8 * MIB, active_connections=6)  # converged at 4
    assert tuner.evaluate(8 * MIB, active_connections=4) == 4
    assert tuner.evaluate(8 * MIB, active_connections=4) == 4
    assert tuner.evaluate(8 * MIB, active_connections=4) == 6  # one probe
    # Probe gains nothing: settle straight back, no oscillation.
    assert tuner.evaluate(8 * MIB, active_connections=6) == 4
    assert tuner.converged


def test_single_connection_never_tunes():
    tuner = ConnectionTuner(1)
    assert tuner.converged
    assert tuner.evaluate(10 * MIB, active_connections=1) == 1
    assert tuner.set_ceiling(1) == 1
