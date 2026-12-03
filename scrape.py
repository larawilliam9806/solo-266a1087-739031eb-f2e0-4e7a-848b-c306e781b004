"""Real /metrics scrape controller with start / pause / one-shot.

A scrape is a genuine HTTP GET to the Flask ``/metrics`` URL (default: the
app's own loopback address).  The server renders one snapshot per response, so
the roster and all counts embedded in a captured document come from the same
point in time.  The manager only parses that single response body; it never
joins it with a second API read.

The background loop can be started and paused from the web UI / API.  While the
loop is running, reporting and roster swaps proceed normally; each iteration
independently captures a fresh consistent snapshot.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from typing import Any

try:  # prometheus-client is a declared dependency; keep import defensive.
    from prometheus_client.parser import text_string_to_metric_families

    HAVE_PROM_PARSER = True
except Exception:  # pragma: no cover - only for stripped-down environments
    HAVE_PROM_PARSER = False


def parse_exposition(raw: str) -> dict[str, Any]:
    """Parse the exposition body into the small summary the UI needs."""
    parsed: dict[str, Any] = {
        "parser_available": HAVE_PROM_PARSER,
        "site_requests": None,
        "site_5xx": None,
        "roster_generation": None,
        "roster_size": None,
        "snapshot_timestamp": None,
        "routes": [],
        "samples": [],
    }
    if not HAVE_PROM_PARSER:
        return parsed

    for family in text_string_to_metric_families(raw):
        for sample in family.samples:
            labels = dict(sample.labels)
            parsed["samples"].append(
                {"name": sample.name, "labels": labels, "value": sample.value}
            )
            if sample.name == "gateway_site_requests_total" and not labels:
                parsed["site_requests"] = sample.value
            elif sample.name == "gateway_site_5xx_total" and not labels:
                parsed["site_5xx"] = sample.value
            elif sample.name == "gateway_roster_generation":
                parsed["roster_generation"] = int(sample.value)
            elif sample.name == "gateway_roster_size":
                parsed["roster_size"] = int(sample.value)
            elif sample.name == "gateway_snapshot_timestamp_seconds":
                parsed["snapshot_timestamp"] = sample.value
            elif sample.name == "gateway_route_requests_total":
                parsed["routes"].append(
                    {
                        "route": labels.get("route"),
                        "route_seq": int(labels.get("route_seq", "0")),
                        "requests": sample.value,
                        "5xx": None,
                    }
                )
            elif sample.name == "gateway_route_5xx_total":
                for route in parsed["routes"]:
                    if (
                        route["route"] == labels.get("route")
                        and route["route_seq"]
                        == int(labels.get("route_seq", "0"))
                    ):
                        route["5xx"] = sample.value
    return parsed


def summarize_result(result: dict[str, Any]) -> dict[str, Any]:
    parsed = result.get("parsed") or {}
    return {
        "id": result["id"],
        "started_at": result["started_at"],
        "ok": result["ok"],
        "http_status": result.get("http_status"),
        "duration_ms": result.get("duration_ms"),
        "snapshot_id": result.get("snapshot_id"),
        "roster_generation": (
            parsed.get("roster_generation")
            if parsed.get("roster_generation") is not None
            else result.get("roster_generation_header")
        ),
        "roster_size": parsed.get("roster_size"),
        "site_requests": parsed.get("site_requests"),
        "site_5xx": parsed.get("site_5xx"),
        "routes": parsed.get("routes", []),
        "error": result.get("error"),
    }


class ScrapeManager:
    def __init__(self, url: str, interval: float = 2.0, timeout: float = 5.0):
        self.url = url
        self.interval = interval
        self.timeout = timeout
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._running = threading.Event()  # set => background loop may scrape
        self._seq = 0
        self.results: deque[dict[str, Any]] = deque(maxlen=30)
        self.latest: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # Control
    # ------------------------------------------------------------------ #

    def start(self, interval: float | int | None = None) -> dict[str, Any]:
        with self._lock:
            if interval is not None:
                interval_value = float(interval)
                if not 0.2 <= interval_value <= 300:
                    raise ValueError("抓取间隔需在 0.2 ~ 300 秒之间")
                self.interval = interval_value
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(
                    target=self._run_loop,
                    name="metrics-real-scraper",
                    daemon=True,
                )
                self._thread.start()
            self._running.set()
            return self.status_locked()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            self._running.clear()
            return self.status_locked()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self.status_locked()

    def status_locked(self) -> dict[str, Any]:
        thread_alive = self._thread is not None and self._thread.is_alive()
        if thread_alive and self._running.is_set():
            state = "running"
        elif thread_alive:
            state = "paused"
        elif self.latest is not None:
            state = "paused"  # one-shot / never started loop, last capture kept
        else:
            state = "idle"
        return {
            "state": state,
            "url": self.url,
            "interval": self.interval,
            "timeout": self.timeout,
            "thread_alive": thread_alive,
            "latest": self.latest,
            "history": [summarize_result(r) for r in reversed(self.results)],
        }

    def get_result(self, result_id: int) -> dict[str, Any] | None:
        with self._lock:
            for result in self.results:
                if result["id"] == result_id:
                    return result
        return None

    def history_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [summarize_result(result) for result in reversed(self.results)]

    def shutdown(self) -> None:
        self._stop.set()
        self._running.set()

    # ------------------------------------------------------------------ #
    # Background loop
    # ------------------------------------------------------------------ #

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            # Block here while paused; pause takes effect between scrapes.
            while not self._running.is_set():
                if self._stop.wait(0.2):
                    return
            try:
                self.scrape_once()
            except Exception as exc:  # defensive: loop must survive
                # scrape_once already records failures; this is a backstop.
                self._record_error(exc)
            if self._stop.wait(self.interval):
                return

    def _record_error(self, exc: Exception) -> None:
        with self._lock:
            self._seq += 1
            result = {
                "id": self._seq,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "url": self.url,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            self.latest = result
            self.results.append(result)

    # ------------------------------------------------------------------ #
    # One real scrape
    # ------------------------------------------------------------------ #

    def scrape_once(self) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            result_id = self._seq
        started_at = datetime.now(timezone.utc).isoformat()
        started_monotonic = time.monotonic()
        result: dict[str, Any] = {
            "id": result_id,
            "started_at": started_at,
            "url": self.url,
            "ok": False,
        }
        try:
            request = urllib.request.Request(
                self.url,
                headers={
                    "User-Agent": "gateway-metrics-scraper/1.0",
                    "Accept": "text/plain; version=0.0.4",
                },
            )
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status_code = getattr(response, "status", None) or response.getcode()
                raw = response.read().decode("utf-8", errors="replace")
                response_headers = {k: v for k, v in response.headers.items()}
            parsed = parse_exposition(raw)
            result.update(
                ok=True,
                http_status=status_code,
                duration_ms=round((time.monotonic() - started_monotonic) * 1000, 2),
                snapshot_id=response_headers.get("X-Snapshot-Id"),
                roster_generation_header=response_headers.get(
                    "X-Roster-Generation"
                ),
                snapshot_time_header=response_headers.get("X-Snapshot-Time"),
                raw=raw,
                parsed=parsed,
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            result.update(
                duration_ms=round((time.monotonic() - started_monotonic) * 1000, 2),
                error=f"{type(exc).__name__}: {exc}",
            )

        with self._lock:
            self.latest = result
            self.results.append(result)
        return result
