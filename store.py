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
            return self._state_locked()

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
