"""Thread-safe ledger for the gateway route-metrics demo.

Business semantics (see task statement):

* Gateway alerting only needs site-wide request / 5xx totals.  Route detail is
  a temporary troubleshooting watch-list of at most ``MAX_ROSTER_PATHS`` paths.
* Every batch is booked against the roster that is active when the batch is
  applied.  A batch is applied under one lock acquisition, so all events in the
  same batch are attributed to the same roster generation.
* Every event increments the site totals and exactly one detail bucket:
  - a path present in the active roster -> that roster entry's series;
  - any other path -> the permanent ``__other__`` bucket.
* Roster replacement is a whole-table swap:
  - paths still present reuse their existing series sequence (counts keep
    accumulating);
  - brand-new paths get a fresh monotonic ``route_seq`` starting at zero;
  - a path removed and later re-added also gets a fresh, distinguishable
    sequence (the old series is retained in the ledger history);
  - the ``__other__`` bucket and site totals are never reset.
* Any invalid roster submission (too many paths, duplicates, bad values) is
  rejected atomically: the previous roster and all counters stay untouched.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

MAX_ROSTER_PATHS = 20
MAX_PATH_LENGTH = 2048
MAX_BATCH_EVENTS = 10000

OTHER_ROUTE = "__other__"
OTHER_SEQ = 0


class RosterError(ValueError):
    """Roster submission rejected; state must remain unchanged."""


class BatchError(ValueError):
    """Batch submission rejected; state must remain unchanged."""


class ObservationError(ValueError):
    """Observation-window control call is invalid for the current state."""


def is_5xx(status: int) -> bool:
    return 500 <= status <= 599


@dataclass
class Series:
    """One distinguishable route series.

    A series identity is ``(path, seq)``.  Reusing the same ``seq`` across
    roster swaps means "the same watched route, counts continue"; a new ``seq``
    means a new watch epoch (first sight or re-add after removal).
    """

    path: str
    seq: int
    born_generation: int
    requests: int = 0
    five_xx: int = 0
    active: bool = True
    closed_generation: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "seq": self.seq,
            "requests": self.requests,
            "5xx": self.five_xx,
            "active": self.active,
            "born_generation": self.born_generation,
            "closed_generation": self.closed_generation,
        }


@dataclass(frozen=True)
class RoutePoint:
    path: str
    seq: int
    requests: int
    five_xx: int


@dataclass(frozen=True)
class Snapshot:
    """A single point-in-time copy of roster + counters.

    The Prometheus renderer builds one exposition document from exactly one
    snapshot, which is what makes "one scrape = one time point" true.
    """

    snapshot_id: str
    captured_ts: float
    captured_at: str
    generation: int
    roster: tuple[tuple[str, int], ...]
    site_requests: int
    site_5xx: int
    other_requests: int
    other_5xx: int
    routes: tuple[RoutePoint, ...]


class MetricsStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._site_requests = 0
        self._site_5xx = 0
        self._other_requests = 0
        self._other_5xx = 0
        self._seq_counter = 0          # monotonic route-sequence allocator
        self._generation = 0           # roster swap generation
        self._snapshot_counter = 0
        self._batches = 0
        self._events = 0
        self._series: dict[int, Series] = {}       # seq -> full history
        self._active_by_path: dict[str, Series] = {}
        self._roster: list[tuple[str, int]] = []   # ordered (path, seq)

        # Observation window state.  A window is a *baseline + delta*
        # construction: start() snapshots every counter under the lock and
        # end() subtracts the same counters.  Because every batch books under
        # one lock acquisition against one roster, a batch can never straddle
        # the boundary -- it is either wholly inside the window or wholly out.
        self._observation: dict[str, Any] | None = None
        self._observation_counter = 0
        self._last_observation: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # Validation (pure, no mutation)
    # ------------------------------------------------------------------ #

    @staticmethod
    def validate_paths(paths: Any) -> list[str]:
        if not isinstance(paths, list):
            raise RosterError(
                "名单必须是路径数组，例如 [\"/api/orders\", \"/api/pay\"]"
            )
        if len(paths) > MAX_ROSTER_PATHS:
            raise RosterError(
                f"明细名单最多 {MAX_ROSTER_PATHS} 条路径，本次提交 {len(paths)} 条；"
                "超限换表整份拒绝，原名单与计数保持不变"
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for index, path in enumerate(paths, start=1):
            if not isinstance(path, str):
                raise RosterError(f"第 {index} 条路径不是字符串: {path!r}")
            if path == "":
                raise RosterError(f"第 {index} 条路径为空字符串")
            if len(path) > MAX_PATH_LENGTH:
                raise RosterError(
                    f"第 {index} 条路径长度超过 {MAX_PATH_LENGTH} 字符"
                )
            if path in seen:
                raise RosterError(
                    f"名单中存在重复路径 {path!r}；重复名单整份拒绝"
                )
            seen.add(path)
            cleaned.append(path)
        return cleaned

    @staticmethod
    def validate_events(events: Any) -> list[dict[str, Any]]:
        if isinstance(events, dict):
            # Convenience: a single event object.
            events = [events]
        if not isinstance(events, list):
            raise BatchError(
                "上报内容必须是事件数组，例如 "
                '[{"path":"/api/orders","status":200}]'
            )
        if len(events) == 0:
            raise BatchError("批次不能为空")
        if len(events) > MAX_BATCH_EVENTS:
            raise BatchError(
                f"单批最多 {MAX_BATCH_EVENTS} 条事件，本次 {len(events)} 条"
            )
        normalized: list[dict[str, Any]] = []
        for index, event in enumerate(events, start=1):
            if not isinstance(event, dict):
                raise BatchError(f"第 {index} 笔事件不是 JSON 对象")
            path = event.get("path")
            status = event.get("status")
            if not isinstance(path, str) or path == "":
                raise BatchError(f"第 {index} 笔事件缺少有效的 path 字符串")
            if len(path) > MAX_PATH_LENGTH:
                raise BatchError(f"第 {index} 笔事件的 path 过长")
            # bool is a subclass of int in Python; reject it explicitly.
            if isinstance(status, bool) or not isinstance(status, int):
                raise BatchError(
                    f"第 {index} 笔事件的 status 必须是 HTTP 状态码整数"
                )
            if not 100 <= status <= 599:
                raise BatchError(
                    f"第 {index} 笔事件 status={status} 不在 HTTP 状态码 "
                    "100..599 范围内"
                )
            normalized.append({"path": path, "status": status})
        return normalized

    # ------------------------------------------------------------------ #
    # Mutations
    # ------------------------------------------------------------------ #

    def apply_batch(self, raw_events: Any) -> dict[str, Any]:
        # Full validation first, so a bad batch never partially books.
        events = self.validate_events(raw_events)
        with self._lock:
            generation = self._generation
            roster_seq = dict(self._roster)  # one roster for the whole batch
            touched: dict[tuple[str, int], dict[str, int]] = {}

            for event in events:
                path = event["path"]
                status = event["status"]
                status_5xx = is_5xx(status)

                # Site-wide totals: every event, no exceptions.
                self._site_requests += 1
                if status_5xx:
                    self._site_5xx += 1

                seq = roster_seq.get(path)
                if seq is None:
                    # Not on this batch's roster -> permanent "other" bucket.
                    self._other_requests += 1
                    if status_5xx:
                        self._other_5xx += 1
                    key = (OTHER_ROUTE, OTHER_SEQ)
                else:
                    series = self._series[seq]
                    series.requests += 1
                    if status_5xx:
                        series.five_xx += 1
                    key = (path, seq)

                bucket = touched.setdefault(
                    key, {"requests": 0, "5xx": 0}
                )
                bucket["requests"] += 1
                if status_5xx:
                    bucket["5xx"] += 1

            self._batches += 1
            self._events += len(events)

            attribution = [
                {
                    "bucket": "other" if path == OTHER_ROUTE else "route",
                    "path": path,
                    "seq": seq,
                    "requests": delta["requests"],
                    "5xx": delta["5xx"],
                }
                for (path, seq), delta in sorted(
                    touched.items(), key=lambda item: (item[0][1], item[0][0])
                )
            ]
            return {
                "accepted": len(events),
                "roster_generation": generation,
                "roster": [{"path": p, "seq": s} for p, s in self._roster],
                "attribution": attribution,
                "site": {
                    "requests": self._site_requests,
                    "5xx": self._site_5xx,
                },
            }

    def set_roster(self, raw_paths: Any) -> dict[str, Any]:
        # Validation outside the lock; nothing is mutated unless valid.
        paths = self.validate_paths(raw_paths)
        with self._lock:
            new_generation = self._generation + 1
            new_roster: list[tuple[str, int]] = []

            for path in paths:
                continuing = self._active_by_path.get(path)
                if continuing is not None:
                    # Still on the list -> same series, counts keep accumulating.
                    new_roster.append((path, continuing.seq))
                else:
                    # New path, or removed-then-readded -> distinguishable new seq.
                    self._seq_counter += 1
                    seq = self._seq_counter
                    series = Series(
                        path=path,
                        seq=seq,
                        born_generation=new_generation,
                    )
                    self._series[seq] = series
                    self._active_by_path[path] = series
                    new_roster.append((path, seq))

            new_path_set = set(paths)
            for path, series in list(self._active_by_path.items()):
                if path not in new_path_set:
                    series.active = False
                    series.closed_generation = new_generation
                    del self._active_by_path[path]

            self._roster = new_roster
            self._generation = new_generation
            if self._observation is not None:
                # Roster swaps proceed normally during an observation; the
                # window report uses this trail to mark partial coverage.
                self._observation["roster_swaps"].append(new_generation)
            return self._state_locked()

    # ------------------------------------------------------------------ #
    # Observation window (start / end; baseline-minus-delta bookkeeping)
    # ------------------------------------------------------------------ #

    def start_observation(self) -> dict[str, Any]:
        """Open an observation window.

        Repeated calls while a window is open are idempotent: the original
        start point (baseline) is preserved.
        """
        with self._lock:
            now = datetime.now(timezone.utc).isoformat()
            if self._observation is not None:
                # Keep the original baseline; only confirm it is still open.
                self._observation["repeat_starts"] += 1
                return self.observation_status_locked()
            self._observation_counter += 1
            self._observation = {
                "id": self._observation_counter,
                "started_at": now,
                "start_generation": self._generation,
                "baseline_site_requests": self._site_requests,
                "baseline_site_5xx": self._site_5xx,
                "baseline_other_requests": self._other_requests,
                "baseline_other_5xx": self._other_5xx,
                # seq -> counters at the start instant
                "baseline_series": {
                    seq: (series.requests, series.five_xx)
                    for seq, series in self._series.items()
                },
                # roster at the start, in display order
                "start_roster": list(self._roster),
                "roster_swaps": [],
                "repeat_starts": 0,
            }
            return self.observation_status_locked()

    def end_observation(self) -> dict[str, Any]:
        """Close the open window and freeze the result.

        The returned document lists the site totals, every route that was
        watched at any moment during the window (even with zero requests) and
        the unwatched ``__other__`` traffic.  The result is stored and never
        mutated by later reports or roster swaps.
        """
        with self._lock:
            if self._observation is None:
                raise ObservationError("当前没有进行中的观察区间，无法结束")
            obs = self._observation
            ended_at = datetime.now(timezone.utc).isoformat()

            site_requests = self._site_requests - obs["baseline_site_requests"]
            site_5xx = self._site_5xx - obs["baseline_site_5xx"]
            other_requests = (
                self._other_requests - obs["baseline_other_requests"]
            )
            other_5xx = self._other_5xx - obs["baseline_other_5xx"]

            start_roster = obs["start_roster"]
            start_paths = {path for path, _seq in start_roster}
            swaps = obs["roster_swaps"]

            # Every series that was active when the window opened OR was born
            # while it was open = every path that was watched at some point.
            candidate_seqs = [seq for _path, seq in start_roster]
            for series in self._series.values():
                if (
                    series.born_generation > obs["start_generation"]
                    and series.seq not in candidate_seqs
                ):
                    candidate_seqs.append(series.seq)

            baseline_series = obs["baseline_series"]
            # Merge per-series segments back into per-path totals: a path
            # removed and re-added gets a fresh series, and its in-roster
            # segments are summed while its out-of-roster gap stays in other.
            per_path: dict[str, dict[str, Any]] = {}
            for seq in candidate_seqs:
                series = self._series[seq]
                base_req, base_5 = baseline_series.get(seq, (0, 0))
                seg_requests = series.requests - base_req
                seg_5xx = series.five_xx - base_5
                entry = per_path.get(series.path)
                if entry is None:
                    entry = {
                        "path": series.path,
                        "requests": 0,
                        "5xx": 0,
                        "segments": [],
                    }
                    per_path[series.path] = entry
                entry["requests"] += seg_requests
                entry["5xx"] += seg_5xx
                entry["segments"].append(
                    {
                        "seq": seq,
                        "born_generation": series.born_generation,
                        "closed_generation": series.closed_generation,
                        "requests": seg_requests,
                        "5xx": seg_5xx,
                    }
                )

            def path_order_key(path: str) -> tuple[int, int, str]:
                for index, (roster_path, _seq) in enumerate(start_roster):
                    if roster_path == path:
                        return (0, index, path)
                return (1, 0, path)

            routes: list[dict[str, Any]] = []
            watched_requests = 0
            watched_5xx = 0
            for path in sorted(per_path, key=path_order_key):
                entry = per_path[path]
                # "全程在名单内": on the roster at the start instant, backed
                # by exactly one series (never removed -> no second segment),
                # and that series is still active at the end instant.  A path
                # added mid-window, removed without re-add, or re-added after
                # removal only covered part of the window.
                only_seq = (
                    entry["segments"][0]["seq"]
                    if len(entry["segments"]) == 1
                    else None
                )
                full_window = (
                    path in start_paths
                    and only_seq is not None
                    and self._series[only_seq].active
                )
                entry["full_window"] = full_window
                entry["coverage"] = (
                    "全程在名单内" if full_window else "仅部分时段在名单内"
                )
                watched_requests += entry["requests"]
                watched_5xx += entry["5xx"]
                routes.append(entry)

            reconciles = (
                watched_requests + other_requests == site_requests
                and watched_5xx + other_5xx == site_5xx
            )

            result = {
                "id": obs["id"],
                "state": "finished",
                "started_at": obs["started_at"],
                "ended_at": ended_at,
                "start_generation": obs["start_generation"],
                "end_generation": self._generation,
                "roster_swaps": len(swaps),
                "roster_swap_generations": list(swaps),
                "repeat_starts": obs["repeat_starts"],
                "site": {
                    "requests": site_requests,
                    "5xx": site_5xx,
                },
                "routes": routes,
                "other": {
                    "path": OTHER_ROUTE,
                    "seq": OTHER_SEQ,
                    "requests": other_requests,
                    "5xx": other_5xx,
                },
                "reconciles": reconciles,
            }
            self._last_observation = result
            self._observation = None
            return {
                "ok": True,
                "observation_state": "finished",
                "active": None,
                "last_result": result,
            }

    def observation_status(self) -> dict[str, Any]:
        with self._lock:
            return self.observation_status_locked()

    def observation_status_locked(self) -> dict[str, Any]:
        active = None
        if self._observation is not None:
            active = {
                "id": self._observation["id"],
                "state": "active",
                "started_at": self._observation["started_at"],
                "start_generation": self._observation["start_generation"],
                "current_generation": self._generation,
                "roster_swaps": len(self._observation["roster_swaps"]),
                "repeat_starts": self._observation["repeat_starts"],
                "start_roster": [
                    {"path": path, "seq": seq}
                    for path, seq in self._observation["start_roster"]
                ],
            }
        state_text = "active" if active is not None else "idle"
        return {
            "ok": True,
            "observation_state": state_text,
            "active": active,
            "last_result": self._last_observation,
        }

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def snapshot(self) -> Snapshot:
        """Copy roster + counters at one instant (used by /metrics)."""
        with self._lock:
            self._snapshot_counter += 1
            snapshot_id = f"snap-{self._snapshot_counter}"
            captured_ts = time.time()
            routes = tuple(
                RoutePoint(
                    path=path,
                    seq=seq,
                    requests=self._series[seq].requests,
                    five_xx=self._series[seq].five_xx,
                )
                for path, seq in self._roster
            )
            return Snapshot(
                snapshot_id=snapshot_id,
                captured_ts=captured_ts,
                captured_at=datetime.fromtimestamp(
                    captured_ts, tz=timezone.utc
                ).isoformat(),
                generation=self._generation,
                roster=tuple(self._roster),
                site_requests=self._site_requests,
                site_5xx=self._site_5xx,
                other_requests=self._other_requests,
                other_5xx=self._other_5xx,
                routes=routes,
            )

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_locked()

    def _state_locked(self) -> dict[str, Any]:
        roster = []
        for path, seq in self._roster:
            series = self._series[seq]
            roster.append(
                {
                    "path": path,
                    "seq": seq,
                    "requests": series.requests,
                    "5xx": series.five_xx,
                    "born_generation": series.born_generation,
                }
            )
        return {
            "ok": True,
            "server_time": datetime.now(timezone.utc).isoformat(),
            "max_roster_paths": MAX_ROSTER_PATHS,
            "roster_generation": self._generation,
            "roster_size": len(self._roster),
            "roster": roster,
            "other": {
                "path": OTHER_ROUTE,
                "seq": OTHER_SEQ,
                "requests": self._other_requests,
                "5xx": self._other_5xx,
            },
            "site": {
                "requests": self._site_requests,
                "5xx": self._site_5xx,
            },
            "ledger": {
                "batches": self._batches,
                "events": self._events,
                "series": [
                    self._series[seq].to_dict()
                    for seq in sorted(self._series)
                ],
            },
        }
