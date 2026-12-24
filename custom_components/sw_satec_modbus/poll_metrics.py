"""In-memory timings for a gateway's serialized polling loop."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from math import ceil
from typing import Literal

PollGroup = Literal["priority", "detail"]
PollOutcome = Literal["ok", "communication_error", "timeout", "data_error", "skipped"]

_WINDOW_SECONDS = 300
_MAX_POLLS = 8192
_OUTCOMES: tuple[PollOutcome, ...] = (
    "ok",
    "communication_error",
    "timeout",
    "data_error",
    "skipped",
)


@dataclass(frozen=True, slots=True)
class _PollAttempt:
    unit_id: int
    group: PollGroup
    started_at: float
    finished_at: float
    outcome: PollOutcome
    target_interval: int | None
    power_gap_seconds: float | None


@dataclass(slots=True)
class _PowerTiming:
    target_interval: int | None = None
    comparable_sample_at: float | None = None
    last_sample_at: float | None = None


def _p95(values: Iterable[float]) -> float | None:
    ordered = sorted(values)
    return ordered[ceil(len(ordered) * 0.95) - 1] if ordered else None


def _rounded(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


def _count_outcomes(polls: Iterable[_PollAttempt]) -> dict[PollOutcome, int]:
    counts = Counter(poll.outcome for poll in polls)
    return {outcome: counts[outcome] for outcome in _OUTCOMES}


class GatewayPollMetrics:
    """Summarize completed polls using the scheduler's monotonic clock."""

    def __init__(self, started_at: float) -> None:
        self._started_at = started_at
        self._discarded_through = started_at
        self._polls: deque[_PollAttempt] = deque()
        self._power_timing: dict[int, _PowerTiming] = {}

    def record(
        self,
        unit_id: int,
        group: PollGroup,
        started_at: float,
        finished_at: float,
        outcome: PollOutcome,
        power_sample: bool = False,
        target_interval: int | None = None,
    ) -> None:
        """Record a finished poll and any real total active power reading."""
        power_gap = None
        if group == "priority":
            timing = self._power_timing.get(unit_id)
            if timing is None:
                timing = self._power_timing[unit_id] = _PowerTiming()
            if timing.target_interval != target_interval:
                timing.target_interval = target_interval
                timing.comparable_sample_at = None
            if power_sample and outcome == "ok":
                if target_interval is not None and timing.comparable_sample_at is not None:
                    power_gap = finished_at - timing.comparable_sample_at
                timing.comparable_sample_at = finished_at
                timing.last_sample_at = finished_at

        self._prune(finished_at)
        if len(self._polls) == _MAX_POLLS:
            self._discarded_through = self._polls.popleft().finished_at
        self._polls.append(
            _PollAttempt(
                unit_id, group, started_at, finished_at, outcome, target_interval, power_gap
            )
        )

    def snapshot(
        self,
        now: float,
        *,
        requested_power_interval: int,
        detail_interval: int,
        active_fast_units: dict[int, int],
        meter_units: list[int],
    ) -> dict[str, object]:
        """Return a rolling snapshot without I/O or Home Assistant state writes."""
        cutoff = self._prune(now)
        elapsed = now - cutoff
        polls_by_unit: dict[int, list[_PollAttempt]] = defaultdict(list)
        polls_by_group: dict[PollGroup, list[_PollAttempt]] = {"priority": [], "detail": []}
        busy = 0.0
        for poll in self._polls:
            busy += poll.finished_at - max(poll.started_at, cutoff)
            polls_by_unit[poll.unit_id].append(poll)
            polls_by_group[poll.group].append(poll)

        meters = []
        cadence_ratios = []
        for unit_id in meter_units:
            target = active_fast_units.get(unit_id, requested_power_interval)
            unit_polls = polls_by_unit[unit_id]
            gaps = [
                poll.power_gap_seconds
                for poll in unit_polls
                if poll.power_gap_seconds is not None and poll.target_interval == target
            ]
            cadence_ratios.extend(gap / target for gap in gaps)
            p95 = _p95(gaps)
            timing = self._power_timing.get(unit_id)
            last_sample_at = timing.last_sample_at if timing is not None else None
            meters.append(
                {
                    "unit_id": unit_id,
                    "power_target_interval_seconds": target,
                    "fast_poll_active": unit_id in active_fast_units,
                    "last_power_sample_age_seconds": _rounded(
                        now - last_sample_at if last_sample_at is not None else None
                    ),
                    "outcomes": _count_outcomes(unit_polls),
                    "power_cadence": {
                        "sample_count": len(gaps),
                        "p95_seconds": _rounded(p95),
                        "max_seconds": _rounded(max(gaps, default=None)),
                        "p95_to_target_ratio": _rounded(p95 / target if p95 is not None else None),
                    },
                }
            )

        outcomes = _count_outcomes(self._polls)
        poll_count = len(self._polls)
        capacity_limited = self._discarded_through > max(
            self._started_at, now - _WINDOW_SECONDS
        )
        timeout_percent = outcomes["timeout"] * 100 / poll_count if poll_count else None
        return {
            "window_seconds": _rounded(elapsed),
            "target_window_seconds": _WINDOW_SECONDS,
            "window_limited_by_capacity": capacity_limited,
            "busy_seconds": _rounded(busy),
            "occupancy_percent": _rounded(busy / elapsed * 100 if elapsed else None),
            "poll_count": poll_count,
            "polls_per_minute": _rounded(poll_count * 60 / elapsed if elapsed else None),
            "timeout_percent": _rounded(timeout_percent),
            "outcomes": outcomes,
            "groups": {
                group: {
                    "poll_count": len(polls),
                    "outcomes": _count_outcomes(polls),
                    "p95_duration_seconds": _rounded(
                        _p95(poll.finished_at - poll.started_at for poll in polls)
                    ),
                }
                for group, polls in polls_by_group.items()
            },
            "requested_power_interval_seconds": requested_power_interval,
            "detail_interval_seconds": detail_interval,
            "power_cadence": {
                "sample_count": len(cadence_ratios),
                "p95_to_target_ratio": _rounded(_p95(cadence_ratios)),
            },
            "meters": meters,
        }

    def _prune(self, now: float) -> float:
        """Discard expired attempts and return the oldest fully observed time."""
        cutoff = max(self._discarded_through, now - _WINDOW_SECONDS)
        while self._polls and self._polls[0].finished_at <= cutoff:
            self._polls.popleft()
        return cutoff
