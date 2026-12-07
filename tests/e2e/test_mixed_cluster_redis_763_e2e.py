# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

"""End-to-end mixed OTel + Prometheus `metrics-*` Redis 763 CLI, upload, preflight, and smoke tests.

Exercises the full installable CLI pipeline (`grafana-migrate`, `obs-migrate`,
`grafana-validate-uploaded`) against the real Grafana Marketplace 763 Redis
dashboard JSON and an in-process HTTP server speaking the Elasticsearch
(`_field_caps`, `_resolve/index`, `_cluster/health`, `_query`) and Kibana
(`/api/dashboards`, `/api/saved_objects`) protocols:

1. Live mixed `metrics-*` migration (`--es-url` + `--kibana-url` + `--upload` +
   `--smoke`, with `--field-profile` omitted and `--field-profile auto`), where:
   - OTel streams (`system.cpu.utilization`, `service.instance.id`,
     `k8s.namespace.name`) share `metrics-*` with Prometheus Redis metrics
     (`metrics.redis_*`, `labels.instance`, `labels.namespace`, `labels.db`,
     `labels.cmd`),
   - collector-stamped `service.instance.id` co-occurs on Redis documents
     alongside target `labels.instance`, and
   - unfiltered `FROM metrics-*` queries fail HTTP 400 due to historic backing-
     index mapping ambiguities unless bounded by a `@timestamp` filter.
2. Offline default migration (`--preflight`, then upload + `grafana-validate-uploaded
   --fail-on-binding-gaps`), reproducing issue #506 where `Total Memory Usage`
   folds two metrics with `CONCAT(COALESCE(TO_STRING(service.instance.id), ""),
   " - ", _series)` and must be caught as `null_series` with a proven
   `labels.instance` / `--field-profile prometheus_native` hint.
3. Offline explicit `--field-profile prometheus_native` migration + upload +
   `grafana-validate-uploaded --fail-on-binding-gaps`, proving zero binding gaps.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from tests.e2e.test_kibana_schema_gate import _schema_failures

REPO_ROOT = Path(__file__).resolve().parents[2]
REDIS_763_PATH = (
    REPO_ROOT
    / "parity-rig"
    / "curated"
    / "grafana_763_redis_exporter"
    / "grafana_provisioning"
    / "dashboards"
    / "redis_763.json"
)

_TS_1 = "2026-12-07T10:00:00.000Z"
_TS_2 = "2026-12-07T10:02:00.000Z"

_KEYWORD_CAP = {"keyword": {"type": "keyword", "searchable": True, "aggregatable": True}}
_GAUGE_CAP = {"double": {"type": "double", "searchable": True, "aggregatable": True, "time_series_metric": "gauge"}}
_COUNTER_CAP = {
    "counter_double": {
        "type": "counter_double",
        "searchable": True,
        "aggregatable": True,
        "time_series_metric": "counter",
    }
}

MIXED_CLUSTER_CAPS: dict[str, dict[str, Any]] = {
    "@timestamp": {"date": {"type": "date", "searchable": True, "aggregatable": True}},
    # Unrelated OTel streams sharing `metrics-*`
    "system.cpu.utilization": _GAUGE_CAP,
    "service.instance.id": _KEYWORD_CAP,
    "service.name": _KEYWORD_CAP,
    "k8s.namespace.name": _KEYWORD_CAP,
    "host.name": _KEYWORD_CAP,
    # Prometheus native Redis exporter stream in `metrics-*`
    "labels.instance": _KEYWORD_CAP,
    "labels.namespace": _KEYWORD_CAP,
    "labels.job": _KEYWORD_CAP,
    "labels.db": _KEYWORD_CAP,
    "labels.cmd": _KEYWORD_CAP,
    "metrics.redis_up": _GAUGE_CAP,
    "metrics.redis_uptime_in_seconds": _GAUGE_CAP,
    "metrics.redis_connected_clients": _GAUGE_CAP,
    "metrics.redis_blocked_clients": _GAUGE_CAP,
    "metrics.redis_memory_used_bytes": _GAUGE_CAP,
    "metrics.redis_memory_max_bytes": _GAUGE_CAP,
    "metrics.redis_db_keys": _GAUGE_CAP,
    "metrics.redis_db_keys_expiring": _GAUGE_CAP,
    "metrics.redis_commands_total": _COUNTER_CAP,
    "metrics.redis_keyspace_hits_total": _COUNTER_CAP,
    "metrics.redis_keyspace_misses_total": _COUNTER_CAP,
    "metrics.redis_net_input_bytes_total": _COUNTER_CAP,
    "metrics.redis_net_output_bytes_total": _COUNTER_CAP,
    "metrics.redis_expired_keys_total": _COUNTER_CAP,
    "metrics.redis_evicted_keys_total": _COUNTER_CAP,
    "metrics.redis_commands_duration_seconds_total": _COUNTER_CAP,
}

_REDIS_COOCCURRING_LABELS = {
    "labels.instance",
    "labels.namespace",
    "labels.job",
    "labels.db",
    "labels.cmd",
    # Collector-stamped OTel resource attr ALSO co-occurs on Redis docs;
    # exact `labels.*` must still win when `--field-profile` is omitted / `auto`.
    "service.instance.id",
}


def _native_payload_to_saved_object(dashboard_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Convert a typed `/api/dashboards` payload into a Kibana Saved Object for smoke."""
    panels_json: list[dict[str, Any]] = []

    def _walk(entries: list[dict[str, Any]], offset: int = 0) -> None:
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            if "panels" in entry and "type" not in entry:
                _walk(entry.get("panels") or [], offset=offset + (idx + 1) * 100)
                continue
            cfg = entry.get("config") or {}
            raw_grid = entry.get("grid") or {}
            grid = {
                "x": int(raw_grid.get("x", 0) or 0),
                "y": int(raw_grid.get("y", 0) or 0),
                "w": int(raw_grid.get("w", 24) or 24),
                "h": int(raw_grid.get("h", 8) or 8),
            }
            title = str(cfg.get("title") or f"panel-{offset + idx}")
            if entry.get("type") == "markdown":
                panels_json.append(
                    {
                        "panelIndex": f"p{offset + idx}",
                        "type": "visualization",
                        "gridData": grid,
                        "embeddableConfig": {"title": title, "savedVis": {"type": "markdown"}},
                    }
                )
                continue
            query = ""
            layers = cfg.get("layers") or []
            if layers and isinstance(layers[0], dict):
                query = str((layers[0].get("data_source") or {}).get("query") or "")
            if not query:
                query = str((cfg.get("data_source") or {}).get("query") or "")
            panels_json.append(
                {
                    "panelIndex": f"p{offset + idx}",
                    "type": "lens",
                    "gridData": grid,
                    "embeddableConfig": {
                        "title": title,
                        "attributes": {"state": {"query": {"esql": query}}},
                    },
                }
            )

    _walk(payload.get("panels") or [])
    raw_pinned = payload.get("pinned_panels") or []
    if isinstance(raw_pinned, list):
        pinned_obj = {"panels": {f"c{i}": item for i, item in enumerate(raw_pinned)}}
    else:
        pinned_obj = raw_pinned
    return {
        "id": dashboard_id,
        "type": "dashboard",
        "attributes": {
            "title": str(payload.get("title") or dashboard_id),
            "panelsJSON": json.dumps(panels_json),
            "pinned_panels": pinned_obj,
        },
    }


def _evaluate_mixed_cluster_esql(
    body: dict[str, Any],
    *,
    bare_metrics: bool = False,
    passthrough_labels: bool = False,
    cooccurring_labels: set[str] | None = None,
    enable_promql_command: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Simulate Elasticsearch `/_query` on a mixed OTel + Prometheus `metrics-*` cluster."""
    query = str(body.get("query") or "").strip()
    redis_labels = cooccurring_labels or _REDIS_COOCCURRING_LABELS

    # 1. Unfiltered `FROM metrics-*` (neither top-level `filter` nor a
    #    `@timestamp` range predicate in `WHERE`) fails with HTTP 400 due to
    #    historic backing-index mapping ambiguities when shard pruning cannot
    #    exclude stale indices.
    if query.startswith("FROM metrics-*") and "filter" not in body and "@timestamp" not in query:
        return 400, {
            "error": {
                "type": "verification_exception",
                "reason": "Found 1 problem\nCannot use field [resource] due to ambiguities",
            }
        }

    # 2. Co-occurrence batch probe:
    #    `FROM metrics-* | WHERE `<metric>` IS NOT NULL | STATS c0 = ..., _m = COUNT(*) | LIMIT 1`
    if "_m = COUNT(*)" in query and "COUNT(CASE(" in query:
        where_metric = re.search(r"WHERE\s+`([^`]+)`\s+IS\s+NOT\s+NULL", query)
        metric_field = where_metric.group(1) if where_metric else ""
        is_redis = (
            metric_field.startswith("metrics.")
            or metric_field.startswith("prometheus.")
            or (bare_metrics and metric_field.startswith("redis_"))
        )
        aliases = re.findall(r"(c\d+)\s*=\s*COUNT\(CASE\(`([^`]+)`\s+IS\s+NOT\s+NULL", query)
        cols = [{"name": alias, "type": "long"} for alias, _ in aliases] + [{"name": "_m", "type": "long"}]
        row = []
        for _, candidate in aliases:
            if is_redis and candidate in redis_labels:
                row.append(24)
            elif not is_redis and candidate in {"service.instance.id", "k8s.namespace.name", "host.name"}:
                row.append(10)
            else:
                row.append(0)
        row.append(24 if is_redis else 0)
        return 200, {"columns": cols, "values": [row]}

    # 3. Native PROMQL command (matching verified ES 9.5.6 behavior):
    #    - With `passthrough_labels=True` (`metrics-prometheus@mappings`
    #      `labels: {type: passthrough}`), bare `instance`/`db`/`cmd` are
    #      indexed and resolve directly.
    #    - With `passthrough_labels=False` (non-passthrough `labels.*` /
    #      `prometheus.labels.*`), bare matchers return 0 rows and bare `by(...)`
    #      drops grouping columns; backticked `` `labels.*` `` + `| RENAME`
    #      matches series and restores column names.
    if query.lstrip().startswith("PROMQL"):
        if not enable_promql_command:
            return 400, {
                "error": {"reason": "verification_exception: Unknown query command [PROMQL]"}
            }
        for raw_param in body.get("params") or []:
            for pname, pval in raw_param.items():
                if pval is None:
                    return 400, {
                        "error": {"reason": f"Parameter [?{pname}] cannot be null"}
                    }
        if "service.instance.id" in query:
            return 200, {"columns": [{"name": "step", "type": "date"}, {"name": "value", "type": "double"}], "values": []}
        val_match = re.search(r"value=\((.+)\)", query, re.DOTALL)
        expr = val_match.group(1) if val_match else query
        if not bare_metrics and re.search(r"(?<![.\w])redis_[a-z_]+", expr):
            return 200, {"columns": [{"name": "step", "type": "date"}, {"name": "value", "type": "double"}], "values": []}
        # Native PROMQL resolves bare labels directly on `metrics-prometheus@mappings`
        # (`not bare_metrics`) or when `passthrough_labels=True`; on `bare_metrics=True`
        # without passthrough (`_compute_schema_profile is None`), bare `instance` is
        # unindexed and must be rewritten to backticked `` `labels.instance` ``.
        native_resolves_bare = passthrough_labels or (not bare_metrics)
        if not native_resolves_bare and re.search(r"(?<![`.\w])instance\s*=~?", expr):
            return 200, {"columns": [{"name": "step", "type": "date"}, {"name": "value", "type": "double"}], "values": []}
        has_db_group = (
            ("by (db" in query or "by(db" in query) if native_resolves_bare else False
        ) or ("`labels.db`" in query and "RENAME `labels.db` AS db" in query)
        has_inst_group = (
            ("instance)" in query and "by (" in query) if native_resolves_bare else False
        ) or ("`labels.instance`" in query and "RENAME `labels.instance` AS instance" in query)
        has_cmd_group = (
            ("by (cmd)" in query or "by(cmd)" in query) if native_resolves_bare else False
        ) or ("`labels.cmd`" in query and "RENAME `labels.cmd` AS cmd" in query)
        if has_db_group and has_inst_group:
            return 200, {
                "columns": [
                    {"name": "step", "type": "date"},
                    {"name": "db", "type": "keyword"},
                    {"name": "instance", "type": "keyword"},
                    {"name": "value", "type": "double"},
                ],
                "values": [[_TS_1, "db0", "redis-0:9121", 120.0], [_TS_2, "db0", "redis-0:9121", 125.0]],
            }
        if has_db_group:
            return 200, {
                "columns": [
                    {"name": "step", "type": "date"},
                    {"name": "db", "type": "keyword"},
                    {"name": "value", "type": "double"},
                ],
                "values": [[_TS_1, "db0", 120.0], [_TS_2, "db0", 125.0]],
            }
        if has_cmd_group:
            return 200, {
                "columns": [
                    {"name": "step", "type": "date"},
                    {"name": "cmd", "type": "keyword"},
                    {"name": "value", "type": "double"},
                ],
                "values": [[_TS_1, "get", 42.0], [_TS_2, "get", 44.0]],
            }
        return 200, {
            "columns": [
                {"name": "@timestamp", "type": "date"},
                {"name": "value", "type": "double"},
            ],
            "values": [[_TS_1, 42.0], [_TS_2, 44.0]],
        }

    # 4. Control options query (`MV_APPEND(".*", ...)`):
    if "MV_APPEND" in query:
        rename_match = re.search(r"RENAME\s+options\s+AS\s+`?([^`\s|]+)`?", query)
        out_col = rename_match.group(1) if rename_match else "options"
        if not bare_metrics and re.search(r"(?<![.\w])redis_up\b", query):
            return 400, {"error": {"reason": "Found 1 problem\nline 1:1: Unknown column [redis_up]"}}
        if out_col in {"service.instance.id", "k8s.namespace.name"}:
            return 200, {"columns": [{"name": out_col, "type": "keyword"}], "values": [[".*"]]}
        if out_col in {"labels.namespace", *(("namespace",) if passthrough_labels else ())}:
            return 200, {
                "columns": [{"name": out_col, "type": "keyword"}],
                "values": [[".*"], ["prod-redis"]],
            }
        if out_col in {"labels.instance", "prometheus.labels.instance", *(("instance",) if passthrough_labels else ())}:
            if "k8s.namespace.name" in query or "service.instance.id" in query:
                return 200, {"columns": [{"name": out_col, "type": "keyword"}], "values": [[".*"]]}
            return 200, {
                "columns": [{"name": out_col, "type": "keyword"}],
                "values": [[".*"], ["redis-0:9121"], ["redis-1:9121"]],
            }
        if out_col.startswith("labels.") or out_col.startswith("prometheus.labels."):
            if "service.instance.id" in query:
                return 200, {"columns": [{"name": out_col, "type": "keyword"}], "values": [[".*"]]}
            return 200, {
                "columns": [{"name": out_col, "type": "keyword"}],
                "values": [[".*"], ["master"]],
            }
        return 200, {"columns": [{"name": out_col, "type": "keyword"}], "values": [[".*"]]}

    # 5. TS / ES|QL panel queries:
    if passthrough_labels:
        disallowed_bare: tuple[str, ...] = (
            ()
            if bare_metrics
            else ("redis_memory_used_bytes", "redis_memory_max_bytes", "redis_keyspace_hits_total")
        )
    else:
        disallowed_bare = (
            ("cmd", "db")
            if bare_metrics
            else ("cmd", "db", "redis_memory_used_bytes", "redis_memory_max_bytes", "redis_keyspace_hits_total")
        )
    assigned_aliases = set(re.findall(r"\b([A-Za-z_]\w*)\s*=(?!=)", query))
    for bare_col in disallowed_bare:
        if bare_col in assigned_aliases:
            continue
        if re.search(rf"(?<![.\w?])`?{re.escape(bare_col)}`?(?![.\w])", query):
            return 400, {"error": {"reason": f"Found 1 problem\nline 1:1: Unknown column [{bare_col}]"}}

    # Folded multi-metric breakdown (`_series = CONCAT(COALESCE(TO_STRING(<split>), ""), " - ", _series)`):
    folded_match = re.search(
        r'_series\s*=\s*CONCAT\(\s*COALESCE\(\s*TO_STRING\(\s*(?:`([^`]+)`|([A-Za-z_][\w.]*))\s*\)\s*,\s*""\s*\)\s*,\s*" - "\s*,\s*_series\s*\)',
        query,
    )
    if folded_match:
        split_field = folded_match.group(1) or folded_match.group(2) or ""
        labels_list = re.findall(r'"([^"]+)"', (re.search(r"EVAL\s+_series\s*=\s*\[([^\]]+)\]", query) or re.match("", "")).group(1) if re.search(r"EVAL\s+_series\s*=\s*\[([^\]]+)\]", query) else '"used", "max"')
        series_names = labels_list or ["used", "max"]
        valid_splits = {"labels.instance", "prometheus.labels.instance", *(("instance",) if passthrough_labels else ())}
        prefix = "redis-0:9121" if split_field in valid_splits else ""
        values = [[_TS_1, f"{prefix} - {s}", 1048576.0 * (i + 1)] for i, s in enumerate(series_names)]
        return 200, {
            "columns": [
                {"name": "time_bucket", "type": "date"},
                {"name": "_series", "type": "keyword"},
                {"name": "_value", "type": "double"},
            ],
            "values": values,
        }

    # Parse final `KEEP ...` columns to return realistic typed columns & rows:
    keep_matches = list(re.finditer(r"\|\s*KEEP\s+([^\n|]+)", query))
    if keep_matches:
        keep_cols = [c.strip().strip("`") for c in keep_matches[-1].group(1).split(",") if c.strip()]
        columns = []
        row1: list[Any] = []
        row2: list[Any] = []
        for col in keep_cols:
            if col in {"time_bucket", "@timestamp"}:
                columns.append({"name": col, "type": "date"})
                row1.append(_TS_1)
                row2.append(_TS_2)
            elif col in {"service.instance.id", "k8s.namespace.name"}:
                columns.append({"name": col, "type": "keyword"})
                row1.append(None)
                row2.append(None)
            elif col.startswith("labels.") or col.startswith("prometheus.labels."):
                columns.append({"name": col, "type": "keyword"})
                sample = "GET" if col.endswith(".cmd") else ("db0" if col.endswith(".db") else "redis-0:9121")
                row1.append(sample)
                row2.append(sample)
            elif col in {"host", "role", "job"}:
                columns.append({"name": col, "type": "keyword"})
                row1.append("redis-0")
                row2.append("redis-1")
            else:
                columns.append({"name": col, "type": "double"})
                row1.append(12.5)
                row2.append(15.0)
        return 200, {"columns": columns, "values": [row1, row2]}

    return 200, {
        "columns": [{"name": "value", "type": "double"}],
        "values": [[42.0]],
    }


class _MixedClusterServer:
    """In-process HTTP server speaking both Elasticsearch and Kibana APIs."""

    def __init__(
        self,
        *,
        bare_metrics: bool = False,
        passthrough_labels: bool = False,
        custom_caps: dict[str, dict[str, Any]] | None = None,
        cooccurring_labels: set[str] | None = None,
        enable_promql_command: bool = True,
    ) -> None:
        self.dashboards_api_store: dict[str, dict[str, Any]] = {}
        self.saved_objects_store: dict[str, dict[str, Any]] = {}
        self.alerting_rules_store: dict[str, dict[str, Any]] = {}
        self.queries: list[dict[str, Any]] = []
        self.caps: dict[str, dict[str, Any]] = dict(custom_caps or MIXED_CLUSTER_CAPS)
        self.passthrough_labels = passthrough_labels
        base_coocc = set(cooccurring_labels or _REDIS_COOCCURRING_LABELS)
        if passthrough_labels:
            for key, val in list(self.caps.items()):
                if key.startswith("labels."):
                    bare_lbl = key.removeprefix("labels.")
                    self.caps.setdefault(bare_lbl, val)
                    base_coocc.add(bare_lbl)
        self.cooccurring_labels: set[str] | None = base_coocc
        self.enable_promql_command = enable_promql_command
        if bare_metrics and custom_caps is None:
            for key, val in list(MIXED_CLUSTER_CAPS.items()):
                if key.startswith("metrics.redis_"):
                    self.caps[key.removeprefix("metrics.")] = val
                    del self.caps[key]
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if not length:
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)

                if path == "/_cluster/health":
                    self._send_json(200, {"status": "green", "number_of_data_nodes": 3, "active_shards": 12})
                    return
                if path.startswith("/_resolve/index/"):
                    self._send_json(
                        200,
                        {
                            "indices": [{"name": ".ds-metrics-otel-default-2026.12.07-000001"}],
                            "data_streams": [
                                {"name": "metrics-generic.prometheus-default"},
                                {"name": "metrics-system.cpu-default"},
                            ],
                            "aliases": [],
                        },
                    )
                    return
                if path.endswith("/_field_caps"):
                    requested = qs.get("fields", ["*"])[0].split(",")
                    if requested == ["*"]:
                        fields = parent.caps
                    else:
                        fields = {k: v for k, v in parent.caps.items() if k in requested}
                    self._send_json(200, {"indices": ["metrics-*"], "fields": fields})
                    return
                if path == "/api/saved_objects/_find":
                    items = list(parent.saved_objects_store.values())
                    self._send_json(
                        200,
                        {"page": 1, "per_page": 100, "total": len(items), "saved_objects": items},
                    )
                    return
                if path.startswith("/api/saved_objects/dashboard/"):
                    did = path.rsplit("/", 1)[-1]
                    if did in parent.saved_objects_store:
                        self._send_json(200, parent.saved_objects_store[did])
                    else:
                        self._send_json(404, {"message": "Not Found"})
                    return
                if path.startswith("/api/dashboards/"):
                    did = path.rsplit("/", 1)[-1]
                    if did in parent.dashboards_api_store:
                        self._send_json(200, parent.dashboards_api_store[did])
                    else:
                        self._send_json(404, {"message": "Not Found"})
                    return
                if path == "/api/alerting/_health":
                    self._send_json(200, {"is_sufficiently_healthy": True})
                    return
                if path == "/api/alerting/rule_types":
                    self._send_json(
                        200,
                        [
                            {"id": ".es-query"},
                            {"id": ".index-threshold"},
                            {"id": "observability.rules.custom_threshold"},
                            {"id": "metrics.alert.threshold"},
                            {"id": "logs.alert.document.count"},
                            {"id": ".esql"},
                        ],
                    )
                    return
                if path == "/api/actions/connector_types":
                    self._send_json(
                        200,
                        [{"id": ".server-log", "enabled": True, "enabled_in_config": True}],
                    )
                    return
                if path == "/api/actions/connectors":
                    self._send_json(200, [])
                    return
                if path == "/api/alerting/rules/_find":
                    items = list(parent.alerting_rules_store.values())
                    self._send_json(
                        200,
                        {"page": 1, "per_page": 100, "total": len(items), "data": items},
                    )
                    return
                self._send_json(200, {"ok": True})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json()

                if path == "/_query":
                    parent.queries.append(body)
                    status, resp = _evaluate_mixed_cluster_esql(
                        body,
                        bare_metrics=bare_metrics,
                        passthrough_labels=parent.passthrough_labels,
                        cooccurring_labels=parent.cooccurring_labels,
                        enable_promql_command=parent.enable_promql_command,
                    )
                    self._send_json(status, resp)
                    return
                if path.endswith("/_field_caps"):
                    self._send_json(200, {"indices": ["metrics-*"], "fields": parent.caps})
                    return
                if path == "/api/dashboards":
                    did = str(body.get("id") or f"dash-{len(parent.dashboards_api_store) + 1}")
                    stored = {"id": did, **body}
                    parent.dashboards_api_store[did] = stored
                    parent.saved_objects_store[did] = _native_payload_to_saved_object(did, body)
                    self._send_json(201, stored)
                    return
                if path == "/api/alerting/rule":
                    rid = str(body.get("id") or f"rule-{len(parent.alerting_rules_store) + 1}")
                    stored_rule = {"id": rid, **body}
                    parent.alerting_rules_store[rid] = stored_rule
                    self._send_json(200, stored_rule)
                    return
                if path.startswith("/api/alerting/rule/") and (
                    path.endswith("/_enable") or path.endswith("/_disable")
                ):
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"message": f"Unhandled POST {path}"})

            def do_PUT(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                if path.startswith("/api/dashboards/"):
                    did = path.rsplit("/", 1)[-1]
                    stored = {"id": did, **body}
                    parent.dashboards_api_store[did] = stored
                    parent.saved_objects_store[did] = _native_payload_to_saved_object(did, body)
                    self._send_json(200, stored)
                    return
                self._send_json(404, {"message": f"Unhandled PUT {path}"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MixedClusterServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _stage_redis_763(tmp_path: Path) -> Path:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(REDIS_763_PATH, in_dir / "redis_763.json")
    return in_dir


def _collect_native_queries_by_title(native_payload: dict[str, Any]) -> dict[str, str]:
    by_title: dict[str, str] = {}
    for entry in native_payload.get("panels") or []:
        if "panels" in entry and "type" not in entry:
            for sub in entry.get("panels") or []:
                scfg = sub.get("config") or {}
                layers = scfg.get("layers") or []
                q = str((layers[0].get("data_source") or {}).get("query") or "") if layers else str((scfg.get("data_source") or {}).get("query") or "")
                if scfg.get("title"):
                    by_title[str(scfg["title"])] = q
            continue
        cfg = entry.get("config") or {}
        layers = cfg.get("layers") or []
        q = str((layers[0].get("data_source") or {}).get("query") or "") if layers else str((cfg.get("data_source") or {}).get("query") or "")
        if cfg.get("title"):
            by_title[str(cfg["title"])] = q
    return by_title


def test_live_mixed_cluster_migrates_uploads_and_smokes_clean(tmp_path: Path):
    """Full CLI e2e on mixed OTel + Prometheus `metrics-*` WITHOUT `--field-profile`
    and WITH `--field-profile auto`: every panel, curated override, native PROMQL
    panel, and chained control resolves to `labels.*` (or bare PromQL labels
    backed by `labels.*`), validates against `schema.json`, and passes `--smoke`."""
    in_dir = _stage_redis_763(tmp_path)

    for sub_name, extra_flags in (
        ("omitted_profile", []),
        ("auto_profile", ["--field-profile", "auto"]),
    ):
        out_dir = tmp_path / sub_name
        smoke_path = out_dir / "smoke_report.json"
        with _MixedClusterServer() as cluster:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "observability_migration.app.cli",
                    "migrate",
                    "--source",
                    "grafana",
                    "--input-mode",
                    "files",
                    "--input-dir",
                    str(in_dir),
                    "--output-dir",
                    str(out_dir),
                    "--assets",
                    "dashboards",
                    "--es-url",
                    cluster.url,
                    "--kibana-url",
                    cluster.url,
                    "--upload",
                    "--smoke",
                    "--smoke-output",
                    str(smoke_path),
                    *extra_flags,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, (
                f"[{sub_name}] CLI failed ({proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

        dashboards_dir = out_dir / "dashboards"
        assert not _schema_failures(dashboards_dir), f"[{sub_name}] schema failures"

        report = json.loads((dashboards_dir / "migration_report.json").read_text())
        dash_report = report["dashboards"][0]
        assert dash_report["migrated"] == 13, dash_report
        assert dash_report["not_feasible"] == 0, dash_report
        assert dash_report["manual"] == 0, dash_report

        native_files = list((dashboards_dir / "native").glob("*.native.json"))
        assert len(native_files) == 1
        native_payload = json.loads(native_files[0].read_text())["payload"]
        queries = _collect_native_queries_by_title(native_payload)

        # Total Memory Usage (folded two-metric XY) and curated overrides use `labels.*`, NEVER `service.instance.id`
        assert "labels.instance" in queries["Total Memory Usage"], queries["Total Memory Usage"]
        assert "service.instance.id" not in queries["Total Memory Usage"], queries["Total Memory Usage"]
        assert "labels.instance" in queries["Hits / Misses per Sec"], queries["Hits / Misses per Sec"]
        assert "service.instance.id" not in queries["Hits / Misses per Sec"], queries["Hits / Misses per Sec"]
        assert "labels.cmd" in queries["Average Time Spent by Command / sec"], queries["Average Time Spent by Command / sec"]
        assert "labels.instance" in queries["Average Time Spent by Command / sec"], queries["Average Time Spent by Command / sec"]

        # Native PROMQL panels keep bare label keys on `prometheus_native` (`metrics.*` +
        # `labels.*` passthrough) and NEVER leak `service.instance.id` or `k8s.namespace.name`.
        for title, q in queries.items():
            assert "service.instance.id" not in q, f"[{sub_name}] {title} leaked service.instance.id:\n{q}"
            assert "k8s.namespace.name" not in q, f"[{sub_name}] {title} leaked k8s.namespace.name:\n{q}"
            if q.lstrip().startswith("PROMQL"):
                assert "`labels." not in q, f"[{sub_name}] {title} rewrote native PROMQL label key:\n{q}"

        # Pinned controls (`namespace` and chained `instance`) both bind to `labels.*`
        raw_pinned = native_payload.get("pinned_panels") or []
        pinned_items = (
            raw_pinned
            if isinstance(raw_pinned, list)
            else list((raw_pinned.get("panels") or {}).values())
        )
        control_queries = {
            cfg["config"]["variable_name"]: cfg["config"]["esql_query"]
            for cfg in pinned_items
            if isinstance(cfg, dict) and isinstance(cfg.get("config"), dict)
        }
        assert "labels.namespace" in control_queries["namespace"], control_queries["namespace"]
        assert "labels.instance" in control_queries["instance"], control_queries["instance"]
        assert "labels.namespace" in control_queries["instance"], (
            f"[{sub_name}] chained $instance control did not scope namespace filter to labels.namespace:\n"
            f"{control_queries['instance']}"
        )
        assert "k8s.namespace.name" not in control_queries["instance"], control_queries["instance"]

        # Every label-bearing panel & control binding is live-verified
        for p in dash_report["panels"]:
            tb = p.get("target_binding") or {}
            if tb.get("status") not in ("", "none"):
                assert tb["status"] == "verified", f"[{sub_name}] {p['title']}: {tb}"
        for cb in dash_report.get("control_bindings") or []:
            assert cb["status"] == "verified", f"[{sub_name}] control {cb}"

        # Post-upload smoke report is 100% clean
        smoke_report = json.loads(smoke_path.read_text())
        assert smoke_report["summary"]["runtime_error_panels"] == 0, smoke_report
        assert smoke_report["summary"]["null_series_panels"] == 0, smoke_report
        assert smoke_report["summary"]["empty_controls"] == 0, smoke_report
        assert smoke_report["summary"]["dashboards_with_binding_gaps"] == 0, smoke_report


def test_offline_default_preflight_and_smoke_catch_folded_memory_binding_gap_issue_506(tmp_path: Path):
    """Issue #506 e2e:
    1. Offline `--preflight` (no `--es-url`, no `--field-profile`) warns about
       `guessed` label bindings (`instance → service.instance.id`).
    2. Uploading that offline-generated dashboard and running
       `grafana-validate-uploaded --fail-on-binding-gaps` against the mixed cluster
       exits non-zero, catches `Total Memory Usage`'s folded `_series` blank
       prefix (`null_columns == ['service.instance.id']`), and proves the
       `labels.instance` / `--field-profile prometheus_native` fix."""
    in_dir = _stage_redis_763(tmp_path)
    preflight_dir = tmp_path / "preflight_out"

    pf_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "observability_migration.adapters.source.grafana.cli",
            "--source",
            "files",
            "--input-dir",
            str(in_dir),
            "--output-dir",
            str(preflight_dir),
            "--preflight",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert pf_proc.returncode == 0, pf_proc.stderr
    pf_report = json.loads((preflight_dir / "dashboards" / "preflight_report.json").read_text())
    assert pf_report["summary"]["target_binding"]["panels"]["guessed"] > 0
    assert pf_report["summary"]["target_binding"]["controls"]["guessed"] > 0
    assert any(
        "instance → service.instance.id (guessed)" in action and "--field-profile" in action
        for action in pf_report["actions"]
    ), pf_report["actions"]

    # Now migrate offline (no `--es-url`, no `--field-profile`), push native payload to Kibana,
    # and run `grafana-validate-uploaded --fail-on-binding-gaps` against the mixed cluster!
    offline_dir = tmp_path / "offline_out"
    mig_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "observability_migration.adapters.source.grafana.cli",
            "--source",
            "files",
            "--input-dir",
            str(in_dir),
            "--output-dir",
            str(offline_dir),
            "--assets",
            "dashboards",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert mig_proc.returncode == 0, mig_proc.stderr
    native_file = next((offline_dir / "dashboards" / "native").glob("*.native.json"))
    native_payload = json.loads(native_file.read_text())["payload"]

    smoke_report_path = tmp_path / "offline_smoke.json"
    with _MixedClusterServer(bare_metrics=True) as cluster:
        # Simulate uploading the offline native payload directly to Kibana
        cluster.dashboards_api_store["redis-offline"] = {"id": "redis-offline", **native_payload}
        cluster.saved_objects_store["redis-offline"] = _native_payload_to_saved_object(
            "redis-offline", native_payload
        )

        val_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.adapters.source.grafana.smoke",
                "--kibana-url",
                cluster.url,
                "--es-url",
                cluster.url,
                "--dashboard-id",
                "redis-offline",
                "--fail-on-binding-gaps",
                "--output",
                str(smoke_report_path),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        # Must exit non-zero because `--fail-on-binding-gaps` caught the binding gaps!
        assert val_proc.returncode != 0, (
            f"Expected non-zero exit from --fail-on-binding-gaps:\n{val_proc.stdout}"
        )

    smoke_report = json.loads(smoke_report_path.read_text())
    dash_smoke = smoke_report["dashboards"][0]
    null_by_title = {p["panel"]: p for p in dash_smoke["null_series_panels"]}
    assert "Total Memory Usage" in null_by_title, dash_smoke["null_series_panels"]
    assert null_by_title["Total Memory Usage"]["null_columns"] == ["service.instance.id"]
    assert any(
        "`labels.instance`" in h and "--field-profile prometheus_native" in h
        for h in null_by_title["Total Memory Usage"]["hints"]
    ), null_by_title["Total Memory Usage"]["hints"]


def test_explicit_prometheus_native_profile_migrates_offline_and_smokes_clean(tmp_path: Path):
    """Explicit `--field-profile prometheus_native` (even migrated offline without
    `--es-url` during translation) emits valid `labels.*` / `metrics.*` queries
    that upload and pass `grafana-validate-uploaded --fail-on-binding-gaps`."""
    in_dir = _stage_redis_763(tmp_path)
    out_dir = tmp_path / "prom_native_out"

    mig_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "observability_migration.app.cli",
            "migrate",
            "--source",
            "grafana",
            "--input-mode",
            "files",
            "--input-dir",
            str(in_dir),
            "--output-dir",
            str(out_dir),
            "--assets",
            "dashboards",
            "--field-profile",
            "prometheus_native",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert mig_proc.returncode == 0, mig_proc.stderr
    dashboards_dir = out_dir / "dashboards"
    assert not _schema_failures(dashboards_dir)

    native_file = next((dashboards_dir / "native").glob("*.native.json"))
    native_payload = json.loads(native_file.read_text())["payload"]
    smoke_report_path = tmp_path / "prom_native_smoke.json"

    with _MixedClusterServer() as cluster:
        cluster.dashboards_api_store["redis-prom-native"] = {
            "id": "redis-prom-native",
            **native_payload,
        }
        cluster.saved_objects_store["redis-prom-native"] = _native_payload_to_saved_object(
            "redis-prom-native", native_payload
        )
        val_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.adapters.source.grafana.smoke",
                "--kibana-url",
                cluster.url,
                "--es-url",
                cluster.url,
                "--dashboard-id",
                "redis-prom-native",
                "--fail-on-binding-gaps",
                "--output",
                str(smoke_report_path),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert val_proc.returncode == 0, f"{val_proc.stdout}\n{val_proc.stderr}"
        smoke_report = json.loads(smoke_report_path.read_text())
        assert smoke_report["summary"]["null_series_panels"] == 0, smoke_report
        assert smoke_report["summary"]["empty_controls"] == 0, smoke_report
        assert smoke_report["summary"]["dashboards_with_binding_gaps"] == 0, smoke_report


def test_live_passthrough_mixed_cluster_keeps_native_promql_labels_bare(tmp_path: Path):
    """When a mixed cluster uses `labels: {type: passthrough}` (`passthrough_labels=True`,
    matching ES `metrics-prometheus@mappings` where both bare `<label>` and
    `labels.<label>` exist in `_field_caps`) alongside OTel `service.instance.id`,
    native PROMQL panels keep bare label keys (`instance=~?instance`, `by (db, instance)`)
    with no spurious `RENAME` pipes."""
    in_dir = _stage_redis_763(tmp_path)
    out_dir = tmp_path / "flat_mixed_out"
    smoke_path = out_dir / "smoke_report.json"

    with _MixedClusterServer(bare_metrics=True, passthrough_labels=True) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "dashboards",
                "--es-url",
                cluster.url,
                "--kibana-url",
                cluster.url,
                "--upload",
                "--smoke",
                "--smoke-output",
                str(smoke_path),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    native_file = next((out_dir / "dashboards" / "native").glob("*.native.json"))
    native_payload = json.loads(native_file.read_text())["payload"]
    queries = _collect_native_queries_by_title(native_payload)
    for title, q in queries.items():
        if q.lstrip().startswith("PROMQL"):
            assert "`labels." not in q, f"{title} rewrote native PROMQL label key:\n{q}"
            assert "service.instance.id" not in q, f"{title} leaked service.instance.id:\n{q}"

    smoke_report = json.loads(smoke_path.read_text())
    assert smoke_report["summary"]["runtime_error_panels"] == 0, smoke_report
    assert smoke_report["summary"]["null_series_panels"] == 0, smoke_report
    assert smoke_report["summary"]["empty_controls"] == 0, smoke_report


def test_live_nonpassthrough_mixed_cluster_rewrites_native_promql_labels_and_smokes_clean(
    tmp_path: Path,
):
    """When a mixed cluster stores `labels.*` WITHOUT `type: passthrough`
    (`passthrough_labels=False`, so bare `instance`/`db`/`cmd` are absent from
    `_field_caps`), native PROMQL panels rewrite absent bare labels to backticked
    `` `labels.*` `` (+ `| RENAME` on `by(...)`), never emit `service.instance.id`,
    and pass post-upload `--smoke` cleanly."""
    in_dir = _stage_redis_763(tmp_path)
    out_dir = tmp_path / "nonpassthrough_mixed_out"
    smoke_path = out_dir / "smoke_report.json"

    with _MixedClusterServer(bare_metrics=True, passthrough_labels=False) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "dashboards",
                "--es-url",
                cluster.url,
                "--kibana-url",
                cluster.url,
                "--upload",
                "--smoke",
                "--smoke-output",
                str(smoke_path),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    native_file = next((out_dir / "dashboards" / "native").glob("*.native.json"))
    native_payload = json.loads(native_file.read_text())["payload"]
    queries = _collect_native_queries_by_title(native_payload)
    for title, q in queries.items():
        assert "service.instance.id" not in q, f"{title} leaked service.instance.id:\n{q}"
    assert "`labels.instance`=~?instance" in queries["Clients"], queries["Clients"]
    assert "`labels.db`" in queries["Total Items per DB"], queries["Total Items per DB"]
    assert "RENAME `labels.db` AS db" in queries["Total Items per DB"], queries["Total Items per DB"]

    smoke_report = json.loads(smoke_path.read_text())
    assert smoke_report["summary"]["runtime_error_panels"] == 0, smoke_report
    assert smoke_report["summary"]["null_series_panels"] == 0, smoke_report
    assert smoke_report["summary"]["empty_controls"] == 0, smoke_report


def _build_mixed_caps_from_dashboards(dashboard_paths: list[Path]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Extract Prometheus metric/label names from real dashboard JSONs and build a
    mixed OTel + `prometheus_native` `_field_caps` map."""
    from observability_migration.adapters.source.grafana.rules import (
        RulePackConfig,
        resolve_pack_for_dashboard,
    )

    caps: dict[str, dict[str, Any]] = {
        "@timestamp": {"date": {"type": "date", "searchable": True, "aggregatable": True}},
        # Conflicting OTel streams in the same `metrics-*` index pattern:
        "system.cpu.utilization": _GAUGE_CAP,
        "service.instance.id": _KEYWORD_CAP,
        "service.name": _KEYWORD_CAP,
        "k8s.namespace.name": _KEYWORD_CAP,
        "k8s.pod.name": _KEYWORD_CAP,
        "k8s.cluster.name": _KEYWORD_CAP,
        "k8s.node.name": _KEYWORD_CAP,
        "k8s.container.name": _KEYWORD_CAP,
        "host.name": _KEYWORD_CAP,
    }
    cooccurring_labels: set[str] = {"service.instance.id"}

    ident_re = re.compile(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\b")
    prom_Label_keys = {
        "instance", "job", "namespace", "pod", "pod_name", "cluster", "node",
        "container", "device", "fstype", "mountpoint", "mode", "cpu", "resource",
        "phase", "uid", "db", "cmd", "direction", "interrupt",
    }
    for lb in prom_Label_keys:
        caps[f"labels.{lb}"] = _KEYWORD_CAP
        cooccurring_labels.add(f"labels.{lb}")

    for path in dashboard_paths:
        raw_text = path.read_text(encoding="utf-8")
        dash = json.loads(raw_text)
        pack = resolve_pack_for_dashboard(dash, RulePackConfig())
        for mname, kind in (pack.metric_kinds or {}).items():
            caps[f"metrics.{mname}"] = _COUNTER_CAP if kind == "counter" else _GAUGE_CAP
        for token in ident_re.findall(raw_text):
            if "_" in token and token.islower() and not token.startswith("__"):
                field = f"metrics.{token}"
                if field not in caps:
                    is_counter = token.endswith(("_total", "_count", "_sum", "_bucket"))
                    caps[field] = _COUNTER_CAP if is_counter else _GAUGE_CAP
    return caps, cooccurring_labels


def test_multi_curated_pack_corpus_on_mixed_cluster_zero_otel_leakage(tmp_path: Path):
    """End-to-end CLI test across multiple real curated dashboards
    (`redis-11835.json`, `k8s-views-global.json`, `node-exporter-full.json`)
    against a mixed OTel + `prometheus_native` `metrics-*` cluster with
    `--field-profile` omitted:
    - All emitted IRs validate against `docs/dashboards/schema.json`.
    - Chained controls (`namespace` -> `pod_name` -> `instance` on 11835;
      `cluster` -> `job` on 15757; `job` -> `instance` on 1860) and curated
      `query_overrides` resolve to `labels.*` (or bare PromQL labels backed by
      `labels.*`) with zero leakage of OTel resource fields
      (`service.instance.id`, `k8s.namespace.name`, `k8s.pod.name`,
      `k8s.cluster.name`, `service.name`)."""
    dash_files = [
        REPO_ROOT / "infra" / "grafana" / "dashboards" / "redis-11835.json",
        REPO_ROOT / "infra" / "grafana" / "dashboards" / "k8s-views-global.json",
        REPO_ROOT / "infra" / "grafana" / "dashboards" / "node-exporter-full.json",
    ]
    in_dir = tmp_path / "multi_in"
    in_dir.mkdir(parents=True, exist_ok=True)
    for src in dash_files:
        shutil.copy(src, in_dir / src.name)

    caps, cooccurring = _build_mixed_caps_from_dashboards(dash_files)
    out_dir = tmp_path / "multi_out"

    with _MixedClusterServer(custom_caps=caps, cooccurring_labels=cooccurring) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "dashboards",
                "--es-url",
                cluster.url,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )

    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    dashboards_dir = out_dir / "dashboards"
    assert not _schema_failures(dashboards_dir)

    forbidden_otel = (
        "service.instance.id",
        "k8s.namespace.name",
        "k8s.pod.name",
        "k8s.cluster.name",
        "k8s.node.name",
        "service.name",
    )
    native_files = sorted((dashboards_dir / "native").glob("*.native.json"))
    assert len(native_files) == 3

    leaks: list[str] = []
    for nf in native_files:
        payload = json.loads(nf.read_text())["payload"]
        queries = _collect_native_queries_by_title(payload)
        for title, q in queries.items():
            for bad in forbidden_otel:
                if bad in q:
                    leaks.append(f"{nf.name} :: panel '{title}' leaked {bad}:\n{q}")
        for ctrl in payload.get("pinned_panels") or []:
            cq = str((ctrl.get("config") or {}).get("esql_query") or "")
            vname = str((ctrl.get("config") or {}).get("variable_name") or "")
            for bad in forbidden_otel:
                if bad in cq:
                    leaks.append(f"{nf.name} :: control '{vname}' leaked {bad}:\n{cq}")

    assert not leaks, f"Found {len(leaks)} OTel / native PROMQL leaks:\n\n" + "\n\n".join(leaks[:10])


def test_all_curated_pack_query_overrides_resolve_metric_scoped_on_mixed_cluster():
    """Walk every `panel.query_overrides` entry across all 37 bundled curated
    Grafana packs and materialize its `esql_query` against a mixed OTel +
    `prometheus_native` `SchemaResolver` (`--field-profile` omitted). Every
    metric-bearing override must resolve its `{{label:...}}` and `{{control:...}}`
    placeholders to `labels.<name>` rather than leaking index-global OTel fields
    from unrelated streams."""
    import yaml

    from observability_migration.adapters.source.grafana.panels import (
        _CURATED_QUERY_TOKEN_RE,
        _materialize_curated_query_override,
    )
    from observability_migration.adapters.source.grafana.rules import (
        load_rule_pack_files,
    )
    from observability_migration.adapters.source.grafana.schema import SchemaResolver

    packs_root = (
        REPO_ROOT
        / "observability_migration"
        / "adapters"
        / "source"
        / "grafana"
        / "curated_packs"
    )
    pack_files = sorted(packs_root.glob("grafana_*/pack.yaml"))
    assert len(pack_files) >= 35, f"Expected >=35 curated packs, found {len(pack_files)}"

    forbidden_otel = (
        "service.instance.id",
        "k8s.namespace.name",
        "k8s.pod.name",
        "k8s.cluster.name",
        "k8s.node.name",
        "k8s.container.name",
        "service.name",
        "host.name",
    )

    checked_overrides = 0
    leaks: list[str] = []

    for pack_path in pack_files:
        raw = yaml.safe_load(pack_path.read_text(encoding="utf-8")) or {}
        overrides = ((raw.get("panel") or {}).get("query_overrides")) or []
        if not overrides:
            continue
        rule_pack = load_rule_pack_files([str(pack_path)])

        # Collect every metric and label/control token referenced in this pack's overrides
        metric_names: set[str] = set()
        label_names: set[str] = set()
        for entry in overrides:
            q = str((entry or {}).get("esql_query") or "")
            for m in _CURATED_QUERY_TOKEN_RE.finditer(q):
                kind = m.group("kind")
                name = m.group("name")
                if kind == "metric":
                    metric_names.add(name)
                elif kind in {"label", "control"}:
                    label_names.add(name)
                    target = (rule_pack.control_field_overrides or {}).get(name, name)
                    label_names.add(target)
                    rewritten = (rule_pack.label_rewrites or {}).get(name, name)
                    label_names.add(rewritten)

        field_cache: dict[str, dict[str, Any]] = {
            "system.cpu.utilization": _GAUGE_CAP,
            **{bad: _KEYWORD_CAP for bad in forbidden_otel},
            **{f"metrics.{m}": _GAUGE_CAP for m in metric_names},
            **{f"labels.{lb}": _KEYWORD_CAP for lb in label_names},
        }
        coocc: dict[tuple[str, str], bool] = {}
        for m in metric_names:
            mf = f"metrics.{m}"
            for bad in forbidden_otel:
                coocc[(mf, bad)] = bad == "service.instance.id"  # even when collector stamps service.instance.id!
            for lb in label_names:
                coocc[(mf, f"labels.{lb}")] = True

        resolver = SchemaResolver(
            rule_pack,
            es_url="https://es.example.test",
            index_pattern="metrics-*",
            field_profile=None,
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = field_cache
        resolver._build_discovered_mappings()
        resolver._cooccurrence_cache = coocc

        for entry in overrides:
            q = str((entry or {}).get("esql_query") or "")
            if not q or ("{{label:" not in q and "{{control:" not in q):
                continue
            checked_overrides += 1
            materialized = _materialize_curated_query_override(q, resolver)
            for bad in forbidden_otel:
                if bad in materialized:
                    leaks.append(
                        f"{pack_path.parent.name} :: {entry.get('title_match')!r} leaked {bad}:\n{materialized}"
                    )

    assert checked_overrides >= 50, f"Expected >=50 label/control-bearing curated overrides, checked {checked_overrides}"
    assert not leaks, f"Leaks in {len(leaks)} curated overrides:\n\n" + "\n\n".join(leaks[:10])


def test_live_complex_promql_families_and_alerts_on_mixed_cluster_e2e(tmp_path: Path):
    """Real CLI e2e for `label_replace`, `label_join` ratio, `group_left` enrichment,
    `nested_agg`, `set_or` union, chained/literal `label_values`, AND `--assets dashboards,alerts`
    against a mixed OTel + Prometheus `metrics-*` cluster."""
    in_dir = tmp_path / "complex_input"
    in_dir.mkdir(parents=True, exist_ok=True)
    dashboard = {
        "uid": "redis-complex-mixed",
        "title": "Redis Advanced Mixed Cluster",
        "schemaVersion": 38,
        "templating": {
            "list": [
                {
                    "name": "instance",
                    "type": "query",
                    "query": 'label_values(redis_up{job!="otel-collector"}, instance)',
                    "multi": False,
                    "includeAll": False,
                },
                {
                    "name": "role",
                    "type": "query",
                    "query": 'label_values(redis_instance_info{instance="$instance", role!="sentinel"}, role)',
                    "multi": True,
                    "includeAll": True,
                },
            ]
        },
        "panels": [
            {
                "id": 1,
                "type": "timeseries",
                "title": "Memory By Host (label_replace)",
                "gridPos": {"x": 0, "y": 0, "w": 12, "h": 8},
                "targets": [
                    {
                        "refId": "A",
                        "expr": 'label_replace(sum by (instance) (redis_memory_used_bytes), "host", "$1", "instance", "(.*):9121")',
                        "legendFormat": "{{host}}",
                    }
                ],
            },
            {
                "id": 2,
                "type": "timeseries",
                "title": "Hit Ratio (on join)",
                "gridPos": {"x": 12, "y": 0, "w": 12, "h": 8},
                "targets": [
                    {
                        "refId": "A",
                        "expr": "sum by (instance) (rate(redis_keyspace_hits_total[5m])) / on (instance) sum by (instance) (rate(redis_commands_total[5m]))",
                        "legendFormat": "{{instance}}",
                    }
                ],
            },
            {
                "id": 3,
                "type": "timeseries",
                "title": "Up Enriched With Role (group_left)",
                "gridPos": {"x": 0, "y": 8, "w": 12, "h": 8},
                "targets": [
                    {
                        "refId": "A",
                        "expr": "sum by (instance) (redis_up) * on (instance) group_left (role) redis_instance_info",
                        "legendFormat": "{{instance}} ({{role}})",
                    }
                ],
            },
            {
                "id": 4,
                "type": "stat",
                "title": "Distinct Instances Per Job (nested_agg)",
                "gridPos": {"x": 12, "y": 8, "w": 12, "h": 8},
                "targets": [
                    {
                        "refId": "A",
                        "expr": "count by (job) (count by (job, instance) (redis_up))",
                        "legendFormat": "{{job}}",
                    }
                ],
            },
            {
                "id": 5,
                "type": "timeseries",
                "title": "Primary Or Replica Up (set_or)",
                "gridPos": {"x": 0, "y": 16, "w": 12, "h": 8},
                "targets": [
                    {
                        "refId": "A",
                        "expr": 'redis_up{instance="redis-0:9121"} or redis_up{instance="redis-1:9121"}',
                        "legendFormat": "{{instance}}",
                    }
                ],
                "alert": {
                    "name": "Redis Down Legacy Alert",
                    "frequency": "1m",
                    "for": "5m",
                    "conditions": [
                        {
                            "type": "query",
                            "query": {"params": ["A", "5m", "now"]},
                            "reducer": {"type": "last", "params": []},
                            "evaluator": {"type": "lt", "params": [1]},
                            "operator": {"type": "and"},
                        }
                    ],
                },
            },
        ],
    }
    (in_dir / "redis_complex.json").write_text(json.dumps(dashboard), encoding="utf-8")

    caps = {
        **MIXED_CLUSTER_CAPS,
        "labels.role": _KEYWORD_CAP,
        "metrics.redis_instance_info": _GAUGE_CAP,
    }
    coocc = set(_REDIS_COOCCURRING_LABELS) | {"labels.role"}

    out_dir = tmp_path / "complex_out"
    smoke_path = out_dir / "smoke_report.json"
    with _MixedClusterServer(custom_caps=caps, cooccurring_labels=coocc) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "all",
                "--es-url",
                cluster.url,
                "--kibana-url",
                cluster.url,
                "--upload",
                "--smoke",
                "--smoke-output",
                str(smoke_path),
                # Force ES|QL translation path so all 5 PromQL family translators execute!
                "--translation-mode",
                "esql",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"CLI failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    dashboards_dir = out_dir / "dashboards"
    assert not _schema_failures(dashboards_dir), "Typed Kibana dashboard schema failed"

    report = json.loads((dashboards_dir / "migration_report.json").read_text())
    dash_report = report["dashboards"][0]
    assert dash_report["migrated"] + dash_report["warnings"] == 5, dash_report
    assert dash_report["not_feasible"] == 0, dash_report
    assert dash_report["manual"] == 0, dash_report

    native_files = list((dashboards_dir / "native").glob("*.native.json"))
    native_payload = json.loads(native_files[0].read_text())["payload"]
    queries = _collect_native_queries_by_title(native_payload)
    assert len(queries) == 5, queries
    for title, q in queries.items():
        assert "service.instance.id" not in q, f"{title} leaked service.instance.id:\n{q}"
        assert "k8s.namespace.name" not in q, f"{title} leaked k8s.namespace.name:\n{q}"
    assert "labels.instance" in queries["Memory By Host (label_replace)"], native_payload["panels"][0]
    assert "labels.instance" in queries["Hit Ratio (on join)"]
    assert "labels.role" in queries["Up Enriched With Role (group_left)"]
    assert "labels.instance" in queries["Distinct Instances Per Job (nested_agg)"]
    assert "labels.instance" in queries["Primary Or Replica Up (set_or)"]

    for ctrl in native_payload.get("controls") or []:
        cq = str((ctrl.get("config") or {}).get("esql_query") or ctrl.get("query") or "")
        assert "service.instance.id" not in cq, f"Control leaked service.instance.id: {ctrl}"

    # Verify alerts asset output ALSO has zero OTel leakage!
    alerts_dir = out_dir / "alerts"
    assert alerts_dir.exists()
    for alert_file in alerts_dir.rglob("*.json"):
        alert_text = alert_file.read_text(encoding="utf-8")
        assert "service.instance.id" not in alert_text, (
            f"Alert artifact {alert_file.name} leaked service.instance.id:\n{alert_text}"
        )

    smoke_report = json.loads(smoke_path.read_text())
    assert smoke_report["dashboards"][0]["status"] == "clean", [
        p for p in smoke_report["dashboards"][0]["panels"] if p.get("status") != "pass"
    ]


def test_live_fleet_prometheus_remote_write_mixed_cluster_e2e(tmp_path: Path):
    """Real CLI e2e on a mixed OTel + Elastic Agent / Fleet `prometheus_remote_write`
    cluster (`prometheus.<metric>.{value,counter}` + `prometheus.labels.*` alongside
    OTel `service.instance.id`), both with `--field-profile` omitted and `auto`."""
    in_dir = _stage_redis_763(tmp_path)

    fleet_caps: dict[str, dict[str, Any]] = {
        "@timestamp": {"date": {"type": "date", "searchable": True, "aggregatable": True}},
        "system.cpu.utilization": _GAUGE_CAP,
        "service.instance.id": _KEYWORD_CAP,
        "k8s.namespace.name": _KEYWORD_CAP,
        "prometheus.labels.instance": _KEYWORD_CAP,
        "prometheus.labels.namespace": _KEYWORD_CAP,
        "prometheus.labels.job": _KEYWORD_CAP,
        "prometheus.labels.db": _KEYWORD_CAP,
        "prometheus.labels.cmd": _KEYWORD_CAP,
    }
    for key, val in MIXED_CLUSTER_CAPS.items():
        if key.startswith("metrics.redis_"):
            logical = key.removeprefix("metrics.")
            suffix = ".counter" if val is _COUNTER_CAP else ".value"
            fleet_caps[f"prometheus.{logical}{suffix}"] = val

    fleet_coocc = {
        "prometheus.labels.instance",
        "prometheus.labels.namespace",
        "prometheus.labels.job",
        "prometheus.labels.db",
        "prometheus.labels.cmd",
        "service.instance.id",
    }

    for sub_name, extra_flags in (
        ("fleet_auto", ["--field-profile", "auto", "--translation-mode", "esql"]),
        ("fleet_explicit", ["--field-profile", "prometheus_remote_write", "--translation-mode", "esql"]),
    ):
        out_dir = tmp_path / sub_name
        smoke_path = out_dir / "smoke_report.json"
        with _MixedClusterServer(custom_caps=fleet_caps, cooccurring_labels=fleet_coocc) as cluster:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "observability_migration.app.cli",
                    "migrate",
                    "--source",
                    "grafana",
                    "--input-mode",
                    "files",
                    "--input-dir",
                    str(in_dir),
                    "--output-dir",
                    str(out_dir),
                    "--assets",
                    "dashboards",
                    "--es-url",
                    cluster.url,
                    "--kibana-url",
                    cluster.url,
                    "--upload",
                    "--smoke",
                    "--smoke-output",
                    str(smoke_path),
                    *extra_flags,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, (
                f"[{sub_name}] CLI failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

        dashboards_dir = out_dir / "dashboards"
        assert not _schema_failures(dashboards_dir), f"[{sub_name}] schema failures"
        native_files = list((dashboards_dir / "native").glob("*.native.json"))
        native_payload = json.loads(native_files[0].read_text())["payload"]
        queries = _collect_native_queries_by_title(native_payload)
        assert "prometheus.labels.instance" in queries["Total Memory Usage"], queries["Total Memory Usage"]
        assert "prometheus.redis_memory_used_bytes.value" in queries["Total Memory Usage"], queries["Total Memory Usage"]
        assert "service.instance.id" not in queries["Total Memory Usage"], queries["Total Memory Usage"]
        assert "prometheus.labels.cmd" in queries["Average Time Spent by Command / sec"], queries["Average Time Spent by Command / sec"]
        smoke_report = json.loads(smoke_path.read_text())
        assert smoke_report["dashboards"][0]["status"] == "clean", smoke_report

    # And when `--field-profile` is omitted on a Fleet `prometheus_remote_write`
    # target (default `otel` plan per #270), `field_resolution` explicitly steers
    # the operator to `--field-profile prometheus_remote_write` / `auto`:
    omitted_out = tmp_path / "fleet_omitted"
    with _MixedClusterServer(custom_caps=fleet_caps, cooccurring_labels=fleet_coocc) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(omitted_out),
                "--assets",
                "dashboards",
                "--es-url",
                cluster.url,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0
    omitted_report = json.loads((omitted_out / "dashboards" / "migration_report.json").read_text())
    field_res = omitted_report.get("field_discovery") or {}
    guidance = field_res.get("operator_guidance") or {}
    assert guidance.get("suggested_field_profile") == "prometheus_remote_write", field_res


def test_explicit_otel_profile_single_command_migrate_upload_smoke_rolls_folded_gap_into_report_e2e(tmp_path: Path):
    """When an operator explicitly forces `--field-profile otel` against a Prometheus
    mixed cluster in a single `obs-migrate migrate --upload --smoke` invocation,
    `--smoke` catches the folded `Total Memory Usage` `CONCAT` blank prefix (#506),
    writes the proven `labels.instance` hint to `smoke_report.json`, and merges
    `null_series` into `migration_report.json` panel `runtime_rollups`."""
    in_dir = _stage_redis_763(tmp_path)
    out_dir = tmp_path / "forced_otel_out"
    smoke_path = out_dir / "smoke_report.json"

    with _MixedClusterServer() as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "dashboards",
                "--field-profile",
                "otel",
                "--es-url",
                cluster.url,
                "--kibana-url",
                cluster.url,
                "--upload",
                "--smoke",
                "--smoke-output",
                str(smoke_path),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"CLI failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    smoke_report = json.loads(smoke_path.read_text())
    dash_smoke = smoke_report["dashboards"][0]
    assert dash_smoke["status"] == "has_binding_gaps", dash_smoke
    null_by_title = {p["panel"]: p for p in dash_smoke.get("null_series_panels") or []}
    assert "Total Memory Usage" in null_by_title, null_by_title
    assert "service.instance.id" in null_by_title["Total Memory Usage"]["null_columns"]
    assert any(
        "labels.instance" in h for h in (null_by_title["Total Memory Usage"].get("hints") or [])
    ), null_by_title["Total Memory Usage"]

    report = json.loads((out_dir / "dashboards" / "migration_report.json").read_text())
    panels_by_title = {p["title"]: p for p in report["dashboards"][0]["panels"]}
    assert "null_series" in (panels_by_title["Total Memory Usage"].get("runtime_rollups") or []), (
        panels_by_title["Total Memory Usage"]
    )


def test_alerts_only_migration_on_mixed_cluster_resolves_labels_instance_e2e(tmp_path: Path):
    """`obs-migrate migrate --assets alerts` (without dashboards and without
    `--field-profile`) constructs `_build_alert_schema_resolver`. On a mixed
    OTel + Prometheus cluster where collector-stamped `service.instance.id` AND `labels.instance`
    both co-occur on Redis documents, migrated ES|QL alert rules must resolve
    `instance` to `labels.instance` rather than `service.instance.id`."""
    in_dir = tmp_path / "alerts_only_in"
    in_dir.mkdir(parents=True, exist_ok=True)
    unified_rules = [
        {
            "uid": "redis-high-mem-alert",
            "title": "Redis High Memory By Instance",
            "ruleGroup": "redis-alerts",
            "folderUID": "folder-1",
            "condition": "C",
            "for": "5m",
            "noDataState": "OK",
            "execErrState": "Error",
            "isPaused": False,
            "labels": {},
            "annotations": {"summary": "Redis memory above threshold"},
            "data": [
                {
                    "refId": "A",
                    "datasourceUid": "prom-uid",
                    "relativeTimeRange": {"from": 300, "to": 0},
                    "model": {
                        "expr": 'max by (instance) (redis_memory_used_bytes{instance=~"redis.*"})',
                    },
                },
                {
                    "refId": "B",
                    "datasourceUid": "__expr__",
                    "relativeTimeRange": {"from": 0, "to": 0},
                    "model": {"type": "reduce", "reducer": "last"},
                },
                {
                    "refId": "C",
                    "datasourceUid": "__expr__",
                    "relativeTimeRange": {"from": 0, "to": 0},
                    "model": {
                        "type": "threshold",
                        "conditions": [{"evaluator": {"type": "gt", "params": [1073741824]}}],
                    },
                },
            ],
        }
    ]
    (in_dir / "alert_rules.json").write_text(json.dumps(unified_rules), encoding="utf-8")
    (in_dir / "grafana_datasources.json").write_text(
        json.dumps([{"uid": "prom-uid", "type": "prometheus", "name": "Prometheus"}]),
        encoding="utf-8",
    )
    (in_dir / "grafana_rule_groups.json").write_text(
        json.dumps([{"folderUid": "folder-1", "title": "redis-alerts", "interval": 60}]),
        encoding="utf-8",
    )

    # Test BOTH in the real CLI `--assets alerts` pipeline:
    # (a) Native PROMQL alert on a flat-metric mixed cluster (`bare_metrics=True`),
    #     where `service.instance.id` and `labels.instance` both co-occur on Redis docs
    #     and `#448` label rewriting is active (`schema_profile is None`): must keep
    #     bare `instance` (backed by `labels.instance`), NEVER rewrite to `service.instance.id`!
    # (b) ES|QL-translated element-wise ratio alert (`redis_memory_used_bytes / redis_memory_max_bytes`,
    #     routed through `_esql_translated_alert_query` via `requires_esql_for_vector_match` #376)
    #     on a mixed `metrics-*` cluster where BOTH `service.instance.id` and `labels.instance`
    #     co-occur: must emit `labels.instance`, NEVER `service.instance.id`!
    unified_rules.append(
        {
            "uid": "redis-esql-ratio-alert",
            "title": "Redis Memory Utilization Ratio By Instance",
            "ruleGroup": "redis-alerts",
            "folderUID": "folder-1",
            "condition": "C",
            "for": "5m",
            "noDataState": "OK",
            "execErrState": "Error",
            "isPaused": False,
            "labels": {},
            "annotations": {"summary": "Redis memory ratio above 80%"},
            "data": [
                {
                    "refId": "A",
                    "datasourceUid": "prom-uid",
                    "relativeTimeRange": {"from": 300, "to": 0},
                    "model": {
                        "expr": 'redis_memory_used_bytes{instance=~"redis.*"} / redis_memory_max_bytes{instance=~"redis.*"}',
                    },
                },
                {
                    "refId": "B",
                    "datasourceUid": "__expr__",
                    "relativeTimeRange": {"from": 0, "to": 0},
                    "model": {"type": "reduce", "reducer": "last"},
                },
                {
                    "refId": "C",
                    "datasourceUid": "__expr__",
                    "relativeTimeRange": {"from": 0, "to": 0},
                    "model": {
                        "type": "threshold",
                        "conditions": [{"evaluator": {"type": "gt", "params": [0.8]}}],
                    },
                },
            ],
        }
    )
    (in_dir / "alert_rules.json").write_text(json.dumps(unified_rules), encoding="utf-8")

    out_dir = tmp_path / "alerts_only_out"
    with _MixedClusterServer(
        bare_metrics=True,
        cooccurring_labels={"service.instance.id", "labels.instance"},
    ) as cluster:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "alerts",
                "--es-url",
                cluster.url,
                "--kibana-url",
                cluster.url,
                "--kibana-api-key",
                "test-key",
                "--upload",
                "--create-alert-rules",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"CLI failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        uploaded_rules = list(cluster.alerting_rules_store.values())

    assert len(uploaded_rules) == 2, uploaded_rules
    alerts_serialized = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted((out_dir / "alerts").rglob("*.json"))
    )
    assert "service.instance.id" not in alerts_serialized, alerts_serialized
    uploaded_serialized = json.dumps(uploaded_rules)
    assert "service.instance.id" not in uploaded_serialized, uploaded_serialized
    assert "max by (`labels.instance`)" in uploaded_serialized, uploaded_serialized
    assert "RENAME `labels.instance` AS instance" in uploaded_serialized, uploaded_serialized
    assert "labels.instance" in uploaded_serialized, uploaded_serialized


def test_redis_763_cli_honors_canonical_elasticsearch_and_kibana_endpoint_env_vars(
    tmp_path: Path,
) -> None:
    """When an operator exports ``ELASTICSEARCH_ENDPOINT``, ``KIBANA_ENDPOINT``,
    and ``KEY`` (per ``docs/command-contract.md``) and runs ``obs-migrate migrate
    --source grafana ... --upload`` without explicit ``--es-url`` / ``--kibana-url``
    flags, schema discovery MUST still run against ``ELASTICSEARCH_ENDPOINT`` so
    panels emit ``labels.instance`` instead of silently falling back offline to
    ``service.instance.id``.
    """
    assert REDIS_763_PATH.is_file()
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    shutil.copy2(REDIS_763_PATH, in_dir / "redis_763.json")
    out_dir = tmp_path / "env_only_out"

    with _MixedClusterServer(
        bare_metrics=True,
        cooccurring_labels={"service.instance.id", "labels.instance"},
    ) as cluster:
        env = {
            k: v
            for k, v in __import__("os").environ.items()
            if k not in {"ES_URL", "KIBANA_URL", "ES_API_KEY", "KIBANA_API_KEY"}
        }
        env["ELASTICSEARCH_ENDPOINT"] = cluster.url
        env["KIBANA_ENDPOINT"] = cluster.url
        env["KEY"] = "test-key"

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "observability_migration.app.cli",
                "migrate",
                "--source",
                "grafana",
                "--input-mode",
                "files",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--assets",
                "dashboards",
                "--upload",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"CLI failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert len(cluster.dashboards_api_store) == 1
        uploaded = next(iter(cluster.dashboards_api_store.values()))

    serialized = json.dumps(uploaded)
    assert "service.instance.id" not in serialized, serialized
    assert "labels.instance" in serialized, serialized






