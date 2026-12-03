"""Prometheus text exposition rendering for one immutable store snapshot.

The document is rendered directly from a single Snapshot so every sample shares
one point in time, with idiomatic integer counter values and correct label
escaping (paths may contain quotes/backslashes/newlines).
"""

from __future__ import annotations

from store import OTHER_ROUTE, OTHER_SEQ, Snapshot

METRICS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def escape_label_value(value: str) -> str:
    """Escape a Prometheus label value per the text exposition spec."""
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace('"', '\\"')
    )


def format_labels(labels: list[tuple[str, str]]) -> str:
    if not labels:
        return ""
    rendered = ",".join(
        f'{name}="{escape_label_value(value)}"' for name, value in labels
    )
    return "{" + rendered + "}"


def append_family(
    lines: list[str],
    name: str,
    help_text: str,
    metric_type: str,
    samples: list[tuple[list[tuple[str, str]], int | float]],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")
    for labels, value in samples:
        label_str = format_labels(labels)
        if isinstance(value, float):
            value_text = f"{value:.3f}" if name.endswith("_seconds") else repr(value)
        else:
            value_text = str(value)
        lines.append(f"{name}{label_str} {value_text}")


def render_metrics(snapshot: Snapshot) -> bytes:
    snap = snapshot
    lines: list[str] = []

    append_family(
        lines,
        "gateway_site_requests_total",
        "全站累计请求数：每笔上报事件都计入，与名单无关。告警主指标之一。",
        "counter",
        [([], snap.site_requests)],
    )
    append_family(
        lines,
        "gateway_site_5xx_total",
        "全站累计 5xx（HTTP 500-599）请求数。告警主指标之一。",
        "counter",
        [([], snap.site_5xx)],
    )

    route_request_samples: list[tuple[list[tuple[str, str]], int]] = []
    route_5xx_samples: list[tuple[list[tuple[str, str]], int]] = []
    for point in snap.routes:
        labels = [("route", point.path), ("route_seq", str(point.seq))]
        route_request_samples.append((labels, point.requests))
        route_5xx_samples.append((labels, point.five_xx))
    # Permanent "other" bucket; its sequence is fixed at 0.
    other_labels = [("route", OTHER_ROUTE), ("route_seq", str(OTHER_SEQ))]
    route_request_samples.append((other_labels, snap.other_requests))
    route_5xx_samples.append((other_labels, snap.other_5xx))

    append_family(
        lines,
        "gateway_route_requests_total",
        "明细路径累计请求数。route 为名单路径；route_seq 是可区分的名单序列"
        "（路径移出后再加入会分配新序列，计数从零开始）；"
        'route="__other__" 为当前名单之外的全部路径。',
        "counter",
        route_request_samples,
    )
    append_family(
        lines,
        "gateway_route_5xx_total",
        "明细路径累计 5xx 请求数，标签同 gateway_route_requests_total。",
        "counter",
        route_5xx_samples,
    )

    append_family(
        lines,
        "gateway_roster_size",
        "当前明细名单的路径条数（上限 20）。",
        "gauge",
        [([], len(snap.roster))],
    )
    append_family(
        lines,
        "gateway_roster_generation",
        "名单整份换表的代次，每次成功提交 +1。",
        "gauge",
        [([], snap.generation)],
    )
    append_family(
        lines,
        "gateway_snapshot_timestamp_seconds",
        "本份 /metrics 快照的取数时点（Unix 秒）；同一份抓取的所有样本共用。",
        "gauge",
        [([], round(snap.captured_ts, 3))],
    )

    return ("\n".join(lines) + "\n").encode("utf-8")
