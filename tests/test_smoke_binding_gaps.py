# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

"""Post-upload smoke evidence for labels bound to fields the data lacks.

Reproduces the Grafana 763 Redis failure on a Prometheus remote-write target:
``service.instance.id`` is mapped on ``metrics-*`` (another stream has it) but
null on the Redis documents, which carry ``instance`` / ``labels.instance``.
Before, smoke reported such a dashboard ``clean``: queries ran and returned
rows. Now the all-null breakdown, the option-less control and the native
PROMQL panels that break on its null parameter are each reported, with a hint
proven by re-running the query with the working spelling.
"""

import json
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from observability_migration.adapters.source.grafana import smoke
from observability_migration.adapters.source.grafana.verification import _semantic_gate
from observability_migration.targets.kibana.smoke_integration import merge_smoke_into_results

_TS = "2026-10-29T11:00:00.000Z"
_KEYWORD = {"keyword": {"type": "keyword", "searchable": True, "aggregatable": True}}


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


def _label_column(query):
    """The label field the query groups or keeps, as the fake target sees it."""
    for name in ("labels.instance", "service.instance.id", "instance"):
        if re.search(r"(?<![\w.?])`?" + re.escape(name) + r"`?(?![\w.])", query):
            return name
    return ""


class _RemoteWriteTarget:
    """Fake ES for the customer layout: ``instance`` has values, the OTel field does not."""

    def __init__(self, existing=("instance", "labels.instance", "service.instance.id")):
        self.existing = set(existing)
        self.queries = []

    def post(self, url, params=None, json=None, headers=None, timeout=None, **_kwargs):
        query = json["query"]
        self.queries.append(query)
        label = _label_column(query)
        value = None if label in ("", "service.instance.id") else "redis-a:9121"
        if query.lstrip().startswith("PROMQL"):
            return _FakeResponse({"columns": [{"name": "value", "type": "double"}], "values": [[3.0]]})
        if "MV_APPEND" in query:  # control options query
            values = [[".*"]] + ([[value]] if value else [])
            return _FakeResponse({"columns": [{"name": label, "type": "keyword"}], "values": values})
        return _FakeResponse(
            {
                "columns": [
                    {"name": "time_bucket", "type": "date"},
                    {"name": label, "type": "keyword"},
                    {"name": "used", "type": "double"},
                ],
                "values": [[_TS, value, 1048576.0], [_TS, value, 1050000.0]],
            }
        )

    def get(self, url, params=None, headers=None, timeout=None, verify=None):
        requested = params["fields"].split(",")
        return _FakeResponse({"fields": {name: _KEYWORD for name in requested if name in self.existing}})


def _lens_panel(index, title, query):
    return {
        "panelIndex": f"p{index}",
        "type": "lens",
        # Dashboards API uploads carry the title here, not on the attributes.
        "embeddableConfig": {"title": title, "attributes": {"state": {"query": {"esql": query}}}},
        "gridData": {"x": 0, "y": index * 8, "w": 24, "h": 8},
    }


_MEMORY_QUERY = (
    "TS metrics-* | WHERE (MV_COUNT(?instance) == 0 OR MV_CONTAINS(TO_STRING(?instance), service.instance.id)) "
    "| STATS used = AVG(LAST_OVER_TIME(redis_memory_used_bytes)) BY time_bucket = TBUCKET(75, ?_tstart, ?_tend), "
    "service.instance.id | KEEP time_bucket, `service.instance.id`, used"
)
_CLIENTS_QUERY = (
    "PROMQL index=metrics-* start=?_tstart end=?_tend buckets=50 "
    "value=(sum(redis_connected_clients{instance=~?instance}))"
)
_CONTROL_QUERY = (
    "FROM metrics-* | WHERE redis_up IS NOT NULL AND `service.instance.id` IS NOT NULL "
    "| STATS count = COUNT(*) BY `service.instance.id` | EVAL options = MV_APPEND(\".*\", `service.instance.id`) "
    "| MV_EXPAND options | STATS count = COUNT(*) BY options | KEEP options "
    "| RENAME options AS `service.instance.id`"
)


def _saved_object():
    return {
        "id": "redis",
        "attributes": {
            "title": "Redis",
            "panelsJSON": json.dumps(
                [_lens_panel(0, "Total Memory Usage", _MEMORY_QUERY), _lens_panel(1, "Clients", _CLIENTS_QUERY)]
            ),
            "pinned_panels": {
                "panels": {
                    "c1": {
                        "type": "esql_control",
                        "config": {"title": "instance", "variable_name": "instance", "esql_query": _CONTROL_QUERY},
                    }
                }
            },
        },
    }


def _inspect(target):
    session = mock.Mock()
    session.post.side_effect = target.post
    with mock.patch.object(smoke.requests, "Session", return_value=session), \
            mock.patch.object(smoke.requests, "post", side_effect=target.post), \
            mock.patch.object(smoke.requests, "get", side_effect=target.get):
        return smoke.inspect_dashboard(_saved_object(), "http://es", timeout=30)


class InspectDashboardBindingGapTests(unittest.TestCase):
    def test_reports_null_series_and_control_without_options(self):
        result = _inspect(_RemoteWriteTarget())

        self.assertEqual(result["status"], "has_binding_gaps")
        [memory] = result["null_series_panels"]
        self.assertEqual(memory["panel"], "Total Memory Usage")
        self.assertEqual(memory["null_columns"], ["service.instance.id"])
        [control] = result["empty_controls"]
        self.assertEqual((control["variable"], control["field"], control["options"]), ("instance", "service.instance.id", 0))
        self.assertEqual(control["dependent_panels"], ["Total Memory Usage", "Clients"])
        self.assertEqual(control["native_promql_dependents"], ["Clients"])

    def test_hint_names_only_spellings_proven_to_return_values(self):
        result = _inspect(_RemoteWriteTarget())

        [hint] = result["null_series_panels"][0]["hints"]
        self.assertIn("`instance`, `labels.instance`", hint)
        self.assertIn("--field-profile prometheus_native", hint)
        self.assertIn("`instance`", result["empty_controls"][0]["hint"])

    def test_hint_reports_a_data_gap_when_no_spelling_has_values(self):
        # Only the OTel field is mapped: no alternative exists to prove.
        result = _inspect(_RemoteWriteTarget(existing=("service.instance.id",)))

        [hint] = result["null_series_panels"][0]["hints"]
        self.assertIn("data gap, not a field-mapping error", hint)

    def test_control_whose_options_query_fails_is_reported_with_a_hint(self):
        # Kibana 9.7 rig: no stream maps the guessed field, so the options query
        # errors instead of returning nothing; the control is just as unusable.
        target = _RemoteWriteTarget()
        real_post = target.post

        def post(url, params=None, json=None, **kwargs):
            if "MV_APPEND" in json["query"] and "service.instance.id" in json["query"]:
                return _FakeResponse(
                    {"error": {"reason": "Found 1 problem\nline 1:46: Unknown column [service.instance.id]"}},
                    status_code=400,
                )
            return real_post(url, params=params, json=json, **kwargs)

        target.post = post
        result = _inspect(target)

        [control] = result["empty_controls"]
        self.assertEqual((control["status"], control["field"]), ("fail", "service.instance.id"))
        self.assertIn("`instance`", control["hint"])
        self.assertEqual(result["status"], "has_binding_gaps")

    def test_correctly_bound_dashboard_is_clean(self):
        target = _RemoteWriteTarget()
        saved = _saved_object()
        attrs = saved["attributes"]
        attrs["panelsJSON"] = attrs["panelsJSON"].replace("service.instance.id", "instance")
        control = attrs["pinned_panels"]["panels"]["c1"]["config"]
        control["esql_query"] = control["esql_query"].replace("service.instance.id", "instance")
        session = mock.Mock()
        session.post.side_effect = target.post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=target.post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        self.assertEqual(result["status"], "clean")
        self.assertEqual(result["controls"][0]["options"], 1)
        self.assertEqual(result["null_series_panels"], [])


class FailingPanelHintTests(unittest.TestCase):
    """Offline guesses against a target where no stream maps the guessed field
    fail outright; those panels get the same evidence-backed hint."""

    def _target(self, query_has_two_missing=False):
        target = _RemoteWriteTarget(existing=("instance", "labels.instance"))
        real_post = target.post

        def post(url, params=None, json=None, **kwargs):
            query = json["query"]
            missing = [name for name in ("service.instance.id", "k8s.namespace.name") if name in query]
            if missing:
                reason = f"Found {len(missing)} problem\n" + "\n".join(
                    f"line 1:1: Unknown column [{name}]" for name in missing
                )
                return _FakeResponse({"error": {"reason": reason}}, status_code=400)
            return real_post(url, params=params, json=json, **kwargs)

        target.post = post
        return target

    def _inspect(self, target, query):
        saved = {"id": "d", "attributes": {"title": "D", "panelsJSON": json.dumps([_lens_panel(0, "Memory", query)])}}
        session = mock.Mock()
        session.post.side_effect = target.post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=target.post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            return smoke.inspect_dashboard(saved, "http://es", timeout=30)

    def test_unknown_column_gets_the_working_spelling(self):
        result = self._inspect(self._target(), _MEMORY_QUERY)
        [panel] = result["failing_panels"]
        [hint] = panel["hints"]
        self.assertIn("`instance`, `labels.instance`", hint)
        self.assertIn("prometheus_native", hint)

    def test_failing_panels_on_same_index_get_hints_from_their_own_query(self):
        # Both panels fail on the same missing field and index, but only the
        # first panel's metric has values under another spelling. Reusing the
        # first panel's hint would misclassify the second panel's data gap.
        target = _RemoteWriteTarget(existing=("instance", "labels.instance"))
        real_post = target.post

        def post(url, params=None, json=None, **kwargs):
            query = json["query"]
            if "service.instance.id" in query:
                return _FakeResponse(
                    {"error": {"reason": "line 1:1: Unknown column [service.instance.id]"}},
                    status_code=400,
                )
            if "blocked_memory_used_bytes" in query:
                label = _label_column(query)
                return _FakeResponse(
                    {
                        "columns": [
                            {"name": "time_bucket", "type": "date"},
                            {"name": label, "type": "keyword"},
                            {"name": "used", "type": "double"},
                        ],
                        "values": [[_TS, None, 1048576.0]],
                    }
                )
            return real_post(url, params=params, json=json, **kwargs)

        target.post = post
        blocked_query = _MEMORY_QUERY.replace("redis_memory_used_bytes", "blocked_memory_used_bytes")
        saved = {
            "id": "d",
            "attributes": {
                "title": "D",
                "panelsJSON": json.dumps(
                    [_lens_panel(0, "Memory", _MEMORY_QUERY), _lens_panel(1, "Blocked Memory", blocked_query)]
                ),
            },
        }
        session = mock.Mock()
        session.post.side_effect = target.post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=target.post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        memory, blocked = result["failing_panels"]
        self.assertIn("`instance`", memory["hints"][0])
        self.assertNotIn("data gap", memory["hints"][0])
        self.assertIn("data gap", blocked["hints"][0])

    def test_several_missing_fields_do_not_read_as_a_data_gap(self):
        query = _MEMORY_QUERY.replace("| KEEP", "| WHERE k8s.namespace.name IS NOT NULL | KEEP")
        result = self._inspect(self._target(), query)
        namespace_hint, instance_hint = result["failing_panels"][0]["hints"]
        # `instance` exists, so the instance field is a mapping error even
        # though the query still fails on the other missing field...
        self.assertIn("other missing fields", instance_hint)
        self.assertNotIn("data gap", instance_hint)
        # ...while no spelling of namespace exists on this target at all.
        self.assertIn("data gap", namespace_hint)


class HelperTests(unittest.TestCase):
    def test_null_dimension_columns(self):
        columns = [{"name": "t", "type": "date"}, {"name": "host", "type": "keyword"}, {"name": "v", "type": "double"}]
        self.assertEqual(smoke._null_dimension_columns(columns, [[_TS, None, 1.0], [_TS, None, 2.0]]), ["host"])
        # Some rows labelled: a real breakdown with a gap, not a binding error.
        self.assertEqual(smoke._null_dimension_columns(columns, [[_TS, None, 1.0], [_TS, "a", 2.0]]), [])
        # No measure values: that is an empty panel, reported as such elsewhere.
        self.assertEqual(smoke._null_dimension_columns(columns, [[_TS, None, None]]), [])
        self.assertEqual(smoke._null_dimension_columns(columns, []), [])

    def test_all_measures_null(self):
        columns = [{"name": "value", "type": "double"}, {"name": "host", "type": "keyword"}]
        self.assertTrue(smoke._all_measures_null(columns, [[None, "a"]]))
        self.assertFalse(smoke._all_measures_null(columns, [[None, "a"], [0.0, "b"]]))
        self.assertFalse(smoke._all_measures_null(columns, []))
        self.assertFalse(smoke._all_measures_null([{"name": "host", "type": "keyword"}], [["a"]]))

    def test_rows_of_null_values_are_an_empty_panel_with_a_reason(self):
        # Grafana 763 "Memory Usage" with Redis maxmemory 0: used / max is null,
        # Kibana shows "No results found", but the query returns one row (#482).
        saved = {
            "id": "d",
            "attributes": {
                "title": "D",
                "panelsJSON": json.dumps(
                    [_lens_panel(0, "Memory Usage", "TS metrics-* | EVAL value = used / max | KEEP value")]
                ),
            },
        }
        session = mock.Mock()
        session.post.return_value = _FakeResponse(
            {"columns": [{"name": "value", "type": "double"}], "values": [[None]]}
        )
        with mock.patch.object(smoke.requests, "Session", return_value=session):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        self.assertEqual(result["status"], "has_empty_panels")
        [panel] = result["empty_panels"]
        self.assertEqual((panel["panel"], panel["rows"]), ("Memory Usage", 1))
        self.assertIn("division by zero", panel["empty_reason"])

    def test_extract_dashboard_controls_reads_both_storage_shapes(self):
        pinned = {"panels": {"a": {"type": "esql_control", "config": {"variable_name": "x", "esql_query": "FROM m"}}}}
        legacy = {"b": {"type": "esqlControl", "explicitInput": {"variableName": "y", "esqlQuery": "FROM n", "title": "Y"}}}
        controls = smoke.extract_dashboard_controls(
            {"pinned_panels": json.dumps(pinned), "controlGroupInput": {"panelsJSON": json.dumps(legacy)}}
        )
        self.assertEqual(
            [(c["variable"], c["title"], c["query"]) for c in controls], [("x", "x", "FROM m"), ("y", "Y", "FROM n")]
        )
        self.assertEqual(smoke.extract_dashboard_controls({}), [])

    def test_panel_title_prefers_embeddable_title_over_panel_index(self):
        self.assertEqual(smoke._panel_title({"panelIndex": "uuid", "embeddableConfig": {"title": "Clients"}}), "Clients")
        self.assertEqual(smoke._panel_title({"panelIndex": "uuid"}), "uuid")

    def test_panels_binding_variable_ignores_identifier_params(self):
        bound, native = smoke._panels_binding_variable(
            "instance",
            [
                ("es", ["FROM m | WHERE x == ?instance"]),
                ("field", ["FROM m | STATS BY ??instance"]),
                ("promql", ["PROMQL index=m value=(up{instance=~?instance})"]),
                ("other", ["FROM m | WHERE x == ?instance_name"]),
            ],
        )
        self.assertEqual((bound, native), (["es", "promql"], ["promql"]))

    def test_substitute_field_respects_boundaries(self):
        query = "FROM m | WHERE MV_CONTAINS(?instance, service.instance.id) | KEEP `service.instance.id`, labels.instance"
        self.assertEqual(
            smoke._substitute_field(query, "service.instance.id", "labels.instance"),
            "FROM m | WHERE MV_CONTAINS(?instance, `labels.instance`) | KEEP `labels.instance`, labels.instance",
        )
        self.assertEqual(smoke._substitute_field("BY instance, labels.instance", "instance", "host"), "BY host, labels.instance")

    def test_alternative_label_fields(self):
        self.assertEqual(
            smoke._alternative_label_fields("service.instance.id")[:3], ["instance", "labels.instance", "prometheus.labels.instance"]
        )
        self.assertIn("instance", smoke._alternative_label_fields("labels.instance"))
        self.assertIn("service.instance.id", smoke._alternative_label_fields("instance"))


def _duration_panel(title, decimals, field="v"):
    """Lens state as Kibana 9.6+ stores the Dashboards API ``duration`` format."""
    params = {"compact": True, "fromUnit": "seconds", "toUnit": "humanizePrecise"}
    if decimals is not None:
        params["decimals"] = decimals
    panel = _lens_panel(0, title, f"TS metrics-* | KEEP t, {field}")
    panel["embeddableConfig"]["attributes"]["state"]["datasourceStates"] = {
        "textBased": {
            "layers": {
                "l0": {
                    "columns": [
                        {"fieldName": "t", "meta": {"type": "date"}},
                        {"fieldName": field, "params": {"format": {"id": "duration", "params": params}}},
                    ]
                }
            }
        }
    }
    return panel


class ControlSelectionBindingTests(unittest.TestCase):
    """Smoke must bind ``?var`` to the control's stored selection, as Kibana does.

    K8s Views Global: ``MV_COUNT(?job) == 0 OR MV_CONTAINS(?job, job)`` matched
    nothing when smoke sent the string ``.*``, so panels with data were "empty".
    """

    def test_control_param_values(self):
        controls = [
            {"variable": "job", "selected": ["node", "kubelet"], "multi": True},
            {"variable": "cluster", "selected": ["prod"], "multi": False},
            {"variable": "pod", "selected": [], "multi": True},
        ]
        self.assertEqual(smoke.control_param_values(controls), {"job": ["node", "kubelet"], "cluster": "prod"})

    def test_panel_queries_use_the_stored_selection(self):
        query = "TS metrics-* | WHERE MV_COUNT(?job) == 0 OR MV_CONTAINS(?job, job) | STATS v = SUM(x) BY t"
        saved = {
            "id": "d",
            "attributes": {
                "title": "D",
                "panelsJSON": json.dumps([_lens_panel(0, "CPU", query)]),
                "pinned_panels": {
                    "panels": {
                        "c": {
                            "type": "esql_control",
                            "config": {
                                "variable_name": "job", "variable_type": "multi_values",
                                "esql_query": "FROM m | STATS BY job", "selected_options": ["node"],
                            },
                        }
                    }
                },
            },
        }

        def post(url, params=None, json=None, **kwargs):
            bound = {k: v for p in json.get("params", []) for k, v in p.items()}
            if json["query"].startswith("FROM m"):
                return _FakeResponse({"columns": [{"name": "job", "type": "keyword"}], "values": [["node"]]})
            value = 1.0 if bound.get("job") == ["node"] else None
            return _FakeResponse({"columns": [{"name": "v", "type": "double"}], "values": [[value]]})

        session = mock.Mock()
        session.post.side_effect = post
        with mock.patch.object(smoke.requests, "Session", return_value=session):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        self.assertEqual(result["status"], "clean")
        self.assertEqual(result["empty_panels"], [])


class TimeWindowTests(unittest.TestCase):
    """Smoke queries the window a viewer sees on load, not a fixed hour.

    Node Exporter disk graphs (saved ``now-15m``) peaked at 3 ms in its own
    window but 0.5 ms in smoke's hour, so smoke flagged an axis Kibana draws fine.
    """

    def test_relative_time_window(self):
        self.assertEqual(smoke.relative_time_window("now-15m", "now"), smoke.timedelta(minutes=15))
        self.assertEqual(smoke.relative_time_window("now-7d"), smoke.timedelta(days=7))
        self.assertIsNone(smoke.relative_time_window("now-1h", "now-5m"))
        self.assertIsNone(smoke.relative_time_window("2026-10-01T00:00:00Z"))

    def test_panels_use_their_override_then_the_saved_dashboard_range(self):
        dashboard_panel = _lens_panel(0, "Disk", "TS m | WHERE @timestamp >= ?_tstart | STATS v = MAX(x)")
        override_panel = _lens_panel(1, "Clients", "PROMQL index=m start=?_tstart end=?_tend value=(up)")
        override_panel["embeddableConfig"]["timeRange"] = {"from": "now-1m", "to": "now"}
        saved = {
            "id": "d",
            "attributes": {
                "title": "D", "timeRestore": True, "timeFrom": "now-15m", "timeTo": "now",
                "panelsJSON": json.dumps([dashboard_panel, override_panel]),
            },
        }
        seen = []

        def post(url, params=None, json=None, **kwargs):
            seen.append(json)
            return _FakeResponse({"columns": [{"name": "v", "type": "double"}], "values": [[1.0]]})

        session = mock.Mock()
        session.post.side_effect = post
        with mock.patch.object(smoke.requests, "Session", return_value=session):
            smoke.inspect_dashboard(saved, "http://es", timeout=30)

        esql, promql = seen
        self.assertIn("NOW() - 900 seconds", esql["query"])
        bounds = {k: v for p in promql["params"] for k, v in p.items()}
        start = smoke.datetime.fromisoformat(bounds["_tstart"].replace("Z", "+00:00"))
        end = smoke.datetime.fromisoformat(bounds["_tend"].replace("Z", "+00:00"))
        self.assertEqual(end - start, smoke.timedelta(minutes=1))


class UnreadableAxisTests(unittest.TestCase):
    """#480: a 0.2 ms series with Kibana 9.6+'s ``decimals: 0`` duration reads "0 ms" on every tick."""

    def _inspect(self, panel, values):
        saved = {"id": "d", "attributes": {"title": "D", "panelsJSON": json.dumps([panel])}}
        session = mock.Mock()
        session.post.return_value = _FakeResponse(
            {
                "columns": [{"name": "t", "type": "date"}, {"name": "v", "type": "double"}],
                "values": [[_TS, value] for value in values],
            }
        )
        with mock.patch.object(smoke.requests, "Session", return_value=session):
            return smoke.inspect_dashboard(saved, "http://es", timeout=30)

    def test_sub_millisecond_series_with_zero_decimals_is_flagged(self):
        result = self._inspect(_duration_panel("Time Spent", 0), [0.00012, 0.00028])

        self.assertEqual(result["status"], "has_unreadable_axes")
        [panel] = result["unreadable_axis_panels"]
        self.assertEqual(panel["unreadable_axes"], [{"column": "v", "peak_seconds": 0.00028, "decimals": 0}])

    def test_readable_cases_are_not_flagged(self):
        cases = {
            "series reaches 1 ms": (_duration_panel("T", 0), [0.0002, 0.006]),
            "format keeps decimals (Kibana 9.5 style)": (_duration_panel("T", None), [0.0002]),
            "two decimals show 0.28 ms": (_duration_panel("T", 2), [0.00028]),
            "all zero": (_duration_panel("T", 0), [0.0, 0.0]),
        }
        for name, (panel, values) in cases.items():
            with self.subTest(name):
                result = self._inspect(panel, values)
                self.assertEqual(result["unreadable_axis_panels"], [])
                self.assertEqual(result["status"], "clean")


class MergeAndGateTests(unittest.TestCase):
    def test_rollups_reach_the_verification_gate(self):
        smoke_report = {
            "dashboards": [
                {
                    "id": "redis",
                    "title": "Redis",
                    "panels": [
                        {"panel": "Total Memory Usage", "status": "null_series"},
                        {"panel": "Clients", "status": "pass"},
                        {"panel": "Uptime", "status": "pass"},
                    ],
                    "empty_controls": [
                        {"dependent_panels": ["Total Memory Usage", "Clients"], "native_promql_dependents": ["Clients"]}
                    ],
                    "unreadable_axis_panels": [{"panel": "Uptime"}],
                }
            ]
        }
        panels = [SimpleNamespace(title=t, status="migrated", runtime_rollups=[]) for t in ("Total Memory Usage", "Clients", "Uptime")]
        result = SimpleNamespace(dashboard_title="Redis", kibana_saved_object_id="redis", panel_results=panels)

        summary = merge_smoke_into_results([result], smoke_report)

        self.assertEqual(
            (summary["null_series"], summary["control_unbound"], summary["control_null_param"],
             summary["unreadable_axis"]),
            (1, 2, 1, 1),
        )
        memory, clients, uptime = panels
        self.assertEqual(memory.runtime_rollups, ["null_series", "control_unbound"])
        self.assertEqual(clients.runtime_rollups, ["control_unbound", "control_null_param"])
        self.assertEqual(uptime.runtime_rollups, ["unreadable_axis"])
        gates = [_semantic_gate(p, None, [], p.runtime_rollups) for p in panels]
        self.assertEqual(gates, ["Yellow", "Red", "Yellow"])


_FOLDED_MEMORY_QUERY = (
    "TS metrics-* "
    "| WHERE (MV_COUNT(?instance) == 0 OR MV_CONTAINS(TO_STRING(?instance), service.instance.id)) "
    "| STATS used = AVG(LAST_OVER_TIME(metrics.redis_memory_used_bytes)), "
    "max = AVG(LAST_OVER_TIME(metrics.redis_memory_max_bytes)) "
    "BY time_bucket = TBUCKET(75, ?_tstart, ?_tend), service.instance.id "
    "| KEEP time_bucket, `service.instance.id`, used, max\n"
    "| EVAL _series = [\"used\", \"max\"]\n"
    "| MV_EXPAND _series\n"
    "| EVAL _value = CASE(_series == \"used\", TO_DOUBLE(used), TO_DOUBLE(max)), "
    "_series = CONCAT(COALESCE(TO_STRING(`service.instance.id`), \"\"), \" - \", _series)\n"
    "| KEEP time_bucket, _series, _value\n"
    "| LIMIT 1000"
)


class _FoldedCompositeTarget:
    """Fake ES where `labels.instance` carries `redis-a:9121` and `service.instance.id` is null."""

    def __init__(self, existing=("labels.instance", "service.instance.id")):
        self.existing = set(existing)

    def post(self, url, params=None, json=None, headers=None, timeout=None, **_kwargs):
        query = json["query"]
        label = _label_column(query)
        prefix = "" if label in ("", "service.instance.id") else "redis-a:9121"
        return _FakeResponse(
            {
                "columns": [
                    {"name": "time_bucket", "type": "date"},
                    {"name": "_series", "type": "keyword"},
                    {"name": "_value", "type": "double"},
                ],
                "values": [
                    [_TS, f"{prefix} - used", 1048576.0],
                    [_TS, f"{prefix} - max", 2097152.0],
                ],
            }
        )

    def get(self, url, params=None, headers=None, timeout=None, verify=None):
        requested = params["fields"].split(",")
        return _FakeResponse({"fields": {name: _KEYWORD for name in requested if name in self.existing}})


class CompositeSeriesBindingGapTests(unittest.TestCase):
    """Issue #506: folded multi-metric breakdown (`_series = CONCAT(COALESCE(TO_STRING(split), ""), " - ", _series)`)
    produces non-null ` - used` / ` - max` strings when `split` is null on every row."""

    def test_folded_multi_metric_blank_prefix_detected_and_hinted(self):
        target = _FoldedCompositeTarget()
        saved = {
            "id": "redis-folded",
            "attributes": {
                "title": "Redis",
                "panelsJSON": json.dumps([_lens_panel(0, "Total Memory Usage", _FOLDED_MEMORY_QUERY)]),
            },
        }
        session = mock.Mock()
        session.post.side_effect = target.post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=target.post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        self.assertEqual(result["status"], "has_binding_gaps")
        [memory] = result["null_series_panels"]
        self.assertEqual(memory["panel"], "Total Memory Usage")
        self.assertEqual(memory["null_columns"], ["service.instance.id"])
        [hint] = memory["hints"]
        self.assertIn("`labels.instance`", hint)
        self.assertIn("--field-profile prometheus_native", hint)

    def test_folded_multi_metric_with_populated_prefix_is_clean(self):
        target = _FoldedCompositeTarget()
        valid_query = _FOLDED_MEMORY_QUERY.replace("service.instance.id", "labels.instance")
        saved = {
            "id": "redis-folded-ok",
            "attributes": {
                "title": "Redis",
                "panelsJSON": json.dumps([_lens_panel(0, "Total Memory Usage", valid_query)]),
            },
        }
        session = mock.Mock()
        session.post.side_effect = target.post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=target.post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            result = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        self.assertEqual(result["status"], "clean")
        self.assertEqual(result["null_series_panels"], [])

    def test_composite_series_group_blank_leading_or_trailing_field_detected(self):
        query = (
            "TS metrics-* | STATS v = AVG(RATE(metrics.x)) BY time_bucket = TBUCKET(1 minute), "
            "`service.instance.id`, `service.name` "
            '| EVAL series_group = CONCAT(COALESCE(TO_STRING(`service.instance.id`), ""), " / ", '
            'COALESCE(TO_STRING(`service.name`), "")) | KEEP time_bucket, series_group, v'
        )
        columns = [
            {"name": "time_bucket", "type": "date"},
            {"name": "series_group", "type": "keyword"},
            {"name": "v", "type": "double"},
        ]
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, " / redis", 1.0], [_TS, " / redis", 2.0]],
                query=query,
            ),
            ["service.instance.id"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, "redis-a:9121 / ", 1.0]],
                query=query,
            ),
            ["service.name"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, " / ", 1.0]],
                query=query,
            ),
            ["service.instance.id", "service.name"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, "redis-a:9121 / redis", 1.0]],
                query=query,
            ),
            [],
        )

    def test_composite_partial_non_blank_empty_and_null_measure_edge_cases(self):
        columns = [
            {"name": "time_bucket", "type": "date"},
            {"name": "_series", "type": "keyword"},
            {"name": "_value", "type": "double"},
        ]
        # Partial non-blank: one row has a blank prefix, another row has a real
        # label value -> NOT a broken field binding!
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, " - used", 10.0], [_TS, "redis-a:9121 - used", 20.0]],
                query=_FOLDED_MEMORY_QUERY,
            ),
            [],
        )
        # Empty result set -> classified as empty, not null_series.
        self.assertEqual(
            smoke._null_dimension_columns(columns, [], query=_FOLDED_MEMORY_QUERY),
            [],
        )
        # All measure values None -> classified as empty, not null_series.
        self.assertEqual(
            smoke._null_dimension_columns(
                columns,
                [[_TS, " - used", None], [_TS, " - max", None]],
                query=_FOLDED_MEMORY_QUERY,
            ),
            [],
        )

    def test_three_part_and_bracketed_composite_breakdowns_detect_any_blank_segment(self):
        # 3-field composite breakdown (`a / b / c`) where middle or outer segments are blank.
        three_part_query = (
            "TS metrics-* | STATS v = AVG(RATE(metrics.x)) "
            "BY time_bucket = TBUCKET(1 minute), `k8s.namespace.name`, `service.name`, `service.instance.id` "
            '| EVAL series_group = CONCAT(COALESCE(TO_STRING(`k8s.namespace.name`), ""), " / ", '
            'COALESCE(TO_STRING(`service.name`), ""), " / ", '
            'COALESCE(TO_STRING(`service.instance.id`), "")) '
            "| KEEP time_bucket, series_group, v"
        )
        sg_cols = [
            {"name": "time_bucket", "type": "date"},
            {"name": "series_group", "type": "keyword"},
            {"name": "v", "type": "double"},
        ]
        # Only middle segment (`service.name`) is blank on every row:
        self.assertEqual(
            smoke._null_dimension_columns(
                sg_cols,
                [[_TS, "prod /  / redis-a:9121", 1.0], [_TS, "staging /  / redis-b:9121", 2.0]],
                query=three_part_query,
            ),
            ["service.name"],
        )
        # All three segments blank:
        self.assertEqual(
            smoke._null_dimension_columns(
                sg_cols,
                [[_TS, " /  / ", 1.0]],
                query=three_part_query,
            ),
            ["k8s.namespace.name", "service.name", "service.instance.id"],
        )

        # Bracketed composite (`method[code]` as in curated `grafana_17347_traefik`):
        traefik_query = (
            "TS metrics-* | STATS requests = SUM(RATE(metrics.traefik_requests_total)) "
            "BY time_bucket = TBUCKET(1 minute), `http.request.method`, `http.response.status_code` "
            '| EVAL slice = CONCAT(COALESCE(TO_STRING(`http.request.method`), ""), "[", '
            'COALESCE(TO_STRING(`http.response.status_code`), ""), "]") '
            "| KEEP time_bucket, slice, requests"
        )
        slice_cols = [
            {"name": "time_bucket", "type": "date"},
            {"name": "slice", "type": "keyword"},
            {"name": "requests", "type": "double"},
        ]
        self.assertEqual(
            smoke._null_dimension_columns(
                slice_cols,
                [[_TS, "GET[]", 5.0], [_TS, "POST[]", 2.0]],
                query=traefik_query,
            ),
            ["http.response.status_code"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                slice_cols,
                [[_TS, "[200]", 5.0], [_TS, "[500]", 1.0]],
                query=traefik_query,
            ),
            ["http.request.method"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                slice_cols,
                [[_TS, "[]", 5.0]],
                query=traefik_query,
            ),
            ["http.request.method", "http.response.status_code"],
        )
        self.assertEqual(
            smoke._null_dimension_columns(
                slice_cols,
                [[_TS, "GET[200]", 5.0]],
                query=traefik_query,
            ),
            [],
        )

    def test_folded_memory_smoke_merges_into_panel_runtime_rollups_and_yellow_gate(self):
        target = _FoldedCompositeTarget()
        # Control returns only `[[".*"]]` (0 real options because `service.instance.id` is null) -> empty_controls!
        def _post(url, params=None, json=None, headers=None, timeout=None, **_kwargs):
            q = json["query"]
            if "MV_APPEND" in q:
                return _FakeResponse(
                    {"columns": [{"name": "service.instance.id", "type": "keyword"}], "values": [[".*"]]}
                )
            return target.post(url, params=params, json=json, headers=headers, timeout=timeout)

        saved = {
            "id": "redis-folded-merge",
            "attributes": {
                "title": "Redis",
                "panelsJSON": json.dumps([_lens_panel(0, "Total Memory Usage", _FOLDED_MEMORY_QUERY)]),
                "pinned_panels": {
                    "panels": {
                        "c1": {
                            "type": "esql_control",
                            "config": {
                                "title": "instance",
                                "variable_name": "instance",
                                "esql_query": _CONTROL_QUERY,
                            },
                        }
                    }
                },
            },
        }
        session = mock.Mock()
        session.post.side_effect = _post
        with mock.patch.object(smoke.requests, "Session", return_value=session), \
                mock.patch.object(smoke.requests, "post", side_effect=_post), \
                mock.patch.object(smoke.requests, "get", side_effect=target.get):
            dash_smoke = smoke.inspect_dashboard(saved, "http://es", timeout=30)

        panel_summary = SimpleNamespace(
            title="Total Memory Usage",
            status="migrated",
            runtime_rollups=[],
        )
        dash_result = SimpleNamespace(
            dashboard_title="Redis",
            kibana_saved_object_id="redis-folded-merge",
            panel_results=[panel_summary],
        )
        summary = merge_smoke_into_results([dash_result], {"dashboards": [dash_smoke]})
        self.assertEqual(summary["null_series"], 1)
        self.assertEqual(summary["control_unbound"], 1)
        self.assertEqual(panel_summary.runtime_rollups, ["null_series", "control_unbound"])
        self.assertEqual(
            _semantic_gate(panel_summary, None, [], panel_summary.runtime_rollups),
            "Yellow",
        )


if __name__ == "__main__":
    unittest.main()
