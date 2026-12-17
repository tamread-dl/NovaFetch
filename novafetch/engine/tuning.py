"""Connection-count auto-tuning: pure decision logic, no I/O.

More connections only help when the bottleneck is per-connection (server
throttles each connection, high latency, lossy path). When the bottleneck
is the link itself or a global server cap, extra connections add overhead
and load for zero gain. This controller hill-climbs: it probes upward while
aggregate throughput measurably improves, and settles back at the smallest
connection count that achieved the best throughput.

The class is deliberately synchronous and side-effect free — the downloader
feeds it periodic aggregate-throughput samples and applies the returned
limit. That makes the policy unit-testable without sockets or clocks.

Policy summary:

- **Start low** at ``min(max_connections, 4)``. Most links/servers saturate
  by four connections; starting at the maximum would storm the server and
  overshoot before the first measurement. Probing steps of ~50% reach 32
  in about six evaluations when extra connections genuinely help.
- **Scale up** only when aggregate throughput improved by more than
  ``gain_threshold`` (5%) over the best seen so far. The 5% band absorbs
  measurement noise (connection startup, disk flushes).
- **Scale down** to the best-performing limit when a probe produced no
  meaningful gain, then *converge*: flat samples cause no further changes,
  so the limit cannot oscillate.
- **Re-probe** only after a sustained throughput drop (>20% below best,
  conditions changed) or a long quiet period (``reprobe_after``
  evaluations), bounding any oscillation to rare single probes.
- **429/503 ceiling**: :meth:`set_ceiling` imposes a hard maximum for the
  rest of the download; the tuner never probes above it.

Samples are smoothed with an exponential moving average before any
decision: raw per-interval throughput is lumpy (chunk coalescing, TCP
bursts, disk flushes) and would otherwise trigger spurious scale-downs
and re-probes.
"""

from __future__ import annotations

#: Connections to start with before any measurement exists.
DEFAULT_START_CONNECTIONS = 4


class ConnectionTuner:
    """Hill-climbing controller for one download's connection limit."""

    def __init__(
        self,
        max_connections: int,
        *,
        start_connections: int | None = None,
        gain_threshold: float = 0.05,
        drop_threshold: float = 0.20,
        reprobe_after: int = 30,
        smoothing: float = 0.5,
    ) -> None:
        self._max = max(1, int(max_connections))
        self._ceiling = self._max
        start = (
            min(self._max, DEFAULT_START_CONNECTIONS)
            if start_connections is None
            else max(1, min(self._max, int(start_connections)))
        )
        self._limit = start
        self._best_limit = start
        self._best_throughput = 0.0
        self._smoothed: float | None = None
        self._smoothing = min(1.0, max(0.0, float(smoothing)))
        self._gain_threshold = gain_threshold
        self._drop_threshold = drop_threshold
        self._reprobe_after = max(1, int(reprobe_after))
        self._converged = start >= self._ceiling
        self._evaluations_since_probe = 0

    @property
    def limit(self) -> int:
        """Current connection limit the downloader should enforce."""
        return self._limit

    @property
    def ceiling(self) -> int:
        """Hard maximum (lowered by 429/503 backoff, never raised)."""
        return self._ceiling

    @property
    def best_limit(self) -> int:
        """Smallest limit that achieved the best observed throughput."""
        return self._best_limit

    @property
    def converged(self) -> bool:
        """True when settled; flat samples will not change the limit."""
        return self._converged

    def set_ceiling(self, ceiling: int) -> int:
        """Impose a hard ceiling (429/503 backoff). Returns the new limit."""
        self._ceiling = max(1, min(self._ceiling, int(ceiling)))
        if self._limit > self._ceiling:
            self._limit = self._ceiling
        if self._best_limit > self._ceiling:
            self._best_limit = self._ceiling
        return self._limit

    def evaluate(
        self,
        throughput_bps: float,
        active_connections: int | None = None,
    ) -> int:
        """Feed one aggregate-throughput sample; return the new limit.

        ``active_connections`` is how many connections were actually busy;
        a sample taken while fewer than the limit were active (download
        tail, host-slot waits) says nothing about the limit's merit and is
        ignored.
        """
        if throughput_bps <= 0:
            return self._limit
        if active_connections is not None and active_connections < self._limit:
            return self._limit
        if self._limit > self._ceiling:
            self._limit = self._ceiling

        if self._smoothed is None:
            self._smoothed = throughput_bps
        else:
            alpha = self._smoothing
            self._smoothed = alpha * throughput_bps + (1.0 - alpha) * self._smoothed

        if self._converged:
            return self._evaluate_converged(self._smoothed)
        return self._evaluate_probing(self._smoothed)

    # -- internals ---------------------------------------------------------

    def _probe_up(self) -> int:
        """Raise the limit ~50% toward the ceiling, or converge there."""
        if self._limit >= self._ceiling:
            self._converged = True
            self._evaluations_since_probe = 0
            return self._limit
        step = max(1, self._limit // 2)
        self._limit = min(self._ceiling, self._limit + step)
        return self._limit

    def _evaluate_probing(self, throughput_bps: float) -> int:
        if self._best_throughput <= 0:
            # First real sample: record it, then test whether more helps.
            self._best_throughput = throughput_bps
            self._best_limit = self._limit
            return self._probe_up()

        if throughput_bps > self._best_throughput * (1.0 + self._gain_threshold):
            # Extra connections demonstrably help: keep climbing.
            self._best_throughput = throughput_bps
            self._best_limit = self._limit
            return self._probe_up()

        if self._limit > self._best_limit:
            # The probe bought nothing: settle at the best-known limit.
            self._limit = self._best_limit
            self._converged = True
            self._evaluations_since_probe = 0
            return self._limit

        # Throughput fell (or was flat) at the best-known limit: conditions
        # changed. Re-baseline here and test whether more connections help
        # under the new conditions.
        self._best_throughput = throughput_bps
        self._best_limit = self._limit
        return self._probe_up()

    def _evaluate_converged(self, throughput_bps: float) -> int:
        if throughput_bps > self._best_throughput:
            # Same limit, better throughput: just track the new best.
            self._best_throughput = throughput_bps
            self._best_limit = self._limit
            self._evaluations_since_probe = 0
            return self._limit
        if throughput_bps < self._best_throughput * (1.0 - self._drop_threshold):
            # Sustained drop: conditions changed, resume probing from here.
            self._best_throughput = throughput_bps
            self._best_limit = self._limit
            self._converged = False
            return self._probe_up()
        # Normal sample below the remembered best: decay the best toward
        # current throughput so an old peak doesn't make ordinary noise
        # look like a drop later. A genuine step drop still triggers
        # above, before decay can mask it.
        self._best_throughput = max(
            throughput_bps, self._best_throughput * 0.95
        )
        self._evaluations_since_probe += 1
        if (
            self._evaluations_since_probe >= self._reprobe_after
            and self._limit < self._ceiling
        ):
            # Long quiet period: one cautious probe in case the path
            # improved. If it gains nothing we settle straight back.
            self._converged = False
            self._evaluations_since_probe = 0
            return self._probe_up()
        return self._limit
