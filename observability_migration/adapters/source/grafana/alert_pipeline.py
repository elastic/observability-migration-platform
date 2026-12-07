# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from observability_migration.core.assets.alerting import (
    build_alerting_ir_from_grafana,
    build_alerting_ir_from_grafana_unified,
)
from observability_migration.core.http import resolve_tls
from observability_migration.core.mapping import AUTOMATED_TIER, map_alerts_batch
from observability_migration.core.reporting.report import print_field_discovery_warning
from observability_migration.core.selection import (
    apply_cli_selection,
    criteria_from_args,
)
from observability_migration.targets.kibana.alerting import (
    RULE_CREATION_NOT_REQUESTED,
    create_rules_from_payloads,
    rule_creation_attempted,
    rule_creation_capability_gap,
    rule_creation_not_requested,
    run_alerting_preflight,
    validate_rule_payload,
)

from .alerts import (
    build_alert_comparison_results,
    build_alert_migration_results,
    build_alert_migration_tasks,
    extract_alerts_from_dashboard,
)
from .extract import (
    extract_all_alerting_resources,
    extract_all_alerting_resources_from_files,
    filter_unified_alert_rules,
    selection_metadata_from_grafana_alert_rule,
    selection_metadata_from_grafana_dashboard,
)


def _selected_space_id(args) -> str:
    return getattr(args, "shadow_space", "") or getattr(args, "space_id", "") or ""


def _verify_from_args(args) -> bool | str:
    return resolve_tls(
        ca_cert=getattr(args, "ca_cert", "") or "",
        insecure=bool(getattr(args, "insecure", False)),
    )


def build_legacy_alert_tasks_from_dashboards(
    raw_dashboards: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for dashboard in raw_dashboards:
        tasks.extend(build_alert_migration_tasks(extract_alerts_from_dashboard(dashboard)))
    return tasks


def build_legacy_alert_irs_from_dashboards(
    raw_dashboards: list[dict[str, Any]],
) -> list[Any]:
    return [
        build_alerting_ir_from_grafana(task)
        for task in build_legacy_alert_tasks_from_dashboards(raw_dashboards)
    ]


def _alert_selection_filters(args) -> tuple[list[str] | None, list[str] | None]:
    """Parse --alert-uids and --alert-folder args into filter lists."""
    raw_uids = getattr(args, "alert_uids", "") or ""
    uids = [u.strip() for u in raw_uids.split(",") if u.strip()] if raw_uids else None
    raw_folders = getattr(args, "alert_folder", "") or ""
    folders = [f.strip() for f in raw_folders.split(",") if f.strip()] if raw_folders else None
    return uids, folders


def load_unified_alerting_resources(args) -> dict[str, Any]:
    grafana_token = getattr(args, "grafana_token", "") or os.getenv("GRAFANA_TOKEN", "")
    if getattr(args, "source", "files") == "api":
        grafana_url = getattr(args, "grafana_url", "") or os.getenv("GRAFANA_URL", "http://localhost:3000")
        grafana_user = getattr(args, "grafana_user", "") or os.getenv("GRAFANA_USER", "admin")
        grafana_password = getattr(args, "grafana_pass", "") or os.getenv("GRAFANA_PASS", "admin")
        resources = extract_all_alerting_resources(
            grafana_url,
            user=grafana_user,
            password=grafana_password,
            token=grafana_token,
            verify=_verify_from_args(args),
        )
    else:
        resources = extract_all_alerting_resources_from_files(getattr(args, "input_dir", ""))

    uids, folders = _alert_selection_filters(args)
    if uids is not None or folders is not None:
        original_count = len(resources.get("alert_rules", []) or [])
        resources = dict(resources)
        resources["alert_rules"] = filter_unified_alert_rules(
            resources.get("alert_rules") or [],
            uids=uids,
            folder_uids=folders,
        )
        filtered_count = len(resources["alert_rules"])
        if original_count != filtered_count:
            print(f"    Alert selection: {filtered_count} of {original_count} rules selected")
    return resources


_DURATION_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_DURATION_TOKEN_RE = re.compile(r"(\d+)([smhdw])")


def _coerce_interval_seconds(value: Any) -> int:
    """Coerce a Grafana group interval to whole seconds.

    The provisioning API returns an integer count of seconds, but file-based
    inputs (e.g. exported provisioning YAML/JSON) may express it as a Prometheus
    duration string such as ``"5m"`` or ``"1m30s"``. Both are accepted; anything
    unparseable yields ``0``.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    tokens = _DURATION_TOKEN_RE.findall(text)
    if not tokens or "".join(f"{n}{u}" for n, u in tokens) != text:
        return 0
    return sum(int(n) * _DURATION_UNIT_SECONDS[u] for n, u in tokens)


def build_group_interval_map(rule_groups: Any) -> dict[tuple[str, str], int]:
    """Map ``(folderUID, ruleGroup)`` to the group's interval in seconds.

    Grafana group dicts key the folder as ``folderUid`` and the group name as
    ``title``; alert rules reference them as ``folderUID``/``ruleGroup``. The
    values match, so the lookup built here resolves directly from a rule.
    """
    intervals: dict[tuple[str, str], int] = {}
    if not isinstance(rule_groups, list):
        return intervals
    for group in rule_groups:
        if not isinstance(group, dict):
            continue
        folder = str(group.get("folderUid", "") or group.get("folderUID", "") or "")
        name = str(group.get("title", "") or "")
        if not folder or not name:
            continue
        seconds = _coerce_interval_seconds(group.get("interval", 0))
        if seconds > 0:
            intervals[(folder, name)] = seconds
    return intervals


def build_unified_alert_irs(unified_resources: dict[str, Any]) -> list[Any]:
    unified_rules = unified_resources.get("alert_rules", [])
    if not isinstance(unified_rules, list):
        return []
    datasource_map = unified_resources.get("datasources", {})
    if not isinstance(datasource_map, dict):
        datasource_map = {}
    group_intervals = build_group_interval_map(unified_resources.get("rule_groups", []))
    grouped_rules = [
        rule
        for rule in unified_rules
        if isinstance(rule, dict) and rule.get("folderUID") and rule.get("ruleGroup")
    ]
    if grouped_rules and not group_intervals:
        # A Grafana group always carries an interval, so resolving none for any
        # rule means the rule-groups data was never fetched (endpoint disabled,
        # missing scope, or no rule_groups artifact). Surface that once, loudly,
        # instead of only as a per-rule semantic loss buried in the report.
        print(
            f"  WARN: No evaluation-group intervals resolved for {len(grouped_rules)} "
            "unified alert rule(s); they will fall back to the default 1m schedule. "
            "Check that the provisioning rule-groups endpoint is reachable."
        )
    return [
        build_alerting_ir_from_grafana_unified(
            rule, datasource_map=datasource_map, group_intervals=group_intervals
        )
        for rule in unified_rules
        if isinstance(rule, dict)
    ]


def build_payload_validation_lookup(
    args,
    mapping_batch: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    payload_validation_by_alert_id: dict[str, Any] = {}
    payload_preflight: dict[str, Any] | None = None
    if not getattr(args, "preflight", False):
        return payload_validation_by_alert_id, payload_preflight
    if not getattr(args, "kibana_url", ""):
        return payload_validation_by_alert_id, payload_preflight

    payload_preflight = run_alerting_preflight(
        args.kibana_url,
        api_key=getattr(args, "kibana_api_key", "") or "",
        space_id=_selected_space_id(args),
        verify=_verify_from_args(args),
    )
    for item in mapping_batch.get("results", []):
        payload = item.get("mapping", {}).get("rule_payload", {})
        if not payload:
            continue
        payload_validation_by_alert_id[str(item.get("alert_id", "") or "")] = validate_rule_payload(
            payload.get("rule_type_id", ""),
            payload.get("params", {}),
            payload_preflight,
        )
    return payload_validation_by_alert_id, payload_preflight


def write_alert_artifacts(
    *,
    output_dir: Path,
    raw_dashboards: list[dict[str, Any]],
    unified_resources: dict[str, Any],
    raw_alert_inputs: list[dict[str, Any]],
    alert_irs: list[Any],
    mapping_batch: dict[str, Any],
    payload_validation_by_alert_id: dict[str, Any] | None = None,
    total_legacy: int = 0,
    total_unified: int = 0,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw_alerts"

    has_unified_resources = any(
        unified_resources.get(key)
        for key in (
            "alert_rules",
            "contact_points",
            "notification_policies",
            "mute_timings",
            "templates",
            "datasources",
        )
    )
    if raw_dashboards or has_unified_resources:
        raw_dir.mkdir(parents=True, exist_ok=True)
        if raw_dashboards:
            raw_dashboards_path = raw_dir / "grafana_dashboards.json"
            with raw_dashboards_path.open("w", encoding="utf-8") as fh:
                json.dump(raw_dashboards, fh, indent=2)
            print(f"    Raw dashboard alerts saved: {raw_dashboards_path}")
        if has_unified_resources:
            for key, data in unified_resources.items():
                path = raw_dir / f"grafana_{key}.json"
                with path.open("w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2)
            unified_rules = unified_resources.get("alert_rules", [])
            contact_points = unified_resources.get("contact_points", [])
            mute_timings = unified_resources.get("mute_timings", [])
            print(f"    Raw alert artifacts saved to: {raw_dir}")
            print(f"    Unified alerting rules: {len(unified_rules) if isinstance(unified_rules, list) else 0}")
            print(f"    Contact points: {len(contact_points) if isinstance(contact_points, list) else 0}")
            print(
                "    Notification policies: "
                f"{'present' if unified_resources.get('notification_policies') else 'none'}"
            )
            print(f"    Mute timings: {len(mute_timings) if isinstance(mute_timings, list) else 0}")

    alert_results_path = output_dir / "alert_migration_results.json"
    with alert_results_path.open("w", encoding="utf-8") as fh:
        json.dump(
            build_alert_migration_results(
                alert_irs,
                total_alerts=len(alert_irs),
                total_legacy=total_legacy,
                total_unified=total_unified,
            ),
            fh,
            indent=2,
        )
    print(f"    Alert migration results: {alert_results_path}")

    alert_comparison_path = output_dir / "alert_comparison_results.json"
    with alert_comparison_path.open("w", encoding="utf-8") as fh:
        json.dump(
            build_alert_comparison_results(
                raw_alert_inputs,
                alert_irs,
                mapping_batch,
                payload_validation_by_alert_id=payload_validation_by_alert_id,
            ),
            fh,
            indent=2,
        )
    print(f"    Alert comparison results: {alert_comparison_path}")


def create_rules_if_requested(
    *,
    args,
    output_dir: Path,
    mapping_batch: dict[str, Any],
    payload_preflight: dict[str, Any] | None,
) -> dict[str, Any]:
    """Create the emitted Kibana rules, and report whether that actually happened.

    Returns a ``rule_creation`` status document (see
    ``targets.kibana.alerting``). A requested creation that was skipped is
    reported on stderr and carried out to the caller so it can fail the run --
    it used to be a bare ``print`` with no exit-code consequence, which left an
    operator who asked for rules and got none looking at a green migration.
    """
    if not getattr(args, "create_alert_rules", False):
        return rule_creation_not_requested()
    gap = rule_creation_capability_gap(args)
    if gap is not None:
        print(f"    ERROR: {gap['headline']}", file=sys.stderr)
        # A skip artifact, so the output directory says "asked for, not done"
        # rather than staying silent about it.
        _write_rule_upload_results(output_dir, gap)
        return gap

    print("\n  Creating Kibana alerting rules (disabled by default)...")
    # --no-draft-alert-rules restricts creation to the fully-automated tier;
    # otherwise leave it None so the engine default (automated + draft) applies.
    creatable_tiers = (
        frozenset({AUTOMATED_TIER})
        if getattr(args, "no_draft_alert_rules", False)
        else None
    )
    rule_upload = create_rules_from_payloads(
        args.kibana_url,
        mapping_batch.get("results", []),
        api_key=getattr(args, "kibana_api_key", "") or "",
        space_id=_selected_space_id(args),
        preflight=payload_preflight,
        enabled=False,
        creatable_tiers=creatable_tiers,
        verify=_verify_from_args(args),
    )
    outcome = rule_creation_attempted(rule_upload)
    rule_upload_path = _write_rule_upload_results(output_dir, {**rule_upload, **outcome})
    print(f"    Alert rule upload results: {rule_upload_path}")
    print(
        "    Created: {created}  Failed: {failed}  Skipped: {skipped}".format(
            **rule_upload["summary"],
        ),
    )
    if rule_upload.get("preflight_unreachable"):
        print(f"    ERROR: {outcome['headline']}", file=sys.stderr)
    if rule_upload["failed"]:
        for failure in rule_upload["failed"][:5]:
            print(
                f"      FAILED: {failure['name']} "
                f"({failure['rule_type_id']}): {failure['error'][:200]}"
            )
    return outcome


def _write_rule_upload_results(output_dir: Path, payload: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    rule_upload_path = output_dir / "alert_rule_upload_results.json"
    with rule_upload_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    return rule_upload_path


def _build_alert_schema_resolver(args):
    """Build a target ``SchemaResolver`` for the alert pipeline, mirroring the
    dashboard path so migrated native-PROMQL alert queries get the same
    ``metrics.<name>`` prefixing on OTel Collector indices (#270).

    Degrades to ``None`` (bare-name passthrough) on any failure or when no ES
    target is configured, so offline / dashboard-less runs are unaffected.
    """
    try:
        from .cli import (
            _apply_native_promql_to_rule_pack,
            _load_configured_rule_pack,
            _resolve_tls_from_args,
        )
        from .schema import SchemaResolver

        rule_pack = _load_configured_rule_pack(args)
        _apply_native_promql_to_rule_pack(rule_pack, args)
        explicit_kw: dict[str, Any] = {}
        if hasattr(args, "field_profile_explicit"):
            explicit_kw["field_profile_explicit"] = bool(args.field_profile_explicit)
        return SchemaResolver(
            rule_pack,
            es_url=getattr(args, "es_url", "") or None,
            index_pattern=getattr(args, "esql_index", "") or getattr(args, "data_view", "") or None,
            es_api_key=getattr(args, "es_api_key", "") or None,
            verify=_resolve_tls_from_args(args),
            field_profile=getattr(args, "field_profile", None),
            **explicit_kw,
        )
    except Exception:
        return None


def run_alert_pipeline(
    args,
    *,
    output_dir: Path,
    raw_dashboards: list[dict[str, Any]] | None = None,
    resolver: Any = None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dashboards = list(raw_dashboards or [])

    try:
        criteria = criteria_from_args(args)
    except ValueError as exc:
        print(f"    ERROR: invalid --select-updated-* value: {exc}", file=sys.stderr)
        sys.exit(1)

    raw_dashboards = apply_cli_selection(
        raw_dashboards,
        selection_metadata_from_grafana_dashboard,
        criteria,
        label="grafana dashboard (alerts)",
        kind="dashboard(s) for alerts",
    )

    legacy_alert_tasks = build_legacy_alert_tasks_from_dashboards(raw_dashboards)
    legacy_alert_irs = [
        build_alerting_ir_from_grafana(task)
        for task in legacy_alert_tasks
    ]
    unified_resources = load_unified_alerting_resources(args)
    unified_rules = unified_resources.get("alert_rules", [])
    if isinstance(unified_rules, list) and not criteria.is_empty:
        datasource_map = unified_resources.get("datasources", {})
        if not isinstance(datasource_map, dict):
            datasource_map = {}
        filtered_rules = apply_cli_selection(
            unified_rules,
            lambda rule: selection_metadata_from_grafana_alert_rule(rule, datasource_map),
            criteria,
            label="grafana alert rule",
            kind="alert rule(s)",
        )
        unified_resources = {**unified_resources, "alert_rules": filtered_rules}
    unified_alert_irs = build_unified_alert_irs(unified_resources)
    all_alert_irs = legacy_alert_irs + unified_alert_irs

    # Reuse the caller's resolver (dashboard flow already built one); only build
    # our own on the alerts-only path so field discovery / the PROMQL probe run
    # once per migrate.
    owns_resolver = resolver is None
    if owns_resolver:
        resolver = _build_alert_schema_resolver(args)
    if resolver is not None and getattr(args, "es_url", ""):
        # Passthrough resolution deliberately does not trigger discovery while
        # emitting raw names. Prime capabilities here so alert translation can
        # still validate every emitted metric/label against the live target.
        resolver.discovery_status()
    metrics_target_guidance = None
    if owns_resolver:
        # Alerts-only runs translate PromQL against the same
        # `esql_index or data_view` target as dashboards, so they hit the same
        # index footguns (#284). The dashboard flow prints this itself.
        from .cli import assess_metrics_target_from_args
        from .metrics_target_guidance import print_metrics_target_guidance

        metrics_target_guidance = assess_metrics_target_from_args(args, resolver)
        print_metrics_target_guidance(metrics_target_guidance)
    mapping_batch = map_alerts_batch(
        all_alert_irs,
        data_view=getattr(args, "data_view", "metrics-*"),
        resolver=resolver,
    )
    payload_validation_by_alert_id, payload_preflight = build_payload_validation_lookup(
        args,
        mapping_batch,
    )

    unified_rules = unified_resources.get("alert_rules", [])
    if not isinstance(unified_rules, list):
        unified_rules = []
    raw_alert_inputs = list(legacy_alert_tasks) + [
        rule for rule in unified_rules if isinstance(rule, dict)
    ]

    write_alert_artifacts(
        output_dir=output_dir,
        raw_dashboards=raw_dashboards,
        unified_resources=unified_resources,
        raw_alert_inputs=raw_alert_inputs,
        alert_irs=all_alert_irs,
        mapping_batch=mapping_batch,
        payload_validation_by_alert_id=payload_validation_by_alert_id,
        total_legacy=len(legacy_alert_irs),
        total_unified=len(unified_alert_irs),
    )
    rule_creation = create_rules_if_requested(
        args=args,
        output_dir=output_dir,
        mapping_batch=mapping_batch,
        payload_preflight=payload_preflight,
    )

    by_tier = dict(mapping_batch.get("summary", {}).get("by_automation_tier", {}) or {})
    by_kind: dict[str, int] = {}
    for ir in all_alert_irs:
        by_kind[ir.kind] = by_kind.get(ir.kind, 0) + 1

    print(f"    Total: {len(all_alert_irs)} (legacy={len(legacy_alert_irs)}, unified={len(unified_alert_irs)})")
    print(f"    By tier: {by_tier}")
    if by_kind:
        print(f"    By kind: {by_kind}")
    summary = {
        "total": len(all_alert_irs),
        "artifacts_dir": str(output_dir),
        "by_automation_tier": by_tier,
        "by_kind": by_kind,
    }
    # Only present when rules were actually asked for, so a run that never used
    # --create-alert-rules keeps the exact summary shape it had before.
    if rule_creation["status"] != RULE_CREATION_NOT_REQUESTED:
        summary["rule_creation"] = rule_creation
    if metrics_target_guidance is not None:
        summary["metrics_target"] = metrics_target_guidance.as_summary()
    if resolver is not None:
        field_discovery = resolver.field_resolution_summary()
        summary["field_discovery"] = field_discovery
        if owns_resolver:
            print_field_discovery_warning(field_discovery)
    return summary


__all__ = [
    "build_group_interval_map",
    "build_legacy_alert_irs_from_dashboards",
    "build_legacy_alert_tasks_from_dashboards",
    "build_unified_alert_irs",
    "create_rules_if_requested",
    "load_unified_alerting_resources",
    "run_alert_pipeline",
    "write_alert_artifacts",
]
