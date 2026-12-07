# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one or more contributor license agreements.
# SPDX-License-Identifier: Elastic-2.0

"""CLI entry point for the Datadog → Kibana migration tool.

Usage:
    python -m observability_migration.adapters.source.datadog.cli \\
        --source files \\
        --input-dir infra/datadog/dashboards \\
        --output-dir datadog_migration_output \\
        --field-profile otel \\
        --data-view "metrics-*"
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, cast

import requests

import observability_migration.targets.kibana.adapter  # noqa: F401
from observability_migration import __version__
from observability_migration.adapters.source.grafana.esql_validate import (
    _query_source_and_index,
    summarize_validation_records,
    validate_query_with_fixes,
)
from observability_migration.adapters.source.grafana.rules import _append_unique
from observability_migration.core.cli_contract import (
    ASSET_CHOICES,
    alert_output_dir,
    dashboard_output_dir,
    normalize_requested_assets,
    reject_removed_surfaces,
)
from observability_migration.core.http import resolve_tls
from observability_migration.core.interfaces.registries import target_registry
from observability_migration.core.interfaces.target_adapter import TargetAdapter
from observability_migration.core.reporting.summary_md import save_markdown_summary
from observability_migration.core.selection import (
    add_selection_arguments,
    apply_cli_selection,
    criteria_from_args,
)
from observability_migration.core.telemetry_contract import write_schema_report_artifacts
from observability_migration.core.verification.disposition import (
    SELF_HEAL_SEMANTIC_LOSS,
    missing_target_field_warning,
    validation_failure_self_heals,
)
from observability_migration.targets.kibana.alerting import exit_if_rule_creation_skipped
from observability_migration.targets.kibana.dashboards_api import (
    dashboard_id_disambiguation_note,
    dashboard_id_for_title,
    upload_warnings_from_reasons,
)
from observability_migration.targets.kibana.native_artifacts import (
    write_ir_artifact,
    write_native_artifact,
    write_native_artifact_index,
)
from observability_migration.targets.kibana.smoke_integration import merge_smoke_into_results

from .curated_packs import load_curated_pack
from .extract import (
    extract_dashboards_from_api,
    extract_dashboards_from_files,
    load_credentials_from_env,
    selection_metadata_from_datadog_dashboard,
)
from .field_map import FieldMapProfile, detect_metric_layout, load_profile
from .generate import generate_dashboard_artifacts
from .manifest import save_migration_manifest
from .models import DashboardResult, NormalizedWidget, TranslationResult
from .normalize import normalize_dashboard
from .planner import plan_widget
from .preflight import (
    PreflightResult,
    build_target_readiness_contract,
    preflight_status_label,
    run_preflight,
    save_target_readiness_contract,
)
from .report import build_summary_view, print_report, save_detailed_report
from .rollout import build_rollout_plan, generate_review_queue, save_rollout_plan
from .translate import translate_widget
from .verification import annotate_results_with_verification, save_verification_packets


def _env_truthy_default(name: str) -> bool:
    return str(os.getenv(name, "") or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_tls_from_args(args: argparse.Namespace) -> bool | str:
    return resolve_tls(
        ca_cert=getattr(args, "ca_cert", "") or "",
        insecure=bool(getattr(args, "insecure", False)),
    )


def _selection_criteria_or_exit(args: argparse.Namespace) -> Any:
    """Build SelectionCriteria from args, exiting 1 on an unparseable date."""
    try:
        return criteria_from_args(args)
    except ValueError as exc:
        print(f"  ERROR: invalid --select-updated-* value: {exc}", file=sys.stderr)
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    verify = _resolve_tls_from_args(args)
    selection = normalize_requested_assets(
        assets=args.assets,
        fetch_alerts=False,
        fetch_monitors=getattr(args, "fetch_monitors", False),
    )
    auto_enabled_upload = False

    if args.list_dashboards:
        target_adapter = target_registry.get("kibana")()
        _handle_list_dashboards(args, target_adapter, verify=verify)
        return
    if args.delete_dashboards:
        target_adapter = target_registry.get("kibana")()
        _handle_delete_dashboards(args, target_adapter, verify=verify)
        return

    if selection.dashboards:
        if (args.browser_audit or args.capture_screenshots) and not args.smoke:
            print("  ERROR: --browser-audit and --capture-screenshots require --smoke")
            sys.exit(2)
        if args.smoke and not args.upload:
            args.upload = True
            auto_enabled_upload = True

        if args.upload and not args.kibana_url:
            print("  ERROR: --kibana-url is required when --upload is set")
            sys.exit(2)
        if args.smoke and not args.es_url:
            print("  ERROR: --es-url is required when --smoke is set")
            sys.exit(2)
    dd_creds = load_credentials_from_env(args.env_file)

    print(f"\n  Datadog → Kibana Migration Tool v{__version__}")
    print(f"  Source: {args.source}")
    print(f"  Field profile: {args.field_profile}")
    print(f"  Output: {args.output_dir}\n")
    if str(getattr(args, "translation_mode", "auto") or "auto").lower() != "auto":
        # Datadog has no native-PROMQL path; --translation-mode is accepted for
        # CLI symmetry with grafana-migrate but does not change behavior.
        print(
            f"  Note: --translation-mode {args.translation_mode} is a no-op for "
            "Datadog (no native PROMQL); using the ES|QL translator\n"
        )
    if auto_enabled_upload:
        print("  Smoke requested: auto-enabling upload step\n")
    try:
        field_map = _load_configured_field_map(args)
    except ValueError as exc:
        print(f"  ERROR: {exc}")
        sys.exit(1)
    _print_field_profile_startup_note(field_map, args)
    _load_live_field_capabilities(field_map, args, verify=verify)
    base_dir = Path(args.output_dir)
    dashboards_dir = dashboard_output_dir(base_dir)
    alerts_dir = alert_output_dir(base_dir)

    dashboard_summary: dict[str, Any] | None = None
    if selection.dashboards:
        target_adapter = target_registry.get("kibana")()
        dashboard_summary = _run_dashboard_pipeline(
            args=args,
            field_map=field_map,
            output_dir=dashboards_dir,
            dd_creds=dd_creds,
            target_adapter=target_adapter,
            verify=verify,
        )

    alert_summary: dict[str, Any] | None = None
    if selection.alerts:
        print("\n  Extracting Datadog monitors...")
        from .alert_pipeline import run_alert_pipeline

        alert_summary = run_alert_pipeline(
            args,
            field_map=field_map,
            output_dir=alerts_dir,
            dd_creds=dd_creds,
        )

    _write_run_summary(
        base_dir,
        requested_assets=selection.label,
        dashboard_summary=dashboard_summary,
        alert_summary=alert_summary,
    )
    # After the summary is written, so the operator keeps the artifacts: a
    # requested --create-alert-rules that created nothing must not exit 0.
    exit_if_rule_creation_skipped(alert_summary)


def _clear_dashboard_artifacts(
    base_dir: Path,
    *,
    native_dir: Path | None = None,
    ir_dir: Path | None = None,
) -> int:
    """Remove a previous run's dashboard artifacts from the output directory.

    Also sweeps the ``yaml/`` and ``compiled/`` directories a pre-native
    release left behind. The pipeline no longer produces either, and leaving
    stale artifacts next to fresh ``native/`` ones invites an operator to
    upload something this run never generated.
    """
    removed = 0
    for legacy_dir in (base_dir / "yaml", base_dir / "compiled"):
        if not legacy_dir.is_dir():
            continue
        for child in legacy_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
            removed += 1
        legacy_dir.rmdir()
    for artifact_dir, pattern in ((native_dir, "*.native.json"), (ir_dir, "*.ir.json")):
        if artifact_dir is not None and artifact_dir.exists():
            for artifact_file in artifact_dir.glob(pattern):
                artifact_file.unlink()
                removed += 1
            index_file = artifact_dir / "index.json"
            if index_file.exists():
                index_file.unlink()
                removed += 1
    return removed


def _load_configured_field_map(args: argparse.Namespace) -> FieldMapProfile:
    field_map = load_profile(args.field_profile)
    if getattr(args, "metric_map_file", None):
        from observability_migration.core.metric_mapping import (
            load_metric_map_files,
            load_tag_map_files,
        )

        field_map.merge_metric_map(load_metric_map_files(args.metric_map_file))
        field_map.merge_tag_map(load_tag_map_files(args.metric_map_file))
    if args.data_view:
        field_map.metric_index = args.data_view
    if args.logs_index:
        field_map.logs_index = args.logs_index
    if args.dataset_filter:
        field_map.metrics_dataset_filter = args.dataset_filter
    if args.logs_dataset_filter:
        field_map.logs_dataset_filter = args.logs_dataset_filter
    if not field_map.metrics_dataset_filter:
        from .field_map import derive_dataset_from_index

        field_map.metrics_dataset_filter = derive_dataset_from_index(field_map.metric_index)
    if not field_map.logs_dataset_filter:
        from .field_map import derive_dataset_from_index

        field_map.logs_dataset_filter = derive_dataset_from_index(field_map.logs_index)
    return field_map


def empty_extraction_message(args: Any) -> str:
    """Explain an empty dashboard extraction in terms of the mode in use.

    Both callers used to print the files-mode sentence unconditionally, so an
    API run with a mistyped ``--dashboard-ids`` interpolated an unset
    ``--input-dir`` as ``..`` and told the operator to fix a flag they never
    passed.
    """
    if str(getattr(args, "input_mode", "") or "") == "api":
        ids = str(getattr(args, "dashboard_ids", "") or "").strip()
        if ids:
            return (
                f"  ERROR: no Datadog dashboards matched --dashboard-ids {ids}. "
                "Check the ids against the dashboard list in Datadog "
                "(the id is the last path segment of the dashboard URL)."
            )
        return (
            "  ERROR: no Datadog dashboards returned by the Datadog API. "
            "Check DD_API_KEY / DD_APP_KEY / DD_SITE reach the intended org, "
            "and that any --select-* filters are not excluding everything."
        )
    return (
        f"  ERROR: no Datadog dashboards found under {getattr(args, 'input_dir', None)}. "
        "Point --input-dir at a directory of Datadog dashboard JSON "
        "exports (each with a top-level 'widgets' key)."
    )


def _run_dashboard_pipeline(
    *,
    args: argparse.Namespace,
    field_map: Any,
    output_dir: Path,
    dd_creds: dict[str, str],
    target_adapter: Any,
    verify: bool | str = True,
) -> dict[str, Any]:
    raw_dashboards = _extract(args)
    if not raw_dashboards:
        print(empty_extraction_message(args), file=sys.stderr)
        sys.exit(1)

    criteria = _selection_criteria_or_exit(args)
    raw_dashboards = apply_cli_selection(
        raw_dashboards,
        selection_metadata_from_datadog_dashboard,
        criteria,
        label="datadog dashboard",
        kind="dashboard(s)",
    )
    if not criteria.is_empty and not raw_dashboards:
        print(
            "  ERROR: no Datadog dashboards matched the --select-* criteria.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"  Found {len(raw_dashboards)} dashboard(s)\n")

    output_dir.mkdir(parents=True, exist_ok=True)
    native_dir = output_dir / "native"
    ir_dir = output_dir / "ir"
    removed_stale_artifacts = _clear_dashboard_artifacts(
        output_dir, native_dir=native_dir, ir_dir=ir_dir,
    )
    if removed_stale_artifacts:
        print(f"  Removed {removed_stale_artifacts} stale dashboard artifact(s) from {output_dir}")

    all_results: list[DashboardResult] = []
    dashboard_outputs: list[tuple[DashboardResult, Any]] = []
    used_artifact_stems: set[str] = set()
    used_dashboard_ids: set[str] = set()

    for raw in raw_dashboards:
        dashboard = normalize_dashboard(raw)
        print(f"  Processing: {dashboard.title} ({len(dashboard.widgets)} widgets)")

        total_count = len(dashboard.widgets)
        for widget in dashboard.widgets:
            total_count += len(widget.children)

        dashboard_result = DashboardResult(
            dashboard_id=dashboard.id,
            dashboard_title=dashboard.title,
            source_file=dashboard.source_file,
            total_widgets=total_count,
        )
        curated_pack = load_curated_pack(dashboard.title)
        dashboard_result.curated_pack_name = str(
            (curated_pack or {}).get("_curated_pack_name") or ""
        )
        preflight_result = _run_dashboard_preflight(dashboard, field_map, args)
        if preflight_result is not None:
            dashboard_result.preflight_passed = preflight_result.passed
            dashboard_result.preflight_issues = [
                _preflight_issue_to_dict(issue) for issue in preflight_result.issues
            ]
            _print_preflight_summary(preflight_result)

        panel_results: list[TranslationResult] = []
        for widget in dashboard.widgets:
            panel_results.append(_translate_widget(widget, field_map, args))
            if widget.children:
                for child in widget.children:
                    panel_results.append(_translate_widget(child, field_map, args))

        dashboard_result.panel_results = panel_results
        # Allocated before the artifacts are built, not after: the collision
        # token that keeps two same-titled dashboards on separate artifact stems
        # is the same token that keeps them off one Kibana dashboard id, and the
        # native payload carries that id.
        dashboard_result.artifact_stem, id_disambiguator = _allocate_artifact_stem(
            title=dashboard.title,
            dashboard_id=dashboard.id,
            used_stems=used_artifact_stems,
            used_ids=used_dashboard_ids,
        )
        # The run's artifacts are native/ + ir/; no dashboard YAML is written
        # (see docs/architecture/asset-model.md), so none is built either --
        # the derived document is available on demand from the IR via
        # ``generate.dashboard_yaml_from_ir``.
        native_dashboard, native_stats, dashboard_ir = generate_dashboard_artifacts(
            dashboard,
            panel_results,
            data_view=field_map.metric_index,
            metrics_dataset_filter=field_map.metrics_dataset_filter,
            logs_dataset_filter=field_map.logs_dataset_filter,
            logs_index=field_map.logs_index,
            field_map=field_map,
            id_disambiguator=id_disambiguator,
        )
        dashboard_result.dashboard_ir = dashboard_ir
        dashboard_result.native_dashboard = native_dashboard
        dashboard_result.native_dashboard_stats = native_stats
        # The dashboard id no longer matches the plain title slug, so say so:
        # nothing else in the run output would explain where it went.
        disambiguation_note = dashboard_id_disambiguation_note(dashboard_ir)
        if disambiguation_note:
            print(f"    WARNING: {disambiguation_note}")

        dashboard_result.recompute_counts()
        all_results.append(dashboard_result)
        dashboard_outputs.append((dashboard_result, dashboard))

    validation_records: list[dict[str, Any]] = []
    validation_summary: dict[str, Any] = {}
    if args.validate and args.es_url:
        validation_records, validation_summary = _validate_all_dashboards(
            dashboard_outputs,
            field_map,
            args,
            verify=verify,
        )
    elif args.validate:
        print("  Validation: skipped (pass --es-url to enable)")

    print("  Writing native Dashboard-as-Code review artifacts...")
    native_index_entries: list[dict[str, Any]] = []
    for dashboard_result, _dashboard in dashboard_outputs:
        if (
            not dashboard_result.artifact_stem
            or dashboard_result.dashboard_ir is None
            or dashboard_result.native_dashboard is None
        ):
            continue
        stem = dashboard_result.artifact_stem
        native_path = write_native_artifact(
            dashboard_ir=dashboard_result.dashboard_ir,
            native_dashboard=dashboard_result.native_dashboard,
            native_stats=dashboard_result.native_dashboard_stats,
            native_dir=native_dir,
            stem=stem,
        )
        ir_path = write_ir_artifact(dashboard_ir=dashboard_result.dashboard_ir, ir_dir=ir_dir, stem=stem)
        dashboard_result.native_artifact_path = str(native_path)
        dashboard_result.ir_artifact_path = str(ir_path)
        native_index_entries.append(
            {
                "stem": stem,
                "title": dashboard_result.dashboard_title,
                "dashboard_id": dashboard_result.native_dashboard.dashboard_id,
                "native_path": str(native_path.relative_to(output_dir)),
                "ir_path": str(ir_path.relative_to(output_dir)),
            }
        )
    if native_index_entries:
        write_native_artifact_index(native_dir, native_index_entries)
    print(f"  {len(native_index_entries)} dashboard(s) written to {native_dir}")

    if args.upload and args.ensure_data_views:
        _ensure_data_views(args, target_adapter, field_map, verify=verify)
    if args.upload:
        _upload_all_dashboards(
            all_results,
            args,
            target_adapter,
            verify=verify,
        )

    smoke_payload: dict[str, Any] = {}
    if args.smoke:
        smoke_payload = _smoke_uploaded_dashboards(
            all_results,
            output_dir,
            args,
            target_adapter,
            verify=verify,
        )

    # Source-side execution hits the live Datadog API per panel. Keep it
    # strictly opt-in (--source-execution): otherwise translation must stay
    # fully offline, even when DD_API_KEY/DD_APP_KEY happen to be in the
    # environment. Forwarding creds unconditionally makes large offline/
    # corpus runs block on api.datadoghq.com.
    source_execution_enabled = getattr(args, "source_execution", False)
    verification_payload = annotate_results_with_verification(
        all_results,
        validation_records,
        datadog_api_key=dd_creds.get("api_key", "") if source_execution_enabled else "",
        datadog_app_key=dd_creds.get("app_key", "") if source_execution_enabled else "",
        datadog_site=dd_creds.get("site", "datadoghq.com"),
        verify=verify,
    )
    for dashboard_result in all_results:
        # Gate tallies exclude structural group widgets (kibana_type=group) so
        # Green/Yellow/Red match the renderable scorecard, not element count.
        gate_panels = [
            panel_result
            for panel_result in dashboard_result.panel_results
            if getattr(panel_result, "kibana_type", "") != "group"
        ]
        dashboard_result.verification_summary = {
            "green": sum(
                1
                for panel_result in gate_panels
                if (panel_result.verification_packet or {}).get("semantic_gate") == "Green"
            ),
            "yellow": sum(
                1
                for panel_result in gate_panels
                if (panel_result.verification_packet or {}).get("semantic_gate") == "Yellow"
            ),
            "red": sum(
                1
                for panel_result in gate_panels
                if (panel_result.verification_packet or {}).get("semantic_gate") == "Red"
            ),
        }

    print_report(all_results)

    report_path = output_dir / "migration_report.json"
    manifest_path = output_dir / "migration_manifest.json"
    verification_path = output_dir / "verification_packets.json"
    readiness_contract_path = output_dir / "target_readiness_contract.json"
    rollout_path = output_dir / "rollout_plan.json"
    readiness_contract = build_target_readiness_contract(
        [dashboard for _, dashboard in dashboard_outputs],
        field_map,
    )
    from observability_migration.core.metric_mapping.reporting import metric_map_summary_from_tracker

    metric_map_summary = metric_map_summary_from_tracker(field_map)
    save_detailed_report(
        all_results,
        str(report_path),
        validation_summary=validation_summary,
        validation_records=validation_records,
        smoke_payload=smoke_payload,
        verification_payload=verification_payload,
        metric_map_summary=metric_map_summary,
    )
    save_migration_manifest(all_results, manifest_path)
    save_verification_packets(verification_payload, verification_path)
    save_target_readiness_contract(readiness_contract, readiness_contract_path)
    try:
        schema_artifacts = write_schema_report_artifacts(output_dir)
    except Exception as exc:  # best-effort: never fail a migration on derived reports
        schema_artifacts = {}
        print(f"  Schema report: skipped ({exc})")
    rollout_plan = build_rollout_plan(
        all_results,
        target_space=args.space_id or "",
        output_dir=str(output_dir),
        smoke_report_path=(
            args.smoke_output or str(output_dir / "uploaded_dashboard_smoke_report.json")
        )
        if args.smoke
        else "",
    )
    save_rollout_plan(rollout_plan, rollout_path)
    print(f"  Verification packets saved: {verification_path}")
    print(f"  Target readiness contract saved: {readiness_contract_path}")
    if schema_artifacts:
        print(f"  Schema change report saved: {schema_artifacts['schema_report']}")
        print(f"  Telemetry contract saved: {schema_artifacts['telemetry_contract']}")
    print(f"  Migration manifest saved: {manifest_path}")
    print(f"  Rollout plan saved: {rollout_path}")
    review_queue = generate_review_queue(rollout_plan)
    if review_queue:
        top_risk = review_queue[:3]
        print("  Review queue (top risk):")
        for item in top_risk:
            gates = item["gates"]
            print(
                f"    {item['dashboard']}: risk={item['risk_score']} "
                f"(G:{gates['green']} Y:{gates['yellow']} R:{gates['red']})"
            )

    try:
        rollout_run_id = (
            rollout_plan.get("run_id", "")
            if isinstance(rollout_plan, dict)
            else getattr(rollout_plan, "run_id", "")
        )
        summary_view = build_summary_view(
            all_results,
            review_queue=review_queue,
            run_id=rollout_run_id,
        )
        summary_md_path = output_dir / "migration_summary.md"
        save_markdown_summary(summary_view, summary_md_path)
        print(f"  Migration summary saved: {summary_md_path}")
    except Exception as exc:  # best-effort: never fail a migration on the summary
        print(f"  Migration summary: skipped ({exc})")

    return {
        "total": len(all_results),
        "artifacts_dir": str(output_dir),
        "validation_summary": validation_summary,
    }


def _write_run_summary(
    base_dir: Path,
    *,
    requested_assets: str,
    dashboard_summary: dict[str, Any] | None,
    alert_summary: dict[str, Any] | None,
) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)
    run_summary = {
        "requested_assets": requested_assets,
        "ran": {
            "dashboards": dashboard_summary is not None,
            "alerts": alert_summary is not None,
        },
    }
    if dashboard_summary is not None:
        run_summary["dashboards"] = dashboard_summary
    if alert_summary is not None:
        run_summary["alerts"] = alert_summary

    summary_path = base_dir / "run_summary.json"
    summary_path.write_text(json.dumps(run_summary, indent=2), encoding="utf-8")
    print(f"  Run summary saved: {summary_path}")


def _translate_widget(
    widget: NormalizedWidget,
    field_map: Any,
    args: argparse.Namespace,
) -> TranslationResult:
    """Plan and translate a single widget."""
    plan = plan_widget(widget)
    return translate_widget(widget, plan, field_map)


def _extract(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Extract dashboards based on source type."""
    if args.source == "files":
        try:
            return extract_dashboards_from_files(args.input_dir)
        except FileNotFoundError:
            print(
                f"  ERROR: no Datadog dashboards found under {args.input_dir}. "
                "Point --input-dir at a directory of Datadog dashboard JSON "
                "exports (each with a top-level 'widgets' key).",
                file=sys.stderr,
            )
            sys.exit(1)

    if args.source == "api":
        creds = load_credentials_from_env(args.env_file)
        if not creds["api_key"] or not creds["app_key"]:
            print("  ERROR: DD_API_KEY and DD_APP_KEY must be set")
            sys.exit(1)
        dashboard_ids = args.dashboard_ids.split(",") if args.dashboard_ids else None
        return extract_dashboards_from_api(
            api_key=creds["api_key"],
            app_key=creds["app_key"],
            site=creds["site"],
            dashboard_ids=dashboard_ids,
            verify=_resolve_tls_from_args(args),
        )

    print(f"  ERROR: unknown source: {args.source}")
    sys.exit(1)


def _load_live_field_capabilities(
    field_map: Any,
    args: argparse.Namespace,
    *,
    verify: bool | str | None = None,
) -> None:
    """Populate live target field capabilities when Elasticsearch access is configured."""
    if not args.es_url:
        print("  Target field capabilities: offline mode (pass --es-url to enable)")
        return
    verify = _resolve_tls_from_args(args) if verify is None else verify
    try:
        counts = field_map.load_live_field_capabilities(
            args.es_url,
            es_api_key=args.es_api_key,
            verify=verify,
        )
    except Exception as exc:
        print(f"  WARNING: target field capability discovery failed: {exc}")
        return
    metric_fields = counts.get("metric_fields", 0)
    log_fields = counts.get("log_fields", 0)
    parts = [f"metrics={metric_fields}"]
    if field_map.logs_index:
        parts.append(f"logs={log_fields}")
    print(f"  Target field capabilities: loaded {' '.join(parts)}")
    _warn_on_field_profile_mismatch(field_map)
    _print_field_profile_operator_guidance(field_map)


def _warn_on_field_profile_mismatch(field_map: Any) -> None:
    """Warn when the chosen profile's field prefix is absent from the target.

    ``prometheus`` and ``prometheus_native`` name two different layouts:
    ``prometheus.metrics.<m>`` (the Elastic Agent Prometheus integration) versus
    a bare ``metrics.<m>``. Choosing the wrong one is silent -- the run migrates,
    reports success, and uploads -- and then every panel fails in Kibana with
    "Unknown column", because nothing ever compared the profile against the index
    it was pointed at. Discovery already holds the live field names here, so say
    so before the operator finds out from a broken dashboard.
    """
    caps = getattr(field_map, "metric_field_caps", None)
    planned = str(getattr(field_map, "name", "") or "")
    # Advisory check: a profile object that does not expose these as a plain
    # string/mapping tells us nothing, so stay quiet rather than guess.
    if not isinstance(caps, dict) or not caps:
        return
    detected = detect_metric_layout(caps)
    if detected is None:
        return
    aliases = {"prometheus_metrics": "prometheus"}
    planned = aliases.get(planned, planned)
    if planned == detected:
        return
    sample = sorted(str(n) for n in caps)[:3]
    if planned in {"prometheus", "prometheus_native"}:
        expected = {
            "prometheus": "prometheus.metrics.",
            "prometheus_native": "metrics.",
        }[planned]
        print(
            f"  WARNING: field profile {field_map.name!r} expects metric fields under "
            f"{expected!r}, but the live fields in {field_map.metric_index!r} look "
            f"like {detected!r} instead (e.g. {', '.join(sample)}). Every panel "
            "will fail in Kibana with \"Unknown column\"."
            f" Did you mean --field-profile {detected}?"
        )
        return
    print(
        f"  WARNING: field profile {field_map.name!r} is querying {field_map.metric_index!r}, "
        f"but the live fields look like the Datadog {detected!r} profile "
        f"(e.g. {', '.join(sample)}). Re-run with --field-profile {detected} "
        "or the translated metric and label fields will not match the target."
    )


def _print_field_profile_operator_guidance(field_map: Any) -> None:
    name = str(getattr(field_map, "name", "") or "")
    metric_map = getattr(field_map, "metric_map", None)
    has_metric_map = isinstance(metric_map, dict) and bool(metric_map)
    if name in {"otel", "default"} and not has_metric_map:
        print(
            "  NOTE: Datadog field profile 'otel' maps tags/attributes well, but it does not\n"
            "        translate Datadog metric names to OTel semantic-convention metric names.\n"
            "        If metric names changed between Datadog and the Elasticsearch target,\n"
            "        add --metric-map-file and re-run --preflight."
        )
    elif name == "elastic_agent":
        print(
            "  NOTE: Datadog field profile 'elastic_agent' only covers common built-in system\n"
            "        metrics out of the box. If this dashboard uses custom app metrics,\n"
            "        make sure your --metric-map-file covers them too."
        )


def _print_field_profile_startup_note(field_map: Any, args: argparse.Namespace) -> None:
    """Print the highest-signal field-profile caveat before migration starts."""
    name = str(getattr(field_map, "name", "") or "")
    metric_map_files = list(getattr(args, "metric_map_file", []) or [])
    if name in {"otel", "default"} and not metric_map_files:
        print(
            "  Note: Datadog --field-profile otel maps tag and attribute names, not metric names.\n"
            "        If the target stores OTel semantic-convention metric names, add\n"
            "        --metric-map-file or the migrated metric queries may be empty.\n"
        )
    elif name == "passthrough":
        print(
            "  Note: Datadog --field-profile passthrough emits raw Datadog metric and\n"
            "        tag names verbatim. Use it only when the target stores those exact names.\n"
        )


def _run_dashboard_preflight(
    dashboard: Any,
    field_map: Any,
    args: argparse.Namespace,
) -> PreflightResult | None:
    """Run Datadog preflight only when explicitly requested."""
    has_capabilities = bool(
        getattr(field_map, "field_caps", {})
        or getattr(field_map, "metric_field_caps", {})
        or getattr(field_map, "log_field_caps", {})
    )
    if not args.preflight:
        return None
    result = run_preflight(dashboard, field_map=field_map)
    if args.preflight and not has_capabilities and not result.issues:
        print("    Preflight: no target field capability data available")
        return None
    return result


def _print_preflight_summary(preflight: PreflightResult) -> None:
    block_count = len(preflight.blocking_issues)
    warn_count = len(preflight.warnings)
    info_count = len([issue for issue in preflight.issues if issue.level == "info"])
    status = preflight_status_label(preflight.passed)
    print(f"    Preflight: {status}  Block: {block_count}  Warn: {warn_count}  Info: {info_count}")
    for issue in preflight.issues[:5]:
        prefix = issue.widget_id + ": " if issue.widget_id else ""
        print(f"      - [{issue.level}] {prefix}{issue.message}")
    if len(preflight.issues) > 5:
        print(f"      ... and {len(preflight.issues) - 5} more")


def _preflight_issue_to_dict(issue: Any) -> dict[str, str]:
    return {
        "level": issue.level,
        "category": issue.category,
        "message": issue.message,
        "widget_id": issue.widget_id,
        "field_name": issue.field_name,
    }


class _DatadogValidationResolver:
    """Minimal resolver adapter for generic ES|QL validation fixes."""

    def __init__(
        self,
        field_map: FieldMapProfile,
        index_pattern: str,
        *,
        es_url: str = "",
        es_api_key: str = "",
        verify: bool | str = True,
    ) -> None:
        self._field_map = field_map
        self._index_pattern = index_pattern or field_map.metric_index
        self._es_url = es_url
        self._es_api_key = es_api_key
        self._verify = verify
        self._concrete_index_cache: list[str] | None = None

    def _context(self) -> str:
        if self._index_pattern == self._field_map.logs_index or self._index_pattern.startswith("logs-"):
            return "log"
        if self._index_pattern == self._field_map.metric_index or self._index_pattern.startswith("metrics-"):
            return "metric"
        return ""

    def _caps(self) -> dict[str, Any]:
        context = self._context()
        if context == "log":
            return cast(dict[str, Any], self._field_map.log_field_caps or self._field_map.field_caps)
        if context == "metric":
            return cast(dict[str, Any], self._field_map.metric_field_caps or self._field_map.field_caps)
        return cast(dict[str, Any], self._field_map.field_caps)

    def _candidate_fields(self, label: str) -> list[str]:
        candidates: list[str] = []
        context = self._context()
        mapped_tag = self._field_map.map_tag(label, context=context)
        if mapped_tag and mapped_tag != label:
            candidates.append(mapped_tag)
        mapped_log = self._field_map.map_log_field(label)
        if mapped_log and mapped_log not in candidates and mapped_log != label:
            candidates.append(mapped_log)
        # metric_map values may be plain strings or MetricMapEntry objects
        # (after --metric-map-file / shared normalize_metric_map). Never append
        # the raw entry — only its target field name.
        raw_metric = self._field_map.metric_map.get(label)
        mapped_metric = ""
        if isinstance(raw_metric, str):
            mapped_metric = raw_metric
        elif raw_metric is not None:
            target = getattr(raw_metric, "target", None)
            if isinstance(target, str):
                mapped_metric = target
            elif isinstance(raw_metric, dict):
                mapped_metric = str(raw_metric.get("target") or "")
        if mapped_metric and mapped_metric not in candidates and mapped_metric != label:
            candidates.append(mapped_metric)
        return candidates

    def resolve_label(self, label: str) -> str:
        for candidate in self._candidate_fields(label):
            exists = self.field_exists(candidate)
            if exists is True or exists is None:
                return candidate
        return label

    def field_exists(self, field_name: str) -> bool | None:
        caps = self._caps()
        if not caps:
            return None
        return field_name in caps

    def _es_headers(self) -> dict[str, str]:
        headers = {}
        if self._es_api_key:
            headers["Authorization"] = f"ApiKey {self._es_api_key}"
        return headers

    def concrete_index_candidates(self) -> list[str]:
        if self._concrete_index_cache is not None:
            return list(self._concrete_index_cache)
        self._concrete_index_cache = []
        if not self._es_url:
            return []
        if not any(token in self._index_pattern for token in ("*", "?", ",")):
            self._concrete_index_cache = [self._index_pattern]
            return list(self._concrete_index_cache)
        try:
            resp = requests.get(
                f"{self._es_url}/_resolve/index/{self._index_pattern}",
                headers=self._es_headers(),
                timeout=10,
                verify=self._verify,
            )
            if resp.status_code != 200:
                return []
            body = resp.json()
            discovered: list[str] = []
            for bucket in ("data_streams", "indices"):
                for entry in body.get(bucket, []) or []:
                    name = entry.get("name")
                    if name and name not in discovered:
                        discovered.append(name)
            self._concrete_index_cache = discovered
        except Exception:
            pass
        return list(self._concrete_index_cache)


def _mark_widget_requires_manual_after_validation(
    result: TranslationResult,
    validation_result: dict[str, Any],
) -> None:
    result.status = "requires_manual"
    result.post_validation_action = "placeholder_empty_result"
    _append_unique(
        result.reasons,
        "Validation only succeeded on an empty fallback data stream",
    )
    _append_unique(
        result.warnings,
        "Validation only succeeded on an empty fallback data stream",
    )
    narrowed_to = (validation_result.get("analysis") or {}).get("narrowed_to_index", "")
    if narrowed_to:
        _append_unique(
            result.warnings,
            f"Fallback validation target `{narrowed_to}` returned zero rows; manual review required.",
        )
        result.post_validation_message = (
            f"Validation only succeeded on empty fallback stream `{narrowed_to}`; manual review required."
        )
    elif not result.post_validation_message:
        result.post_validation_message = "Validation only succeeded on an empty fallback stream; manual review required."
    if "empty fallback data stream during validation" not in result.semantic_losses:
        result.semantic_losses.append("empty fallback data stream during validation")


def _mark_widget_requires_manual_after_failed_validation(
    result: TranslationResult,
    validation_result: dict[str, Any],
) -> None:
    result.status = "requires_manual"
    result.post_validation_action = "placeholder_validation_failed"
    _append_unique(
        result.reasons,
        "Live ES|QL validation failed; uploaded placeholder instead of a broken runtime panel",
    )
    _append_unique(
        result.warnings,
        "Live ES|QL validation failed; uploaded placeholder instead of a broken runtime panel",
    )
    error = ((validation_result or {}).get("error") or "").splitlines()[0].strip()
    if error:
        _append_unique(result.warnings, f"Validation error: {error}")
        result.post_validation_message = f"Validation failed: {error}"
    elif not result.post_validation_message:
        result.post_validation_message = "Live ES|QL validation failed; manual review required."
    if "validation failure placeholder" not in result.semantic_losses:
        result.semantic_losses.append("validation failure placeholder")


def _mark_widget_migrated_with_missing_target_fields(
    result: TranslationResult,
    validation_result: dict[str, Any],
) -> None:
    """Keep the real visualization for a widget whose live validation only failed
    because a target field or index has not been ingested yet.

    The translated ES|QL is structurally valid; Kibana renders an empty panel
    today and self-heals once telemetry arrives. Replacing it with a markdown
    placeholder would force a needless re-migration, so attach a warning and keep
    the panel instead (issue #154).
    """
    result.status = "warning"
    if result.confidence > 0.7:
        result.confidence = 0.7
    warning = missing_target_field_warning(validation_result)
    _append_unique(result.reasons, warning)
    _append_unique(result.warnings, warning)
    if SELF_HEAL_SEMANTIC_LOSS not in result.semantic_losses:
        result.semantic_losses.append(SELF_HEAL_SEMANTIC_LOSS)


def _apply_failed_validation_outcome(
    result: TranslationResult,
    validation_result: dict[str, Any],
) -> str:
    """Decide what to do with a widget whose live ES|QL validation failed.

    Missing target fields/indexes are a data-timing issue (the panel self-heals
    once telemetry arrives), so keep the visualization with a warning. A
    genuinely malformed query stays a markdown placeholder (issue #154).

    Returns ``"self_heal"`` or ``"placeholder"``.
    """
    if validation_failure_self_heals(validation_result):
        _mark_widget_migrated_with_missing_target_fields(result, validation_result)
        return "self_heal"
    _mark_widget_requires_manual_after_failed_validation(result, validation_result)
    return "placeholder"


def _rewrite_dashboard_artifacts(
    dashboard: Any,
    result: DashboardResult,
    field_map: Any,
) -> None:
    """Regenerate a dashboard's artifacts after validation changed its panels.

    The run writes native/ + ir/, so only the IR and the native payload are
    regenerated and stored back on ``result``.
    """
    native_dashboard, native_stats, dashboard_ir = generate_dashboard_artifacts(
        dashboard,
        result.panel_results,
        data_view=field_map.metric_index,
        metrics_dataset_filter=field_map.metrics_dataset_filter,
        logs_dataset_filter=field_map.logs_dataset_filter,
        logs_index=field_map.logs_index,
        field_map=field_map,
    )
    result.dashboard_ir = dashboard_ir
    result.native_dashboard = native_dashboard
    result.native_dashboard_stats = native_stats


def _validate_all_dashboards(
    dashboard_outputs: list[tuple[DashboardResult, Any]],
    field_map: Any,
    args: argparse.Namespace,
    *,
    verify: bool | str = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate emitted Datadog ES|QL queries against Elasticsearch."""
    print("\n  Validating ES|QL queries against Elasticsearch...")
    validation_records: list[dict[str, Any]] = []
    total_queries = 0
    passed = 0
    fixed = 0
    fixed_empty = 0
    failed = 0
    skipped = 0
    self_healing_failed = 0
    manualized_failed = 0
    resolver_cache: dict[str, _DatadogValidationResolver] = {}

    for result, dashboard in dashboard_outputs:
        per_dashboard_counts: dict[str, int] = {}
        dashboard_changed = False
        for panel_result in result.panel_results:
            if not panel_result.esql_query:
                continue
            total_queries += 1
            _source_cmd, index_pattern = _query_source_and_index(panel_result.esql_query)
            cache_key = index_pattern or field_map.metric_index
            resolver = resolver_cache.get(cache_key)
            if resolver is None:
                resolver = _DatadogValidationResolver(
                    field_map,
                    cache_key,
                    es_url=args.es_url,
                    es_api_key=args.es_api_key or "",
                    verify=verify,
                )
                resolver_cache[cache_key] = resolver
            validation_result = validate_query_with_fixes(
                panel_result.esql_query,
                args.es_url,
                resolver,
                es_api_key=args.es_api_key or None,
                verify=verify,
            )
            status = validation_result["status"]
            per_dashboard_counts[status] = per_dashboard_counts.get(status, 0) + 1
            if status == "pass":
                passed += 1
            elif status == "fixed":
                fixed += 1
                panel_result.esql_query = validation_result["query"]
                dashboard_changed = True
            elif status == "fixed_empty":
                fixed_empty += 1
                panel_result.esql_query = validation_result["query"]
                _mark_widget_requires_manual_after_validation(panel_result, validation_result)
                dashboard_changed = True
            elif status == "fail":
                failed += 1
                if _apply_failed_validation_outcome(panel_result, validation_result) == "self_heal":
                    self_healing_failed += 1
                else:
                    manualized_failed += 1
                dashboard_changed = True
            elif status == "skip":
                skipped += 1

            validation_records.append(
                {
                    "dashboard": result.dashboard_title,
                    "dashboard_id": result.dashboard_id,
                    "widget": panel_result.title,
                    "widget_id": panel_result.widget_id,
                    "status": status,
                    "query": validation_result["query"],
                    "error": validation_result["error"],
                    "fix_attempts": validation_result["fix_attempts"],
                    "analysis": validation_result["analysis"],
                }
            )
        result.validation_summary = per_dashboard_counts
        result.recompute_counts()
        if dashboard_changed:
            _rewrite_dashboard_artifacts(dashboard, result, field_map)

    validation_summary = summarize_validation_records(validation_records)
    print(
        f"  Validated {total_queries} queries: "
        f"{passed} passed, {fixed} auto-fixed, {fixed_empty} manualized after empty fallback, "
        f"{failed} failed ({self_healing_failed} kept as empty panels awaiting data, "
        f"{manualized_failed} replaced with upload-safe placeholders), {skipped} skipped"
    )
    if validation_summary.get("missing_labels"):
        top_labels = list(validation_summary["missing_labels"].items())[:5]
        print("  Top missing labels: " + ", ".join(f"{name} ({count})" for name, count in top_labels))
    if validation_summary.get("missing_metrics"):
        top_metrics = list(validation_summary["missing_metrics"].items())[:5]
        print("  Top missing metrics: " + ", ".join(f"{name} ({count})" for name, count in top_metrics))
    if validation_summary.get("counter_type_mismatches"):
        top_counters = list(validation_summary["counter_type_mismatches"].items())[:5]
        print("  Residual counter type mismatches: " + ", ".join(f"{name} ({count})" for name, count in top_counters))
    if validation_summary.get("empty_fallback_indexes"):
        top_fallbacks = list(validation_summary["empty_fallback_indexes"].items())[:5]
        print("  Empty fallback streams: " + ", ".join(f"{name} ({count})" for name, count in top_fallbacks))
    return validation_records, validation_summary


def _handle_list_dashboards(
    args: argparse.Namespace,
    target_adapter: Any,
    *,
    verify: bool | str | None = None,
) -> None:
    if not args.kibana_url:
        print("  ERROR: --kibana-url is required for --list-dashboards")
        sys.exit(2)
    verify = _resolve_tls_from_args(args) if verify is None else verify
    dashboards = target_adapter.list_dashboards(
        args.kibana_url,
        api_key=args.kibana_api_key,
        space_id=args.space_id,
        verify=verify,
    )
    print(f"\n  Found {len(dashboards)} dashboard(s) in Kibana:\n")
    for d in dashboards:
        title = d.get("attributes", {}).get("title", "(untitled)")
        print(f"    {d.get('id', '???'):40s}  {title}")


def _handle_delete_dashboards(
    args: argparse.Namespace,
    target_adapter: Any,
    *,
    verify: bool | str | None = None,
) -> None:
    if not args.kibana_url:
        print("  ERROR: --kibana-url is required for --delete-dashboards")
        sys.exit(2)
    ids = [i.strip() for i in args.delete_dashboards.split(",") if i.strip()]
    if not ids:
        print("  ERROR: provide comma-separated dashboard IDs")
        sys.exit(2)
    verify = _resolve_tls_from_args(args) if verify is None else verify
    result = target_adapter.delete_dashboards(
        args.kibana_url,
        ids,
        api_key=args.kibana_api_key,
        space_id=args.space_id,
        verify=verify,
    )
    print(f"\n  Cleared {len(result['cleared'])} dashboard(s)")
    if result["failed"]:
        for f in result["failed"]:
            print(f"    FAILED: {f['id']}: {f['error'][:200]}")
    print(f"\n  Note: {result['note']}")


def _ensure_data_views(
    args: argparse.Namespace,
    target_adapter: Any,
    field_map: Any,
    *,
    verify: bool | str | None = None,
) -> list[dict[str, Any]]:
    patterns: list[str] = []
    if field_map.metric_index:
        patterns.append(field_map.metric_index)
    if field_map.logs_index:
        patterns.append(field_map.logs_index)
    if not patterns:
        patterns = ["metrics-*"]
    print(f"\n  Ensuring data views: {', '.join(patterns)}")
    verify = _resolve_tls_from_args(args) if verify is None else verify
    try:
        created = target_adapter.ensure_data_views(
            args.kibana_url,
            data_view_patterns=patterns,
            api_key=args.kibana_api_key,
            space_id=args.space_id,
            verify=verify,
        )
        for dv in created:
            print(f"    OK: {dv.get('title', '???')} (id={dv.get('id', '???')})")
        # Returned rather than only printed so a caller can correlate what was
        # created. The upload no longer depends on this: both entry points ensure
        # the patterns their payload actually references
        # (KibanaTargetAdapter._ensure_data_views_for_upload), so an
        # options_list_control resolves to a real data view id whether or not
        # --ensure-data-views ran. This stays as the explicit, operator-visible
        # way to pre-create the profile's indices.
        return list(created)
    except Exception as exc:
        print(f"    WARNING: data view creation failed: {exc}")
    return []


def _upload_all_dashboards(
    results: list[DashboardResult],
    args: argparse.Namespace,
    target_adapter: Any,
    *,
    verify: bool | str | None = None,
) -> None:
    """Upload dashboards to Kibana via the shared target runtime.

    Uploads the in-memory native payload each dashboard already carries through
    the typed Kibana Dashboards API; nothing is read back off disk.
    """
    from observability_migration.targets.kibana.compile import (
        detect_space_id_from_kibana_url,
        kibana_url_for_space,
    )

    verify = _resolve_tls_from_args(args) if verify is None else verify
    target_space = detect_space_id_from_kibana_url(args.kibana_url) or "default"
    upload_space = args.space_id or ""
    upload_kibana_url = kibana_url_for_space(args.kibana_url, upload_space)

    print(f"\n  Uploading dashboards to {upload_kibana_url}")
    # Shared across the loop: a dashboard id reached twice would upsert over an
    # earlier dashboard and report "updated". See
    # ``dashboards_api._upload_native_api_payload``.
    uploaded_dashboard_ids: set[str] = set()
    for dr in results:
        dr.upload_attempted = True
        stem = dr.artifact_stem or (dr.dashboard_title or dr.dashboard_id or "untitled")

        if not dr.artifact_stem or dr.native_dashboard is None:
            dr.uploaded = False
            dr.upload_error = "Upload skipped because no dashboard artifact was generated."
            print(f"    UPLOAD SKIPPED: {stem}: {dr.upload_error}")
            continue
        upload_result = target_adapter.upload_dashboard(
            kibana_url=args.kibana_url,
            space_id=upload_space,
            kibana_api_key=args.kibana_api_key,
            es_url=getattr(args, "es_url", ""),
            es_api_key=getattr(args, "es_api_key", ""),
            verify=verify,
            native_dashboard=dr.native_dashboard,
            native_dashboard_stats=dr.native_dashboard_stats,
            artifact_label=dr.artifact_stem,
            seen_dashboard_ids=uploaded_dashboard_ids,
        )
        dr.uploaded = upload_result["success"]
        # An empty source dashboard is a no-op, not a failed upload: real
        # accounts carry scratch dashboards with no widgets, and calling those
        # errors buries the failures that matter.
        nothing_to_upload = bool(upload_result.get("nothing_to_upload"))
        dr.upload_skipped_reason = (
            f"{stem}: the source dashboard has no panels" if nothing_to_upload else ""
        )
        dr.upload_error = (
            ""
            if upload_result["success"] or nothing_to_upload
            else upload_result["output"][:500]
        )
        dr.upload_warnings = upload_warnings_from_reasons(
            upload_result.get("unmapped_reasons", {})
        )
        dr.upload_dropped_panels = list(upload_result.get("dropped_panels") or [])
        dr.uploaded_space = upload_space or target_space
        dr.uploaded_kibana_url = upload_result["kibana_url"]
        if upload_result["success"]:
            print(f"    Uploaded: {stem}")
        elif nothing_to_upload:
            print(f"    UPLOAD SKIPPED: {stem}: the source dashboard has no panels")
        else:
            print(f"    UPLOAD FAILED: {stem}: {dr.upload_error[:200]}")
        # Named per panel, not just counted: an HTTP 200 upload that dropped
        # panels is invisible unless the report says which ones.
        for dropped in dr.upload_dropped_panels:
            reason = f": {str(dropped.get('reason') or '')[:300]}" if dropped.get("reason") else ""
            print(
                f"    DROPPED PANEL {dropped.get('title') or '(untitled)'}{reason}",
                file=sys.stderr,
            )
        for warning in dr.upload_warnings:
            print(f"    warning: {warning}", file=sys.stderr)


def _build_smoke_dashboard_indexes(
    smoke_payload: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    for dashboard in smoke_payload.get("dashboards", []):
        dashboard_id = str(dashboard.get("id", "") or "")
        dashboard_title = str(dashboard.get("title", "") or "")
        if dashboard_id and dashboard_id not in by_id:
            by_id[dashboard_id] = dashboard
        if dashboard_title and dashboard_title not in by_title:
            by_title[dashboard_title] = dashboard
    return by_id, by_title


def _apply_smoke_dashboard_state(
    result: DashboardResult,
    smoke_dashboard: dict[str, Any] | None,
    *,
    output_path: Path,
    browser_requested: bool,
) -> None:
    result.smoke_attempted = True
    result.smoke_report_path = str(output_path)
    result.browser_audit_attempted = browser_requested
    if not smoke_dashboard:
        result.smoke_status = "not_run"
        result.smoke_error = "Uploaded dashboard was not found in the smoke report."
        if browser_requested:
            result.browser_audit_status = "not_run"
            result.browser_audit_error = ""
        return

    result.kibana_saved_object_id = str(smoke_dashboard.get("id", "") or "")
    layout = smoke_dashboard.get("layout", {}) or {}
    overlaps = layout.get("overlaps", []) or []
    invalid_sizes = layout.get("invalid_sizes", []) or []
    out_of_bounds = layout.get("out_of_bounds", []) or []
    result.layout_checked = True
    if overlaps or invalid_sizes or out_of_bounds:
        result.layout_error = (
            f"{len(overlaps)} overlap(s), {len(invalid_sizes)} invalid size(s), "
            f"{len(out_of_bounds)} out-of-bounds panel(s)"
        )
    else:
        result.layout_error = ""

    status = str(smoke_dashboard.get("status", "") or "")
    if status == "clean":
        result.smoke_status = "pass"
        result.smoke_error = ""
    elif status in {"has_runtime_errors", "has_layout_issues"}:
        result.smoke_status = "fail"
        if status == "has_runtime_errors":
            result.smoke_error = f"{len(smoke_dashboard.get('failing_panels', []) or [])} panel runtime error(s)"
        else:
            result.smoke_error = result.layout_error or "Uploaded dashboard has layout issues."
    elif status == "has_binding_gaps":
        result.smoke_status = "binding_gap"
        result.smoke_error = (
            f"{len(smoke_dashboard.get('null_series_panels', []) or [])} null-series panel(s), "
            f"{len(smoke_dashboard.get('empty_controls', []) or [])} control(s) without options"
        )
    elif status == "has_unreadable_axes":
        result.smoke_status = "unreadable_axis"
        result.smoke_error = (
            f"{len(smoke_dashboard.get('unreadable_axis_panels', []) or [])} panel(s) whose duration "
            "axis reads the same value on every tick"
        )
    elif status == "has_empty_panels":
        result.smoke_status = "empty_result"
        result.smoke_error = f"{len(smoke_dashboard.get('empty_panels', []) or [])} empty panel(s)"
    elif status == "has_runtime_gaps":
        result.smoke_status = "not_runtime_checked"
        total_gaps = len(smoke_dashboard.get("not_runtime_checked_panels", []) or [])
        lens_by_design = len(smoke_dashboard.get("lens_by_design_panels", []) or [])
        unexpected_gaps = len(smoke_dashboard.get("unexpected_runtime_gap_panels", []) or [])
        if not lens_by_design and not unexpected_gaps:
            for panel in smoke_dashboard.get("not_runtime_checked_panels", []) or []:
                if panel.get("coverage_reason") == "lens_by_design":
                    lens_by_design += 1
                else:
                    unexpected_gaps += 1
        if lens_by_design and not unexpected_gaps:
            result.smoke_error = f"{lens_by_design} panel(s) still Lens by design"
        elif unexpected_gaps and not lens_by_design:
            result.smoke_error = f"{unexpected_gaps} unexpected runtime coverage gap panel(s)"
        else:
            result.smoke_error = (
                f"{total_gaps} panel(s) not runtime-checked "
                f"({lens_by_design} still Lens by design, {unexpected_gaps} unexpected gap(s))"
            )
    else:
        result.smoke_status = "not_run"
        result.smoke_error = ""

    browser_info = smoke_dashboard.get("browser_audit", {}) or {}
    browser_status = str(browser_info.get("status", "") or "not_requested")
    if browser_requested:
        if browser_status == "clean":
            result.browser_audit_status = "pass"
            result.browser_audit_error = ""
        elif browser_status in {"error", "failed"}:
            result.browser_audit_status = "fail"
            result.browser_audit_error = "; ".join(browser_info.get("issues", []) or []) or str(browser_info.get("error", "") or "")
        else:
            result.browser_audit_status = "not_run"
            result.browser_audit_error = str(browser_info.get("error", "") or "")


def _smoke_uploaded_dashboards(
    results: list[DashboardResult],
    output_dir: Path,
    args: argparse.Namespace,
    target_adapter: TargetAdapter,
    *,
    verify: bool | str | None = None,
) -> dict[str, Any]:
    uploaded_results = [result for result in results if result.uploaded]
    if not uploaded_results:
        print("\n  Smoke validation skipped: no dashboards uploaded successfully")
        return {}

    smoke_output = Path(args.smoke_output) if args.smoke_output else output_dir / "uploaded_dashboard_smoke_report.json"
    dashboard_titles = [result.dashboard_title for result in uploaded_results if result.dashboard_title]
    verify = _resolve_tls_from_args(args) if verify is None else verify

    print(f"\n  Smoke validating uploaded dashboards ({len(uploaded_results)})...")
    try:
        smoke_payload = target_adapter.smoke(
            kibana_url=args.kibana_url,
            es_url=args.es_url,
            kibana_api_key=args.kibana_api_key,
            es_api_key=args.es_api_key,
            space_id=args.space_id,
            output_path=smoke_output,
            screenshot_dir=str(output_dir / "dashboard_qa"),
            browser_audit_dir=str(output_dir / "browser_qa"),
            dashboard_titles=dashboard_titles,
            timeout=args.smoke_timeout,
            browser_audit=args.browser_audit,
            capture_screenshots=args.capture_screenshots,
            chrome_binary=args.chrome_binary,
            verify=verify,
        )
    except Exception as exc:
        message = str(exc)
        print(f"    SMOKE FAILED: {message}")
        for result in uploaded_results:
            result.smoke_attempted = True
            result.smoke_status = "fail"
            result.smoke_error = message
            result.smoke_report_path = str(smoke_output)
            result.browser_audit_attempted = args.browser_audit
            for panel_result in result.panel_results:
                _append_unique(panel_result.runtime_rollups, "smoke_failed")
            if args.browser_audit:
                result.browser_audit_status = "fail"
                result.browser_audit_error = message
                for panel_result in result.panel_results:
                    _append_unique(panel_result.runtime_rollups, "browser_failed")
        return {}

    merge_summary = merge_smoke_into_results(uploaded_results, smoke_payload)
    smoke_by_id, smoke_by_title = _build_smoke_dashboard_indexes(smoke_payload)
    for result in uploaded_results:
        smoke_dashboard = None
        if result.kibana_saved_object_id:
            smoke_dashboard = smoke_by_id.get(result.kibana_saved_object_id)
        if smoke_dashboard is None:
            smoke_dashboard = smoke_by_title.get(result.dashboard_title)
        if smoke_dashboard is None:
            for panel_result in result.panel_results:
                _append_unique(panel_result.runtime_rollups, "not_runtime_checked")
        _apply_smoke_dashboard_state(
            result,
            smoke_dashboard,
            output_path=smoke_output,
            browser_requested=args.browser_audit,
        )

    summary = smoke_payload.get("summary", {}) or {}
    lens_by_design = summary.get("lens_by_design_panels", 0)
    unexpected_runtime_gaps = summary.get("unexpected_runtime_gap_panels", 0)
    runtime_gap_suffix = ""
    if summary.get("not_runtime_checked_panels", 0):
        runtime_gap_suffix = (
            f" ({lens_by_design} still Lens by design, "
            f"{unexpected_runtime_gaps} unexpected gap(s))"
        )
    print(
        "    Smoke summary: "
        f"{summary.get('runtime_error_panels', 0)} runtime error panel(s), "
        f"{summary.get('empty_panels', 0)} empty panel(s), "
        f"{summary.get('not_runtime_checked_panels', 0)} not runtime-checked panel(s)"
        f"{runtime_gap_suffix}, "
        f"{summary.get('dashboards_with_layout_issues', 0)} dashboard(s) with layout issues"
    )
    if args.browser_audit:
        print(
            "    Browser audit: "
            f"{summary.get('dashboards_with_browser_errors', 0)} dashboard(s) with visible errors"
        )
    if merge_summary.get("merged"):
        print(
            "    Smoke merge: "
            f"{merge_summary.get('smoke_failed', 0)} smoke_failed, "
            f"{merge_summary.get('browser_failed', 0)} browser_failed, "
            f"{merge_summary.get('empty_result', 0)} empty_result, "
            f"{merge_summary.get('not_runtime_checked', 0)} not_runtime_checked"
        )
    return cast(dict[str, Any], smoke_payload)


def _safe_filename(title: str) -> str:
    """Convert a dashboard title to a safe filename."""
    import re
    name = re.sub(r"[^\w\s-]", "", title).strip().lower()
    name = re.sub(r"[\s]+", "_", name)
    return name[:80] or "untitled"


def _allocate_artifact_stem(
    title: str,
    dashboard_id: str | None,
    used_stems: set[str],
    used_ids: set[str] | None = None,
) -> tuple[str, str]:
    """Allocate a unique artifact filename stem to avoid collisions.

    The stem names every artifact for one dashboard
    (``native/<stem>.native.json``, ``ir/<stem>.ir.json``).

    Returns ``(stem, id_disambiguator)``. The second value is empty unless the
    title collided with one already allocated, in which case it is the token
    that made the stem unique -- and the same token is appended to the Kibana
    dashboard id (see
    ``targets/kibana/dashboards_api.py::_stable_dashboard_id_from_ir``). Both
    come from one allocation so the artifact name and the dashboard id agree:
    ``shared_title_dash-beta`` <-> ``obs-migrate-shared-title-dash-beta``.

    A collision is checked on the Kibana dashboard id too (*used_ids*), since
    different titles can slug to one id.
    """
    used_ids = used_ids if used_ids is not None else set()
    base = _safe_filename(title)

    def take(stem: str, token: str) -> bool:
        kibana_id = dashboard_id_for_title(title, token)
        if stem in used_stems or kibana_id in used_ids:
            return False
        used_stems.add(stem)
        used_ids.add(kibana_id)
        return True

    if take(base, ""):
        return base, ""

    raw_dashboard_id = str(dashboard_id or "").strip()
    if raw_dashboard_id:
        id_suffix = _safe_filename(raw_dashboard_id)[:24]
        if take(f"{base}_{id_suffix}", id_suffix):
            return f"{base}_{id_suffix}", id_suffix

    index = 2
    while not take(f"{base}_{index}", str(index)):
        index += 1
    return f"{base}_{index}", str(index)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    reject_removed_surfaces(
        list(sys.argv[1:] if argv is None else argv), prog="datadog-migrate"
    )
    parser = argparse.ArgumentParser(
        description="Migrate Datadog dashboards to Kibana",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--source",
        dest="source",
        choices=["files", "api"],
        default=None,
        help="Input mode alias: 'files' (JSON exports) or 'api' (Datadog API). Prefer --input-mode.",
    )
    parser.add_argument(
        "--input-mode",
        dest="input_mode",
        choices=["files", "api"],
        default=None,
        help="Input mode: 'files' (JSON exports) or 'api' (Datadog API).",
    )
    parser.add_argument(
        "--input-dir", default="infra/datadog/dashboards",
        help="Directory with exported Datadog dashboard JSON files",
    )
    parser.add_argument(
        "--output-dir", default="datadog_migration_output",
        help="Output directory for native dashboard artifacts and reports",
    )
    parser.add_argument(
        "--assets",
        choices=ASSET_CHOICES,
        default="dashboards",
        help="Asset family to migrate: dashboards only, alerts only, or both",
    )
    parser.add_argument(
        "--field-profile", default="otel",
        help="Field mapping profile: otel (tag/attribute mapping only; metric "
             "renames still need --metric-map-file), elastic_agent, prometheus "
             "(alias: prometheus_metrics), prometheus_native, passthrough "
             "(strict raw names), or path to YAML",
    )
    parser.add_argument(
        "--metric-map-file",
        action="append",
        default=[],
        help=(
            "Source-neutral YAML file with top-level metric_map and/or tag_map "
            "entries (metric_map renames metric names; tag_map renames tag/attribute "
            "names to ES fields, e.g. host: host.name). May be repeated; later files "
            "override earlier entries and the active field profile."
        ),
    )
    parser.add_argument(
        "--data-view",
        default=None,
        help="Elasticsearch index pattern for metrics data (defaults from --field-profile)",
    )
    parser.add_argument(
        "--logs-index", default="",
        help="Elasticsearch index pattern for logs (defaults from profile)",
    )
    parser.add_argument(
        "--es-url",
        default=os.getenv("ELASTICSEARCH_ENDPOINT") or os.getenv("ES_URL") or "",
        help="Elasticsearch URL for live target field discovery",
    )
    parser.add_argument(
        "--es-api-key",
        default=os.getenv("ES_API_KEY") or os.getenv("KEY") or "",
        help="API key for Elasticsearch (defaults to ES_API_KEY or KEY env var)",
    )
    parser.add_argument(
        "--env-file", default="datadog_creds.env",
        help="Path to Datadog credentials .env file",
    )
    parser.add_argument(
        "--dashboard-ids", default="",
        help="Comma-separated Datadog dashboard IDs to fetch (API mode)",
    )
    parser.add_argument(
        "--validate", action="store_true",
        help="Validate emitted ES|QL against Elasticsearch before upload",
    )
    parser.add_argument(
        "--translation-mode",
        dest="translation_mode",
        choices=["auto", "native", "esql"],
        default="auto",
        help=(
            "Accepted for symmetry with grafana-migrate (issue #158). No-op for "
            "Datadog: there is no native-PROMQL path, so every widget always "
            "uses the ES|QL translator regardless of this value. The flag is "
            "validated so scripts can pass a uniform --translation-mode."
        ),
    )
    parser.add_argument(
        "--source-execution", action="store_true",
        help=(
            "Execute each panel's source query against the live Datadog API "
            "to build source/target comparison verification packets. Requires "
            "DD_API_KEY/DD_APP_KEY (env or --env-file). Off by default: "
            "translation stays fully offline and never calls the Datadog API."
        ),
    )
    parser.add_argument(
        "--upload", action="store_true",
        help="Upload dashboards to Kibana via the typed Dashboards API",
    )
    parser.add_argument(
        "--smoke", action="store_true",
        help="Run post-upload smoke validation against the uploaded Kibana dashboards",
    )
    parser.add_argument(
        "--preflight", action="store_true",
        help="Run Datadog preflight checks before translation",
    )
    parser.add_argument(
        "--dataset-filter", default="",
        help="Explicit data_stream.dataset value for metrics dashboard filter "
             "(auto-derived from --data-view when possible)",
    )
    parser.add_argument(
        "--logs-dataset-filter", default="",
        help="Explicit data_stream.dataset value for logs dashboard filter "
             "(auto-derived from --logs-index when possible)",
    )
    parser.add_argument(
        "--kibana-url",
        default=os.getenv("KIBANA_ENDPOINT") or os.getenv("KIBANA_URL") or "",
        help="Kibana URL for upload",
    )
    parser.add_argument(
        "--kibana-api-key",
        default=os.getenv("KIBANA_API_KEY") or os.getenv("KEY") or "",
        help="API key for Kibana upload (defaults to KIBANA_API_KEY or KEY env var)",
    )
    parser.add_argument(
        "--space-id", default="",
        help="Optional Kibana space ID for upload",
    )
    parser.add_argument(
        "--smoke-output", default="",
        help="Optional path for the post-upload smoke report JSON",
    )
    parser.add_argument(
        "--smoke-timeout", type=int, default=30,
        help="Timeout in seconds for Kibana/Elasticsearch smoke requests",
    )
    parser.add_argument(
        "--browser-audit", action="store_true",
        help="During smoke validation, scan uploaded dashboards for visible browser-side runtime errors",
    )
    parser.add_argument(
        "--capture-screenshots", action="store_true",
        help="During smoke validation, capture dashboard screenshots",
    )
    parser.add_argument(
        "--chrome-binary", default=os.getenv("CHROME_BINARY", ""),
        help="Optional Chrome/Chromium binary path for browser audit or screenshots",
    )
    parser.add_argument(
        "--ensure-data-views", action="store_true",
        help="Auto-create required data views in the target Kibana cluster before upload",
    )
    parser.add_argument(
        "--list-dashboards", action="store_true",
        help="List dashboards currently in the target Kibana cluster and exit",
    )
    parser.add_argument(
        "--delete-dashboards", default="",
        help="Comma-separated dashboard IDs to delete (overwrite with empty) from Kibana and exit",
    )
    parser.add_argument(
        "--fetch-monitors", action="store_true",
        help=(
            "Deprecated compatibility alias for alert-capable runs; prefer "
            "--assets alerts or --assets all."
        ),
    )
    parser.add_argument(
        "--create-alert-rules", action="store_true",
        help=(
            "Create emitted Kibana alerting rules for alert-capable asset "
            "selection (--assets alerts, --assets all, or the deprecated "
            "--fetch-monitors alias). Both fully-automated and draft "
            "(review-required) translations are created disabled and tagged "
            "'obs-migration'; draft rules also get 'obs-migration-review' so "
            "they are easy to find and enable after inspection. Pass "
            "--no-draft-alert-rules to create only fully-automated rules. "
            "Requires alert-capable asset selection, --kibana-url, and "
            "--kibana-api-key."
        ),
    )
    parser.add_argument(
        "--no-draft-alert-rules", action="store_true",
        help=(
            "With --create-alert-rules, skip draft (review-required) "
            "translations and create only fully-automated rules. Draft rules "
            "are created by default."
        ),
    )
    parser.add_argument(
        "--monitor-ids", default="",
        help="Comma-separated Datadog monitor IDs to extract",
    )
    parser.add_argument(
        "--monitor-query", default="",
        help="Datadog monitor search query for filtered discovery",
    )
    parser.add_argument(
        "--ca-cert", default=os.getenv("OBS_MIGRATE_CA_CERT", ""),
        help=(
            "Path to a custom CA certificate (bundle) used to verify TLS for all "
            "outbound connections (Datadog, Elasticsearch, Kibana). "
            "Defaults to OBS_MIGRATE_CA_CERT env var."
        ),
    )
    parser.add_argument(
        "--insecure", action="store_true",
        default=_env_truthy_default("OBS_MIGRATE_INSECURE"),
        help=(
            "Disable TLS certificate verification for all outbound connections. "
            "Insecure — for testing or trusted migration environments only. "
            "Defaults to OBS_MIGRATE_INSECURE env var."
        ),
    )
    add_selection_arguments(parser)

    args = parser.parse_args(argv)
    if args.source and args.input_mode and args.source != args.input_mode:
        parser.error("--source and --input-mode must match when both are provided")
    input_mode = args.input_mode or args.source or "files"
    args.input_mode = input_mode
    args.source = input_mode
    return args


if __name__ == "__main__":
    main()
