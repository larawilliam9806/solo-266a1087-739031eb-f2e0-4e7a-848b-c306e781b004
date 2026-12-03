#!/usr/bin/env python3
"""End-to-end self-check for the gateway route-metrics service.

Runs against a LIVE server (default http://127.0.0.1:8000) over real HTTP,
including the server-side real /metrics scraper.  Standard library only;
uses prometheus_client's parser when it is importable for extra checks.

Usage:
    python3 tests/selfcheck.py [--base-url http://127.0.0.1:8000]

Exit code 0 = every assertion passed.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from prometheus_client.parser import text_string_to_metric_families

    HAVE_PARSER = True
except Exception:
    HAVE_PARSER = False

PASS_COUNT = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} :: {detail}")
        print(f"  FAIL  {name}  {detail}")


def http_request(method: str, url: str, body=None, raw: bytes | None = None,
                 headers: dict | None = None, timeout: float = 10.0):
    """Return (status_code, json_or_None, text, response_headers)."""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if raw is not None:
        data = raw
        hdrs.setdefault("Content-Type", "application/json")
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k: v for k, v in resp.headers.items()}
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        resp_headers = {k: v for k, v in (exc.headers or {}).items()}
        status = exc.code
    parsed = None
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
    return status, parsed, text, resp_headers


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def get(self, path: str):
        return http_request("GET", f"{self.base}{path}")

    def post(self, path: str, body=None, raw=None):
        return http_request("POST", f"{self.base}{path}", body=body, raw=raw)


def parse_metrics(text: str):
    samples = []
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            samples.append((sample.name, dict(sample.labels), sample.value))
    return samples


def find_sample(samples, name, **labels):
    for sname, labs, value in samples:
        if sname == name and all(labs.get(k) == v for k, v in labels.items()):
            return value
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    args = parser.parse_args()
    cli = Client(args.base_url)
    print(f"== selfcheck against {cli.base} (prom parser: {HAVE_PARSER}) ==")

    # Wait for health.
    healthy = False
    for _ in range(50):
        status, data, _, _ = cli.get("/api/health")
        if status == 200 and data and data.get("ok"):
            healthy = True
            break
        time.sleep(0.2)
    check("GET /api/health 200", healthy)
    if not healthy:
        print("server not reachable; aborting")
        return 2

    status, page, html, _ = cli.get("/")
    check("GET / serves dashboard", status == 200 and "网关路由指标台" in html,
          f"status={status}")
    status, _, js, _ = cli.get("/static/app.js")
    check("GET /static/app.js 200", status == 200 and "scrape" in js, f"status={status}")

    prefix = f"/selfcheck-{os.getpid()}-{int(time.time() * 1000)}"
    A = f"{prefix}/orders"
    B = f"{prefix}/pay"
    C = f"{prefix}/users"
    X = f"{prefix}/unknown"

    # Baseline (server may be fresh; delta-based assertions stay valid).
    _, base_state, _, _ = cli.get("/api/state")
    base_site_req = base_state["site"]["requests"]
    base_site_5 = base_state["site"]["5xx"]
    base_other_req = base_state["other"]["requests"]
    base_other_5 = base_state["other"]["5xx"]
    base_gen = base_state["roster_generation"]

    # ------------------------------------------------------------------ #
    print("\n[1] first roster: [A, B]")
    status, data, _, _ = cli.post("/api/roster", {"paths": [A, B]})
    check("roster submit 200", status == 200 and data.get("ok"), f"status={status} body={data}")
    gen1 = data["roster_generation"]
    check("generation incremented by exactly 1", gen1 == base_gen + 1, f"gen={gen1} base={base_gen}")
    seq_a1 = next(e["seq"] for e in data["roster"] if e["path"] == A)
    seq_b1 = next(e["seq"] for e in data["roster"] if e["path"] == B)
    check("two entries with distinct seqs", seq_a1 != seq_b1 and len(data["roster"]) == 2)

    # ------------------------------------------------------------------ #
    print("\n[2] batch 1 booked under roster gen1")
    b1 = [
        {"path": A, "status": 200},
        {"path": A, "status": 500},
        {"path": B, "status": 503},
        {"path": X, "status": 404},
        {"path": X, "status": 201},
    ]
    status, data, _, _ = cli.post("/api/report", {"events": b1})
    check("batch1 accepted 5", status == 200 and data.get("accepted") == 5, str(data)[:300])
    check("batch1 booked at gen1 (same roster)", data.get("roster_generation") == gen1,
          f"got {data.get('roster_generation')}")
    attr = {(a["path"], a["seq"]): a for a in data["attribution"]}
    check("A attribution delta +2 req / +1 5xx",
          attr.get((A, seq_a1), {}).get("requests") == 2
          and attr.get((A, seq_a1), {}).get("5xx") == 1, str(attr))
    check("B attribution delta +1 / +1",
          attr.get((B, seq_b1), {}).get("requests") == 1
          and attr.get((B, seq_b1), {}).get("5xx") == 1, str(attr))
    check("X -> other delta +2 / 0",
          attr.get(("__other__", 0), {}).get("requests") == 2
          and attr.get(("__other__", 0), {}).get("5xx") == 0, str(attr))

    _, st, _, _ = cli.get("/api/state")
    check("site requests +5", st["site"]["requests"] == base_site_req + 5,
          f"{st['site']['requests']} vs {base_site_req + 5}")
    check("site 5xx +2", st["site"]["5xx"] == base_site_5 + 2,
          f"{st['site']['5xx']} vs {base_site_5 + 2}")
    ra = next(e for e in st["roster"] if e["path"] == A)
    rb = next(e for e in st["roster"] if e["path"] == B)
    check("A series counts 2/1", (ra["requests"], ra["5xx"]) == (2, 1), str(ra))
    check("B series counts 1/1", (rb["requests"], rb["5xx"]) == (1, 1), str(rb))
    check("other counts +2/0",
          (st["other"]["requests"], st["other"]["5xx"]) == (base_other_req + 2, base_other_5))

    # ------------------------------------------------------------------ #
    print("\n[3] batch 2 same roster")
    b2 = [{"path": A, "status": 502}, {"path": B, "status": 200}, {"path": X, "status": 500}]
    status, data, _, _ = cli.post("/api/report", b2)  # bare array accepted
    check("bare-array batch accepted", status == 200 and data.get("accepted") == 3, str(data)[:200])
    _, st, _, _ = cli.get("/api/state")
    ra = next(e for e in st["roster"] if e["path"] == A)
    rb = next(e for e in st["roster"] if e["path"] == B)
    check("A accumulated to 3/2", (ra["requests"], ra["5xx"]) == (3, 2), str(ra))
    check("B accumulated to 2/1", (rb["requests"], rb["5xx"]) == (2, 1), str(rb))
    check("other accumulated to +3/1 vs baseline",
          (st["other"]["requests"], st["other"]["5xx"]) ==
          (base_other_req + 3, base_other_5 + 1), str(st["other"]))
    check("site totals after 8 events: +8/+4",
          (st["site"]["requests"], st["site"]["5xx"]) ==
          (base_site_req + 8, base_site_5 + 4), str(st["site"]))

    # ------------------------------------------------------------------ #
    print("\n[4] roster swap [A, C]: A continues, C starts at zero")
    status, data, _, _ = cli.post("/api/roster", [A, C])
    check("roster swap 200", status == 200 and data.get("ok"), str(data)[:200])
    gen2 = data["roster_generation"]
    check("generation +1", gen2 == gen1 + 1)
    entries = {e["path"]: e for e in data["roster"]}
    check("A keeps SAME seq (counts continue)", entries[A]["seq"] == seq_a1,
          f"{entries[A]['seq']} vs {seq_a1}")
    seq_c1 = entries[C]["seq"]
    check("C gets a brand-new higher seq", seq_c1 > seq_a1 and seq_c1 > seq_b1,
          f"seq_c={seq_c1} a={seq_a1} b={seq_b1}")
    check("C starts at zero", entries[C]["requests"] == 0 and entries[C]["5xx"] == 0,
          str(entries[C]))
    check("B removed from active roster", all(e["path"] != B for e in data["roster"]))
    check("A counts survived swap (3/2)",
          (entries[A]["requests"], entries[A]["5xx"]) == (3, 2), str(entries[A]))

    print("\n[5] batch 3: B now unlisted -> other; C and A booked")
    b3 = [{"path": B, "status": 200}, {"path": C, "status": 500}, {"path": A, "status": 200}]
    status, data, _, _ = cli.post("/api/report", {"events": b3})
    check("batch3 accepted", status == 200 and data["accepted"] == 3, str(data)[:200])
    attr = {(a["path"], a["seq"]): a for a in data["attribution"]}
    check("B (removed) now books to other +1/0",
          attr.get(("__other__", 0), {}).get("requests") == 1
          and attr.get(("__other__", 0), {}).get("5xx") == 0, str(attr))
    check("C new seq gets +1/1",
          attr.get((C, seq_c1), {}).get("requests") == 1
          and attr.get((C, seq_c1), {}).get("5xx") == 1, str(attr))
    check("A continuing seq gets +1/0",
          attr.get((A, seq_a1), {}).get("requests") == 1
          and attr.get((A, seq_a1), {}).get("5xx") == 0, str(attr))
    _, st, _, _ = cli.get("/api/state")
    check("A now 4/2 (continued accumulation)",
          (next(e for e in st["roster"] if e["path"] == A)["requests"],
           next(e for e in st["roster"] if e["path"] == A)["5xx"]) == (4, 2))
    check("C now 1/1",
          (next(e for e in st["roster"] if e["path"] == C)["requests"],
           next(e for e in st["roster"] if e["path"] == C)["5xx"]) == (1, 1))
    check("other cumulative +4/1 vs baseline",
          (st["other"]["requests"], st["other"]["5xx"]) ==
          (base_other_req + 4, base_other_5 + 1), str(st["other"]))
    check("site after 11 events +11/+5",
          (st["site"]["requests"], st["site"]["5xx"]) ==
          (base_site_req + 11, base_site_5 + 5), str(st["site"]))

    # ------------------------------------------------------------------ #
    print("\n[6] clear roster, then re-add A -> distinguishable new sequence")
    status, data, _, _ = cli.post("/api/roster", [])
    check("empty roster accepted", status == 200 and data["roster_size"] == 0, str(data)[:160])
    gen3 = data["roster_generation"]
    status, data, _, _ = cli.post("/api/roster", {"paths": [A]})
    check("re-add A accepted", status == 200 and data.get("ok"), str(data)[:200])
    gen4 = data["roster_generation"]
    seq_a2 = data["roster"][0]["seq"]
    check("re-added A gets NEW seq > old", seq_a2 > seq_a1, f"new={seq_a2} old={seq_a1}")
    check("new A series starts at zero",
          data["roster"][0]["requests"] == 0 and data["roster"][0]["5xx"] == 0)
    _, st, _, _ = cli.get("/api/state")
    old_series = next(s for s in st["ledger"]["series"] if s["seq"] == seq_a1)
    new_series = next(s for s in st["ledger"]["series"] if s["seq"] == seq_a2)
    check("old A seq retained with 4/2 and closed",
          (old_series["requests"], old_series["5xx"], old_series["active"]) == (4, 2, False),
          str(old_series))
    check("new A seq active at 0/0",
          (new_series["requests"], new_series["5xx"], new_series["active"]) == (0, 0, True),
          str(new_series))

    status, data, _, _ = cli.post("/api/report", {"events": [{"path": A, "status": 500}]})
    check("report to re-added A uses new seq",
          data["attribution"][0]["seq"] == seq_a2
          and data["attribution"][0]["5xx"] == 1, str(data["attribution"]))
    _, st, _, _ = cli.get("/api/state")
    new_series = next(s for s in st["ledger"]["series"] if s["seq"] == seq_a2)
    old_series = next(s for s in st["ledger"]["series"] if s["seq"] == seq_a1)
    check("new seq now 1/1; old seq untouched 4/2",
          (new_series["requests"], new_series["5xx"]) == (1, 1)
          and (old_series["requests"], old_series["5xx"]) == (4, 2),
          f"new={new_series} old={old_series}")
    final_site_req = base_site_req + 12
    final_site_5 = base_site_5 + 6
    check("site totals after 12 events +12/+6",
          (st["site"]["requests"], st["site"]["5xx"]) ==
          (final_site_req, final_site_5), str(st["site"]))
    current_gen = st["roster_generation"]

    # ------------------------------------------------------------------ #
    print("\n[7] over-limit / invalid roster -> whole-table rejection")
    too_many = [f"{prefix}/p{i}" for i in range(21)]
    status, data, _, _ = cli.post("/api/roster", {"paths": too_many})
    check("21 paths -> 400", status == 400 and data.get("rejected") is True,
          f"status={status}")
    check("error mentions max 20", "20" in (data.get("error") or ""), data.get("error", ""))
    check("rejection payload carries current roster",
          data.get("current", {}).get("roster_generation") == current_gen
          and [e["path"] for e in data["current"]["roster"]] == [A],
          str(data.get("current", {}).get("roster"))[:200])
    _, st_after, _, _ = cli.get("/api/state")
    check("roster unchanged after over-limit",
          st_after["roster_generation"] == current_gen
          and [e["path"] for e in st_after["roster"]] == [A]
          and st_after["roster"][0]["seq"] == seq_a2)

    for label, bad in [("duplicate", [A, A]), ("non-string", [123]),
                       ("empty-string", [""]), ("wrong-type", "not-a-list")]:
        status, data, _, _ = cli.post("/api/roster", {"paths": bad} if not isinstance(bad, str) else bad)
        check(f"invalid roster rejected: {label}", status == 400 and not data.get("ok"),
              f"status={status} data={str(data)[:160]}")
    _, st_after, _, _ = cli.get("/api/state")
    check("roster still unchanged after invalid submissions",
          st_after["roster_generation"] == current_gen
          and [e["path"] for e in st_after["roster"]] == [A])

    print("\n[8] invalid batch rejected atomically")
    before = cli.get("/api/state")[1]["site"]
    status, data, _, _ = cli.post("/api/report", {"events": [{"path": A, "status": 999}]})
    check("status 999 -> 400", status == 400 and not data.get("ok"), str(data)[:160])
    status, data, _, _ = cli.post("/api/report", {"events": [{"path": A}]})
    check("missing status -> 400", status == 400, str(data)[:160])
    status, data, _, _ = cli.post("/api/report", {"events": [{"path": "x", "status": True}]})
    check("bool status -> 400", status == 400, str(data)[:160])
    after = cli.get("/api/state")[1]["site"]
    check("no counters changed by rejected batches", before == after, f"before={before} after={after}")

    # Malformed JSON body.
    status, data, _, _ = cli.post("/api/report", raw=b"{not json")
    check("malformed JSON -> 400", status == 400, f"status={status}")

    # ------------------------------------------------------------------ #
    print("\n[9] /metrics exposition is a consistent snapshot")
    status, _metrics_json, metrics_text, mheaders = cli.get("/metrics")
    check("/metrics 200", status == 200, f"status={status}")
    check("content type prometheus", "text/plain" in mheaders.get("Content-Type", "")
          and "version=0.0.4" in mheaders.get("Content-Type", ""),
          mheaders.get("Content-Type", ""))
    snap_id = mheaders.get("X-Snapshot-Id")
    check("snapshot headers present", bool(snap_id) and mheaders.get("X-Roster-Generation") == str(current_gen),
          f"{mheaders.get('X-Snapshot-Id')} gen={mheaders.get('X-Roster-Generation')}")

    def value_line(name, labels=None):
        pattern = re.escape(name)
        if labels:
            lbl = ",".join(f'{k}="{v}"' for k, v in labels.items())
            pattern += r"\{" + re.escape(lbl).replace(r"\=", "=") + r"\}\s+(\d+(?:\.\d+)?)"
        else:
            pattern += r"\s+(\d+(?:\.\d+)?)"
        match = re.search(r"^" + pattern + r"\s*$", metrics_text, re.MULTILINE)
        return float(match.group(1)) if match else None

    check("site requests line == state",
          value_line("gateway_site_requests_total") == final_site_req,
          f"line={value_line('gateway_site_requests_total')} expected={final_site_req}")
    check("site 5xx line == state",
          value_line("gateway_site_5xx_total") == final_site_5,
          f"line={value_line('gateway_site_5xx_total')} expected={final_site_5}")
    check("current A new-seq line present with 1",
          value_line("gateway_route_requests_total",
                     {"route": A, "route_seq": str(seq_a2)}) == 1,
          "new A series line missing/wrong")
    check("current A new-seq 5xx line present with 1",
          value_line("gateway_route_5xx_total",
                     {"route": A, "route_seq": str(seq_a2)}) == 1,
          "new A 5xx line missing/wrong")
    other_expected = base_other_req + 4
    check("__other__ seq0 line present",
          value_line("gateway_route_requests_total",
                     {"route": "__other__", "route_seq": "0"}) == other_expected,
          f"other line={value_line('gateway_route_requests_total', {'route': '__other__', 'route_seq': '0'})} expected={other_expected}")
    check("retired A old seq not exported",
          value_line("gateway_route_requests_total",
                     {"route": A, "route_seq": str(seq_a1)}) is None,
          "old seq should not be in current roster export")
    check("retired B/C paths not exported",
          value_line("gateway_route_requests_total", {"route": B, "route_seq": str(seq_b1)}) is None
          and value_line("gateway_route_requests_total", {"route": C, "route_seq": str(seq_c1)}) is None,
          "retired routes must leave the detail export")
    check("roster_generation gauge == current",
          value_line("gateway_roster_generation") == current_gen,
          str(value_line("gateway_roster_generation")))
    check("roster_size gauge == 1", value_line("gateway_roster_size") == 1)
    check("HELP/TYPE headers emitted",
          "# TYPE gateway_site_requests_total counter" in metrics_text
          and "# TYPE gateway_route_requests_total counter" in metrics_text)

    if HAVE_PARSER:
        samples = parse_metrics(metrics_text)
        check("prometheus parser: site sample",
              find_sample(samples, "gateway_site_requests_total") == final_site_req)
        check("prometheus parser: A seq label",
              find_sample(samples, "gateway_route_requests_total",
                          route=A, route_seq=str(seq_a2)) == 1)
        gen_sample = find_sample(samples, "gateway_roster_generation")
        check("parser generation matches header", gen_sample == current_gen, str(gen_sample))
    else:
        print("  (prometheus_client not importable; parser checks skipped)")

    # ------------------------------------------------------------------ #
    print("\n[10] one-shot real scrape captures the same snapshot")
    status, data, _, _ = cli.post("/api/scrape/once")
    check("scrape/once HTTP 200", status == 200 and data.get("ok"), str(data)[:200])
    result = data["result"]
    check("scrape result ok & real HTTP 200", result.get("ok") is True
          and result.get("http_status") == 200, result.get("error", ""))
    check("scrape recorded snapshot id", bool(result.get("snapshot_id")))
    parsed = result["parsed"]
    _, state_now, _, _ = cli.get("/api/state")
    check("scraped site counts equal state at quiescent point",
          parsed["site_requests"] == state_now["site"]["requests"]
          and parsed["site_5xx"] == state_now["site"]["5xx"],
          f"scraped={parsed['site_requests']}/{parsed['site_5xx']} state="
          f"{state_now['site']['requests']}/{state_now['site']['5xx']}")
    scraped_a = next((r for r in parsed["routes"] if r["route"] == A and r["route_seq"] == seq_a2), None)
    check("scraped roster contains A new seq with paired 5xx",
          scraped_a is not None and scraped_a["requests"] == 1 and scraped_a["5xx"] == 1,
          str(scraped_a))
    check("scrape raw body equals a fresh /metrics shape (parseable)",
          "gateway_site_requests_total" in result.get("raw", ""))

    # ------------------------------------------------------------------ #
    print("\n[11] background scrape start / pause")
    status, data, _, _ = cli.post("/api/scrape/start", {"interval": 0.5})
    check("start returns running", status == 200 and data.get("state") == "running", str(data)[:200])
    deadline = time.time() + 6
    latest_id = None
    while time.time() < deadline:
        _, st, _, _ = cli.get("/api/scrape/status")
        if st.get("latest") and st["latest"]["id"] >= result["id"] + 2:
            latest_id = st["latest"]["id"]
            break
        time.sleep(0.15)
    check("background loop produced fresh scrapes", latest_id is not None, f"latest={latest_id}")

    status, data, _, _ = cli.post("/api/scrape/pause")
    check("pause returns paused", status == 200 and data.get("state") == "paused", str(data)[:200])
    _, st_paused, _, _ = cli.get("/api/scrape/status")
    frozen_id = st_paused["latest"]["id"]
    time.sleep(1.4)  # > 2 intervals; no new scrape may appear after pause
    _, st_after_pause, _, _ = cli.get("/api/scrape/status")
    check("no scrape after pause (snapshot frozen)",
          st_after_pause["state"] == "paused" and st_after_pause["latest"]["id"] == frozen_id,
          f"frozen={frozen_id} now={st_after_pause['latest']['id']} state={st_after_pause['state']}")

    # ------------------------------------------------------------------ #
    print("\n[12] concurrency: reporting + roster swaps while scraping")
    cli.post("/api/scrape/start", {"interval": 0.2})  # resume fast loop
    stop_at = time.time() + 4.0
    errors: list[str] = []
    metric_docs: list[dict] = []
    lock = threading.Lock()
    rng = random.Random(42)
    churn_paths = [A, C, f"{prefix}/dyn1", f"{prefix}/dyn2", X]
    roster_modes = [
        [A],
        [A, C],
        [f"{prefix}/dyn1"],
        [A, f"{prefix}/dyn1", f"{prefix}/dyn2"],
        [C, f"{prefix}/dyn2"],
        [],
    ]

    def reporter():
        while time.time() < stop_at:
            events = []
            for _ in range(rng.randint(1, 5)):
                p = rng.choice(churn_paths)
                s = rng.choice([200, 200, 201, 404, 500, 502, 503])
                events.append({"path": p, "status": s})
            status, data, _, _ = cli.post("/api/report", {"events": events})
            if status != 200 or not data.get("ok"):
                with lock:
                    errors.append(f"report {status}: {str(data)[:120]}")
            time.sleep(0.01)

    def roster_changer():
        i = 0
        while time.time() < stop_at:
            mode = roster_modes[i % len(roster_modes)]
            i += 1
            status, data, _, _ = cli.post("/api/roster", {"paths": mode})
            if status != 200 or not data.get("ok"):
                with lock:
                    errors.append(f"roster {status}: {str(data)[:120]}")
            time.sleep(0.05)

    def metrics_hammer():
        while time.time() < stop_at:
            status, _metrics_json, text, headers = cli.get("/metrics")
            if status != 200:
                with lock:
                    errors.append(f"metrics status {status}")
                continue
            gen_header = headers.get("X-Roster-Generation")
            try:
                if HAVE_PARSER:
                    samples = parse_metrics(text)
                    gen_sample = find_sample(samples, "gateway_roster_generation")
                    with lock:
                        metric_docs.append({"gen_header": gen_header, "gen_sample": gen_sample})
            except Exception as exc:  # parser must never choke on our output
                with lock:
                    errors.append(f"parse: {type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(reporter), pool.submit(roster_changer), pool.submit(metrics_hammer)]
        for f in futs:
            f.result()

    cli.post("/api/scrape/pause")
    check("concurrent writers produced no API errors", not errors,
          "; ".join(errors[:5]))
    check("metrics hammer captured many consistent docs", len(metric_docs) > 20,
          f"docs={len(metric_docs)}")
    mismatches = [d for d in metric_docs
                 if d["gen_sample"] is None
                 or float(d["gen_sample"]) != float(d["gen_header"])]
    check("each /metrics doc: header gen == body gen (single snapshot)",
          not mismatches, f"mismatches={len(mismatches)} e.g. {mismatches[:2]}")

    # Inspect every captured scrape record for paired route samples.
    _, st_sc, _, _ = cli.get("/api/scrape/status")
    bad_captures = []
    checked_captures = 0
    for summary in st_sc.get("history", []):
        rid = summary["id"]
        status, data, _, _ = cli.get(f"/api/scrape/results/{rid}")
        if status != 200:
            bad_captures.append(f"result {rid} fetch {status}")
            continue
        result = data["result"]
        if not result.get("ok"):
            continue
        checked_captures += 1
        parsed = result["parsed"]
        if any(r.get("5xx") is None for r in parsed["routes"]):
            bad_captures.append(f"capture {rid} unpaired route samples")
        if parsed.get("roster_generation") is None or result.get("roster_generation_header") is None \
                or int(parsed["roster_generation"]) != int(result["roster_generation_header"]):
            bad_captures.append(f"capture {rid} gen mismatch")
    check("captured scrapes internally consistent", not bad_captures and checked_captures > 0,
          f"checked={checked_captures} bad={bad_captures[:3]}")

    # Quiescent final cross-check.
    status, data, _, _ = cli.post("/api/scrape/once")
    _, st_final, _, _ = cli.get("/api/state")
    rp = data["result"]["parsed"]
    check("final scrape matches final state",
          rp["site_requests"] == st_final["site"]["requests"]
          and rp["site_5xx"] == st_final["site"]["5xx"],
          f"scrape={rp['site_requests']}/{rp['site_5xx']} "
          f"state={st_final['site']['requests']}/{st_final['site']['5xx']}")

    # Leave the scraper paused and report.
    cli.post("/api/scrape/pause")

    # ------------------------------------------------------------------ #
    print("\n[13] observation window: start/end, roster churn, frozen result")
    OP, OQ, OR, OX = (f"{prefix}/obs-{n}" for n in ("p", "q", "r", "x"))

    # Ending with no open window is a 409, state stays idle.
    status, obs_idle, _, _ = cli.get("/api/observation/status")
    check("observation status reachable", status == 200 and obs_idle.get("ok"), str(obs_idle)[:160])
    status, data, _, _ = cli.post("/api/observation/end")
    check("end with no window -> 409", status == 409 and not data.get("ok"), f"status={status}")

    # Open a window on roster [OP, OQ]; a repeated start keeps the same start.
    cli.post("/api/roster", {"paths": [OP, OQ]})
    status, data, _, _ = cli.post("/api/observation/start")
    check("observation start 200 active",
          status == 200 and data.get("observation_state") == "active" and data["active"],
          str(data)[:160])
    obs_id = data["active"]["id"]
    obs_start_gen = data["active"]["start_generation"]
    first_started_at = data["active"]["started_at"]
    status, data, _, _ = cli.post("/api/observation/start")
    check("repeat start preserves original baseline",
          data["active"]["id"] == obs_id
          and data["active"]["started_at"] == first_started_at
          and data["active"]["repeat_starts"] == 1, str(data["active"]))

    # Traffic on both watched paths plus one unwatched path.
    cli.post("/api/report", {"events": [
        {"path": OP, "status": 200}, {"path": OP, "status": 500},
        {"path": OQ, "status": 200}, {"path": OX, "status": 503},
    ]})
    # Remove OQ (OP, OR added): OQ gap traffic -> other; OR never gets a request.
    cli.post("/api/roster", {"paths": [OP, OR]})
    cli.post("/api/report", {"events": [{"path": OQ, "status": 502}]})
    # Re-add OQ with a fresh sequence; its in-roster segments must be summed.
    cli.post("/api/roster", {"paths": [OP, OQ]})
    cli.post("/api/report", {"events": [{"path": OQ, "status": 200}]})

    status, data, _, _ = cli.post("/api/observation/end")
    check("observation end 200 finished",
          status == 200 and data.get("observation_state") == "finished", str(data)[:160])
    ob = data["last_result"]
    check("observation id and two swaps recorded",
          ob["id"] == obs_id and ob["roster_swaps"] == 2
          and len(ob["roster_swap_generations"]) == 2, str(ob)[:200])
    check("observation site deltas 6/3",
          (ob["site"]["requests"], ob["site"]["5xx"]) == (6, 3), str(ob["site"]))
    check("observation other holds gap + unwatched: 2/2",
          (ob["other"]["requests"], ob["other"]["5xx"]) == (2, 2), str(ob["other"]))
    obs_routes = {r["path"]: r for r in ob["routes"]}
    check("all watched paths listed incl. zero-request OR",
          set(obs_routes) == {OP, OQ, OR}, str(sorted(obs_routes)))
    check("OP full-window 2/1",
          (obs_routes[OP]["requests"], obs_routes[OP]["5xx"],
           obs_routes[OP]["full_window"]) == (2, 1, True), str(obs_routes[OP]))
    check("OQ segments summed 2/0, partial, two segments",
          (obs_routes[OQ]["requests"], obs_routes[OQ]["5xx"],
           obs_routes[OQ]["full_window"]) == (2, 0, False)
          and len(obs_routes[OQ]["segments"]) == 2, str(obs_routes[OQ]))
    check("OR zero requests still listed, partial",
          (obs_routes[OR]["requests"], obs_routes[OR]["5xx"],
           obs_routes[OR]["full_window"]) == (0, 0, False), str(obs_routes[OR]))
    check("observation reconciles watched + other == site", ob["reconciles"] is True)

    # The finished result is frozen against later reports and roster swaps.
    cli.post("/api/report", {"events": [{"path": OP, "status": 500}] * 4})
    cli.post("/api/roster", {"paths": [OP, OQ, OR]})
    status, st_obs, _, _ = cli.get("/api/observation/status")
    check("idle after end, last result retained",
          st_obs["observation_state"] == "idle"
          and st_obs["last_result"]["id"] == obs_id, str(st_obs)[:160])
    frozen = st_obs["last_result"]
    check("frozen result not rewritten by later writes",
          (frozen["site"]["requests"], frozen["site"]["5xx"]) == (6, 3)
          and (frozen["other"]["requests"], frozen["other"]["5xx"]) == (2, 2)
          and len(frozen["routes"]) == 3, str(frozen)[:200])

    # A second window computes fresh, independent deltas (baseline model).
    status, data, _, _ = cli.post("/api/observation/start")
    obs2 = data["active"]["id"]
    check("second window gets a new id", obs2 > obs_id, f"{obs2} vs {obs_id}")
    cli.post("/api/report", {"events": [
        {"path": OP, "status": 200}, {"path": OP, "status": 200},
        {"path": OQ, "status": 500},
    ]})
    status, data, _, _ = cli.post("/api/observation/end")
    ob2 = data["last_result"]
    check("second window deltas independent: 3/1, other 0/0",
          (ob2["site"]["requests"], ob2["site"]["5xx"]) == (3, 1)
          and (ob2["other"]["requests"], ob2["other"]["5xx"]) == (0, 0), str(ob2)[:200])
    check("second window reconciles", ob2["reconciles"] is True)
    status, data, _, _ = cli.post("/api/observation/end")
    check("double end -> 409", status == 409, f"status={status}")

    print("\n" + "=" * 64)
    print(f"selfcheck result: {PASS_COUNT} passed, {len(FAILURES)} failed "
          f"(parser={HAVE_PARSER})")
    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
