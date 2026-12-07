# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

"""Issue #163: label resolution must be metric-aware.

A ``label_values(metric, label)`` control (and panel selectors / group-bys
scoped to a metric) must resolve the label to the candidate field that
*co-occurs* with the scoped metric, not just any field that exists globally in
the index. The classic failure: ``instance`` exists in ``metrics-*`` (written by
some unrelated source) so the global short-circuit emitted ``instance``, but the
scoped metric's documents carry the instance under ``service.instance.id`` — so
scope and label selected disjoint document sets and everything rendered empty.
"""

import unittest
from unittest.mock import Mock, patch

from observability_migration.adapters.source.grafana.rules import RulePackConfig
from observability_migration.adapters.source.grafana.schema import SchemaResolver


def _live_resolver(field_cache, cooccurrence, field_profile="otel"):
    """A resolver with live caps and pre-seeded co-occurrence results.

    ``cooccurrence`` maps ``(metric_field, candidate)`` to True/False/None, the
    contract of the real ES|QL COUNT probe. Seeding the per-pair cache exercises
    the real resolution path (issue #182 batched probe) without any network.
    """
    resolver = SchemaResolver(
        RulePackConfig(),
        es_url="https://es",
        index_pattern="metrics-*",
        field_profile=field_profile,
    )
    resolver._discovery_attempted = True
    resolver._field_cache = dict(field_cache)
    resolver._discovery_status = "ok"
    resolver._cooccurrence_cache = dict(cooccurrence)
    return resolver


class TestMetricAwareLabelResolution(unittest.TestCase):
    def test_otel_shape_resolves_to_cooccurring_otel_field(self):
        # `instance` exists globally (other sources write it) but does NOT
        # co-occur with the scoped metric; `service.instance.id` does.
        resolver = _live_resolver(
            field_cache={"instance": {}, "service.instance.id": {}, "metrics.redis_up": {}},
            cooccurrence={
                ("metrics.redis_up", "instance"): False,
                ("metrics.redis_up", "service.instance.id"): True,
            },
        )
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.redis_up"),
            "service.instance.id",
        )

    def test_prometheus_shape_resolves_to_bare_label(self):
        # Symmetric case: the metric's label lands flat under `instance`, so the
        # bare label co-occurs and the OTel field does not.
        resolver = _live_resolver(
            field_cache={"instance": {}, "service.instance.id": {}, "node_cpu_seconds_total": {}},
            cooccurrence={
                ("node_cpu_seconds_total", "instance"): True,
                ("node_cpu_seconds_total", "service.instance.id"): False,
            },
        )
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="node_cpu_seconds_total"),
            "instance",
        )

    def test_no_cooccurrence_falls_back_to_global_short_circuit(self):
        # Data-gap case (namespace/pod): nothing co-occurs with the metric, so
        # resolution falls back to the index-global source-faithful field.
        resolver = _live_resolver(
            field_cache={"instance": {}, "service.instance.id": {}, "metrics.redis_up": {}},
            cooccurrence={
                ("metrics.redis_up", "instance"): False,
                ("metrics.redis_up", "service.instance.id"): False,
            },
        )
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.redis_up"),
            "instance",
        )

    def test_no_metric_field_preserves_global_behaviour(self):
        # Backward compatible: without a metric, the global short-circuit wins
        # exactly as before — no probe is consulted.
        resolver = _live_resolver(
            field_cache={"instance": {}, "service.instance.id": {}},
            cooccurrence={},
        )
        self.assertEqual(resolver.resolve_label("instance"), "instance")

    def test_remote_write_profile_prefers_namespaced_label_over_otel(self):
        # Dual-shipping prometheus_remote_write index: both the source-faithful
        # `prometheus.labels.instance` and an OTel `service.instance.id` co-occur
        # with the metric. The planned profile's namespaced form must win —
        # metric-aware co-occurrence must not regress planned Prometheus emit.
        resolver = _live_resolver(
            field_cache={
                "prometheus.labels.instance": {},
                "prometheus.redis_up.value": {},
                "service.instance.id": {},
            },
            cooccurrence={
                ("prometheus.redis_up.value", "prometheus.labels.instance"): True,
                ("prometheus.redis_up.value", "service.instance.id"): True,
            },
            field_profile="prometheus_remote_write",
        )
        self.assertEqual(resolver.schema_profile(), "prometheus_remote_write")
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="prometheus.redis_up.value"),
            "prometheus.labels.instance",
        )

    def test_prometheus_metrics_profile_prefers_namespaced_label_over_otel(self):
        resolver = _live_resolver(
            field_cache={
                "prometheus.labels.instance": {},
                "prometheus.metrics.redis_up": {},
                "service.instance.id": {},
            },
            cooccurrence={
                ("prometheus.metrics.redis_up", "prometheus.labels.instance"): True,
                ("prometheus.metrics.redis_up", "service.instance.id"): True,
            },
            field_profile="prometheus_metrics",
        )
        self.assertEqual(resolver.schema_profile(), "prometheus_metrics")
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="prometheus.metrics.redis_up"),
            "prometheus.labels.instance",
        )

    def test_native_profile_prefers_namespaced_label_over_otel(self):
        # Same guard for the native `/_prometheus` layout: `labels.instance`
        # is the source-faithful field and must be preferred over `service.instance.id`.
        resolver = _live_resolver(
            field_cache={
                "labels.instance": {},
                "metrics.redis_up": {},
                "service.instance.id": {},
            },
            cooccurrence={
                ("metrics.redis_up", "labels.instance"): True,
                ("metrics.redis_up", "service.instance.id"): True,
            },
            field_profile="prometheus_native",
        )
        self.assertEqual(resolver.schema_profile(), "prometheus_native")
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.redis_up"),
            "labels.instance",
        )


class TestMetricAwareForwarding(unittest.TestCase):
    """resolve_control_field / resolve_labels forward the scoped metric so all
    three buggy sites (control breakdown, panel WHERE, panel BY/KEEP) inherit
    the metric-aware resolution from the one primitive."""

    @staticmethod
    def _resolver():
        resolver = _live_resolver(
            field_cache={"instance": {}, "service.instance.id": {}, "metrics.redis_up": {}},
            cooccurrence={
                ("metrics.redis_up", "instance"): False,
                ("metrics.redis_up", "service.instance.id"): True,
            },
        )
        return resolver

    def test_resolve_control_field_forwards_metric(self):
        resolver = self._resolver()
        self.assertEqual(
            resolver.resolve_control_field("instance", metric_field="metrics.redis_up"),
            "service.instance.id",
        )

    def test_resolve_labels_forwards_metric(self):
        resolver = self._resolver()
        self.assertEqual(
            resolver.resolve_labels(["instance"], metric_field="metrics.redis_up"),
            ["service.instance.id"],
        )


class TestControlBreakdownIsMetricAware(unittest.TestCase):
    """End-to-end at the control site: a live field cache containing a bare
    `instance` (written by unrelated sources) must NOT win when the scoped
    metric carries the instance under `service.instance.id` (issue #163)."""

    def _resolver(self):
        rp = RulePackConfig()
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "service.instance.id": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "metrics.redis_up": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._cooccurrence_cache = {
            ("metrics.redis_up", "instance"): False,
            ("metrics.redis_up", "service.instance.id"): True,
        }
        return rp, resolver

    def test_control_breakdown_uses_cooccurring_field(self):
        from observability_migration.adapters.source.grafana.panels import translate_variables
        from observability_migration.adapters.source.grafana.runtime_features import (
            PROMQL_LABEL_MATCHER_PARAMS,
            set_runtime_feature,
        )

        rp, resolver = self._resolver()
        # The scoping metric resolves to the physical `metrics.redis_up` field.
        resolver.resolve_metric_field = lambda name, **kw: "metrics.redis_up"
        set_runtime_feature(rp, PROMQL_LABEL_MATCHER_PARAMS, supported=True, source="probe")

        controls = translate_variables(
            [{
                "type": "query",
                "name": "instance",
                "label": "Instance",
                "multi": False,
                "query": "label_values(redis_up, instance)",
            }],
            datasource_index="metrics-*",
            rule_pack=rp,
            resolver=resolver,
        )
        self.assertEqual(len(controls), 1)
        query = controls[0]["query"]
        self.assertIn("BY `service.instance.id`", query)
        self.assertNotIn("BY instance", query)


class TestPanelPathsAreMetricAware(unittest.TestCase):
    """The panel selector (WHERE) and group-by (BY/KEEP) paths must resolve a
    metric-scoped label by co-occurrence with the fragment's metric (#163)."""

    def _resolver(self):
        rp = RulePackConfig()
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "service.instance.id": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "redis_up": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._cooccurrence_cache = {
            ("redis_up", "instance"): False,
            ("redis_up", "service.instance.id"): True,
        }
        return rp, resolver

    def _translate(self, expr, rp, resolver):
        from observability_migration.adapters.source.grafana.translate import (
            translate_promql_to_esql,
        )

        return translate_promql_to_esql(
            expr,
            esql_index="metrics-*",
            panel_type="timeseries",
            rule_pack=rp,
            resolver=resolver,
        )

    def test_panel_group_by_uses_cooccurring_field(self):
        rp, resolver = self._resolver()
        ctx = self._translate("sum(redis_up) by (instance)", rp, resolver)
        self.assertIn("service.instance.id", ctx.esql_query)
        self.assertNotIn(" BY instance", ctx.esql_query)
        self.assertNotIn(", instance", ctx.esql_query)

    def test_panel_selector_where_uses_cooccurring_field(self):
        rp, resolver = self._resolver()
        ctx = self._translate('redis_up{instance=~"redis.*"}', rp, resolver)
        self.assertIn("service.instance.id", ctx.esql_query)
        self.assertNotIn("WHERE instance ", ctx.esql_query)

    def _resolver_with_numeric_bare_label(self):
        # Global `instance` is numeric (a string matcher on it would be flagged
        # incompatible), but the metric-scoped instance lands on the keyword
        # `service.instance.id` that co-occurs with the metric.
        rp = RulePackConfig()
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {"double": {"type": "double", "aggregatable": True, "searchable": True}},
            "service.instance.id": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "redis_up": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._cooccurrence_cache = {
            ("redis_up", "instance"): False,
            ("redis_up", "service.instance.id"): True,
        }
        return rp, resolver

    def test_no_false_incompatible_filter_warning_when_metric_aware_field_is_compatible(self):
        # The incompatibility check must resolve with the same scoped metric the
        # generator uses; otherwise it inspects numeric `instance` and falsely
        # claims an incompatible-field drop while the query correctly uses the
        # keyword `service.instance.id` (#163 review).
        rp, resolver = self._resolver_with_numeric_bare_label()
        ctx = self._translate('redis_up{instance=~"redis.*"}', rp, resolver)
        self.assertIn("service.instance.id", ctx.esql_query)
        self.assertFalse(
            any("incompatible target field" in w for w in ctx.warnings),
            f"unexpected incompatible-field drop warning: {ctx.warnings}",
        )

    def test_no_false_incompatible_group_warning_when_metric_aware_field_is_compatible(self):
        rp, resolver = self._resolver_with_numeric_bare_label()
        ctx = self._translate("sum(redis_up) by (instance)", rp, resolver)
        self.assertIn("service.instance.id", ctx.esql_query)
        self.assertFalse(
            any("incompatible target field" in w for w in ctx.warnings),
            f"unexpected incompatible-field drop warning: {ctx.warnings}",
        )


class TestPanelTranslationPrimesPerMetric(unittest.TestCase):
    """Issue #182: translating a panel must prime co-occurrence for all of a
    fragment's labels in ONE batched probe, not one probe per label."""

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_multi_label_panel_issues_single_probe(self, mock_post):
        from observability_migration.adapters.source.grafana.translate import (
            translate_promql_to_esql,
        )

        # `instance` co-occurs via service.instance.id; `job` via service.name.
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "columns": [
                    {"name": "c0", "type": "long"},  # instance
                    {"name": "c1", "type": "long"},  # service.instance.id
                    {"name": "c2", "type": "long"},  # service.name (job)
                ],
                "values": [[0, 9, 4]],
            },
        )
        rp = RulePackConfig()
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "service.instance.id": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "service.name": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "redis_up": {"double": {"type": "double", "aggregatable": True}},
        }

        ctx = translate_promql_to_esql(
            'sum(redis_up{instance=~"redis.*"}) by (instance, job)',
            esql_index="metrics-*",
            panel_type="timeseries",
            rule_pack=rp,
            resolver=resolver,
        )
        # Both labels resolved to their co-occurring fields...
        self.assertIn("service.instance.id", ctx.esql_query)
        self.assertIn("service.name", ctx.esql_query)
        # ...in a single batched co-occurrence probe for the whole fragment.
        self.assertEqual(mock_post.call_count, 1)


class TestCooccurrenceProbe(unittest.TestCase):
    @staticmethod
    def _resolver():
        resolver = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._field_cache = {"metrics.redis_up": {}, "service.instance.id": {}}
        resolver._discovery_status = "ok"
        return resolver

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_probe_returns_true_when_count_positive(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {"columns": [{"name": "c0", "type": "long"}], "values": [[889]]},
        )
        resolver = self._resolver()
        self.assertIs(resolver._cooccurs("metrics.redis_up", "service.instance.id"), True)
        # The probe scopes the metric in WHERE and counts the candidate, both
        # backticked by the probe itself.
        _, kwargs = mock_post.call_args
        query = kwargs["json"]["query"]
        self.assertIn("`metrics.redis_up` IS NOT NULL", query)
        self.assertIn("COUNT(CASE(`service.instance.id` IS NOT NULL, 1, NULL))", query)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_probe_returns_false_when_count_zero(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {"columns": [{"name": "c0", "type": "long"}], "values": [[0]]},
        )
        resolver = self._resolver()
        self.assertIs(resolver._cooccurs("metrics.redis_up", "instance"), False)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_probe_returns_none_on_error_status(self, mock_post):
        mock_post.return_value = Mock(status_code=400, json=lambda: {})
        resolver = self._resolver()
        self.assertIsNone(resolver._cooccurs("metrics.redis_up", "instance"))

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_probe_is_cached_per_pair(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {"columns": [{"name": "c0", "type": "long"}], "values": [[5]]},
        )
        resolver = self._resolver()
        resolver._cooccurs("metrics.redis_up", "service.instance.id")
        resolver._cooccurs("metrics.redis_up", "service.instance.id")
        self.assertEqual(mock_post.call_count, 1)


class TestBatchedCooccurrenceProbe(unittest.TestCase):
    """Issue #182: resolving a metric-scoped label must collapse the
    per-candidate co-occurrence checks into a SINGLE batched ``/_query`` probe
    per metric, instead of one blocking round-trip per candidate."""

    @staticmethod
    def _resolver():
        resolver = SchemaResolver(
            RulePackConfig(), es_url="https://es", index_pattern="metrics-*"
        )
        resolver._discovery_attempted = True
        resolver._field_cache = {
            "instance": {},
            "service.instance.id": {},
            "metrics.redis_up": {},
        }
        resolver._discovery_status = "ok"
        return resolver

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_resolution_issues_single_batched_probe(self, mock_post):
        # `instance` does not co-occur with the metric, `service.instance.id`
        # does. One batched STATS query must count both candidates at once.
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "columns": [
                    {"name": "c0", "type": "long"},
                    {"name": "c1", "type": "long"},
                ],
                "values": [[0, 7]],
            },
        )
        resolver = self._resolver()
        resolved = resolver.resolve_label("instance", metric_field="metrics.redis_up")
        self.assertEqual(resolved, "service.instance.id")
        self.assertEqual(mock_post.call_count, 1)
        _, kwargs = mock_post.call_args
        query = kwargs["json"]["query"]
        # The metric is scoped once in WHERE; each candidate is counted in STATS.
        self.assertIn("`metrics.redis_up` IS NOT NULL", query)
        self.assertIn("COUNT(CASE(`instance` IS NOT NULL, 1, NULL))", query)
        self.assertIn("COUNT(CASE(`service.instance.id` IS NOT NULL, 1, NULL))", query)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_batch_results_are_cached_per_pair(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "columns": [
                    {"name": "c0", "type": "long"},
                    {"name": "c1", "type": "long"},
                ],
                "values": [[0, 7]],
            },
        )
        resolver = self._resolver()
        resolver.resolve_label("instance", metric_field="metrics.redis_up")
        resolver.resolve_label("instance", metric_field="metrics.redis_up")
        # Second resolution must be served entirely from the per-pair cache.
        self.assertEqual(mock_post.call_count, 1)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_prime_batches_every_label_in_one_probe(self, mock_post):
        # Per-metric batching (issue #182): priming a fragment's whole label set
        # (`instance` → 2 candidates, `job` → 1) issues ONE query covering every
        # candidate; the subsequent per-label resolutions hit the warm cache and
        # issue no further probes.
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "columns": [
                    {"name": "c0", "type": "long"},  # instance
                    {"name": "c1", "type": "long"},  # service.instance.id
                    {"name": "c2", "type": "long"},  # host.name
                    {"name": "c3", "type": "long"},  # service.name (job)
                ],
                "values": [[0, 7, 0, 5]],
            },
        )
        resolver = SchemaResolver(
            RulePackConfig(), es_url="https://es", index_pattern="metrics-*"
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {},
            "service.instance.id": {},
            "host.name": {},
            "service.name": {},
            "metrics.foo": {},
        }
        resolver.prime_label_cooccurrence(["instance", "job"], "metrics.foo")
        self.assertEqual(mock_post.call_count, 1)
        # One query, every candidate counted.
        query = mock_post.call_args.kwargs["json"]["query"]
        for field in ("instance", "service.instance.id", "host.name", "service.name"):
            self.assertIn(f"COUNT(CASE(`{field}` IS NOT NULL, 1, NULL))", query)
        # Resolution now served entirely from the primed cache.
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.foo"),
            "service.instance.id",
        )
        self.assertEqual(
            resolver.resolve_label("job", metric_field="metrics.foo"), "service.name"
        )
        self.assertEqual(mock_post.call_count, 1)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_prime_skips_ignored_and_rewritten_labels(self, mock_post):
        # `resolve_label` short-circuits rule-pack ignored/rewritten labels before
        # any probe; priming must mirror that, or it issues round-trips for labels
        # resolution will never probe (defeats #182's goal).
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {"columns": [{"name": "c0", "type": "long"}], "values": [[5]]},
        )
        rp = RulePackConfig()
        rp.label_rewrites = {"instance": "host.name"}
        rp.ignored_labels = list(rp.ignored_labels) + ["job"]
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*")
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "instance": {},
            "service.instance.id": {},
            "host.name": {},
            "service.name": {},
            "metrics.foo": {},
        }
        # Only ignored/rewritten labels → nothing to probe.
        resolver.prime_label_cooccurrence(["instance", "job"], "metrics.foo")
        self.assertEqual(mock_post.call_count, 0)
        # A normal label (node → host.name candidate, present in cache) still
        # primes in a single batched probe.
        resolver.prime_label_cooccurrence(["node"], "metrics.foo")
        self.assertEqual(mock_post.call_count, 1)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_batch_error_falls_back_to_per_candidate_probes(self, mock_post):
        # Issue #182 regression guard: a batched STATS couples every candidate.
        # If one lower-priority candidate makes the whole query 400 (e.g. a type
        # conflict across dual-shipping indices), the batch returns None for the
        # entire set. Without a fallback that would cache None for the primary
        # candidate too and revert the label to index-global resolution —
        # re-introducing the #163 disjoint-document-set bug. The resolver must
        # re-probe each candidate alone so the co-occurring primary still wins.
        batch_400 = Mock(status_code=400, json=lambda: {})

        def per_candidate(*_args, **kwargs):
            query = kwargs["json"]["query"]
            if "COUNT(CASE(`instance` IS NOT NULL, 1, NULL))" in query and "COUNT(CASE(`service.instance.id` IS NOT NULL, 1, NULL))" in query:
                # The combined batch query fails (one field is incompatible).
                return batch_400
            if "COUNT(CASE(`service.instance.id` IS NOT NULL, 1, NULL))" in query:
                return Mock(
                    status_code=200,
                    json=lambda: {
                        "columns": [{"name": "c0", "type": "long"}],
                        "values": [[7]],
                    },
                )
            # The incompatible candidate, probed alone, still errors.
            return batch_400

        mock_post.side_effect = per_candidate
        resolver = self._resolver()
        resolved = resolver.resolve_label("instance", metric_field="metrics.redis_up")
        # Primary candidate resolves correctly despite the poisoned batch.
        self.assertEqual(resolved, "service.instance.id")
        # One batched probe + one per-candidate probe each for the fallback.
        self.assertEqual(mock_post.call_count, 3)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_single_candidate_batch_error_does_not_re_probe(self, mock_post):
        # With only one candidate the batch query IS the per-candidate query, so
        # the error fallback must not issue a redundant second identical probe.
        mock_post.return_value = Mock(status_code=400, json=lambda: {})
        resolver = SchemaResolver(
            RulePackConfig(), es_url="https://es", index_pattern="metrics-*"
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {"instance": {}, "metrics.foo": {}}
        self.assertIsNone(resolver._cooccurs("metrics.foo", "instance"))
        self.assertEqual(mock_post.call_count, 1)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_batch_probe_maps_results_by_column_name(self, mock_post):
        # Robust against column reordering: map COUNT aliases by name, not index.
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "columns": [
                    {"name": "c1", "type": "long"},
                    {"name": "c0", "type": "long"},
                ],
                "values": [[7, 0]],
            },
        )
        resolver = self._resolver()
        resolved = resolver.resolve_label("instance", metric_field="metrics.redis_up")
        self.assertEqual(resolved, "service.instance.id")


class TestCuratedQueryOverridesAreMetricAware(unittest.TestCase):
    """Curated ``query_overrides`` must resolve ``{{label:...}}`` and
    ``{{control:...}}`` tokens scoped to the override's own ``{{metric:...}}``
    instead of falling back to index-global ``_discovered_mappings``."""

    def test_redis_763_curated_override_resolves_labels_instance_on_mixed_cluster(self):
        from observability_migration.adapters.source.grafana.panels import translate_panel
        from observability_migration.adapters.source.grafana.rules import (
            RulePackConfig,
            resolve_pack_for_dashboard,
        )

        dashboard = {
            "gnetId": 763,
            "title": "Redis Dashboard for Prometheus Redis Exporter 1.x",
            "tags": ["prometheus", "redis"],
        }
        resolved_pack = resolve_pack_for_dashboard(dashboard, RulePackConfig())
        resolver = SchemaResolver(
            resolved_pack,
            es_url="https://es",
            index_pattern="metrics-*",
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "service.instance.id": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "labels.instance": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "labels.cmd": {
                "keyword": {"type": "keyword", "aggregatable": True, "searchable": True}
            },
            "metrics.redis_keyspace_hits_total": {
                "counter_double": {
                    "type": "counter_double",
                    "aggregatable": True,
                    "time_series_metric": "counter",
                }
            },
            "metrics.redis_keyspace_misses_total": {
                "counter_double": {
                    "type": "counter_double",
                    "aggregatable": True,
                    "time_series_metric": "counter",
                }
            },
            "metrics.redis_commands_duration_seconds_total": {
                "counter_double": {
                    "type": "counter_double",
                    "aggregatable": True,
                    "time_series_metric": "counter",
                }
            },
            "metrics.redis_commands_total": {
                "counter_double": {
                    "type": "counter_double",
                    "aggregatable": True,
                    "time_series_metric": "counter",
                }
            },
        }
        resolver._build_discovered_mappings()
        # Unrelated OTel stream has service.instance.id, whereas Redis stream
        # has labels.instance and labels.cmd.
        resolver._cooccurrence_cache = {
            ("metrics.redis_keyspace_hits_total", "service.instance.id"): False,
            ("metrics.redis_keyspace_hits_total", "labels.instance"): True,
            ("metrics.redis_commands_duration_seconds_total", "service.instance.id"): False,
            ("metrics.redis_commands_duration_seconds_total", "labels.instance"): True,
            ("metrics.redis_commands_duration_seconds_total", "labels.cmd"): True,
        }

        hits_panel = {
            "id": 1,
            "type": "timeseries",
            "title": "Hits / Misses per Sec",
            "gridPos": {"x": 0, "y": 0, "w": 12, "h": 7},
            "targets": [
                {
                    "refId": "A",
                    "expr": 'irate(redis_keyspace_hits_total{instance=~"$instance"}[5m])',
                    "legendFormat": "hits, {{ instance }}",
                },
                {
                    "refId": "B",
                    "expr": 'irate(redis_keyspace_misses_total{instance=~"$instance"}[5m])',
                    "legendFormat": "misses, {{ instance }}",
                },
            ],
        }
        yaml_panel, result = translate_panel(
            hits_panel,
            datasource_index="metrics-*",
            esql_index="metrics-*",
            rule_pack=resolved_pack,
            resolver=resolver,
        )
        query = (yaml_panel.get("esql") or {}).get("query") or ""
        self.assertEqual(result.status, "migrated")
        self.assertIn("labels.instance", query)
        self.assertNotIn("service.instance.id", query)

        avg_cmd_panel = {
            "id": 20,
            "type": "timeseries",
            "title": "Average Time Spent by Command / sec",
            "gridPos": {"x": 0, "y": 7, "w": 12, "h": 7},
            "targets": [
                {
                    "refId": "A",
                    "expr": (
                        'sum(irate(redis_commands_duration_seconds_total{instance=~"$instance"}[1m])) by (cmd)'
                        ' / sum(irate(redis_commands_total{instance=~"$instance"}[1m])) by (cmd)'
                    ),
                    "legendFormat": "{{ cmd }}",
                }
            ],
        }
        cmd_yaml, cmd_result = translate_panel(
            avg_cmd_panel,
            datasource_index="metrics-*",
            esql_index="metrics-*",
            rule_pack=resolved_pack,
            resolver=resolver,
        )
        cmd_query = (cmd_yaml.get("esql") or {}).get("query") or ""
        self.assertEqual(cmd_result.status, "migrated")
        self.assertIn("labels.instance", cmd_query)
        self.assertIn("labels.cmd", cmd_query)
        self.assertNotIn("service.instance.id", cmd_query)


class TestMixedClusterLabelResolution(unittest.TestCase):
    """Mixed OTel + Prometheus clusters (shared ``metrics-*``) when
    ``--field-profile`` is omitted or ``auto``."""

    def test_omitted_profile_prefers_cooccurring_labels_instance_over_collector_otel_attr(self):
        # An OTel Collector / Elastic Agent scrape stamps collector-level
        # `service.instance.id` AND target-level `labels.instance` on the same
        # Redis documents. When the operator did NOT explicitly assert
        # `--field-profile otel`, the exact Prometheus label namespace wins.
        resolver = SchemaResolver(
            RulePackConfig(),
            es_url="https://es",
            index_pattern="metrics-*",
            field_profile=None,
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "service.instance.id": {"keyword": {"type": "keyword", "aggregatable": True}},
            "labels.instance": {"keyword": {"type": "keyword", "aggregatable": True}},
            "redis_memory_used_bytes": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._cooccurrence_cache = {
            ("redis_memory_used_bytes", "service.instance.id"): True,
            ("redis_memory_used_bytes", "labels.instance"): True,
        }
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="redis_memory_used_bytes"),
            "labels.instance",
        )

    def test_explicit_otel_profile_still_prefers_otel_candidate_when_both_cooccur(self):
        resolver = _live_resolver(
            field_cache={
                "service.instance.id": {},
                "labels.instance": {},
                "redis_memory_used_bytes": {},
            },
            cooccurrence={
                ("redis_memory_used_bytes", "service.instance.id"): True,
                ("redis_memory_used_bytes", "labels.instance"): True,
            },
            field_profile="otel",
        )
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="redis_memory_used_bytes"),
            "service.instance.id",
        )

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_cooccurrence_probe_sends_recent_time_filter_avoiding_old_index_ambiguity(self, mock_post):
        # Without a @timestamp request filter, old backing indices in `metrics-*`
        # with conflicting field mappings fail `FROM metrics-*` with HTTP 400.
        def fake_query(*_args, **kwargs):
            body = kwargs["json"]
            if "filter" not in body:
                return Mock(status_code=400, json=lambda: {})
            return Mock(
                status_code=200,
                json=lambda: {
                    "columns": [
                        {"name": "_m", "type": "long"},
                        {"name": "c0", "type": "long"},
                        {"name": "c1", "type": "long"},
                    ],
                    "values": [[12, 12, 0]],
                },
            )

        mock_post.side_effect = fake_query
        resolver = SchemaResolver(
            RulePackConfig(),
            es_url="https://es",
            index_pattern="metrics-*",
            field_profile=None,
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "service.instance.id": {"keyword": {"type": "keyword", "aggregatable": True}},
            "labels.instance": {"keyword": {"type": "keyword", "aggregatable": True}},
            "metrics.redis_memory_used_bytes": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._build_discovered_mappings()
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.redis_memory_used_bytes"),
            "labels.instance",
        )
        self.assertEqual(mock_post.call_count, 1)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_cooccurrence_probe_retries_unfiltered_when_recent_window_is_empty(self, mock_post):
        def fake_query(*_args, **kwargs):
            body = kwargs["json"]
            if "filter" in body:
                return Mock(
                    status_code=200,
                    json=lambda: {
                        "columns": [
                            {"name": "_m", "type": "long"},
                            {"name": "c0", "type": "long"},
                        ],
                        "values": [[0, 0]],
                    },
                )
            return Mock(
                status_code=200,
                json=lambda: {
                    "columns": [
                        {"name": "_m", "type": "long"},
                        {"name": "c0", "type": "long"},
                    ],
                    "values": [[5, 5]],
                },
            )

        mock_post.side_effect = fake_query
        resolver = SchemaResolver(
            RulePackConfig(),
            es_url="https://es",
            index_pattern="metrics-*",
            field_profile=None,
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "labels.instance": {"keyword": {"type": "keyword", "aggregatable": True}},
            "metrics.redis_memory_used_bytes": {"double": {"type": "double", "aggregatable": True}},
        }
        self.assertEqual(
            resolver.resolve_label("instance", metric_field="metrics.redis_memory_used_bytes"),
            "labels.instance",
        )
        self.assertEqual(mock_post.call_count, 2)

    def test_auto_profile_on_mixed_zero_doc_caps_falls_back_to_labels_prefix(self):
        # Mixed index (`service.instance.id` + `labels.cmd` + bare `redis_up`)
        # with 0 docs ingested yet: `auto` cannot prove a pure Prometheus layout
        # (`auto_fallback == "otel"`), yet `--field-profile auto` still picks the
        # live-verified `labels.cmd` field instead of emitting a missing `cmd`.
        resolver = SchemaResolver(
            RulePackConfig(),
            field_profile="auto",
        )
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "service.instance.id": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "labels.cmd": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "redis_up": {"double": {"type": "double", "aggregatable": True}},
        }
        resolver._build_discovered_mappings()
        resolver.begin_binding_capture()
        cmd_field = resolver.resolve_label("cmd")
        bindings = resolver.end_binding_capture()
        self.assertEqual(cmd_field, "labels.cmd")
        self.assertTrue(all(entry["status"] == "verified" for entry in bindings), bindings)

        # Conversely, default `otel` without co-occurrence keeps plan→verify
        # intact and marks unverified OTel defaults as `missing` so preflight
        # and the migration summary surface them.
        otel_resolver = SchemaResolver(RulePackConfig(), field_profile=None)
        otel_resolver._discovery_attempted = True
        otel_resolver._discovery_status = "ok"
        otel_resolver._field_cache = {
            "labels.instance": {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}},
            "metrics.redis_up": {"double": {"type": "double", "aggregatable": True}},
        }
        otel_resolver._build_discovered_mappings()
        otel_resolver.begin_binding_capture()
        inst_field = otel_resolver.resolve_label("instance")
        otel_bindings = otel_resolver.end_binding_capture()
        self.assertEqual(inst_field, "service.instance.id")
        self.assertEqual([entry["status"] for entry in otel_bindings], ["missing"])


def _mixed_cluster_resolver(
    extra_fields=None,
    extra_cooccurrence=None,
    field_profile=None,
    rule_pack=None,
):
    """Build a mixed OTel + Prometheus `metrics-*` resolver."""
    kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
    dbl = {"double": {"type": "double", "aggregatable": True, "searchable": True}}
    cnt = {"counter_double": {"type": "counter_double", "aggregatable": True, "searchable": True, "time_series_metric": "counter"}}
    fields = {
        "@timestamp": {"date": {"type": "date", "aggregatable": True, "searchable": True}},
        # OTel APM / Host streams in `metrics-*`
        "service.instance.id": kw,
        "service.name": kw,
        "host.name": kw,
        "k8s.pod.name": kw,
        "k8s.namespace.name": kw,
        "k8s.node.name": kw,
        "http.server.request.duration": dbl,
        # Prometheus streams in `metrics-*`
        "labels.instance": kw,
        "labels.job": kw,
        "labels.cmd": kw,
        "labels.db": kw,
        "labels.device": kw,
        "labels.mode": kw,
        "labels.fstype": kw,
        "labels.role": kw,
        "labels.cluster": kw,
        "labels.dc": kw,
        "labels.cpu": kw,
        "labels.pod": kw,
        "labels.namespace": kw,
        "labels.node": kw,
        "metrics.redis_up": dbl,
        "metrics.redis_instance_info": dbl,
        "metrics.redis_memory_used_bytes": dbl,
        "metrics.node_disk_read_bytes_total": cnt,
        "metrics.node_network_receive_bytes_total": cnt,
        "metrics.node_network_transmit_bytes_total": cnt,
        "metrics.node_cpu_seconds_total": cnt,
        "metrics.kube_pod_status_phase": dbl,
        "metrics.kube_pod_info": dbl,
    }
    if extra_fields:
        fields.update(extra_fields)

    cooc = {}
    prom_metrics = [
        k for k in fields if k.startswith("metrics.") or k.startswith("prometheus.")
    ]
    otel_candidates = [
        "service.instance.id",
        "service.name",
        "host.name",
        "k8s.pod.name",
        "k8s.namespace.name",
        "k8s.node.name",
    ]
    for m in prom_metrics:
        for oc in otel_candidates:
            cooc[(m, oc)] = False
        for f in fields:
            if f.startswith("labels."):
                cooc[(m, f)] = True
    for f in fields:
        if f.startswith("labels."):
            cooc[("http.server.request.duration", f)] = False
    cooc[("http.server.request.duration", "service.instance.id")] = True
    cooc[("http.server.request.duration", "service.name")] = True
    if extra_cooccurrence:
        cooc.update(extra_cooccurrence)

    resolver = SchemaResolver(
        rule_pack or RulePackConfig(),
        es_url="https://es",
        index_pattern="metrics-*",
        field_profile=field_profile,
    )
    resolver._discovery_attempted = True
    resolver._discovery_status = "ok"
    resolver._field_cache = fields
    resolver._cooccurrence_cache = cooc
    resolver._build_discovered_mappings()
    return resolver


class TestVariableScopeFilterMetricResolution(unittest.TestCase):
    """Direct tests for `_extract_variable_scope_filters` and `_extract_variable_scope_param_filters`."""

    def test_literal_scope_matchers_all_operators_resolve_metric_scoped(self):
        from observability_migration.adapters.source.grafana.panels import (
            _extract_variable_scope_filters,
        )

        resolver = _mixed_cluster_resolver()
        query = (
            'label_values(node_disk_read_bytes_total{'
            'instance="redis:9121", device!="nbd1", mode=~"r.*", fstype!~"tmpfs|overlay"'
            '}, device)'
        )
        clauses = _extract_variable_scope_filters(query, resolver, RulePackConfig())
        joined = " AND ".join(clauses)
        self.assertNotIn("service.instance.id", joined)
        self.assertIn('`labels.instance` == "redis:9121"', joined)
        self.assertIn('`labels.device` != "nbd1"', joined)
        self.assertIn('`labels.mode` RLIKE "r.*"', joined)
        self.assertIn('NOT `labels.fstype` RLIKE "tmpfs|overlay"', joined)

    def test_chained_param_scope_matchers_all_operators_resolve_metric_scoped(self):
        from observability_migration.adapters.source.grafana.panels import (
            _extract_variable_scope_param_filters,
        )

        resolver = _mixed_cluster_resolver()
        query = (
            'label_values(redis_instance_info{'
            'instance="$instance", role!="$role", cluster=~"$cluster", dc!~"$dc"'
            '}, maxmemory_policy)'
        )
        clauses, refs = _extract_variable_scope_param_filters(
            query,
            variables_by_name={
                "instance": {"name": "instance", "multi": False},
                "role": {"name": "role", "multi": False},
                "cluster": {"name": "cluster", "multi": False},
                "dc": {"name": "dc", "multi": False},
            },
            resolver=resolver,
            rule_pack=RulePackConfig(),
        )
        self.assertEqual(refs, ["instance", "role", "cluster", "dc"])
        joined = "\n".join(clauses)
        self.assertNotIn("service.instance.id", joined)
        self.assertIn("`labels.instance`", joined)
        self.assertIn("`labels.role`", joined)
        self.assertIn("`labels.cluster`", joined)
        self.assertIn("`labels.dc`", joined)

    def test_scope_filters_handle_absent_metric_no_metric_and_stub_resolver(self):
        from observability_migration.adapters.source.grafana.panels import (
            _extract_variable_scope_filters,
            _extract_variable_scope_param_filters,
        )

        resolver = _mixed_cluster_resolver()
        # Absent metric falls back cleanly without crashing.
        absent_clauses, absent_refs = _extract_variable_scope_param_filters(
            'label_values(nonexistent_metric{instance="$instance"}, role)',
            variables_by_name={"instance": {"name": "instance", "multi": False}},
            resolver=resolver,
            rule_pack=RulePackConfig(),
        )
        self.assertEqual(len(absent_clauses), 1)
        self.assertEqual(absent_refs, ["instance"])

        # Unscoped `label_values(instance)` has no `{...}` matchers -> empty list.
        self.assertEqual(
            _extract_variable_scope_filters("label_values(instance)", resolver, RulePackConfig()),
            [],
        )

        # 1-arg stub resolver without `metric_field` keyword triggers TypeError fallback cleanly.
        class _OneArgStubResolver:
            def resolve_control_field(self, name):
                return f"custom.{name}"

        stub = _OneArgStubResolver()
        self.assertEqual(
            _extract_variable_scope_filters(
                'label_values(redis_up{instance="a"}, job)',
                stub,
                RulePackConfig(),
            ),
            ['`custom.instance` == "a"'],
        )
        chained_stub, chained_refs = _extract_variable_scope_param_filters(
            'label_values(redis_up{instance="$instance"}, job)',
            variables_by_name={"instance": {"name": "instance", "multi": False}},
            resolver=stub,
            rule_pack=RulePackConfig(),
        )
        self.assertEqual(len(chained_stub), 1)
        self.assertEqual(chained_refs, ["instance"])
        self.assertIn("`custom.instance`", chained_stub[0])


class TestNativePromQLLabelResolutionMixedCluster(unittest.TestCase):
    """#448 native PROMQL label rewriting & conflict checks on flat-metric mixed clusters
    (where `_compute_schema_profile` is `None` so `#448` rewriting is active)."""

    def _flat_mixed_resolver(self, extra_fields=None, extra_cooccurrence=None):
        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True, "searchable": True}}
        cnt = {"counter_double": {"type": "counter_double", "aggregatable": True, "searchable": True, "time_series_metric": "counter"}}
        fields = {
            "@timestamp": {"date": {"type": "date", "aggregatable": True, "searchable": True}},
            "service.instance.id": kw,
            "service.name": kw,
            "labels.instance": kw,
            "labels.cmd": kw,
            "redis_up": dbl,
            "redis_commands_total": cnt,
            "http_server_request_duration": dbl,
        }
        if extra_fields:
            fields.update(extra_fields)
        cooc = {
            ("redis_up", "labels.instance"): True,
            ("redis_up", "service.instance.id"): False,
            ("redis_commands_total", "labels.instance"): True,
            ("redis_commands_total", "labels.cmd"): True,
            ("redis_commands_total", "service.instance.id"): False,
            ("http_server_request_duration", "labels.instance"): False,
            ("http_server_request_duration", "service.instance.id"): True,
        }
        if extra_cooccurrence:
            cooc.update(extra_cooccurrence)
        res = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*", field_profile=None)
        res._discovery_attempted = True
        res._discovery_status = "ok"
        res._field_cache = fields
        res._cooccurrence_cache = cooc
        res._build_discovered_mappings()
        self.assertIsNone(res.schema_profile())
        return res

    def test_passthrough_labels_kept_bare_without_spurious_rename(self):
        from observability_migration.adapters.source.grafana.panels import (
            _resolve_native_promql_label_fields,
            _unresolvable_native_promql_labels,
            build_native_promql_query,
        )

        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        # Real ES `metrics-prometheus@mappings` (`labels: {type: passthrough}`)
        # exposes BOTH bare `<label>` and `labels.<label>` in `_field_caps`.
        resolver = self._flat_mixed_resolver(
            extra_fields={
                "instance": kw,
                "cmd": kw,
            },
            extra_cooccurrence={
                ("redis_commands_total", "instance"): True,
                ("redis_commands_total", "cmd"): True,
                ("redis_commands_total", "labels.instance"): True,
                ("redis_commands_total", "labels.cmd"): True,
            },
        )
        expr = 'sum by (instance, cmd) (rate(redis_commands_total{instance=~"redis.*"}[5m]))'
        rewritten, rename_map = _resolve_native_promql_label_fields(
            expr, resolver, metric_field="redis_commands_total"
        )
        self.assertEqual(rewritten, expr)
        self.assertEqual(rename_map, {})
        self.assertEqual(_unresolvable_native_promql_labels(expr, resolver), [])

        native_q = build_native_promql_query(
            expr,
            index="metrics-*",
            resolver=resolver,
        )
        self.assertNotIn("service.instance.id", native_q)
        self.assertNotIn("`labels.instance`", native_q)
        self.assertNotIn("RENAME", native_q)

    def test_nonpassthrough_labels_rewritten_and_renamed_when_bare_label_absent(self):
        from observability_migration.adapters.source.grafana.panels import (
            _resolve_native_promql_label_fields,
            _unresolvable_native_promql_labels,
            build_native_promql_query,
        )

        # Non-passthrough `metrics-*-*` / `prometheus.labels.*` streams on a mixed
        # cluster do NOT have bare `instance` or `cmd` in `_field_caps`; ES 9.x
        # PROMQL requires backticked `` `labels.*` `` / `` `prometheus.labels.*` ``
        # + `| RENAME` to match series and preserve `by(...)` columns.
        resolver = self._flat_mixed_resolver()
        expr = 'sum by (instance, cmd) (rate(redis_commands_total{instance=~"redis.*"}[5m]))'
        rewritten, rename_map = _resolve_native_promql_label_fields(
            expr, resolver, metric_field="redis_commands_total"
        )
        self.assertIn("`labels.instance`", rewritten)
        self.assertIn("`labels.cmd`", rewritten)
        self.assertEqual(
            rename_map,
            {"labels.instance": "instance", "labels.cmd": "cmd"},
        )
        self.assertEqual(_unresolvable_native_promql_labels(expr, resolver), [])

        native_q = build_native_promql_query(
            expr,
            index="metrics-*",
            resolver=resolver,
        )
        self.assertNotIn("service.instance.id", native_q)
        self.assertIn('`labels.instance`=~"redis.*"', native_q)
        self.assertIn("sum by (`labels.instance`, `labels.cmd`)", native_q)
        self.assertIn("| RENAME `labels.instance` AS instance", native_q)
        self.assertIn("| RENAME `labels.cmd` AS cmd", native_q)

    def test_otel_metric_on_same_mixed_cluster_still_rewrites_and_renames(self):
        from observability_migration.adapters.source.grafana.panels import (
            build_native_promql_query,
        )

        resolver = self._flat_mixed_resolver()
        expr = 'sum by (instance) (http_server_request_duration{instance=~"svc.*"})'
        native_q = build_native_promql_query(
            expr,
            index="metrics-*",
            resolver=resolver,
        )
        self.assertIn("`service.instance.id`", native_q)
        self.assertIn("| RENAME `service.instance.id` AS instance", native_q)

    def test_binary_promql_across_bare_and_labels_prefix_is_not_a_conflict(self):
        from observability_migration.adapters.source.grafana.panels import (
            _conflicting_native_promql_labels,
        )

        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True, "searchable": True}}
        resolver = self._flat_mixed_resolver(
            extra_fields={
                "instance": kw,
                "node_load1": dbl,
            },
            extra_cooccurrence={
                ("redis_up", "instance"): True,
                ("redis_up", "labels.instance"): False,
                ("redis_up", "service.instance.id"): False,
                ("node_load1", "instance"): False,
                ("node_load1", "labels.instance"): True,
                ("node_load1", "service.instance.id"): False,
            },
        )
        expr = 'redis_up{instance="a"} + node_load1{instance="a"}'
        self.assertEqual(_conflicting_native_promql_labels(expr, resolver), [])

    def test_binary_promql_across_prometheus_and_otel_metrics_detects_true_conflict(self):
        from observability_migration.adapters.source.grafana.panels import (
            _conflicting_native_promql_labels,
        )

        resolver = self._flat_mixed_resolver()
        expr = 'redis_up{instance="a"} + http_server_request_duration{instance="a"}'
        conflicts = _conflicting_native_promql_labels(expr, resolver)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0][0], "instance")


class TestCuratedOverrideEdgeCases(unittest.TestCase):
    """Edge cases for `_curated_override_scope_metric` and `_materialize_curated_query_override`."""

    def test_multi_metric_override_picks_first_live_confirmed_metric(self):
        from observability_migration.adapters.source.grafana.panels import (
            _curated_override_scope_metric,
            _materialize_curated_query_override,
        )

        resolver = _mixed_cluster_resolver()
        query = (
            "TS metrics-* "
            "| STATS a = AVG(`{{metric:absent_metric:gauge}}`), "
            "b = AVG(`{{metric:redis_memory_used_bytes:gauge}}`) "
            "BY time_bucket = TBUCKET(1 minute), `{{label:instance}}`"
        )
        self.assertEqual(
            _curated_override_scope_metric(query, resolver),
            "metrics.redis_memory_used_bytes",
        )
        materialized = _materialize_curated_query_override(query, resolver)
        self.assertIn("`labels.instance`", materialized)
        self.assertNotIn("service.instance.id", materialized)

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_override_with_control_field_overrides_batches_cooccurrence_in_single_probe(self, mock_post):
        from observability_migration.adapters.source.grafana.panels import (
            _materialize_curated_query_override,
        )

        def fake_esql(*_args, **kwargs):
            q = kwargs["json"]["query"]
            cols = []
            vals = []
            for m in q.split("STATS ", 1)[1].split(" = COUNT(")[:-1]:
                alias = m.split(",")[-1].strip()
                cols.append({"name": alias, "type": "long"})
                if alias == "_m":
                    vals.append(10)
                    continue
                part = q.split(f"{alias} = COUNT(CASE(`", 1)[1].split("`", 1)[0]
                vals.append(10 if part.startswith("labels.") else 0)
            cols.append({"name": "_m", "type": "long"})
            vals.append(10)
            return Mock(status_code=200, json=lambda: {"columns": cols, "values": [vals]})

        mock_post.side_effect = fake_esql
        rp = RulePackConfig(control_field_overrides={"Instance": "instance"})
        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        hist = {"histogram": {"type": "histogram", "aggregatable": True}}
        resolver = SchemaResolver(rp, es_url="https://es", index_pattern="metrics-*", field_profile=None)
        resolver._discovery_attempted = True
        resolver._discovery_status = "ok"
        resolver._field_cache = {
            "service.instance.id": kw,
            "labels.instance": kw,
            "labels.le": kw,
            "metrics.http_request_duration_seconds": hist,
        }
        resolver._build_discovered_mappings()

        query = (
            "FROM metrics-* "
            "| WHERE (MV_COUNT(?Instance) == 0 OR MV_CONTAINS(TO_STRING(?Instance), `{{control:Instance}}`)) "
            "| STATS p99 = PERCENTILE({{metric:http_request_duration_seconds:histogram}}, 99) "
            "BY `{{label:le}}`"
        )
        materialized = _materialize_curated_query_override(query, resolver)
        self.assertIn("`labels.instance`", materialized)
        self.assertIn("`labels.le`", materialized)
        self.assertIn("TO_TDIGEST(metrics.http_request_duration_seconds)", materialized)
        self.assertNotIn("service.instance.id", materialized)
        self.assertEqual(mock_post.call_count, 1)

    def test_one_arg_stub_resolver_falls_back_cleanly(self):
        from observability_migration.adapters.source.grafana.panels import (
            _materialize_curated_query_override,
        )

        class _StubResolver:
            def resolve_metric_field(self, name, prefer="gauge", **_kw):
                return f"m.{name}"

            def resolve_label(self, name):
                return f"l.{name}"

            def resolve_control_field(self, name):
                return f"c.{name}"

        out = _materialize_curated_query_override(
            "FROM idx | WHERE `{{control:inst}}` == ?inst | STATS v = AVG(`{{metric:up:gauge}}`) BY `{{label:job}}`",
            _StubResolver(),
        )
        self.assertIn("`c.inst`", out)
        self.assertIn("`m.up`", out)
        self.assertIn("`l.job`", out)


class TestSchemaResolverMixedClusterEdgeCases(unittest.TestCase):
    """Edge cases in `SchemaResolver` mixed-cluster priority & co-occurrence probing."""

    def test_prometheus_labels_prefix_beats_otel_on_default_and_auto_but_not_explicit_otel(self):
        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True, "searchable": True}}
        fields = {
            "service.instance.id": kw,
            "prometheus.labels.instance": kw,
            "prometheus.redis_up.value": dbl,
        }
        cooc = {
            ("prometheus.redis_up.value", "service.instance.id"): True,
            ("prometheus.redis_up.value", "prometheus.labels.instance"): True,
        }
        for prof in (None, "auto"):
            res = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*", field_profile=prof)
            res._discovery_attempted = True
            res._discovery_status = "ok"
            res._field_cache = dict(fields)
            res._cooccurrence_cache = dict(cooc)
            res._build_discovered_mappings()
            self.assertEqual(
                res.resolve_label("instance", metric_field="prometheus.redis_up.value"),
                "prometheus.labels.instance",
            )

        explicit_otel = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*", field_profile="otel")
        explicit_otel._discovery_attempted = True
        explicit_otel._discovery_status = "ok"
        explicit_otel._field_cache = dict(fields)
        explicit_otel._cooccurrence_cache = dict(cooc)
        explicit_otel._build_discovered_mappings()
        self.assertEqual(
            explicit_otel.resolve_label("instance", metric_field="prometheus.redis_up.value"),
            "service.instance.id",
        )

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_batch_400_falls_back_to_single_probes_with_time_filter(self, mock_post):
        seen_filters = []

        def fake_post(*_args, **kwargs):
            body = kwargs["json"]
            seen_filters.append("filter" in body)
            q = body["query"]
            # Multi-candidate batch fails (e.g. `host.name` has conflicting types even in now-24h)
            if "c1 = COUNT(" in q:
                return Mock(status_code=400, json=lambda: {})
            if "`host.name`" in q:
                return Mock(status_code=400, json=lambda: {})
            val = 8 if "`labels.instance`" in q else 0
            return Mock(
                status_code=200,
                json=lambda: {
                    "columns": [{"name": "c0", "type": "long"}, {"name": "_m", "type": "long"}],
                    "values": [[val, 8]],
                },
            )

        mock_post.side_effect = fake_post
        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True}}
        res = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*", field_profile=None)
        res._discovery_attempted = True
        res._discovery_status = "ok"
        res._field_cache = {
            "labels.instance": kw,
            "service.instance.id": kw,
            "host.name": kw,
            "metrics.redis_up": dbl,
        }
        res._build_discovered_mappings()
        self.assertEqual(res.resolve_label("instance", metric_field="metrics.redis_up"), "labels.instance")
        self.assertTrue(all(seen_filters), f"Expected every probe to carry now-24h filter: {seen_filters}")

    @patch("observability_migration.adapters.source.grafana.schema.requests.post")
    def test_unfiltered_retry_500_degrades_gracefully_without_crashing(self, mock_post):
        def fake_post(*_args, **kwargs):
            body = kwargs["json"]
            if "filter" in body:
                return Mock(
                    status_code=200,
                    json=lambda: {
                        "columns": [{"name": "c0", "type": "long"}, {"name": "_m", "type": "long"}],
                        "values": [[0, 0]],
                    },
                )
            return Mock(status_code=500, json=lambda: {})

        mock_post.side_effect = fake_post
        kw = {"keyword": {"type": "keyword", "aggregatable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True}}
        res = SchemaResolver(RulePackConfig(), es_url="https://es", index_pattern="metrics-*", field_profile=None)
        res._discovery_attempted = True
        res._discovery_status = "ok"
        res._field_cache = {"labels.instance": kw, "service.instance.id": kw, "metrics.redis_up": dbl}
        res._build_discovered_mappings()
        # Probe returns None -> falls back without raising an exception.
        resolved = res.resolve_label("instance", metric_field="metrics.redis_up")
        self.assertEqual(resolved, "labels.instance")

    def test_zero_doc_mixed_cluster_prefers_live_labels_over_discovered_otel_mapping(self):
        kw = {"keyword": {"type": "keyword", "aggregatable": True, "searchable": True}}
        dbl = {"double": {"type": "double", "aggregatable": True}}
        fields = {
            "service.instance.id": kw,
            "labels.instance": kw,
            "metrics.redis_up": dbl,
        }
        zero_cooc = {
            ("metrics.redis_up", "labels.instance"): False,
            ("metrics.redis_up", "service.instance.id"): False,
        }
        for prof, explicit in (("auto", True), ("otel", False)):
            res = SchemaResolver(
                RulePackConfig(),
                es_url="https://es",
                index_pattern="metrics-*",
                field_profile=prof,
                field_profile_explicit=explicit,
            )
            res._discovery_attempted = True
            res._discovery_status = "ok"
            res._field_cache = dict(fields)
            res._cooccurrence_cache = dict(zero_cooc)
            res._build_discovered_mappings()
            self.assertEqual(
                res.resolve_label("instance", metric_field="metrics.redis_up"),
                "labels.instance",
            )


class TestTranslatorFamiliesMixedClusterMetricScope(unittest.TestCase):
    """Ensure `label_replace`, `label_join`, `nested_agg`, `set_or`, and `resolve_labels_rule`
    resolve labels metric-scoped on mixed OTel + Prometheus `metrics-*` clusters."""

    def test_label_replace_on_aggregated_metric_resolves_src_metric_scoped(self):
        from observability_migration.adapters.source.grafana.translate import translate_promql_to_esql

        resolver = _mixed_cluster_resolver()
        for expr, expected_op in (
            (
                'label_replace(sum by (instance) (redis_memory_used_bytes), "host", "$1", "instance", "(.*)")',
                "EVAL host = `labels.instance`",
            ),
            (
                'label_replace(sum by (instance) (redis_memory_used_bytes), "host", "$1", "instance", "(.*):9121")',
                "GROK `labels.instance`",
            ),
        ):
            ctx = translate_promql_to_esql(
                expr,
                datasource_index="metrics-*",
                rule_pack=RulePackConfig(),
                resolver=resolver,
            )
            self.assertNotEqual(ctx.feasibility, "not_feasible", ctx.warnings)
            self.assertIn("labels.instance", ctx.esql_query)
            self.assertIn(expected_op.replace("`", ""), ctx.esql_query.replace("`", ""))
            self.assertNotIn("service.instance.id", ctx.esql_query)

    def test_label_join_ratio_and_group_left_enrichment_resolve_metric_scoped(self):
        from observability_migration.adapters.source.grafana.translate import translate_promql_to_esql

        resolver = _mixed_cluster_resolver()
        ratio_ctx = translate_promql_to_esql(
            "sum by (instance) (rate(node_network_receive_bytes_total[5m])) "
            "/ on (instance) sum by (instance) (rate(node_network_transmit_bytes_total[5m]))",
            datasource_index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        self.assertIn("labels.instance", ratio_ctx.esql_query)
        self.assertNotIn("service.instance.id", ratio_ctx.esql_query)
        self.assertNotIn(
            "Approximated PromQL join ratio as same-bucket ES|QL ratio",
            ratio_ctx.warnings,
        )

        enrich_ctx = translate_promql_to_esql(
            "sum by (pod, namespace) (kube_pod_status_phase) * on (pod, namespace) group_left (node) kube_pod_info",
            datasource_index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        self.assertIn("labels.pod", enrich_ctx.esql_query)
        self.assertIn("labels.namespace", enrich_ctx.esql_query)
        self.assertIn("labels.node", enrich_ctx.esql_query)
        self.assertNotIn("k8s.pod.name", enrich_ctx.esql_query)
        self.assertNotIn("k8s.namespace.name", enrich_ctx.esql_query)
        self.assertNotIn("k8s.node.name", enrich_ctx.esql_query)
        self.assertNotIn(
            "Dropped group_left label enrichment; kept primary metric series only",
            enrich_ctx.warnings,
        )

    def test_nested_agg_standalone_and_formula_resolve_inner_labels_metric_scoped(self):
        from observability_migration.adapters.source.grafana.translate import translate_promql_to_esql

        resolver = _mixed_cluster_resolver()
        standalone = translate_promql_to_esql(
            "count by (job) (count by (job, instance) (redis_up))",
            datasource_index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        self.assertIn("COUNT_DISTINCT", standalone.esql_query)
        self.assertIn("labels.instance", standalone.esql_query)
        self.assertIn("labels.job", standalone.esql_query)
        self.assertNotIn("service.instance.id", standalone.esql_query)

        formula = translate_promql_to_esql(
            'sum by (instance) (rate(node_cpu_seconds_total{mode!="idle"}[5m])) '
            "/ count by (instance) (count by (instance, cpu) (node_cpu_seconds_total))",
            datasource_index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        self.assertIn("labels.instance", formula.esql_query)
        self.assertIn("labels.cpu", formula.esql_query)
        self.assertNotIn("service.instance.id", formula.esql_query)

    def test_promql_set_or_union_resolves_distinguishing_labels_metric_scoped(self):
        from observability_migration.adapters.source.grafana.translate import translate_promql_to_esql

        resolver = _mixed_cluster_resolver()
        ctx = translate_promql_to_esql(
            'redis_up{instance="redis-a:9121"} or redis_up{instance="redis-b:9121"}',
            datasource_index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        self.assertIn("labels.instance", ctx.esql_query)
        self.assertNotIn("service.instance.id", ctx.esql_query)

    def test_generic_resolve_labels_rule_scopes_to_context_metric_and_preserves_control_tokens(self):
        from observability_migration.adapters.source.grafana.translate import (
            TranslationContext,
            resolve_labels_rule,
        )

        resolver = _mixed_cluster_resolver()
        ctx = TranslationContext(
            promql_expr="redis_up",
            data_view="metrics-*",
            index="metrics-*",
            rule_pack=RulePackConfig(),
            resolver=resolver,
        )
        ctx.metric_name = "redis_up"
        ctx.group_labels = ["instance", "??grouping"]
        ctx.output_group_fields = ["time_bucket", "instance", "??grouping"]
        resolve_labels_rule(ctx)
        self.assertEqual(ctx.group_labels, ["labels.instance", "??grouping"])
        self.assertEqual(ctx.output_group_fields, ["time_bucket", "labels.instance", "??grouping"])


class TestMetricsInExprNoFalsePositives(unittest.TestCase):
    """`_metrics_in_expr` and `_live_missing_metrics_for_expr` must not treat
    `label_replace`/`label_join`/`count_values` string literals or `on(...)` /
    `group_left(...)` label lists as missing Prometheus metric names."""

    def test_string_literals_and_vector_matching_labels_not_scanned_as_metrics(self):
        from observability_migration.adapters.source.grafana.panels import (
            _live_missing_metrics_for_expr,
        )
        from observability_migration.adapters.source.grafana.series_labels import (
            _metrics_in_expr,
        )

        self.assertEqual(
            _metrics_in_expr(
                'label_replace(sum by (instance) (redis_memory_used_bytes), "host", "$1", "instance", "(.*):9121")'
            ),
            {"redis_memory_used_bytes"},
        )
        self.assertEqual(
            _metrics_in_expr(
                'label_join(redis_up, "endpoint", ":", "instance", "job")'
            ),
            {"redis_up"},
        )
        self.assertEqual(
            _metrics_in_expr(
                "sum by (instance) (redis_up) * ON (instance) GROUP_LEFT (role) redis_instance_info"
            ),
            {"redis_up", "redis_instance_info"},
        )
        self.assertEqual(
            _metrics_in_expr('count_values("version", redis_instance_info)'),
            {"redis_instance_info"},
        )

        resolver = _mixed_cluster_resolver()
        self.assertEqual(
            _live_missing_metrics_for_expr(
                'label_replace(sum by (instance) (redis_memory_used_bytes), "host", "$1", "instance", "(.*):9121")',
                resolver,
            ),
            [],
        )
        self.assertEqual(
            _live_missing_metrics_for_expr(
                "sum by (instance) (rate(node_network_receive_bytes_total[5m])) "
                "/ on (instance) group_left (role) sum by (instance) (rate(node_network_transmit_bytes_total[5m]))",
                resolver,
            ),
            [],
        )

    def test_alert_schema_resolver_and_alternate_index_resolver_preserve_field_profile_explicit(self):
        from types import SimpleNamespace

        from observability_migration.adapters.source.grafana.alert_pipeline import (
            _build_alert_schema_resolver,
        )
        from observability_migration.adapters.source.grafana.panels import (
            _resolver_for_index,
        )

        # 1. `--assets alerts` with `--field-profile` omitted (`field_profile="otel"`, `field_profile_explicit=False`)
        omitted_args = SimpleNamespace(
            es_url="",
            esql_index="metrics-*",
            data_view="metrics-*",
            logs_index="",
            dataset_filter="",
            logs_dataset_filter="",
            es_api_key="",
            ca_cert="",
            insecure=False,
            field_profile="otel",
            field_profile_explicit=False,
            rules_file=None,
            metric_map_file=None,
            plugin=None,
            no_curated_packs=False,
            translation_mode="esql",
        )
        alert_res = _build_alert_schema_resolver(omitted_args)
        self.assertIsNotNone(alert_res)
        self.assertFalse(alert_res._field_profile_explicit)

        explicit_args = SimpleNamespace(**{**omitted_args.__dict__, "field_profile_explicit": True})
        explicit_alert_res = _build_alert_schema_resolver(explicit_args)
        self.assertTrue(explicit_alert_res._field_profile_explicit)

        # 2. `_resolver_for_index` cloning a default resolver for `logs-*`
        base_res = SchemaResolver(
            RulePackConfig(),
            es_url="https://es",
            index_pattern="metrics-*",
            field_profile="otel",
            field_profile_explicit=False,
        )
        alt_res = _resolver_for_index(base_res, RulePackConfig(), "logs-*")
        self.assertFalse(alt_res._field_profile_explicit)





