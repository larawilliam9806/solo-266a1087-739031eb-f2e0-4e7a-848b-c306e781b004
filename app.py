"""Flask application: Prometheus metrics exit + JSON API + dashboard.

Run locally (development):
    python app.py
Then open http://127.0.0.1:8000/

Docker Compose runs gunicorn with a SINGLE worker (in-memory ledger state).
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request, Response

from metrics_render import METRICS_CONTENT_TYPE, render_metrics
from scrape import ScrapeManager
from store import BatchError, MetricsStore, ObservationError, RosterError


def create_app() -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False  # Chinese error messages / paths stay readable
    # Generous ceiling: a max-size batch (10k events) is well under 8 MiB.
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    store = MetricsStore()

    port = int(os.environ.get("PORT", "8000"))
    default_scrape_url = f"http://127.0.0.1:{port}/metrics"
    scrape_url = os.environ.get("SCRAPE_BASE_URL", default_scrape_url)
    scrape_interval = float(os.environ.get("SCRAPE_INTERVAL", "2"))
    scraper = ScrapeManager(scrape_url, interval=scrape_interval)

    app.extensions["metrics_store"] = store
    app.extensions["scrape_manager"] = scraper

    # ------------------------------------------------------------------ #
    # Pages
    # ------------------------------------------------------------------ #

    @app.get("/")
    def index():
        return render_template("index.html")

    # ------------------------------------------------------------------ #
    # Operational endpoints
    # ------------------------------------------------------------------ #

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "gateway-route-metrics",
                "metrics_path": "/metrics",
                "scrape_url": scrape_url,
            }
        )

    @app.get("/api/state")
    def api_state():
        """Full ledger: site totals, current roster with seqs/counts, history."""
        return jsonify(store.state())

    @app.post("/api/report")
    def api_report():
        """Batch report path/status events.

        Accepted bodies:
          {"events": [{"path": "/a", "status": 200}, ...]}
          [{"path": "/a", "status": 200}, ...]
          {"path": "/a", "status": 200}
        """
        body = request.get_json(silent=True)
        if body is None:
            return jsonify(
                {"ok": False, "error": "请求体必须是 JSON（Content-Type: application/json）"}
            ), 400
        if isinstance(body, dict) and "events" in body:
            events = body["events"]
        else:
            events = body
        try:
            result = store.apply_batch(events)
        except BatchError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, **result})

    @app.post("/api/roster")
    def api_roster():
        """Replace the whole detail roster (max 20 paths, atomic reject).

        Accepted bodies:
          {"paths": ["/api/orders", "/api/pay"]}
          ["/api/orders", "/api/pay"]
        """
        body = request.get_json(silent=True)
        if body is None:
            return jsonify(
                {"ok": False, "error": "请求体必须是 JSON（Content-Type: application/json）"}
            ), 400
        if isinstance(body, dict) and "paths" in body:
            paths = body["paths"]
        else:
            paths = body
        try:
            state = store.set_roster(paths)
        except RosterError as exc:
            # Whole-table rejection: report the untouched current roster.
            return jsonify(
                {
                    "ok": False,
                    "rejected": True,
                    "error": str(exc),
                    "current": store.state(),
                }
            ), 400
        return jsonify({"ok": True, **state})

    # ------------------------------------------------------------------ #
    # Observation window (handover troubleshooting interval)
    # ------------------------------------------------------------------ #

    @app.get("/api/observation/status")
    def api_observation_status():
        """Active window info plus the frozen result of the last finished one."""
        return jsonify(store.observation_status())

    @app.post("/api/observation/start")
    def api_observation_start():
        """Open the single observation window.

        Calling this while a window is already open is idempotent: the
        original start point and its baseline are kept.
        """
        return jsonify(store.start_observation())

    @app.post("/api/observation/end")
    def api_observation_end():
        """Close the open window; the result is frozen and returned."""
        try:
            result = store.end_observation()
        except ObservationError as exc:
            # 409 Conflict: the requested transition is invalid in this state.
            return jsonify(
                {
                    "ok": False,
                    "error": str(exc),
                    "observation": store.observation_status(),
                }
            ), 409
        return jsonify(result)

    # ------------------------------------------------------------------ #
    # Real scrape control
    # ------------------------------------------------------------------ #

    @app.get("/api/scrape/status")
    def api_scrape_status():
        return jsonify({"ok": True, **scraper.status()})

    @app.post("/api/scrape/start")
    def api_scrape_start():
        data = request.get_json(silent=True) or {}
        try:
            status = scraper.start(data.get("interval"))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, **status})

    @app.post("/api/scrape/pause")
    def api_scrape_pause():
        return jsonify({"ok": True, **scraper.pause()})

    @app.post("/api/scrape/resume")
    def api_scrape_resume():
        # start() on an existing paused loop simply re-arms it.
        return jsonify({"ok": True, **scraper.start(None)})

    @app.post("/api/scrape/once")
    def api_scrape_once():
        """Perform one real HTTP scrape of /metrics right now."""
        result = scraper.scrape_once()
        return jsonify({"ok": True, "result": result})

    @app.get("/api/scrape/results")
    def api_scrape_results():
        return jsonify({"ok": True, "history": scraper.history_summaries()})

    @app.get("/api/scrape/results/<int:result_id>")
    def api_scrape_result_detail(result_id: int):
        result = scraper.get_result(result_id)
        if result is None:
            return jsonify({"ok": False, "error": f"未找到抓取记录 #{result_id}"}), 404
        return jsonify({"ok": True, "result": result})

    # ------------------------------------------------------------------ #
    # Prometheus metrics exit (one consistent snapshot per response)
    # ------------------------------------------------------------------ #

    @app.get("/metrics")
    def metrics():
        snapshot = store.snapshot()
        body = render_metrics(snapshot)
        response = Response(body, content_type=METRICS_CONTENT_TYPE)
        response.headers["X-Snapshot-Id"] = snapshot.snapshot_id
        response.headers["X-Roster-Generation"] = str(snapshot.generation)
        response.headers["X-Snapshot-Time"] = snapshot.captured_at
        return response

    # ------------------------------------------------------------------ #
    # Error handling
    # ------------------------------------------------------------------ #

    @app.errorhandler(404)
    def handle_404(_error):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": f"接口不存在: {request.path}"}), 404
        return Response("Not Found", status=404, mimetype="text/plain")

    @app.errorhandler(405)
    def handle_405(_error):
        if request.path.startswith("/api/"):
            return jsonify(
                {"ok": False, "error": f"方法 {request.method} 不允许"}
            ), 405
        return Response("Method Not Allowed", status=405, mimetype="text/plain")

    @app.errorhandler(413)
    def handle_413(_error):
        return jsonify(
            {"ok": False, "error": "请求体过大（上限 8 MiB），请分批上报"}
        ), 413

    return app


# Gunicorn target:  app:app  (single worker keeps the ledger in one process)
app = create_app()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
