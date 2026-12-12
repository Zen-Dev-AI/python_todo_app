"""Generate the Grafana dashboard JSON (``python observability/build_dashboard.py``).

Written as code rather than hand-edited JSON: the panels read as a list of
(title, query) pairs, and the layout is computed.
"""

import json
from pathlib import Path

PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
OUT = Path(__file__).parent / "dashboards" / "todo.json"

ROWS: list[tuple[str, list[dict[str, object]]]] = [
    (
        "API (RED: rate, errors, duration)",
        [
            {
                "title": "Requests / s by route",
                "unit": "reqps",
                "exprs": [
                    (
                        'sum by (http_route) (rate(http_server_request_duration_seconds_count{service_name="todo-api"}[1m]))',
                        "{{http_route}}",
                    ),
                ],
            },
            {
                "title": "5xx error ratio",
                "unit": "percentunit",
                "exprs": [
                    (
                        'sum(rate(http_server_request_duration_seconds_count{service_name="todo-api",http_response_status_code=~"5.."}[1m]))'
                        ' / sum(rate(http_server_request_duration_seconds_count{service_name="todo-api"}[1m]))',
                        "5xx",
                    ),
                ],
            },
            {
                "title": "Latency p50 / p95 / p99",
                "unit": "s",
                "exprs": [
                    (
                        f'histogram_quantile({q}, sum by (le) (rate(http_server_request_duration_seconds_bucket{{service_name="todo-api"}}[1m])))',
                        f"p{int(q * 100)}",
                    )
                    for q in (0.5, 0.95, 0.99)
                ],
            },
            {
                "title": "p95 by route",
                "unit": "s",
                "exprs": [
                    (
                        'histogram_quantile(0.95, sum by (le, http_route) (rate(http_server_request_duration_seconds_bucket{service_name="todo-api"}[1m])))',
                        "{{http_route}}",
                    ),
                ],
            },
        ],
    ),
    (
        "Background jobs",
        [
            {
                "title": "Queue depth (messages waiting)",
                "unit": "short",
                "exprs": [
                    ("max by (queue) (todo_queue_depth)", "{{queue}}"),
                ],
            },
            {
                "title": "Jobs by status",
                "unit": "short",
                "exprs": [
                    (
                        'max by (kind, status) (todo_jobs{status=~"pending|queued|running|dead"})',
                        "{{kind}} {{status}}",
                    ),
                ],
            },
            {
                "title": "Job attempts / min by outcome",
                "unit": "short",
                "exprs": [
                    (
                        "sum by (kind, outcome) (rate(todo_job_attempts_total[5m])) * 60",
                        "{{kind}} {{outcome}}",
                    ),
                ],
            },
            {
                "title": "Job duration p50 / p95",
                "unit": "s",
                "exprs": [
                    (
                        f"histogram_quantile({q}, sum by (le, kind) (rate(todo_job_duration_seconds_bucket[5m])))",
                        f"{{{{kind}}}} p{int(q * 100)}",
                    )
                    for q in (0.5, 0.95)
                ],
            },
        ],
    ),
    (
        "Dependencies",
        [
            {
                "title": "DB connections in use by service",
                "unit": "short",
                "exprs": [
                    (
                        'sum by (service_name) (db_client_connection_count{db_client_connection_state="used"})',
                        "{{service_name}}",
                    ),
                ],
            },
            {
                "title": "GitHub request duration p95",
                "unit": "s",
                "exprs": [
                    (
                        "histogram_quantile(0.95, sum by (le, http_response_status_code) (rate(http_client_request_duration_seconds_bucket[5m])))",
                        "{{http_response_status_code}}",
                    ),
                ],
            },
        ],
    ),
]


def panel(spec: dict[str, object], panel_id: int, x: int, y: int) -> dict[str, object]:
    exprs = spec["exprs"]
    assert isinstance(exprs, list)
    return {
        "id": panel_id,
        "type": "timeseries",
        "title": spec["title"],
        "datasource": PROM,
        "gridPos": {"h": 8, "w": 12, "x": x, "y": y},
        "fieldConfig": {"defaults": {"unit": spec["unit"]}, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}},
        "targets": [
            {
                "refId": chr(65 + i),
                "datasource": PROM,
                "expr": expr,
                "legendFormat": legend,
            }
            for i, (expr, legend) in enumerate(exprs)
        ],
    }


def build() -> dict[str, object]:
    panels: list[dict[str, object]] = []
    y, panel_id = 0, 1
    for row_title, specs in ROWS:
        panels.append(
            {
                "id": panel_id,
                "type": "row",
                "title": row_title,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
                "collapsed": False,
            }
        )
        panel_id += 1
        y += 1
        for index, spec in enumerate(specs):
            panels.append(panel(spec, panel_id, 12 * (index % 2), y + 8 * (index // 2)))
            panel_id += 1
        y += 8 * ((len(specs) + 1) // 2)
    panels.append(
        {
            "id": panel_id,
            "type": "logs",
            "title": "Warnings and errors (all services)",
            "datasource": LOKI,
            "gridPos": {"h": 10, "w": 24, "x": 0, "y": y},
            "targets": [
                {
                    "refId": "A",
                    "datasource": LOKI,
                    "expr": '{service_name=~"todo.*"} | detected_level=~"warn|error|WARNING|ERROR"',
                }
            ],
            "options": {
                "showTime": True,
                "wrapLogMessage": True,
                "sortOrder": "Descending",
            },
        }
    )
    return {
        "uid": "todo-app",
        "title": "todo-app",
        "tags": ["todo-app"],
        "timezone": "utc",
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "schemaVersion": 39,
        "panels": panels,
    }


if __name__ == "__main__":
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(build(), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
