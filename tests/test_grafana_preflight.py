# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from observability_migration.adapters.source.grafana import cli, manifest, preflight
from observability_migration.adapters.source.grafana.rules import RulePackConfig
from observability_migration.adapters.source.grafana.schema import SchemaResolver


class GrafanaPreflightReportTests(unittest.TestCase):
    def test_serverless_cluster_health_410_is_reported_as_unsupported_not_error(self):
        response = mock.Mock(status_code=410)

        with mock.patch.object(preflight.requests, "get", return_value=response):
            readiness = preflight.probe_target_readiness(
                "https://example.es",
                required_index_patterns=[],
                es_api_key="test-key",
            )

        self.assertEqual(readiness["status"], "ok")
        self.assertEqual(readiness["errors"], [])
        self.assertEqual(readiness["cluster_health"]["status"], "serverless")
        self.assertTrue(readiness["cluster_health"]["unsupported"])

    def test_static_analysis_summary_does_not_claim_green_panels_are_deployment_ready(self):
        panel = SimpleNamespace(
            readiness="",
            verification_packet={
                "semantic_gate": "Green",
                "source_execution": {"status": "not_configured"},
            },
        )
        result = SimpleNamespace(total_panels=1, panel_results=[panel])

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={"required_indexes": {}, "required_fields": {}, "counter_expectations": {}, "totals": {}},
            source_urls_configured=False,
            target_url_configured=False,
        )

        summary = report["customer_action_summary"]
        self.assertEqual(report["summary"]["readiness"]["ready"], 0)
        self.assertIn("Panels: 1 (1 Green by static analysis)", summary)
        self.assertNotIn("ready for deployment", summary)

    def test_preflight_report_includes_dashboard_control_warnings(self):
        panel = SimpleNamespace(
            readiness="",
            verification_packet={
                "semantic_gate": "Green",
                "source_execution": {"status": "not_configured"},
            },
        )
        result = SimpleNamespace(
            dashboard_title="Chained controls",
            total_panels=1,
            panel_results=[panel],
            control_warnings=["variable 'id' is broader than its Grafana scope"],
        )

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={
                "required_indexes": {},
                "required_fields": {},
                "counter_expectations": {},
                "totals": {},
            },
        )

        self.assertEqual(report["summary"]["control_warnings"], 1)
        self.assertEqual(
            report["control_warnings"],
            [{
                "dashboard": "Chained controls",
                "warnings": ["variable 'id' is broader than its Grafana scope"],
            }],
        )
        self.assertTrue(
            any("1 dashboard control warning" in action for action in report["actions"]),
            report["actions"],
        )

    def test_serverless_action_summary_does_not_report_zero_data_nodes(self):
        panel = SimpleNamespace(
            readiness="elastic_ready",
            verification_packet={
                "semantic_gate": "Green",
                "source_execution": {"status": "not_configured"},
            },
        )
        result = SimpleNamespace(total_panels=1, panel_results=[panel])

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={"required_indexes": {}, "required_fields": {}, "counter_expectations": {}, "totals": {}},
            source_urls_configured=False,
            target_url_configured=True,
            target_readiness={
                "cluster_health": {
                    "status": "serverless",
                    "unsupported": True,
                    "message": "Cluster health API is not available on Elasticsearch Serverless.",
                },
            },
        )

        summary = report["customer_action_summary"]
        self.assertIn("Target cluster: SERVERLESS (cluster health API not available)", summary)
        self.assertNotIn("0 data nodes", summary)
        self.assertNotIn("0 active shards", summary)

    def test_schema_contract_uses_source_fields_not_derived_output_aliases(self):
        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-*",
                "source_type": "TS",
                "metric": "http_requests_total",
                "group_labels": ["service.name"],
                "label_filters": ['service.name=~"api"', 'env="prod"'],
                "output_metric_field": "computed_rate",
                "output_group_fields": ["time_bucket", "service"],
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result])

        self.assertEqual(contract["required_indexes"], {"metrics-*": 1})
        self.assertEqual(set(contract["required_fields"]), {"http_requests_total", "service.name", "env"})
        self.assertEqual(contract["required_fields"]["http_requests_total"]["roles"], ["metric"])
        self.assertEqual(contract["required_fields"]["service.name"]["roles"], ["filter", "group_by"])
        self.assertEqual(contract["required_fields"]["env"]["roles"], ["filter"])
        self.assertEqual(set(contract["counter_expectations"]), {"http_requests_total"})
        self.assertNotIn("computed_rate", contract["required_fields"])
        self.assertNotIn("time_bucket", contract["required_fields"])
        self.assertNotIn("service", contract["required_fields"])

    def test_schema_contract_ignores_computed_value_alias_when_source_expression_has_metrics(self):
        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-*",
                "source_type": "TS",
                "metric": "computed_value",
                "source_expression": "sum(rate(foo_total[5m])) / sum(rate(bar_total[5m]))",
                "output_metric_field": "computed_value",
                "output_group_fields": ["time_bucket"],
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result])

        self.assertEqual(set(contract["required_fields"]), {"foo_total", "bar_total"})
        self.assertEqual(set(contract["counter_expectations"]), {"foo_total", "bar_total"})
        self.assertNotIn("computed_value", contract["required_fields"])
        self.assertNotIn("computed_value", contract["counter_expectations"])

    def test_schema_contract_does_not_treat_histogram_bucket_label_as_metric(self):
        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-*",
                "source_type": "TS",
                "source_expression": (
                    "histogram_quantile(0.99, "
                    "sum by (le) (rate(http_request_duration_seconds_bucket[5m])))"
                ),
                "output_metric_field": "value",
                "output_group_fields": ["step"],
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result])

        self.assertEqual(set(contract["required_fields"]), {"http_request_duration_seconds_bucket"})
        self.assertNotIn("le", contract["required_fields"])
        self.assertNotIn("histogram_quantile", contract["required_fields"])
        self.assertNotIn("sum", contract["required_fields"])

    def test_counter_expectations_ignore_gauge_like_fields_in_ts_queries(self):
        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-*",
                "source_type": "TS",
                "source_expression": (
                    "rate(container_cpu_usage_seconds_total[1m]) "
                    "/ kube_pod_container_resource_limits_cpu_cores"
                ),
                "output_metric_field": "value",
                "output_group_fields": ["step"],
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result])

        self.assertEqual(
            set(contract["required_fields"]),
            {
                "container_cpu_usage_seconds_total",
                "kube_pod_container_resource_limits_cpu_cores",
            },
        )
        self.assertEqual(set(contract["counter_expectations"]), {"container_cpu_usage_seconds_total"})

    def test_schema_contract_checks_native_profile_resolved_target_fields(self):
        class NativeResolver:
            _index_pattern = "metrics-native-*"

            def schema_profile(self):
                return "prometheus_native"

            def discovery_status(self):
                return {"status": "ok", "error": "", "field_count": 3}

            def resolve_metric_field(self, metric_name, *, prefer=None):
                return f"metrics.{metric_name}"

            def resolve_label(self, label):
                return f"labels.{label}"

            def field_exists(self, field_name):
                return field_name in {
                    "metrics.http_requests_total",
                    "labels.service",
                    "labels.env",
                }

            def field_type(self, field_name):
                return "double" if field_name.startswith("metrics.") else "keyword"

            def is_counter(self, metric_name):
                return metric_name == "http_requests_total"

        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-native-*",
                "source_type": "TS",
                "metric": "http_requests_total",
                "group_labels": ["service"],
                "label_filters": ['env="prod"'],
                "output_metric_field": "computed_rate",
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result], NativeResolver())

        self.assertEqual(contract["schema_profile"], "prometheus_native")
        self.assertEqual(contract["field_capabilities_index"], "metrics-native-*")
        self.assertEqual(
            contract["field_capabilities_discovery"],
            {"status": "ok", "error": "", "field_count": 3},
        )
        self.assertIn("metrics.http_requests_total", contract["required_fields"])
        self.assertIn("labels.service", contract["required_fields"])
        self.assertIn("labels.env", contract["required_fields"])
        self.assertNotIn("http_requests_total", contract["required_fields"])
        metric = contract["required_fields"]["metrics.http_requests_total"]
        self.assertEqual(metric["source_fields"], ["http_requests_total"])
        self.assertEqual(metric["target_field"], "metrics.http_requests_total")
        self.assertEqual(metric["status"], "confirmed")
        self.assertEqual(metric["type"], "double")
        self.assertEqual(
            contract["counter_expectations"]["metrics.http_requests_total"]["source_field"],
            "http_requests_total",
        )
        self.assertTrue(
            contract["counter_expectations"]["metrics.http_requests_total"]["confirmed_counter"],
        )

    def test_schema_contract_reports_planned_profile_mismatch_from_resolver_summary(self):
        resolver = SchemaResolver(
            RulePackConfig(),
            es_url="https://es.example",
            index_pattern="metrics-*",
            field_profile="prometheus_remote_write",
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "metrics.http_requests_total": {"double": {"type": "double"}},
            "labels.instance": {"keyword": {"type": "keyword"}},
            "instance": {"keyword": {"type": "keyword"}},
            "http_requests_total": {"long": {"type": "long"}},
        }
        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-*",
                "source_type": "TS",
                "metric": "http_requests_total",
                "group_labels": ["instance"],
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result], resolver)

        self.assertEqual(contract["field_profile"], "prometheus_remote_write")
        self.assertEqual(contract["planned_schema_profile"], "prometheus_remote_write")
        self.assertEqual(contract["detected_schema_profile"], "prometheus_native")
        self.assertTrue(contract["profile_mismatch"])
        self.assertEqual(contract["schema_profile"], "prometheus_native")

    def test_schema_contract_checks_remote_write_profile_resolved_target_fields(self):
        class RemoteWriteResolver:
            _index_pattern = "metrics-prometheus.remote_write-*"

            def schema_profile(self):
                return "prometheus_remote_write"

            def resolve_metric_field(self, metric_name, *, prefer=None):
                suffix = "counter" if prefer == "counter" else "value"
                return f"prometheus.{metric_name}.{suffix}"

            def resolve_label(self, label):
                return f"prometheus.labels.{label}"

            def field_exists(self, field_name):
                return field_name in {
                    "prometheus.http_requests_total.counter",
                    "prometheus.labels.service",
                }

            def field_type(self, field_name):
                return "double" if field_name.endswith(".counter") else "keyword"

            def is_counter(self, metric_name):
                return metric_name == "http_requests_total"

        panel = SimpleNamespace(
            query_ir={
                "target_index": "metrics-prometheus.remote_write-*",
                "source_type": "TS",
                "metric": "http_requests_total",
                "group_labels": ["service"],
                "output_metric_field": "computed_rate",
                "semantic_losses": [],
            },
            reasons=[],
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        contract = preflight.build_target_schema_contract([result], RemoteWriteResolver())

        self.assertEqual(contract["schema_profile"], "prometheus_remote_write")
        self.assertIn("prometheus.http_requests_total.counter", contract["required_fields"])
        self.assertIn("prometheus.labels.service", contract["required_fields"])
        self.assertNotIn("http_requests_total", contract["required_fields"])
        self.assertEqual(
            contract["required_fields"]["prometheus.labels.service"]["source_fields"],
            ["service"],
        )

    def test_native_promql_panels_are_not_reported_as_metrics_mapping_needed(self):
        panel = SimpleNamespace(
            status="migrated",
            query_language="promql",
            datasource_type="prometheus",
            notes=["Native PROMQL: original PromQL reused via ES|QL PROMQL command"],
            query_ir={"family": "native_promql"},
        )

        self.assertEqual(manifest.classify_panel_readiness(panel), "elastic_ready")


class TestPreflightReport(unittest.TestCase):
    def test_contract_summary_counts_exact_after_fulfillment_panels(self):
        panel = SimpleNamespace(
            query_ir={"target_index": "metrics-*", "source_type": "TS"},
            target_query_contract={"canonical_target": "ts"},
            contract_evaluation={"status": "exact_after_fulfillment"},
            fulfillment_plan={"status": "required", "actions": [{"kind": "narrow_index_pattern"}]},
        )
        result = SimpleNamespace(inventory={}, panel_results=[panel])

        summary = preflight.build_target_contract_summary([result])

        self.assertEqual(summary["totals"]["exact_after_fulfillment"], 1)
        self.assertEqual(summary["action_kinds"]["narrow_index_pattern"], 1)

    def test_customer_action_summary_mentions_fulfillment_actions(self):
        summary = preflight._build_action_summary(
            results=[],
            blockers=[],
            actions=[],
            evidence_level="high",
            schema_contract={"required_indexes": {}, "required_fields": {}, "counter_expectations": {}, "totals": {}},
            target_contract_summary={
                "totals": {
                    "exact_after_fulfillment": 1,
                    "degraded_if_forced": 2,
                    "blocked": 1,
                },
                "action_kinds": {"narrow_index_pattern": 1},
            },
        )

        self.assertIn("CONTRACT STATUS exact_after_fulfillment: 1", summary)
        self.assertIn("CONTRACT STATUS degraded_if_forced: 2", summary)
        self.assertIn("CONTRACT STATUS blocked: 1", summary)
        self.assertIn("narrow_index_pattern", summary)
        self.assertNotIn("All preflight checks passed", summary)


class TestGrafanaCliPreflight(unittest.TestCase):
    def test_preflight_cli_writes_target_query_contract_summary(self):
        results = [SimpleNamespace(total_panels=1, panel_results=[])]
        schema_contract = {
            "required_indexes": {"metrics-*": 1},
            "required_fields": {},
            "counter_expectations": {},
            "totals": {},
        }
        target_contract_summary = {
            "totals": {"degraded_if_forced": 2},
            "action_kinds": {"narrow_index_pattern": 1},
        }
        preflight_report = {"customer_action_summary": "summary"}
        args = SimpleNamespace(
            prometheus_url="",
            loki_url="",
            es_url="",
            es_api_key="",
            suggest_rule_pack_out=None,
        )

        with TemporaryDirectory() as tmpdir, \
            mock.patch.object(cli, "_collect_referenced_metrics", return_value=set()), \
            mock.patch.object(cli, "_collect_referenced_labels", return_value=set()), \
            mock.patch.object(cli, "probe_source_metric_inventory", return_value={"status": "not_configured"}), \
            mock.patch.object(cli, "build_target_schema_contract", return_value=schema_contract), \
            mock.patch.object(cli, "build_target_contract_summary", return_value=target_contract_summary) as build_summary, \
            mock.patch.object(cli, "probe_target_readiness", return_value={"status": "not_configured"}), \
            mock.patch.object(cli, "build_datasource_audit", return_value={}), \
            mock.patch.object(cli, "build_dashboard_complexity", return_value=[]), \
            mock.patch.object(cli, "build_preflight_report", return_value=preflight_report) as build_report, \
            mock.patch.object(cli, "save_preflight_report"), \
            mock.patch.object(cli, "save_preflight_json") as save_contract:
            cli._run_preflight_reporting(
                args=args,
                results=results,
                resolver=None,
                base_dir=Path(tmpdir),
                validation_summary={},
                validation_records=[],
                verification_payload={},
            )

        build_summary.assert_called_once_with(results)
        self.assertEqual(
            build_report.call_args.kwargs["target_contract_summary"],
            target_contract_summary,
        )
        self.assertEqual(
            save_contract.call_args_list[1].args,
            (
                target_contract_summary,
                Path(tmpdir) / "target_query_contract_summary.json",
            ),
        )


class DatasourceAuditVariableTests(unittest.TestCase):
    def test_template_variable_influx_is_non_migratable(self):
        panel = SimpleNamespace(
            datasource_type="",
            datasource_name="${datasource}",
            datasource_uid="${datasource}",
        )
        result = SimpleNamespace(
            dashboard_title="Influx dash",
            panel_results=[panel],
            inventory={
                "datasource_variables": [
                    {"name": "datasource", "type": "influxdb"},
                ],
            },
        )

        audit = preflight.build_datasource_audit([result])

        self.assertTrue(audit["non_migratable"])
        self.assertEqual(audit["non_migratable"][0]["type"], "influxdb")
        self.assertEqual(audit["non_migratable_panels"], 1)
        self.assertEqual(audit["datasource_types"], {"influxdb": 1})
        self.assertEqual(sum(audit["datasource_types"].values()), 1)
        self.assertEqual(audit["unresolved_datasource_panels"], 0)

    def test_unresolved_datasource_variable_is_not_a_clean_bill(self):
        panel = SimpleNamespace(
            datasource_type="",
            datasource_name="${DS_INFLUX}",
            datasource_uid="${DS_INFLUX}",
        )
        result = SimpleNamespace(
            dashboard_title="Mystery dash",
            panel_results=[panel],
            inventory={},
        )

        audit = preflight.build_datasource_audit([result])

        self.assertEqual(audit["non_migratable"], [])
        self.assertTrue(audit["unresolved_datasource_variables"])
        self.assertEqual(audit["unresolved_datasource_panels"], 1)

    def test_unresolved_datasource_type_variable_counts_panels_despite_case(self):
        panel = SimpleNamespace(
            datasource_type="${DS_INFLUX}",
            datasource_name="",
            datasource_uid="",
            status="migrated",
            grafana_type="stat",
            verification_packet={},
            readiness="",
        )
        result = SimpleNamespace(
            dashboard_title="Case dash",
            panel_results=[panel],
            inventory={},
            total_panels=1,
        )

        audit = preflight.build_datasource_audit([result])

        self.assertEqual(audit["non_migratable"], [])
        self.assertEqual(len(audit["unresolved_datasource_variables"]), 1)
        self.assertEqual(audit["unresolved_datasource_panels"], 1)
        self.assertEqual(sum(audit["datasource_types"].values()), 1)

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={
                "required_indexes": {},
                "required_fields": {},
                "counter_expectations": {},
                "totals": {},
            },
            datasource_audit=audit,
        )
        self.assertTrue(
            any("datasource template variable" in blocker for blocker in report.get("blockers", [])),
            report.get("blockers"),
        )

    def test_prometheus_type_with_templated_uid_is_not_unresolved(self):
        panel = SimpleNamespace(
            datasource_type="prometheus",
            datasource_name="",
            datasource_uid="${DS_PROM}",
            status="migrated",
            grafana_type="stat",
            verification_packet={},
            readiness="",
        )
        result = SimpleNamespace(
            dashboard_title="Redis 763",
            panel_results=[panel],
            inventory={},
            total_panels=1,
        )

        audit = preflight.build_datasource_audit([result])

        self.assertEqual(audit["datasource_types"], {"prometheus": 1})
        self.assertEqual(audit["unresolved_datasource_panels"], 0)
        self.assertEqual(audit["unresolved_datasource_variables"], [])
        self.assertEqual(audit["non_migratable"], [])

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={
                "required_indexes": {},
                "required_fields": {},
                "counter_expectations": {},
                "totals": {},
            },
            datasource_audit=audit,
        )
        self.assertFalse(
            any("datasource template variable" in blocker for blocker in report.get("blockers", [])),
            report.get("blockers"),
        )

    def test_inputs_declared_ds_placeholder_resolves_to_plugin_id(self):
        inventory = manifest.build_dashboard_inventory({
            "__inputs": [
                {
                    "name": "DS_PROMETHEUS",
                    "type": "datasource",
                    "pluginId": "prometheus",
                },
            ],
            "templating": {"list": []},
            "panels": [],
        })
        self.assertEqual(
            inventory["datasource_variables"],
            [{"name": "DS_PROMETHEUS", "type": "prometheus"}],
        )

        panel = SimpleNamespace(
            datasource_type="",
            datasource_name="${DS_PROMETHEUS}",
            datasource_uid="${DS_PROMETHEUS}",
        )
        result = SimpleNamespace(
            dashboard_title="Prometheus All",
            panel_results=[panel],
            inventory=inventory,
        )

        audit = preflight.build_datasource_audit([result])

        self.assertEqual(audit["datasource_types"], {"prometheus": 1})
        self.assertEqual(audit["unresolved_datasource_panels"], 0)
        self.assertEqual(audit["non_migratable"], [])

    def test_templating_list_overrides_inputs_for_same_variable_name(self):
        inventory = manifest.build_dashboard_inventory({
            "__inputs": [
                {"name": "datasource", "type": "datasource", "pluginId": "prometheus"},
            ],
            "templating": {
                "list": [
                    {"name": "datasource", "type": "datasource", "query": "influxdb"},
                ],
            },
            "panels": [],
        })
        self.assertEqual(
            inventory["datasource_variables"],
            [{"name": "datasource", "type": "influxdb"}],
        )

    def test_redis_763_marketplace_export_stays_prometheus(self):
        path = (
            Path(__file__).resolve().parents[1]
            / "parity-rig/curated/grafana_763_redis_exporter"
            / "grafana_provisioning/dashboards/redis_763.json"
        )
        dashboard = json.loads(path.read_text())
        inventory = manifest.build_dashboard_inventory(dashboard)
        panels = []
        for panel in dashboard.get("panels") or []:
            if not isinstance(panel, dict):
                continue
            ds = panel.get("datasource")
            if not isinstance(ds, dict):
                continue
            panels.append(
                SimpleNamespace(
                    datasource_type=str(ds.get("type") or ""),
                    datasource_name="",
                    datasource_uid=str(ds.get("uid") or ""),
                )
            )
        self.assertGreaterEqual(len(panels), 1)
        result = SimpleNamespace(
            dashboard_title="Redis",
            panel_results=panels,
            inventory=inventory,
        )
        audit = preflight.build_datasource_audit([result])
        self.assertEqual(audit["datasource_types"].get("prometheus"), len(panels))
        self.assertNotIn("variable_ref", audit["datasource_types"])
        self.assertEqual(audit["unresolved_datasource_panels"], 0)

    def test_preflight_report_surfaces_guessed_and_missing_target_bindings(self):
        guessed_panel = SimpleNamespace(
            readiness="",
            grafana_type="timeseries",
            status="migrated",
            target_binding={
                "status": "guessed",
                "fields": [
                    {
                        "label": "instance",
                        "field": "service.instance.id",
                        "basis": "otel_default",
                        "status": "guessed",
                    }
                ],
            },
            verification_packet={
                "semantic_gate": "Green",
                "source_execution": {"status": "not_configured"},
            },
        )
        verified_panel = SimpleNamespace(
            readiness="",
            grafana_type="timeseries",
            status="migrated",
            target_binding={
                "status": "verified",
                "fields": [
                    {
                        "label": "instance",
                        "field": "labels.instance",
                        "basis": "cooccurrence",
                        "status": "verified",
                    }
                ],
            },
            verification_packet={
                "semantic_gate": "Green",
                "source_execution": {"status": "not_configured"},
            },
        )
        result = SimpleNamespace(
            dashboard_title="Redis",
            total_panels=2,
            panel_results=[guessed_panel, verified_panel],
            control_bindings=[
                {
                    "variable": "instance",
                    "status": "missing",
                    "fields": [
                        {
                            "label": "instance",
                            "field": "service.instance.id",
                            "basis": "otel_default",
                            "status": "missing",
                        }
                    ],
                }
            ],
        )

        report = preflight.build_preflight_report(
            [result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={
                "required_indexes": {},
                "required_fields": {},
                "counter_expectations": {},
                "totals": {},
            },
            source_urls_configured=True,
            target_url_configured=True,
        )

        tb = report["summary"]["target_binding"]
        self.assertEqual(tb["panels"]["guessed"], 1)
        self.assertEqual(tb["panels"]["verified"], 1)
        self.assertEqual(tb["controls"]["missing"], 1)
        self.assertTrue(
            any(
                "instance → service.instance.id" in action and "--field-profile" in action
                for action in report["actions"]
            ),
            report["actions"],
        )
        self.assertIn("instance → service.instance.id", report["customer_action_summary"])

        clean_result = SimpleNamespace(
            dashboard_title="Redis",
            total_panels=1,
            panel_results=[verified_panel],
            control_bindings=[
                {
                    "variable": "instance",
                    "status": "verified",
                    "fields": [
                        {
                            "label": "instance",
                            "field": "labels.instance",
                            "basis": "cooccurrence",
                            "status": "verified",
                        }
                    ],
                }
            ],
        )
        clean_report = preflight.build_preflight_report(
            [clean_result],
            validation_summary={},
            validation_records=[],
            verification_payload={},
            schema_contract={
                "required_indexes": {},
                "required_fields": {},
                "counter_expectations": {},
                "totals": {},
            },
            source_urls_configured=True,
            target_url_configured=True,
        )
        self.assertFalse(
            any("unverified label" in action.lower() for action in clean_report["actions"]),
            clean_report["actions"],
        )


if __name__ == "__main__":
    unittest.main()
