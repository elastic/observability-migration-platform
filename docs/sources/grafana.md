# Grafana Source Adapter

## Overview

The Grafana adapter is the most mature source path in the platform. It handles
file and API extraction, panel translation, verification artifacts, preflight
reporting, optional upload, and post-upload smoke validation.

Grafana query translation has four paths:

1. **Native PROMQL** (the preferred, highest-fidelity target): wraps
   compatible PromQL in `PROMQL index=... value=(expr)` for highest fidelity on
   Elastic Serverless. When `--es-url` is set, the target is probed and the run
   falls back to ES|QL translation only when the `PROMQL` command is *confirmed*
   unsupported. An inconclusive probe (transport/auth error) keeps native PROMQL
   — the optimistic default — and warns, rather than routing a possibly-capable
   cluster down the fallback. With no `--es-url` there is no cluster to probe, so
   native PROMQL is assumed. Use `--translation-mode {auto,native,esql}` only
   for explicit operator overrides; `auto` remains the normal path.
   (Per-construct fallback to ES|QL still applies automatically when a specific
   PromQL function/family is unsupported.)
2. **Rule-engine ES|QL**: parses PromQL with `promql-parser`, classifies the
   expression, and translates it through the rule pipeline.
3. **LLM fallback ES|QL**: optional local-AI fallback for panels the rule
   engine marks `not_feasible`.
4. **Native ES|QL reuse**: passes through existing Elasticsearch queries.

## Entry Points

| Surface | Command |
|---|---|
| Dedicated CLI | `.venv/bin/grafana-migrate ...` |
| Module entry point | `.venv/bin/python -m observability_migration.adapters.source.grafana.cli ...` |
| Unified CLI | `.venv/bin/obs-migrate migrate --source grafana ...` |
| Integrated smoke validation | `grafana-migrate --smoke ...` or `obs-migrate migrate --source grafana --smoke ...` |
| Standalone smoke validation | `.venv/bin/grafana-validate-uploaded ...` or `.venv/bin/python -m observability_migration.adapters.source.grafana.validate_uploaded_dashboards ...` |
| Corpus generation | `.venv/bin/grafana-generate-corpus ...` or `.venv/bin/python -m observability_migration.adapters.source.grafana.corpus ...` |

## Supported Assets

| Asset | Status |
|---|---|
| Dashboards | Full extraction from files and API |
| Panels | 40+ panel types with layout preservation |
| Queries (PromQL) | Mature translation with native PROMQL and ES\|QL paths |
| Queries (LogQL) | ES\|QL translation |
| Variables / Controls | Label values, range, text, interval |
| Alerts (legacy) | Task extraction with Kibana rule suggestions |
| Annotations | Candidate event annotations |
| Links / Drilldowns | URL and dashboard drilldowns |
| Transformations | Redesign task classification |
| Preflight | Customer-facing readiness reports |
| Verification | Verification packets and semantic gates |
| Smoke validation | Saved-object runtime validation and browser audit |

### Live Extraction Scope

Live extraction is available through `--source api` on the dedicated CLI and
`--input-mode api` on `obs-migrate migrate --source grafana`.

The current API path:
- uses environment-driven connection settings (`GRAFANA_URL`, `GRAFANA_USER`, `GRAFANA_PASS`)
- sends HTTP basic-auth requests through the current extractor implementation
- pulls dashboard documents from `/api/search` and `/api/dashboards/uid/<uid>`
- is capped at 500 dashboards per search request today

Links, annotations, transformations, and legacy alert tasks are derived from
dashboard JSON during migration. They are not fetched as separate first-class
Grafana API assets in the current migration surface.

### File Export Scope

File-based dashboard migration uses `--source files` on the dedicated CLI and
`--input-mode files` on `obs-migrate migrate --source grafana`, with
`--input-dir` pointing at a directory of Grafana dashboard JSON exports.

From Grafana's Share → Export dialog, use the **default** export: Model =
**Classic**, format = **JSON**. You do not need to open Advanced options.
API-shaped exports (`{"dashboard": {...}, "meta": {...}}`) saved as `.json`
are also accepted.

Not supported today:
- Grafana V1 / V2 resource export models (`apiVersion` / `kind` / `metadata` /
  `spec` wrappers)
- YAML exports

Those shapes are skipped by the extractor and surface as `no Grafana
dashboards found ... expected top-level 'panels' or 'rows' key`.

The "Share dashboard with another instance" / "Export for sharing externally"
toggles only replace datasource uid/name with placeholders in report metadata;
they do not change whether migration accepts the file.

## Execution Pipeline

The dedicated Grafana CLI is not just a translator. It is the most complete
end-to-end source pipeline in the repo.

```text
rule packs/plugins/schema setup
  -> extract dashboards
  -> translate_dashboard() (assemble DashboardIR; derive native payload)
  -> optional metadata polish (rebuild DashboardIR; re-derive native payload)
  -> optional emitted-query validation and IR sync (same IR rebuild)
  -> persist native/IR review artifacts
  -> optional upload (typed API, native_dashboard derived from IR)
  -> optional integrated smoke validation / browser audit / screenshot capture
  -> verification packets and report artifacts
  -> optional preflight probes and schema contract
  -> rollout plan
```

| Stage | Primary code | What happens |
|---|---|---|
| Setup | `cli.py`, `rules.py`, `schema.py` | Load rule packs/plugins, configure dataset filters, build `SchemaResolver`, discover fields when `--es-url` is present |
| Extract | `extract.py` | Read dashboards from files or Grafana API |
| Translate + emit | `panels.py`, `translate.py`, `promql.py` | Choose native `PROMQL`, rule-engine ES\|QL, LLM fallback, or native ES\|QL reuse; map panels; assemble `DashboardIR`; derive the native Dashboards API payload from it. No dashboard YAML is written |
| Feature-gap extraction | `links.py`, `annotations.py`, `alerts.py`, `transforms.py` | Collect reviewer-facing artifacts for non-query surfaces |
| Optional validate | `esql_validate.py` | Validate emitted target queries against Elasticsearch, auto-fix safe cases, and manualize broken ones |
| Native/IR review artifacts | `targets/kibana/native_artifacts.py` | Persist `dashboards/native/*.native.json`, `dashboards/ir/*.ir.json`, and `dashboards/native/index.json` after final IR/native regeneration so review artifacts match an immediate upload |
| Optional upload | `targets/kibana/adapter.py`, `dashboards_api.py`, `native_artifacts.py` | Typed API upload of the in-memory `native_dashboard` derived from the IR; standalone `obs-migrate upload --artifact-dir` uploads the persisted `native/*.native.json` byte-for-byte. There is no YAML input and no fallback renderer |
| Optional integrated smoke | `cli.py`, `targets/kibana/smoke.py`, `smoke_integration.py` | Validate uploaded dashboards, optionally run browser audit / screenshots, then merge post-upload smoke results back into the migration evidence |
| Verification + reporting | `verification.py`, `report.py`, `manifest.py`, `rollout.py` | Build semantic gates, save reports/manifests/verification packets, and generate rollout guidance |
| Optional preflight mode | `preflight.py` | Probe source inventory, target readiness, and required target contract for readiness assessment |

Important detail: Grafana `translate_dashboard()` is a broad stage. It already
includes layout normalization, variable/control translation, `DashboardIR`
assembly, and the derived native payload, not just query translation. It writes
nothing to disk and returns just the `MigrationResult` (it no longer takes an
`output_dir` or returns a YAML path).

Bundled Grafana curated packs can change query semantics, variable/control
behavior, and final Kibana geometry. Packs attach by `gnetId` first; when
that id is missing (common on Grafana copies), an exact `title_hint` match
is enough even if dashboard tags were stripped too. Tag overlap is required
only when the dashboard still has tags. Query fixes land through
`panel.query_overrides`; scope-only or misleading variable controls can be
suppressed or rewritten through curated-pack plugins; layout fixes land through
`panel.layout_overrides` after the standard Kibana layout transform and before
final overlap cleanup. A `query_overrides` entry with a non-empty `esql_query`
also replaces a Grafana `text` panel with that query, so markdown that only
interpolated template variables becomes a live tile; text panels without such
an override still migrate as markdown. `query_overrides.status_override` is a
ceiling, not an unconditional assignment: if the panel's own targets reference
a source metric the hand-written override never emits, the panel downgrades to
`migrated_with_warnings` (confidence capped at `0.6`) with an explicit "Target
telemetry missing from curated override" reason, the same disclosure the
non-pack path uses for a metric that never made it into an otherwise-migrated
fused query ("Dropped from migrated query"). Both checks require live
field-caps discovery (`--es-url`) to resolve the metric's actual field name;
without it they no-op rather than guess. Any `{{metric:}}` token that
field-caps proved absent is stripped from the hand-written override so the
rest of the panel can still render. Metrics listed in the pack's
`live_optional_metrics` are expected omissions and are not reported as pack
gaps; any other stripped metric is reported as "Target telemetry missing from
curated override" and caps the panel at `migrated_with_warnings`. An override
that leaves a source metric out on purpose (for example a PromQL `and on(...)`
join with no ES|QL equivalent) lists it under `dropped_source_metrics` and
explains the drop in `approximation_note`; the note caps the status, and the
listed metric is not also reported as missing telemetry. A presence
filter (`metric IS NOT NULL`) that was the only use of an absent metric does
not leave a count of every series: when no remaining aggregation reads a
metric, the panel becomes a missing-telemetry card. When stripping removes
every series, or leaves only group columns such as the time bucket (for
example a ratio that lost one operand), the panel is that same card instead of
an Elasticsearch unknown-column error or an empty chart. `kibana_type_override` forces the
Lens chart type when the curated query shape does not match the Grafana panel
(for example a stacked CPU graph emitted as overlay lines). `drop_time_from`
strips Grafana's panel `timeFrom` so the override follows the dashboard time
picker; use it when a pinned window (commonly 24h hourly bars) renders empty
in Lens on mixed `metrics-*` even though `_query` returns rows.
`panel.layout_overrides` can also set `title` to rename a section or leaf
panel after translation (Grafana's empty first row becomes Kibana
"Section 1"; a pack can rename it to "Overview"), `section_match` so a
duplicate title in Global vs Database gets independent geometry
(`section_match` is the Grafana row title, the same string `query_overrides`
use, captured before any section rename), `panel_id` so same-section
duplicate titles (741's three `Total` KPI tiles) get independent queries and
names, `hide_title` to keep metric/gauge chrome titles visible (when a pack
also `title`-renames the chrome, the inner Lens label is cleared against the
*source* title so Lens does not look for a leftover column like `Used`),
`kibana_type_override` /
`xy_mode` to pick the Lens chart (stacked bar for composition-over-time,
line for rates) without replacing the query, and `legend_position` to move an
XY legend (`right` for a long categorical breakdown that does not fit under
the plot). `metric_color: none` drops a metric tile's threshold color, the same
as Grafana's stat `colorMode: none`, for a plain value such as an uptime
duration; on any other panel type the request is skipped with a panel warning.
The `kibana_type_override`, `xy_mode`, and `legend_position` keys are **presentation-only** and stay inside the XY
family: `layout_overrides.kibana_type_override` accepts `line` / `bar` / `area`
only (a rule pack asking for `metric`, `gauge`, `datatable`, … is rejected at
load time), because this late pass rewrites `esql.type` / `mode` / `legend`
without rebuilding the query, while those shapes require different keys
(`primary`, `metric`, `breakdowns`) — use `query_overrides` (`esql_query` plus
its own `kibana_type_override`) for an output-shape change. `xy_mode` needs a
stackable effective type (`bar` / `area`; a Kibana line chart has no stacking
mode). When a matched panel translated to a non-XY chart, the presentation
request is skipped and reported as a panel warning (capped at
`migrated_with_warnings`) rather than emitted as dashboard JSON that
`docs/dashboards/schema.json` rejects. `query_overrides` accept the same `section_match` so a duplicated
Global vs Database title can get different ES|QL (for example Global
deadlocks must not take `?Database`). Grafana 5 singlestat
panels store units on the panel root (`format: bytes` / `s` / `percent`);
those map to Lens bytes, duration, and `%` formats. Helm-flavored community
dashboards (PostgreSQL Database 9628) may also ship a pack `plugin.py` that
rewrites `query_result()` Instance variables to `label_values()` so Kibana
still gets a populate query after the unused `release` / `namespace` cascade
is dropped. Native PROMQL also strips `ignored_labels` matchers (so a Helm
`release` filter cannot bind a kernel `release` field from mixed `metrics-*`
and empty the panel). The PostgreSQL Exporter Quickstart (14114) plugin
rewrites Instance from Prometheus `up{job=~"postgres.*"}` to
`label_values(pg_up, instance)` — Elastic prometheus_native scrapes store
exporter health as `pg_up`, not scrape `up` — and drops the unused `$job`
control so native PROMQL panels are not left with an empty Instance param.
The pack also restretches QPS to the Rows height and lays the four remaining
graphs as a 24+24 grid so the short Grafana singlestat does not leave a hole,
and replaces the mixin's `{{__name__}}` connections legend (which GROKs to
`(null)` under native PROMQL) with a per-`(instance, datname)` ES|QL series
composited into one Lens XY breakdown.
The PostgreSQL Exporter (12485) pack targets the same exporter family but was
authored against an older `postgres_exporter` lineage, so its `metric_map`
bridges four names that changed in `prometheuscommunity/postgres-exporter`
v0.15 (`pg_database_size` → `pg_database_size_bytes`, `pg_replication_lag` →
`pg_replication_lag_seconds`, `pg_stat_statements_calls` →
`pg_stat_statements_calls_total`, `pg_stat_statements_total_time_seconds` →
`pg_stat_statements_seconds_total`), and its `metric_kinds` force
`pg_stat_activity_count` / `pg_locks_count` / `pg_stat_database_numbackends` to
`gauge` (the `_count` suffix would otherwise make the offline heuristic
`rate()` a gauge). Its plugin repopulates the `Instance` control from
`label_values(pg_up, instance)` (the source `up{job="postgres-exporter"}` job
filter never matches an Elastic scrape) and anchors the bare
`label_values(datname)` `Database` control on `pg_stat_database_numbackends`,
and the `Interval` Grafana interval variable is dropped rather than emitted as
an inert control. The source `Database: $Database` row is a Grafana *repeated*
row driven by a multi-select variable; Kibana cannot repeat panels, so the
migration emits one expanded Database section with a **single-select** Database
control (an explicit control warning says so). Selecting a database scopes those
panels, but several databases rendered side by side is not reproduced — the
per-database panel fidelity labels describe the selected database, not the
repetition. Duplicate Global/Database panel titles are laid out with
`section_match` so the Database header is a hole-free 3+2 KPI grid and the
composition panels (connections by state, locks by mode) render as stacked
bars with the lock-mode legend on the right. Grafana's duplicated `blk_read_time` legend on I/O Read/Write time is
replaced with explicit Read/Write series. Deadlocks and temporary files legend
by `datname` instead of a leftover metric name. Average query runtime uses last-non-null
`rate(seconds_total)/rate(calls_total)` instead of native PROMQL
`LAST(delta/delta)` — the incomplete window-edge bucket is often 0/0, which
Kibana's duration formatter renders as N/A even while Query rate is populated
(Grafana's own singlestat also maps a null current value to "N/A"). `pg_stat_statements` / `pg_postmaster_start_time_seconds`
panels (Query rate, Average query runtime, Uptime) only show data when the
target exporter runs the `stat_statements` + `postmaster` collectors and the
`pg_stat_statements` extension is installed; otherwise they degrade to an
honest field/data gap.

The Kubernetes cluster-monitoring (cAdvisor 315) pack bridges a pre-1.16
cAdvisor lineage: `label_rewrites` map `pod_name`/`container_name` to the modern
`labels.pod`/`labels.container`, and `ignored_labels` strip dead selector
matchers (`kubernetes_io_hostname`, `image`, `name`) so the per-pod/per-container
panels are not filtered to empty. Its `$Node` variable is dropped as inert —
modern cAdvisor container series carry no node label. Because the native PROMQL
DSL rewrites a grouped metric but leaves the Lens breakdown accessor bound to the
pre-rewrite label (a `by (pod_name)` panel then fails with "invalid column" once
`pod_name` becomes `labels.pod`), the pack emits explicit `query_overrides` for
the Pods CPU/memory panels so the ES|QL output column and the Lens breakdown stay
aligned on `labels.pod`, and for the Pods/All-processes network panels so the
transmit series is named `Sent` rather than the fused `Value B`. All-processes
panels group by the cAdvisor cgroup `id` (`labels.id`, excluding the root
cgroup). The obsolete container-runtime series are honest gaps
rather than fabricated aggregates: docker (`name!~"^k8s_"`) and rkt
(`rkt_container_name`) targets are dropped from the multi-runtime container
panels (disclosed as an approximation), and the systemd system-service panels
(`systemd_service_name`, a pre-labelmap relabel that no longer exists) degrade to
an honest empty via an impossible-filter override instead of erroring on a
non-existent breakdown column. The cluster-total KPI strip additionally needs the
node `machine_*` metrics and the root-cgroup (`id="/"`) + `container_fs_*` series
to populate.

The Kubernetes cluster-monitoring 1621 pack is the community fork of 315 whose
Cluster Filesystem usage sums every cAdvisor `device=~"^/dev/.*$"` partition
instead of 315's `^/dev/[sv]d[a-z][1-9]$` (which misses nvme and extra disks).
Filesystem KPIs `LAST_OVER_TIME` per device then `SUM`. Unlike 315, `$Node` is
kept: `kubernetes_io_hostname` rewrites to canonical `instance`, the plugin
populates from `label_values(machine_cpu_cores, instance)` and marks the control
multi-select so first paint is Grafana All. Duplicate Used/Total tiles are
renamed Memory/CPU/Filesystem used/total on a 48-col strip. A copy that drops
`gnetId` is 1621 when a panel query still contains `^/dev/.*$`; otherwise the
shared title stays on 315.

The Kubernetes Pod Metrics (747) pack is pod-scoped cAdvisor plus
kube-state-metrics. Heapster `pod_name` / `io_kubernetes_pod_name` rewrite to
canonical `pod`; `$Node` follows the 741/1621 instance bridge. Hidden Grafana
variables (`$Pod_ip`, `$phase`, `$container`) only interpolated markdown
(`# $Pod_ip`); Kibana cannot interpolate those, so curated ES|QL datatables
list `pod` → `pod_ip` / `container`, and the phase tile keeps the 9628-style
metric legend. `$Pod` is multi-select on
`kube_pod_info`. Restarts map `kube_pod_container_status_restarts` → `*_total`.
Pod-scoped queries also require the canonical `pod` label so `MV_CONTAINS`
cannot include the root cgroup (`id="/"`) the way PromQL `pod=~` would reject
unlabeled series. Grafana's CPU Total tile queried node-wide container CPU rate with
`format=bytes`; Kibana titles it Node CPU and shows a number. Network
butterflies are named Received/Sent; All-processes panels group by cgroup `id`.

The Kubernetes Cluster (kube-state-metrics 6417) pack targets the KSM +
`node_exporter` family and was authored against an older lineage: `metric_map`
bridges the renamed names (`node_filesystem_size`/`_free` →
`node_filesystem_size_bytes`/`_free_bytes`, `kube_pod_container_status_restarts`
→ `kube_pod_container_status_restarts_total`), and `metric_kinds` classify the
KSM gauges and the restarts counter explicitly. Its `query_overrides` reshape the
resource-split KSM metrics — `kube_node_status_allocatable{resource="cpu"|"memory"|"pods"}`
and `kube_pod_container_resource_requests{resource=...}` — so the cluster
CPU/Memory/Pod usage tiles, capacity graphs, and the two absolute request
tiles compute against the modern shape, and group the Deployment Replicas
table by deployment. The pack `plugin.py` rewrites the constant `.*`
`$node`/`$namespace` variables into multi-select `label_values()` controls so
first paint selects every concrete option (Kibana's stand-in for Grafana All)
instead of hydrating to a single namespace/node. The removed `OutOfDisk` node
condition is a documented gap.

The Kubernetes Deployment metrics (741) pack is a pre-1.16 cAdvisor +
kube-state-metrics mix. Heapster labels (`pod_name`, `io_kubernetes_pod_name`,
`io_kubernetes_container_name`) rewrite to `labels.pod` / `labels.container`.
`$Node` is *not* dropped: `kubernetes_io_hostname` rewrites to
`labels.instance` and the plugin populates Node from
`label_values(machine_cpu_cores, instance)` so the control actually filters
on a modern scrape (Grafana's `label_values(kubernetes_io_hostname)` is
empty). `$Deployment` is a bare `label_values(deployment)` that the plugin
anchors on `kube_deployment_status_replicas`; cAdvisor panels that filter
`pod_name=~"^$Deployment.*$"` cannot be parameterized as a full-value
matcher, so curated ES|QL binds `STARTS_WITH(labels.pod, ?Deployment)`
(Grafana's `.*` All sentinel skips the prefix). Same-section duplicate titles (three `Total` / two `Used` KPI
tiles) are selected with `panel_id` and renamed Memory/CPU/Replicas
used/total and laid out as a hole-free 48-col strip (three ratio gauges
over six named tiles). Docker/rkt container series are dropped as an
approximation; network butterflies are named Received/Sent; All-processes
panels group by cgroup `labels.id`.

The Kubernetes Nodes (8171) pack targets node_exporter 0.16+. The source
"Idle CPU" PromQL is `100 - idle` (busy %) despite the title — Kibana keeps
that formula, legends Busy by `labels.cpu`, and the layout override renames
the panel CPU Busy. "Disk I/O" queries `node_nfsd_disk_bytes_*` (NFS
*server* counters, empty on typical Kubernetes nodes); the pack maps those
to `node_disk_read_bytes_total` / `node_disk_written_bytes_total` and names
the series Read / Written / IO time. Network Received/Transmitted use curated
ES|QL (`time_bucket` + `labels.device`, `$server` bound) because native PROMQL
`GROK _timeseries` + `KEEP step` returns rows at `/_query` but Lens XY shows
"No results found". `$server` stays
`label_values(node_boot_time_seconds, instance)`.

The Kubernetes Cluster Autoscaler (3831) pack targets cluster-autoscaler
`/metrics`. Grafana plots several `*_total` counters with bare `sum()` (no
`rate()`), so Kibana keeps `LAST_OVER_TIME` cumulative totals rather than
`RATE`. Every panel is curated ES|QL because native PROMQL `LAST(value, step)`
is empty in Lens on prometheus_native ingest. `time()-last_activity` becomes
`DATE_DIFF` seconds. Nodes available is `ready/total * 100` (Grafana percent
0–100) so the Kibana number+% tile shows 100%, not 1%. The placeholder
Grafana row `"New row"` flattens to top-level panels placed at `y: 2` after
the Info and Activity sections. KPI chrome titles are shortened for Kibana
tiles (Safe to autoscale, Unscheduled pods, Since scale-down/autoscale, Net
scaled nodes); the 0/1 safe-to-scale gauge has no Yes/No value map.

The node-exporter disk graphs (9852) pack covers the second most-popular node
exporter dashboard (~5M downloads). Three things the engine handles without pack
help: the IO Wait per core two-layer Min/Avg/Max split (issue #355), the
element-wise `rate(A)/rate(B)` same-bucket ratio (issue #376), and the
`$RateInterval` interval-variable disclosure (issue #356 — the rate window is
fixed at 5m in the translated PROMQL; ES|QL panels use a TBUCKET bucket-width).
What the pack adds: `node_vmstat_oom_kill` is pinned as a **gauge** —
node_exporter declares it `# TYPE ... untyped` (Prometheus reports its type as
`unknown`) because it is a raw `/proc/vmstat` passthrough, so there is no
counter declaration to honour. The source panel still calls `irate()` on it,
which Prometheus permits only because it does not type-check; Elasticsearch
does, and rejects `RATE`/`IRATE` on a field it did not map `counter_*`. The pin
lets the engine degrade `irate()` to its gauge analogue (surfaced as a warning)
rather than emit an `IRATE` the target rejects at runtime. `$Node` / `$CPU` /
`$Disk` variables map to `instance` / `cpu` / `device` labels; the Disk IO
panel names its three series `Weighted IO time` / `Write time` / `Read time`
grouped per device; and the four per-device ratio panels (`Write size`, `Write
latency`, `Read size`, `Read latency`) produce a named output column instead of
`computed_value`. The 24-column source layout scales cleanly to the 48-column
Kibana grid without gaps.

#### Exporter `untyped` counters on the native remote-write endpoint

Many exporters declare cumulative counters as `untyped`: mysqld_exporter status
counters (`mysql_global_status_queries`, …), postgres_exporter
`pg_stat_database_*`, node_exporter vmstat/netstat. Elasticsearch's
`/_prometheus` remote-write endpoint stores `untyped` as a **gauge**, and ES|QL
`RATE`/`IRATE`/`INCREASE` reject anything that is not `counter_*`, so a panel that
keeps `RATE` fails at runtime even when a curated pack pins the metric as a
counter. With `--es-url`, every emitted `RATE`/`IRATE` over a field the live caps
type as a non-counter number becomes `(DELTA(field, W) / W_seconds)` and
`INCREASE` becomes `DELTA` (`W`: the call's own window, else a fixed `TBUCKET`
width, else 5 minutes). That is how PromQL computes a counter's rate; on the
native layout it matched Prometheus `rate()` (10.741342 vs 10.74134). Like
PromQL `delta()` it does not compensate for counter resets, so a restart inside a
window shows as a negative dip; the panel says so. Offline runs keep `RATE`,
because nothing proves the target typing.

The Kubernetes App Metrics (1471) pack is a pre-1.16 cAdvisor + app-HTTP mix.
Heapster labels (`container_name`, `pod_name`, `kubernetes_io_hostname`) and
HTTP `kubernetes_namespace` rewrite to canonical `container` / `pod` /
`instance` / `namespace`. `$container` is used both as the cAdvisor container
and as HTTP `app` (dashboard convention: `app` equals container name). The
pack plugin rewrites the populate queries off `container_name`. Request rate
restores the nginx series the engine drops (status vs code grouping) as
Grafana-style `native | 200` / `nginx | 500` / `haproxy | 2xx` series (one
Lens breakdown, not a cartesian Native-by-code legend). nginx/haproxy metrics are
`live_optional`. Per-pod graphs group by `pod` rather than `(id, pod_name)`
and drop Grafana's limit/request reference lines (Lens XY has one breakdown).
Response-time panels approximate `histogram_quantile` with `PERCENTILE` of
the duration gauge.

The kube-state-metrics v2 (13332) pack keeps the modern `resource=` cluster
tiles and shows them as percents. Container CPU and memory request tiles still
authored against `kube_pod_container_resource_requests_cpu_cores` /
`_memory_bytes` are reshaped onto `kube_pod_container_resource_requests`.
`changes()` on the restart counter is `RATE` on the latest 30-minute
bucket per series, times 1800 seconds (ES|QL `DELTA` rejects counter fields).
Earlier buckets in that window are not added. Deployment, StatefulSet, job, and PVC
tables group by the object the Grafana legend named. The HPA chart splits
series by namespace and name. HPAs sitting on their min or max are tables
and stay cluster-wide, because those source queries do not filter cluster
or namespace. The CPU capacity chart names capacity, allocatable,
requested, and limit after the metric each series plots. Cluster memory
capacity is shown in bytes; the source axis unit is `bits`. Cluster, node,
and namespace controls stay on the queries.

The cluster volume dashboard (11454) approximates `predict_linear` fill-in-a-week
as available bytes divided by one day of used-byte growth. The infrastructure
"current" table is the exception: its source range is a week, so that slope is
a week of growth scaled back to a daily rate. The pack replaces the
0/1 alert-history graphs with a count of volumes at risk. PVCs at or above the
revision-14 textbox default of 80% are a count, a table, and an hourly count.
Hourly, daily, and weekly use-rate charts keep those windows (`DELTA` over
1 hour, 24 hours, and 168 hours) and one series per claim. Weekly points are
one per day so the line stays inside the dashboard time range. OpenShift
`pv_collector_*` counts are `kube_persistentvolumeclaim_status_phase`. The
Grafana alert list is a gap.

The namespace volume dashboard (11455) is that cluster dashboard scoped to one
namespace. The namespace control is an exact match. When the upload can reach
Elasticsearch, the control opens on the first namespace, as Grafana does for a
variable with no saved value. Otherwise it starts empty. An empty control and
the `.*` option both match every namespace. Per-claim series and rows
keep the namespace (`namespace (claim)`), so claims with the same name in
different namespaces stay separate. The "current" table is the exception: the
source query lists infrastructure namespaces (`openshift-*`, `kube-*`,
`default`, `logging`) and a week of growth, and it does not follow the
namespace control. Fill-in-a-week and the revision-6 textbox default of 80% use
the same approximations as the cluster dashboard. The hourly, daily, and weekly
rates keep their 1-hour, 24-hour, and 168-hour windows, but all three are
plotted hourly as sliding windows. A daily or weekly bucket starts at midnight,
before the start of the default 6-hour range, and Kibana would hide its only
point. OpenShift `pv_collector_*` counts are
`kube_persistentvolumeclaim_status_phase` in the selected namespace. PVC Stats
also lists claims that have `kube_persistentvolumeclaim_info` but no kubelet
stats (pending or unmounted), with empty values. Grafana repeats one
used-and-capacity chart per claim from a hidden claim variable. Kibana has no
panel repeat, so the migration emits one chart that plots used and capacity for
every claim in the namespace, and no claim control.

The persistent-volume dashboard (12660) keeps one selected volume. Used bytes
are capacity minus available, and free inodes are total minus used. The
percent tiles use that same sum, so a volume reported by more than one kubelet
stays a single number. Cluster, namespace, and volume controls filter the
queries when set and match every volume when unset, so the panels populate on
first load and where the cluster label is absent, along with the kubelet job.
The scrape `metrics_path` selector is
omitted; that label is not stored as a metric dimension. The two source rows
are both titled `Dashboard Row`; Kibana names them Bytes and Inodes.

The resource-requests dashboard (7187) reads the pre-1.14
`*_cpu_cores` and `*_memory_bytes` names from
`kube_node_status_allocatable`, `kube_pod_container_resource_requests`, and
`kube_pod_container_resource_limits` with `resource` `cpu` or `memory`.
Charts plot the smallest node's allocatable and the busiest node's requests
and limits. The percent tiles divide that busiest-node request by that
smallest-node allocatable. Memory stays in bytes.

The pod view (15760) turns the info stats into tables of the legend labels
(owner, node, IP, priority, QoS, last termination) for every selected pod.
Request and limit ratios cannot express the PromQL `and on` running-pod join,
so they use the namespace, pod, and cluster controls and stay on the 0–1
scale of the source `percentunit` axis. Each tile averages 30-minute buckets
over the last hour, so it has a value on any dashboard time range. Empty
container names are omitted on every per-container panel, so the pod cgroup is
not summed with each container or drawn as its own series. Per-container CPU
and memory drop the cAdvisor `id` breakdown and sum across the selected pods. Received traffic is positive and transmitted is negative.
OOM and restart charts are an increase over the dashboard time range, and
they keep the source axis max of 1. The issue and unscheduled tables stay
cluster-wide, as in the source queries. The job control filters restarts. It
has no All option and defaults to `kube-state-metrics`, as in the source;
clearing it shows every job.

The namespace view (15758) measures the selected namespaces against the
cluster. CPU and memory gauges divide namespace usage by
`machine_cpu_cores` and `machine_memory_bytes` and stay on a 0–1 scale.
The CPU and memory stats list Real, Requests, Limits, and Cluster Total.
Requests and limits cannot express the PromQL `and on` running-pod join, so
they use the namespace and cluster controls. Cluster Total does not follow
the namespace selection. Series with an empty container name are omitted
where the source filters `image!=""`. The owner control matches the start
of the pod name, which is how the source uses `created_by_name` on cAdvisor
series that have no owner label. Ready and Running follow that owner;
Waiting, the current restart count, and Terminated stay on the namespace.
Unavailable replicas ignore the owner prefix because that gauge has no pod
label. Unexpected phases are one series per pod; the source legend says
deployment and the query groups by pod. Status reason stays cluster-wide.
The QoS chart does not draw the total-pods line again, because that line is
the sum of the classes. Received traffic is positive and transmitted is
negative. Persistent-volume percent and free inodes stay on a 0–1 scale.
An empty namespace or owner selection, including Grafana's All value `.*`,
is every value. Object types the target did not ingest are left off the
resource count. When `kube_pod_status_reason` was not ingested, the panel names that
missing metric instead of inventing a reason. The `resolution` variable is a scrape step; chart buckets follow the
dashboard time range.

The global view (15757) turns the CPU and memory bargauges into Real,
Requests, and Limits tiles. Windows series are omitted, so Real is the Linux
reading a kube-prometheus-stack cluster shows after the source averages or
sums the two OS series. Requests and limits stay ratios of machine capacity
on the gauges and absolute cores or bytes on the stat tiles. The resource
count chart names each object; namespaces use `kube_namespace_created`, and
object types the target did not ingest are left off the chart. Namespace
charts drop the Windows `+ on(namespace)` join and drop the cAdvisor series
with an empty container name, matching `image!=""`. Pod network is unfiltered,
because kubelet reports it on the sandbox series. Received traffic is positive
and transmitted is negative. Virtual devices matching `veth`, `azv`, or `lxc`
stay off the device chart. The Nodes, Namespaces, and Running Pods tiles
count the last 5 minutes before the end of the time range, like a Prometheus
instant query. An empty job selection is every job. Requests and limits on the
CPU and memory gauges use `machine_cpu_cores` and `machine_memory_bytes` when
those kube-prometheus recording rules are present, and node CPU count or
MemTotal otherwise. The `resolution` variable is a scrape step; chart buckets
follow the dashboard time range.

The persistent-volume dashboard (13646) approximates `predict_linear` full-in
2 days, 5 days, and 1 week as available bytes divided by one day of decline
in available bytes, which is the series `predict_linear` reads. The tiles read
the day before the range start, so the decline is a full day whatever the
dashboard time range. The warning tile counts claims at or above 80% used, the
revision-2 textbox default. The claim table shows capacity, used, and
available in GiB, used percent, and the phase name. Storage class and volume
name stay off that table because the info series does not share the kubelet
label set. The storage-class table uses the kube-state-metrics v2 labels
`reclaim_policy` and `volume_binding_mode`. Hourly, daily, and weekly rates
keep those windows (`DELTA` over 1 hour, 24 hours, and 168 hours); the daily
and weekly queries read one window before the range start so the first points
are not cut short. An empty namespace selection is every namespace.

The apiserver dashboard (12006) names latency series p95, p90, and p50.
kube-apiserver publishes classic `*_bucket` counters, not a duration gauge,
so each point is the upper bound of the first bucket whose cumulative rate
reaches the quantile, without `histogram_quantile` interpolation. Bucket
bounds are read from the `le` label as numbers, so `1e-08`, `1`, and `1.0`
all work and any bucket layout is accepted. When only `+Inf` reaches the
quantile, the point is the highest finite bound, as in Prometheus. Targets
that store these durations only as a `histogram` field, with no `*_bucket`
series, show the missing-telemetry card. Request rate stays one series per verb. CONNECT and WATCH stay
off the request-latency chart. The cache hit ratio is hits divided by hits
plus misses and stays on a 0–1 scale. The etcd latency chart shares a row
with the cache hit ratio.

The K8S dashboard (15661) keeps node, namespace, container, and pod as exact
matches. An empty control or `.*` is every value. The `origin_prometheus`
selector is omitted, the same way a scrape `metrics_path` selector is omitted:
that label is not a target field, so panels include every series and no
control is emitted for it.
CPU rates are `irate`. Memory, requests, and limits are last gauges. Tables
and bars show each column's newest bucket that has a value, so an `irate` in a
bucket with one sample does not blank the cell. Usage
ratios divide by allocatable, and container CPU percent divides usage by
`container_spec_cpu_quota / 100000`. Namespace charts keep the source
thresholds, more than 0.5 cores and more than 1GiB of working set. The
Cassandra heap series is omitted. cAdvisor reports pod network on the pod
sandbox, not on app containers, so the source joins it onto containers with
`group_right`. The pack does the same by grouping by pod: pod network sums
every network series of the pod, and the Container control keeps pods that
have a matching `kube_pod_container_info` series. In the pod table, restarts
take their node from the pod's other series, as the source's `kube_pod_info`
join does. Series that the source legends by pod alone add the container name,
so a pod with two containers draws two lines. The untitled cluster stat is
titled from its first legend, Workload, and the pack renames it Cluster counts.
Per-key taint stats are folded into the normal-node count. With no other
taints, Normal Node is the node count. The microservice row is expanded.
Titles that contain `$Node` or `$NameSpace` are matched after Grafana's
variable text is removed.

The kubelet dashboard (12123) keeps the mixin counters as rates and the
gauges as last values. Cluster is an exact match. Instance is an exact match,
and an empty value or `.*` is every instance. The scrape `metrics_path`
selector is omitted. Runtime, storage, cgroup, PLEG, and request-latency 99th
percentiles are the upper bound of the first classic histogram bucket whose
cumulative rate reaches 0.99, the same reduction as the apiserver dashboard.
The pod start-duration series in the source calls `histogram_quantile` on the
`_count` metric; that line uses the bucket metric. Config errors are the
change in the gauge over 5 minutes, divided by 300. RPC rate is one series per
status class (`2xx`, `3xx`, `4xx`, `5xx`).

The system API server dashboard (15761) is the kube-prometheus-stack view.
Values match the source queries, including two wrong source unit labels:
mean latency (the duration-sum rate divided by the duration-count rate) is in
seconds under an `ms` unit, and CPU (`process_cpu_seconds_total`) is in cores
under a `percent` unit. The 5xx ratio stays on a 0–1 scale. Requests by code,
by verb, and the stacked instance chart do not filter on job. The job control
has no All option and opens on `.*`; Grafana opens on the first apiserver job.
With `.*` or no job selected, the latency and error charts show every job
(only the API server exports those metrics), and Health Status, Work Queue,
CPU, and Memory show only jobs whose name contains `apiserver`, because every
target exports `up` and the process metrics. Pick a job if yours is named
differently. Deprecated APIs list group, version, resource, and
removed_release, as the source groups them, plus the gauge value as a `seen`
column. An empty cluster selection is every cluster. When field caps prove
`apiserver_request_total` is absent, the job dropdown cannot be scoped to it
and lists every job; the default `.*` selection still keeps health, CPU, and
memory on jobs whose name contains `apiserver`. The `resolution` variable is a
scrape step; chart buckets follow the dashboard time range.

The system CoreDNS dashboard (15762) is the kube-prometheus-stack view.
Health is the latest `up` per instance. CPU is `process_cpu_seconds_total`
in cores; the source `percentunit` axis shows that core count as a fraction
of one core. Average packet size is the size-sum rate divided by the
size-count rate. Forward requests and DNS errors do not filter on instance.
Cache hits and misses are both split by cache type. Cache size is
`coredns_cache_entries` by type; the source unit is bytes, which draws an
entry count as a size, so the Kibana axis is a count. The three heatmaps are
the per-second rate of each finite cumulative `le` bucket, so each bucket
includes every smaller one and the widest buckets read hottest. Grafana
(`format: heatmap`) converts the buckets to per-bucket counts and uses
`increase`; ES|QL has no window function to subtract neighbouring buckets.
`+Inf` is left off so the axis stays on the finite buckets, and the request
and response size charts also drop `le="0"`. An empty cluster, job, or instance selection, including
Grafana's All value `.*`, is every value. An empty protocol selection is
every protocol. The `$protocol` titles no longer mention the variable. The
`resolution` variable is a scrape step; chart buckets follow the dashboard
time range. When field caps prove `coredns_build_info` is absent, the job
dropdown lists jobs from `coredns_dns_requests_total` (or another CoreDNS
metric) instead of every scraped job. When no CoreDNS metric is present, it
offers one value that matches no series, so panels stay empty instead of
plotting other exporters.

The node pod resources dashboard (16367) expands the kubernetes-mixin
recording rules to cAdvisor and kube-state-metrics. CPU and memory charts
draw one series per pod plus a `max capacity` series from
`kube_node_status_capacity`. Capacity is aggregated on its own branch,
because one time-series aggregation drops a gauge that does not share the
pod counter series. Quota tables list usage, requests, limits, and
the usage ratio. Requests and limits come from
kube-state-metrics for the `cpu` or `memory` resource, a separate series
from cAdvisor, so each is aggregated on its own branch and joined by pod. The
ratio uses a 0–100 scale because one datatable cannot format cores
and `percentunit` as different columns. Memory quota also lists RSS, cache,
and swap, in bytes. The pod cgroup (empty container name) is omitted. The
node filter uses the `node` label on the series; the mixin joins
`kube_pod_info` when cAdvisor has no node label. Pending and Running are not
joined, so a succeeded pod can still appear. An empty cluster or node
selection is every value.

The AWS EKS dashboard (20577) is CloudWatch ContainerInsights, not PromQL.
Tiles and charts read the ContainerInsights metric names. CloudWatch names
that are not ES|QL identifiers (`4xxErrors`, `401ErrorRate`, and the other
status-code rates) are stored under `s3_*`, `cloudfront_*`, and `sqs_*`
fields documented on the panel. The pack emits no `data_stream.dataset`
dashboard filter, because CloudWatch data is not in the `prometheus`
dataset. The source pins `ClusterName` to one
cluster; these queries include every cluster. Utilization gauges stay on a
0–100 scale with the source thresholds at 60, 80, and 90. The by-node CPU
chart is labeled by node. Container history plots the running-container
gauge; the source `SampleCount` counted CloudWatch samples. Log panels list
the latest 100 `cloudwatch_log_event` documents, one row per event, for
`log_stream` `eks-cluster` and `fluentbit`, because CloudWatch Logs Insights is not a metric query. The
Secrets Manager panel has an empty metric name in the source, so it reads
`secretsmanager_resource_count` and stays a missing-telemetry card until
that gauge exists.

The Traefik official Kubernetes dashboard (17347) keeps the source Apdex
formula: for HTTP 200, by method, the 0.3s bucket rate plus the 1.2s bucket
rate, divided by two, divided by the count rate. The 1.2s bucket is already
cumulative, so this is not classic Apdex. SLO panels stay on a 0–1 scale and
drop services that are inside the threshold. Service names drop the
`@provider` suffix, in the service control as in the source variable regex and
in chart series. Series that share a name once the suffix is dropped are
summed; latency and SLO ratios sum their parts before dividing. The `service`
filter reads Traefik's own `service` label, never `service.name`. An empty
entrypoint or service selection is every value; a chosen service matches that
prefix (`service=~"$service.*"`). Traefik Instances counts instances seen in
the last 5 minutes before the end of the time range, like the source
`lastNotNull` reduce. Other codes keeps requests without a `code` label. The
`interval` variable is a Grafana step, so rates follow the dashboard time
range and the 2xx, 5xx, and other-code titles no longer mention `$interval`.
`topk(15)` is omitted so each chart stays one stable time series.

The node view (15759) lists pods on the selected node. The pod count and the
pod list use the last 5 minutes before the end of the time range, like a
Prometheus instant query, so deleted pods drop out. The overview is one
row of CPU, memory, and pod count, with used, total, and uptime flush
underneath and the pod list beside both rows. Uptime stays a plain duration:
Kibana metric color fills the whole tile, so the source green/yellow/red
value thresholds are not copied. CPU, memory, load,
network, and filesystem charts filter on the selected instance instead of
drawing one series per instance. `percentunit` ratios stay 0–1; panels whose
source unit is already `percent` stay on a 0–100 scale. The instance dropdown
does not apply the source `nodename` regex, so choose the instance that
matches the node. The `resolution` variable is a scrape step; chart buckets
follow the dashboard time range. CPU usage by pod sums cAdvisor
`container_cpu_usage_seconds_total` by pod on the selected node;
`node_cpu_seconds_total` has no pod label; memory usage by pod omits the pod
cgroup the same way. Number of CPU Core Throttled keeps the node_exporter
`node_cpu_core_throttles_total` thermal throttle rate for the selected instance.
The CPU and RAM tiles average 30-minute buckets over the last hour. With no
instance selected, the CPU tile averages every CPU of every instance, so it
stays 0–1.
`node_disk_io_now` is a gauge of in-progress I/O; ES|QL cannot `rate()` a
gauge, so that chart shows the last count by device.

Each pack is registered in `curated_packs/registry.yaml` with a
`gnet_revision` and `dashboard_sha256` — maintainer-verified provenance pins
recording the exact grafana.com revision the pack authors read, re-checkable
with `scripts/verify_curated_pack_pins.py`
(`docs/contributing/dev-commands.md`). These are not enforced against operator
dashboards at migration time: a pristine grafana.com download differs
structurally from any real Grafana-instance import/export, so that comparison
would mismatch on every real migration. A pack silently missing dashboard
content is instead caught per-panel by the dropped-source-metric disclosure
described above.

The console pipeline is **5 stages**, not 7: `[1/5] Extracting dashboards`,
`[2/5] Translating dashboards`, `[3/5] Verification-packet ES|QL validation`,
`[4/5] Writing native Dashboard-as-Code review artifacts`, `[5/5] Generating
report`, followed by an unnumbered `Rollout plan & feature summaries` step. The
old `[4/7] Linting generated dashboard YAML` and `[5/7] Compiling YAML ->
Kibana NDJSON via kb-dashboard-cli` stages were removed.

## Schema Resolution and Field Naming

Grafana dashboards use Prometheus label names (`instance`, `job`, `namespace`)
and metric names (`node_cpu_seconds_total`) that may not match the Elasticsearch
field names in the target cluster. The Grafana adapter uses `SchemaResolver`
and rule packs to bridge this gap — this is the Grafana equivalent of Datadog's
field profiles.

`--field-profile` selects the **planned** target layout. Translation emits field
names for that plan immediately (including offline runs with no `--es-url`).
With `--es-url`, live `_field_caps` **verify** the plan — they do not silently
remap queries to a different detected layout.

> **Breaking change (plan→emit→verify):** Default **`otel`** no longer picks a
> Prometheus namespaced layout from live caps alone. Use **`--field-profile auto
> --es-url`** to infer Fleet typed remote-write, classic Metricbeat nested, or
> native `/_prometheus` layouts, or set **`prometheus_remote_write`** /
> **`prometheus_metrics`** / **`prometheus_native`** explicitly when you know the
> ingest route. Under **`otel`**, `resolve_metric_field()` still field-selects
> `metrics.<name>` when caps advertise that field but not the bare PromQL name
> (OTel Collector / issue #270) — that is not profile remapping. When live caps
> clearly look like a named Prometheus layout while the plan is still `otel`,
> migrate records a warning; emit stays on `otel` (no silent remap).

| Profile | Offline emit | With `--es-url` |
|---|---|---|
| **`otel`** (default) | Bare / OTel-candidate mapping | Verify fields; warn on missing |
| **`prometheus_remote_write`** | `prometheus.<metric>.{counter,value,rate}`, `prometheus.labels.*` | Verify; `profile_mismatch` if caps look like another named layout |
| **`prometheus_metrics`** | `prometheus.metrics.<metric>`, `prometheus.labels.*` | Same mismatch rule (classic Metricbeat `use_types=false`) |
| **`prometheus_native`** | `metrics.<metric>`, `labels.*` | Same mismatch rule |
| **`passthrough`** | Source names verbatim (rule-pack overrides still apply) | Validate bare names when possible; no automatic remapping |
| **`auto`** (Grafana-only) | Rejected without `--es-url` | Detect clear typed / nested / native layout; ambiguous or empty caps → emit as **`otel`** + warn |

Example planned layouts:

| Profile | Metric `http_requests_total` → | Label `service` → |
|---|---|---|
| `prometheus_remote_write` | `prometheus.http_requests_total.counter` / `.value` / `.rate` | `prometheus.labels.service` |
| `prometheus_metrics` | `prometheus.metrics.http_requests_total` | `prometheus.labels.service` |
| `prometheus_native` | `metrics.http_requests_total` | `labels.service` |
| `otel` (default) | `http_requests_total` (pass-through) | exact match → OTel candidate → as-is |
| `passthrough` | `http_requests_total` | `service` |

When `profile_mismatch` is true (planned profile ≠ detected named layout),
translation **keeps the plan**. The flag is recorded on
`required_target_contract.json` for operator visibility; it is not a separate
preflight gate beyond existing missing-field severity.

When live discovery is decisive enough to help but not safe enough to remap
automatically, the CLI now prints operator guidance directly:

- `suggested_field_profile=<profile>` when live caps clearly match another
  named Prometheus layout
- `Next step: ...` with the exact re-run guidance

The same guidance is also recorded under `operator_guidance` in
`required_target_contract.json`.

### How Schema Resolution Works

Within the chosen profile, **labels** resolve through this order:

| Priority | Source | How to configure |
|---|---|---|
| 1 (highest) | Rule-pack `label_rewrites` | `--rules-file custom-pack.yaml` |
| 2 | Exact field match (source-faithful) | target advertises the label as a real field |
| 3 | Profile-namespaced field (`prometheus.labels.<l>` / `labels.<l>`) | chosen `--field-profile` |
| 4 | Live ES `_field_caps` OTel discovery | `--es-url` flag (verify only) |
| 5 | Built-in Prometheus → OTel candidate mappings | always available offline |
| 6 (lowest) | Pass-through (use label as-is) | default fallback |

**Metrics** may also use `--metric-map-file` (shared building block with
Datadog). The file uses a source-neutral top-level `metric_map` mapping. Exact
renames (`source: target` or `{target: ...}`) win over profile/passthrough and
over rule-pack `query.metric_map` entries with the same source metric. Entries
with `transform` or `attribute_filter`, or a non-1 `unit_scale`, are
**class-2**: the target rename applies and emitters honor filter, scale, and
rate-transform semantics in ES|QL (with warnings when counter/gauge kind is
unknown for transform planning).
Author maps for your environment with `--metric-map-file` (and
`obs-migrate metric-map scaffold` to list unmapped sources); the tool does not
ship a dashboard-specific Prom→OTel dictionary or auto-suggest renames.
Preflight
`required_target_contract.json` lists required fields (a worklist, not a full
Prom→OTEL dictionary) and may include `mapped_from` when source ≠ target.
Unmapped Prometheus recording-rule names (colon-separated) are flagged in
panel notes and contract gaps so empty panels are not mistaken for ordinary
rename misses.

`resolve_metric_field()` applies `metric_map` first, then rewrites metric names
per profile, and `is_counter()` resolves counter-vs-gauge
(rule-pack `metric_kinds` → `counter_suffixes` → the field's `time_series_metric`
capability → the profile's counter field) so `rate()`/`irate()` stay correct.

**`metric_map` and native PROMQL do not mix.** Native PROMQL embeds the
*literal* source PromQL text and never calls `resolve_metric_field`. When you
pass `--metric-map-file` and leave `--translation-mode` at `auto`, Grafana
automatically uses ES|QL translation so the map applies — the same operator
path as Datadog. If you force `--translation-mode native` while a map is
loaded, panels that stay on the native path attach a warning
(`metric_map not applied for <metric>: native PROMQL requires literal target
metric names`) and are marked `migrated_with_warnings`.

**Label resolution in native PROMQL (issue #448).** When `--es-url` is set and
discovery succeeds (`discovery_status == ok`), the native PROMQL path now calls
`resolve_label` for every label matcher key and every grouping label — the same
resolution that the ES|QL path has used since issue #163. For example, on an
OTel Collector target (`mapping.mode: otel`, index
`metrics-prometheusreceiver.otel-default`) where Grafana panels use the
Prometheus label `instance`, the emitted matcher becomes
`` `service.instance.id`=~?Node `` and a `| RENAME `service.instance.id` AS
instance` pipe restores the original column name for downstream Lens code.
The `RENAME` covers `by (…)` labels, which are the grouping labels that become
result columns; `without (…)` and the vector-matching modifiers
(`on`/`ignoring`/`group_left`/`group_right`) are resolved in the expression but
produce no column to rename.

Two cases keep bare Prometheus label names, unchanged from previous behaviour:

- **Without `--es-url`**, or when discovery is inconclusive. Offline runs emit
  exactly what they emitted before.
- **On the Prometheus-namespaced layouts** (`prometheus_native`,
  `prometheus_remote_write`, `prometheus_metrics`). There, labels are stored at
  `labels.<name>` / `prometheus.labels.<name>` and the Elasticsearch PROMQL
  command resolves bare matcher and grouping keys against those namespaced
  fields on its own, so rewriting the key is unnecessary — and would pair a
  namespaced label key with a bare metric name. This covers both the profile
  you selected (`--field-profile prometheus_native`, …, or `auto` resolving to
  one of them) **and** a layout that live `_field_caps` detect under the
  default `otel` profile: the plan emits bare/OTel candidate names there (with
  the `live caps look like <layout>` warning), and resolving `instance` to an
  OTel guess the target does not have would degrade every such panel. The same
  condition gates both degrades below.

One asymmetry to be aware of: Elasticsearch's PROMQL command automatically
resolves bare datapoint attributes (labels stored at `attributes.*` in the OTel
model) — bare `device=~"vdb"` works even on an OTel target because `device`
lives at `attributes.device`, and the PROMQL engine resolves `attributes.*`
itself. However, it does **not** resolve `resource.attributes.*`: a bare
`instance` matcher returns zero rows because `service.instance.id` is stored at
`resource.attributes.service.instance.id`, outside the PROMQL engine's
automatic scope. `resolve_label` already knows this distinction; the fix simply
wires its output into the native PROMQL emission.

When a matcher or grouping label resolves to a field that live caps prove
absent, the panel degrades to ES|QL with a note (`Native PROMQL skipped: target
has no field for PromQL label(s) <names>; native matchers/groupings would not
preserve the source series, so the panel migrates via ES|QL`) rather than emitting a silently-dead native
matcher or collapsing a grouping dimension. Multi-metric expressions likewise
degrade when metric-scoped resolution maps the same Prometheus label to
different target fields: choosing either field would silently mis-handle the
other operand. This is **the fourth degrade gate** documented in
`docs/command-contract.md`.

**Migrated alerting rules take the same two decisions.** A rule whose PromQL
hits either case is routed through the ES|QL translator instead of native
PROMQL; when the translator has no form for the expression either, the rule
carries no source-faithful query and is reported as `manual_required` with
`payload_status: blocked_no_source_faithful_query`. A rule has no panel notes
to carry a degrade explanation, so read the rule's payload status rather than
looking for a `Native PROMQL skipped` note. This matters more for rules than
for panels: an alert on a label that resolves to an absent field matches zero
series, and a rule that never fires is a quieter failure than an empty panel.

> **Verify requires live data.** Without `--es-url`, or before telemetry lands,
> per-field status may be `unknown` — the planned layout still drives emitted
> queries. After ingest, rerun with a reachable `--es-url` and confirm
> `field_profile`, `planned_schema_profile`, `detected_schema_profile`,
> `profile_mismatch`, `field_capabilities_discovery`, and resolved target-field
> `status` in `required_target_contract.json`.

> **Important limitation:** Grafana has strong built-in support for
> Prometheus-shaped targets and OTel-style field selection, but it does **not**
> currently ship a built-in `elastic_agent` schema profile for ECS/system-metric
> targets. If your target stores semantically renamed system fields rather than
> Prometheus metric names, expect explicit `--metric-map-file` and/or rule-pack
> overrides.

> **Feasibility is invariant to `--es-url`.** The feasibility verdict answers
> only *was the panel translated successfully?* A panel that translates into
> valid ES|QL but whose source metric or grouping field has not yet been
> ingested is **not** reclassified as `not_feasible` — that is a transient *data
> readiness* condition surfaced as a warning (`... is missing from live schema
> discovery (data readiness, not translation infeasibility)`), owned by the
> telemetry-preparation step. `not_feasible` is reserved for constructs the
> target genuinely cannot express, so pointing the same run at a populated vs.
> empty cluster yields the same per-panel verdict.

Dashboard migration writes `schema_change_report.md` and
`telemetry_contract.json` under `<output-dir>/dashboards/` automatically. Use
the schema report for the per-panel Prometheus source field -> Elastic target
field table, and use `required_target_contract.json` for live field-existence
status.

### Built-in Prometheus → OTel Mappings

When no rule-pack override or live field match is available, the resolver
falls back to these built-in candidate mappings:

| Prometheus label | OTel / Elasticsearch candidates |
|---|---|
| `instance` | `service.instance.id`, `host.name`, `host.ip` |
| `job` | `service.name` |
| `namespace` | `k8s.namespace.name` |
| `pod` | `k8s.pod.name` |
| `container` | `k8s.container.name`, `container.name` |
| `node` | `k8s.node.name`, `host.name` |
| `cluster` | `k8s.cluster.name`, `orchestrator.cluster.name` |
| `hostname` | `host.name`, `nodename` |

When live `_field_caps` are available, the resolver checks which candidate
actually exists in the target cluster and — when a panel or control scopes to a
metric — probes recent (`now-24h`, retrying unfiltered when empty) document
co-occurrence so unrelated streams sharing `metrics-*` do not hijack label
mappings. When `--field-profile` is omitted or `auto`, exact Prometheus label
namespaces (`labels.<l>`, `prometheus.labels.<l>`) outrank collector/host OTel
resource attributes (`service.instance.id`, `host.name`) if both co-occur on the
metric's documents.

Offline, these candidates are guesses. On a Prometheus remote-write target
(ES `/_prometheus` → `metrics-generic.prometheus-default`, which stores
`instance` / `labels.instance`) an offline default run binds `instance` to
`service.instance.id`: breakdowns render one `(null)` series and the Instance
control has no options. The migration summary's `Target binding` line and
`--preflight` action items report
such fields as `guessed` (offline, `--field-profile` omitted) or `missing`
(live caps lack them), and post-upload smoke flags the resulting null or
blank-prefixed composite series and
option-less controls with a proven fix. See
[Target binding](../command-contract.md#target-binding).

### Customizing Field Mapping via Rule Packs

Rule packs provide the Grafana-side equivalent of Datadog custom field
profiles. Under the `query:` section, a rule pack can specify
`label_rewrites` (source spelling → **canonical** label, e.g. `pod_name: pod`),
`label_candidates` to extend the candidate list with OTel/bare spellings
(never `labels.*` / `prometheus.labels.*` — the resolver namespaces those
per `--field-profile`), `source_label_names` (canonical → original source
spelling, used under `--field-profile passthrough`), and `ignored_labels`
to suppress labels that should not appear in target queries. The `controls:`
section can override field names used by Kibana dashboard controls; those
overrides are also canonical (`Deployment: deployment`) unless the value is
a concrete non-canonical field (escape hatch).

Bundled curated packs follow the same contract. Hand-written `esql_query`
strings use `` `{{label:pod}}` `` / `{{control:instance}}` / `{{metric:name:gauge}}`
placeholders so grouping columns, controls, and metrics resolve per profile and
co-occur with the override's own `{{metric:...}}` field when `--es-url` is
configured. `{{metric:name:histogram}}`
is a `PERCENTILE()` operand: it resolves to `TO_TDIGEST(field)` when the target
field is a classic `histogram` and to the bare field otherwise, the same rule
the generic `histogram_quantile` translation uses. `metric_map` targets are
bare logical metric names (see `docs/command-contract.md`). Grafana migrate
exits non-zero if a target already has the active Prometheus profile prefix
(`metrics.*` under `prometheus_native`, and the equivalent for
`prometheus_metrics` / `prometheus_remote_write`). Verify a pack
with `scripts/run_cross_profile_corpus.py` so emitted ES|QL has zero
profile leakage and `prometheus_native` output stays byte-identical.

```yaml
query:
  label_rewrites:
    pod_name: pod
    kubernetes_io_hostname: instance

  source_label_names:
    pod: pod_name
    instance: kubernetes_io_hostname

  label_candidates:
    datname:
      - datname

  ignored_labels:
    - __name__

controls:
  field_overrides:
    Deployment: deployment
    Node: instance
```

Load a rule pack with:

```bash
obs-migrate migrate \
  --source grafana \
  --input-mode files \
  --input-dir infra/grafana/dashboards \
  --output-dir migration_output \
  --rules-file my-rule-pack.yaml \
  --es-url "$ELASTICSEARCH_ENDPOINT" \
  --es-api-key "$KEY"
```

To emit a validated starter rule-pack template:

```bash
.venv/bin/obs-migrate extensions --source grafana --format yaml --template-out custom-rule-pack.yaml
```

### Comparison with Datadog Field Profiles

| Aspect | Grafana (SchemaResolver + rule packs) | Datadog (FieldMapProfile) |
|---|---|---|
| Operator model | Plan with `--field-profile`, then verify with `--es-url` | Same plan→verify model; **no `auto`** |
| Metric name mapping | Planned profile rewrites (`otel`, Fleet remote_write, Metricbeat nested, native, passthrough) | Explicit `metric_map` + automatic dot-to-underscore + optional prefix/suffix |
| Tag / label mapping | `SchemaResolver` with multi-level priority and live verification | `tag_map` dictionary with optional `tag_prefix` fallback |
| Customization | `--metric-map-file` for metric renames; rule-pack YAML (`--rules-file`) for advanced Grafana rules | `--metric-map-file` for metric renames; custom profile YAML (`--field-profile path.yaml`) for advanced Datadog profiles |
| Live field discovery | `--es-url` verifies the plan; does not silently remap | `--es-url` loads `_field_caps` into the profile |
| Built-in defaults | Prometheus → OTel candidate list | Per-profile tag maps (OTel, Prometheus, Elastic Agent) |
| Named profiles | `otel`, `prometheus_remote_write`, `prometheus_metrics`, `prometheus_native`, `passthrough`, `auto` (Grafana-only) | `otel`, `elastic_agent`, `prometheus` (Metricbeat), `prometheus_native` (ES `/_prometheus`), `passthrough`, or YAML path |

### Label Matcher Value Types

A PromQL label matcher value is always a string — `{le="0.5"}`, `{status_code="500"}`
— but the target field has a real type, and ES|QL rejects a cross-family
comparison (`first argument ... is [numeric] so second argument must also be
[numeric]`). With live field caps loaded (`--es-url`), two things happen:

* **Non-`le` labels** whose target field is numeric have the matcher **dropped**,
  and the panel records `Dropped label filters with incompatible target field
  types during migration`. The filter is lost but reported — the query stays
  valid.
* **Histogram `le`** cannot be dropped: the bucket boundary *is* the series
  identity, so `histogram_quantile` would be wrong without it. A numeric `le`
  is therefore compared numerically:

| Target `le` mapping | Matcher | Emitted ES\|QL |
| --- | --- | --- |
| `double` / `long` | `le="0.5"` | `le == 0.5` |
| `double` / `long` | `le="1"` | `le == 1` |
| `double` / `long` | `le!="0.5"` | `(le != 0.5 OR le IS NULL)` |
| `double` / `long` | `le=~"0\.5"` | `TO_STRING(le) RLIKE "0\.5"` |
| `double` / `long` | `le="+Inf"` | `TO_STRING(le) == "+Inf"` |
| `keyword` | `le="1"` | `(le == "1" OR le == "1.0")` |
| unknown (no `--es-url`) | `le="1"` | `(le == "1" OR le == "1.0")` |

A numeric mapping needs no `"1"`/`"1.0"` spelling alternation — `le == 1`
already matches a stored `1.0`. That alternation exists only because string
equality cannot see the two spellings are the same boundary, and it stays for
the keyword exporters (e.g. express-prometheus-middleware) that need it.

`RLIKE` and `LIKE` take a string argument, so a numeric field is cast rather
than compared directly. `+Inf` is a real histogram boundary but not an ES|QL
numeric literal, so it also compares through `TO_STRING(...)`: a numeric field
holds no such value, so no rows can match, but the query stays valid instead of
failing verification.

Residual: an `le` matcher bound to a Grafana template variable (`le="$bucket"`)
still emits `le == ?bucket`, which will fail if the control binds a string
against a numeric field. Literal `le` values — what `histogram_quantile`
dashboards actually use — are covered.

### Grouping Template Variables (Late-Bound `by ($var)`)

Grafana dashboards often expose the grouping dimension as a template variable
(`sum(rate(metric[5m])) by ($grouping)`), so the viewer picks the breakdown at
view time. This is a *late-bound* grouping dimension: the exact field is unknown
at migration time.

- **Pure `by ($var)` → interactive ES|QL field control.** When the target binds
  ES|QL named parameters (`esql_named_param_binding`, probed from `--es-url`) and
  the variable resolves to a set of selectable target fields, the dimension is
  migrated to a Kibana ES|QL identifier/field control (`variable_type: fields`).
  The query emits `STATS ... BY grouping = ??grouping`: the `??grouping`
  identifier binds to the viewer's selection, while the aggregated column keeps
  the **stable alias** `grouping` so the Lens breakdown accessor always resolves
  the same column. The control's `choices` come from the variable's option list
  and its current value becomes the default. For **custom** variables, options
  stay as control choices even when live schema discovery remaps them to a
  profile path that is not present yet (e.g. `exporter` → missing
  `labels.exporter`) — that is data readiness, not an empty choice set.
- **Concrete label alongside the variable → graceful degrade (collision fix).**
  `by (exporter, $grouping)` is **not** turned into a shared field control. One
  Lens XY breakdown accessor cannot safely follow a field control whose choices
  may collide with the concrete grouping column (`exporter`), which produced a
  "Provided column name or index is invalid" render error. Instead the explicit
  `exporter` grouping is kept and the optional `$grouping` selector is dropped
  with a warning, so the panel still renders. Re-add the extra breakdown in
  Kibana if needed.
- **Not feasible (degrade gracefully).** `without ($var)` (ES|QL grouping is
  positive), multiple variables in one clause (a single XY breakdown cannot host
  several field controls), an empty choice set after resolution (e.g. query
  variables whose options cannot be resolved), no
  `esql_named_param_binding` capability, and query shapes that cannot carry the
  identifier (e.g. two-stage counts, binary expressions) all stay
  `not_feasible`. A validator reverts to `not_feasible` if a deferred `??var`
  never reached the emitted query, so a grouping dimension is never silently
  dropped. If another panel uses the same variable as a value parameter
  (`?var`), the late-bound grouping panel also stays `not_feasible`: one
  dashboard control cannot bind the same name as both a value and an identifier,
  so the existing value-bound panel/control is preserved instead.

This is exercised by the late-bound grouping render-audit canary
(`build_late_bound_grouping_canary`) so the interactive control and the
collision degrade are both proven to render in Kibana (see `docs/testing.md`).

### Literal-Valued Template Variables (`textbox` / `constant`)

A `textbox` variable is free-text input and a `constant` variable is a fixed,
always-hidden dashboard value. Neither selects over series: the value is a
literal the dashboard author typed, and Grafana interpolates it into the PromQL
string before Prometheus ever sees the query. The migration does the same, in a
dashboard pre-pass that runs before any translation path
(`_substitute_literal_variable_values`), so
`... >= ($pvc_percent_used_warning_threshold / 100)` with a default of `80`
migrates exactly like `... >= (80 / 100)`.

- **Which values are inlined.** Only values that are themselves valid PromQL
  literals: numbers (`80`, `0.95`, `1e3`), durations (`5m`, `1h30m`), and
  metric/label-name identifiers (`node_cpu_seconds_total`, `job:rate:sum`).
  A regex (`.*`), an alternation, a comma-separated list, a whole
  sub-expression, a PromQL keyword, or a duration Prometheus would reject
  (`1m1h` — compound units must descend) is **not** inlined; placing it safely
  would need a real PromQL parse of the surrounding context. Grafana's
  `${var:format}` modifiers are honored: value-preserving ones (`raw`, `text`,
  `value`) are inlined, quoting/encoding ones (`json`, `singlequote`,
  `percentencode`, `csv`, …) are left alone.
- **The current selection decides.** The value the dashboard renders with
  (`current`) wins, and the declared default (`query`) applies only when there
  is none. A current value that is *present but not a safe literal* is dropped
  rather than replaced by the default — inlining the default would silently
  compute the panel against a number nobody selected. Nothing is inlined then,
  so the guardrail below surfaces the gap instead.
- **Label matchers are deliberately excluded.** `{namespace="$ns"}` keeps the
  ES|QL named-parameter path (`namespace == ?ns` plus a Kibana control), which
  stays *interactive* — strictly better than freezing the filter to one value.
  String literals are skipped for the same reason, in all three PromQL quote
  styles (`"…"`, `'…'`, and raw `` `…` ``): in
  `label_replace(v, "dst", "$1", …)`, `$1` is a regex backreference, not a
  variable.
- **The frozen value is disclosed.** A `textbox` whose value reached a query
  gets a `control_warnings` entry naming the literal, because the viewer can no
  longer change it without editing the panel query. When the same variable also
  drives a label matcher *anywhere in the dashboard* it keeps an interactive
  control there, so the warning additionally says that changing that control no
  longer changes the inlined value as it did in Grafana. Only positions that are
  genuinely parameterized count as still-interactive, tested with the same
  predicate that binds the parameter: a quoted matcher value that is *entirely*
  one variable (regex anchors on `=~` / `!~` aside) and is not a `$__` built-in.
  So a string argument, a backtick-quoted or unquoted value, and a partial value
  such as `job="shard-$n"` never produce that claim. A `constant` is not
  reported: it is not user-changeable in Grafana either, so inlining loses
  nothing.

#### Variables That Cannot Be Inlined Never Ship A Phantom Column

`preprocess_grafana_macros` rewrites any remaining `$var` into the bare PromQL
identifier `label_<var>` so the AST parser still accepts the expression. Most
shapes then drop or block that placeholder, but a variable sitting in a **binary
operand** (`metric_a / metric_b >= ($threshold / 100)`) parses as a genuine
metric selector and used to survive into the emitted ES|QL as the column
`label_<var>` — under the field profile's metric prefix, e.g.
`metrics.label_threshold`. That column can never exist, so the panel uploaded
cleanly and then rendered an Elasticsearch `Unknown column` error tile.

The priority-13 validator `template_variable_placeholder_column_rule` now
reverts such a panel to `not_feasible` with a warning naming the variable, so it
becomes an honest "Manual review required" placeholder instead. Blaming a
variable takes three pieces of evidence, so a target metric genuinely named
`label_...` (kube-state-metrics really does expose some) is never mistaken for a
placeholder:

1. the name appears as a `$var` reference in the **source** PromQL;
2. macro preprocessing *created* an identifier carrying `label_<var>` as a whole
   `:`-delimited segment — its count in the cleaned expression exceeds the count
   in the source, so `foo + label_threshold{job="$threshold"}` (a real metric
   next to a matcher variable) is left alone while `metric:$threshold:rate5m`
   (which becomes the single unresolvable identifier
   `metric:label_threshold:rate5m`) is caught;
3. the **emitted** query *reads from the index* a column that resolves to one of
   those created identifiers, after stripping the field profile's prefix and,
   under `--field-profile prometheus_remote_write`, its `.value` / `.counter` /
   `.rate` suffix. A bound `?param` is a request value, and the target of
   `EVAL x = …` / `STATS x = …` / `RENAME y AS x` is computed rather than looked
   up, so neither counts — but occurrences are judged in query order, so the
   renderer's ordinary `metric = AGG(metric)` shape still reads the index on its
   right-hand side, and a read that precedes a later definition of the same name
   still counts.

The LLM last resort (`--llm-endpoint`) runs *after* the validators, and it is
prompted with the cleaned PromQL where the placeholder already looks like a
field, so a recovered query is re-checked against the same three tests and
refused when it reads the placeholder — the panel stays an honest placeholder
instead of shipping the phantom column through the recovery path.

`--validate` cannot excuse this either: the live-validation self-heal path
(`validation_failure_self_heals`) treats an `Unknown column` whose name derives
from a source template variable as a translation error rather than
not-yet-ingested telemetry, so it is never downgraded from a placeholder to a
`migrated_with_warnings` warning. It recognizes the column under any field
profile, including the `prometheus.<name>.value` shape of
`prometheus_remote_write`. That gate lives in core and cannot inspect the
pre-/post-macro expressions, so it abstains when the source itself already names
`label_<var>` *outside a string literal* — inside one (including an unterminated
one) the name is a matcher value being compared against, not a metric the source
reads, so it does not excuse the phantom. The adapter-side rule above is the
precise check, and only
sources whose translator synthesises the placeholder pass a source expression in
(Grafana does; Datadog has no such convention).

### Template Variables in Metric / Label Names

A Grafana template variable that forms part of the **metric or label name** is
unresolvable at migration time and always degrades to `not_feasible` with a
clear warning — never a silent or garbage query. (A `textbox` or `constant`
variable holding a plain metric name is interpolated first, per the section
above, so these guardrails only see names that are genuinely unknown offline.)
Three forms are caught:

| Form | Example | Guardrail |
|------|---------|-----------|
| Dynamic **function name** | `${metric:value}(series[5m])` | `_TEMPLATE_FUNC_VAR_RE` |
| **Prefix**-glued to identifier | `${prefix:raw}metric_total` | `_PREFIX_GLUED_TEMPLATE_VAR_RE` |
| **Suffix**-glued to identifier | `metric_total${suffix}` | `_GLUED_TEMPLATE_VAR_RE` |

All three are caught by the priority-5 `template_variable_guardrail_rule`
preprocessor, before any ES|QL is rendered, so the result carries an empty
`esql_query` and a warning naming the specific variable (e.g. `$prefix`).
Grafana's own built-in macros (`${__range_s}`, `${__rate_interval}`, …) start
with `__` and are excluded from the prefix-glued check; they are expanded by
`preprocess_grafana_macros` at priority 10.

The prefix-glued check deliberately ignores **templated durations**: in
`metric[${step}m]` (range), `metric[5m:${step}m]` (subquery resolution), and
`metric offset ${off}h` (offset modifier) the variable is a duration, not a
metric or label name, and the surrounding metric is concrete. Matching it here
would emit a misleading "metric or label name is built from a Grafana template
variable" diagnostic that blames the (concrete) metric name. Rather than
special-case where the variable sits, the guardrail **strips range/subquery
selectors and offset values first** (`_RANGE_SELECTOR_RE`, `_OFFSET_MODIFIER_RE`)
and then scans what remains — so a template variable anywhere in an actual
identifier, including a recording-rule name (`${env}:job:rate` **or**
`job:${env}:rate`, whose variable segment follows a colon), still degrades with
the dynamic-name warning, while every duration variable is removed regardless of
its position.

### Chained/Label-Filtered Query Variables And Control Warnings (Issue #269)

Grafana query variables can chain: `label_values(metric{instance="$instance"},
id)` scopes `$id`'s option list to whichever `$instance` is currently
selected.

- **On targets that bind named ES|QL params inside values-query controls, the
  chained scope is preserved.** The migrated `$id` control keeps the source
  dependency by emitting a parameterized populate query, for example
  `... WHERE (?instance == "" OR labels.instance RLIKE ?instance ...)`.
  This was verified against the local Kibana `9.5.0-SNAPSHOT` stack in August
  2026: selecting an upstream control narrowed the downstream control's option
  list at runtime.
- **When that capability is not available, the chained scope still degrades
  loudly rather than silently.** The migrated `$id` control still works and
  still lists real values, but it lists *every* `id` rather than only the ones
  under the selected `$instance`. That degradation is recorded as a
  `MigrationResult.control_warnings` entry, printed under `CONTROL WARNINGS`
  in the CLI summary, included in the Markdown summary warning worklist, and
  recorded per-dashboard in the JSON report, migration manifest, and preflight
  report (`control_warnings`), rather than only being discoverable by reading
  the emitted ES|QL. Unsupported visible `query_result()` variables, textbox
  variables, unresolved fields, incompatible field types, and non-aggregatable
  fields use the same surfaced warning path.
- **Cascade parents are not treated as inert.** A variable such as `$namespace`
  that no panel binds, but that still appears in a dependent control's
  populate query (`?namespace` narrowing `$instance` options), is kept without
  the "renders but changes no panel" warning — selecting it does change the
  downstream dropdown. The inert-control warning still fires when a variable is
  unused by both panels and other controls.
- **A control whose target field is absent is kept with a data-readiness
  warning.** When live schema discovery (`--es-url`) positively confirms a
  variable's resolved field doesn't exist on the target, the control remains
  in the dashboard so offline and live migrations have the same structure,
  any panel `?var` binding remains valid, and the dropdown can self-heal once
  telemetry containing the field arrives. Its option list may be empty until
  then, so a matching `control_warnings` entry explains the data-readiness
  gap. Controls have no `PanelResult`-style per-item tracking of their own, so
  `control_warnings` is dashboard-scoped rather than per-control.

### Interval, Custom, And Other Non-Query Variables (Issue #356)

Grafana `interval` variables (a dropdown of durations, e.g. `20s,1m,5m`) have
no Kibana control equivalent and are intentionally skipped by
`interval_variable_rule` — Kibana's time picker controls the *displayed*
range, which is the variable's most common use. `custom` variables (a static
comma-separated value list) are also skipped by default; if one is referenced
as `$var`/`?var` inside a panel query, `_ensure_param_controls` (issue #131)
synthesizes a binding control after translation, but a `custom` variable never
referenced that way has nothing to bind.

Neither skip is safe when the variable is doing more than that. Dashboard
9852's `RateInterval` is the sharp counter-example: 16 targets use it as the
**rate window** (`rate(node_disk_written_bytes_total[$RateInterval])`), which
has nothing to do with the time picker — Grafana keeps the rate window fixed
at, e.g., `1m` regardless of the displayed range so the line stays smooth. A
duration variable used this way, or any other variable type that ends up with
no control *and* no `?var` binding, is not equivalent to "handled by the time
picker" — it silently hands control of the window to a translator-chosen
substitute. ES|QL panels pick a `TBUCKET` bucket-width; native PROMQL panels
typically inline a fixed range (dashboard 9852's disk panels become
`rate(...[5m])` even when Grafana's current `RateInterval` was `1m`). Neither
tracks the source value, and either can differ from it in either direction.

`translate_dashboard` therefore runs one disclosure pass after every control
has been synthesized (variable translation, `_ensure_param_controls`,
late-bound group controls, `?var` retargeting): for every templating-list
variable that is not bound to a control — checking both the ES|QL
`variable_name` key and the classic options/range `_source_variable_name` key
(a classic control never sets `variable_name`, so looking at that key alone
would falsely flag a working dropdown as dropped) — it checks whether any
panel's *original* PromQL `expr` still references `$var` / `${var}`. If so, it
appends a `control_warnings` entry naming the variable, so the loss is printed
under `CONTROL WARNINGS` and recorded in the JSON report / migration manifest
/ preflight report, matching every other control degradation on this page.
`interval` variables get a specific message calling out both the ES|QL
`TBUCKET` substitute and the native PROMQL fixed-range inline; every other
type gets a generic "referenced but dropped" message. A variable that is
genuinely unused by every panel is never warned about — there is nothing lost
to disclose. This is disclosure only: the variable is not migrated into a
working control (that would require parameterizing the ES|QL duration literal,
which is unverified and out of scope for this fix).

### Variable Label Filters (`metric{label="$var"}` → `?var`)

When a dashboard's templating list defines named variables used in PromQL label
matchers, dashboard translation enables ES|QL named-parameter binding for that
pass (unless a live `--es-url` probe already recorded that the cluster cannot
bind). Matchers become `WHERE field == ?var` / `RLIKE ?var`, and
`_ensure_param_controls` synthesizes a binding control for every emitted
parameter (issue #131 / #132).

- Offline single-panel translation without templating still drops `$var`
  matchers and warns — that path has no controls to bind.
- A literal match-all regex matcher (`{hpa=~".*"}`) is not a variable. It also
  matches series where the label is absent, so omitting it changes nothing and
  it no longer raises *Dropped variable-driven label filters during migration*
  (issue #375) — that warning had pointed operators at a filter loss that never
  happened.
- A verified-unsupported probe state is never overridden: no unbound `?var` is
  uploaded.
- Native `PROMQL` is preferred for control-bound label matchers by default
  (no `--kibana-url`, or an inconclusive Kibana version probe), matching the
  offline native-PROMQL posture. Panels that still cannot stay native fall
  through to ES|QL via the existing translator / live-validator gates.
  When `--kibana-url` reports Kibana 9.5+, control binding is confirmed
  (elastic/kibana#271244). A verified Kibana older than 9.5 (for example 9.4)
  forces the ES|QL `RLIKE ?var` path as a safety net — the supported product
  floor remains Kibana 9.5+ (`minimum_kibana_version: 9.5.0`).

Exercised by `build_label_matcher_param_canary` (also uploaded by
`scripts/run_render_audit_local.sh`).

### Regular Controls vs. Variable (ES|QL) Controls (Issue #312)

Kibana has two dashboard control shapes, and a migrated Grafana template
variable becomes one or the other by a single deterministic rule — whether the
target can **bind ES|QL named parameters** for that migration pass:

- **Variable (ES|QL) control** (`type: esql`, `variable_type: values`) — emitted
  when named-parameter binding is available. Panel `$var` label matchers are
  rewritten to native ES|QL parameters (`WHERE field == ?var` / `RLIKE ?var`),
  so the control must *define* that parameter. Because a dashboard's templating
  list enables binding for the pass (see *Variable Label Filters* above, unless
  a live `--es-url` probe recorded the cluster cannot bind), **every** variable
  on a templated dashboard — including ones no panel references — becomes a
  variable control. This keeps all variables the same shape (a dashboard does
  not end up with one regular control and one variable control) and preserves
  Grafana parity for unused variables instead of quietly downgrading them.
- **Regular options/range control** (`type: options` / `type: range`, backed by
  a `field` + `data_view`) — emitted only when the target cannot bind ES|QL
  parameters at all. Then `$var` matchers are dropped-and-warned (no `?var` to
  bind), so a generic data-view control is the faithful shape and, again, every
  variable uses it consistently.

The split is therefore *per target capability*, never per individual variable.

**Multi-select.** A Grafana `multi: true` variable stays multi-select in
Kibana. Scalar `== ?var` / `RLIKE ?var` cannot bind an array, so the matcher is
emitted as `MV_CONTAINS(TO_STRING(?var), ".*") OR MV_CONTAINS(TO_STRING(?var), field)`
with `single_select: false`. The `".*"` sentinel preserves Grafana's All option.
`TO_STRING` (issue #353) keeps that guardrail type-safe: Elasticsearch infers
the bound parameter's type from the JSON values Kibana sends, so numeric-looking
options (CPU indices, ports, PIDs) can arrive as an integer array and fail
compile-time type verification against the keyword sentinel/field. Some Kibana
builds still send those options as keyword strings (`["0","1"]`); `TO_STRING` on
an already-keyword value is a no-op, so the wrap is unconditional. Matching is
exact rather than regex (`RLIKE` rejects a computed pattern). Regular options
controls, which do not bind an ES|QL parameter, keep the source `multi` flag.

**Value-list filters.** A `label_values(metric{device!="nbd1"}, device)`
variable restricts its option list to series matching the selector. The
migrated ES|QL values control preserves those *literal* matchers as extra
`WHERE` predicates (`... AND device != "nbd1"`), so excluded values (`nbd1`) do
not appear in the dropdown. Supported operators map as `=`/`!=` →
`==`/`!=` and `=~`/`!~` → `RLIKE`/`NOT RLIKE`. Selector matchers that reference
*another* template variable (`{instance="$instance"}`) are the chained-scope
case above (issue #269): on param-capable targets they stay as `?var`
predicates inside the control query; otherwise they cannot be expressed as a
fixed predicate and are surfaced as a `control_warnings` degradation instead.

## Command Coverage

Grafana command examples and the canonical shared migration contract are
centralized in `docs/command-contract.md` to avoid duplication and stale
snippets.

Use that doc for:
- dedicated Grafana migration flows (`grafana-migrate`)
- unified `obs-migrate migrate --source grafana`
- the asset scope contract (`--assets {dashboards,alerts,all}` plus the
  deprecated `--fetch-alerts` alias)
- integrated `--smoke`, `--browser-audit`, and `--capture-screenshots` migration flows
- extension catalog commands
- standalone post-upload smoke validation commands

## Dashboard and Panel Time State

- The source dashboard's own time window (`dashboard.time.{from,to}`) and
  auto-refresh (`dashboard.refresh`) are normalized onto `DashboardIR.time_range`
  / `.refresh_interval` and carried straight through to the Dashboards API's
  own `time_range: {from, to, mode}` / `refresh_interval: {pause, value}`
  fields -- not through the deprecated kb-dashboard-core YAML shape, which has
  no slot for `refresh_interval` at all and no `mode` on `time_range`. A
  relative bound (`now-6h`, `now/d`) passes through unchanged as Elasticsearch
  date math; an absolute bound (epoch milliseconds, 13+ digits) converts to
  ISO 8601. A bare shorter all-digit string (e.g. epoch seconds) is refused
  rather than misread as milliseconds. Kibana only restores a window when
  both `from` and `to` are present, so a one-sided source range is dropped
  with a warning instead of being emitted and then flagged lossy on upload.
  `dashboard.refresh` (e.g. `"30s"`) converts to milliseconds; an explicit
  off (`refresh: false`, `""`, or `null`) emits `{pause: true, value: 0}` so
  the author's "do not auto-refresh" intent survives a target Kibana whose
  own default may auto-refresh. A missing `refresh` key leaves
  `refresh_interval` unset so Kibana keeps its default. An unrecognized
  `from`/`to`/`refresh` value is dropped with a `control_warnings` entry
  instead of shipping something the API would reject.
- A panel's "Override relative time" (`timeFrom`, e.g. `"6h"`) becomes that
  panel's own `esql.time_range` -- Kibana's per-panel `time_range` override,
  applied uniformly across every ES|QL chart type. `timeShift` (a "compare to
  last week"-style window shift) has no Dashboards API equivalent -- the API's
  panel `time_range` is an absolute override, not a shift -- so it degrades
  gracefully to a migration-report warning instead of emitting a `time_range`
  that would silently show the wrong window. Setting both on the same panel
  keeps the `timeFrom` override and still warns about the dropped `timeShift`.

## Grafana-Specific Notes

- `--assets {dashboards,alerts,all}` is the canonical selector on both the
  dedicated and unified migration surfaces. `--fetch-alerts` remains only as a
  deprecated compatibility alias. Using the alias always emits a deprecation
  warning; if the requested asset selection is `dashboards`, including explicit
  `--assets dashboards`, runtime normalization upgrades the run to `--assets all`.
- Dashboard artifacts are written under `<output-dir>/dashboards`; alert
  artifacts are written under `<output-dir>/alerts`.
- Panels that Grafana saved as repeat clones (`repeatPanelId` pointing at a
  panel with `repeat`) are not migrated. Grafana discards and rebuilds those
  clones on load, so the migration works from the repeat template: it fans the
  template out per value when the variable's values are known, and otherwise
  keeps the single template panel with a warning. Clones inside repeated rows
  are kept.
- Native PromQL is the preferred, highest-fidelity target. When
  `--es-url` reaches a target *confirmed* to lack ES|QL `PROMQL` support, the
  run downgrades to ES|QL translation; an inconclusive probe keeps native PromQL
  and warns. `--translation-mode {auto,native,esql}` can override the automatic
  decision when an operator needs to request native PROMQL where supported or
  disable native PROMQL and force ES|QL translation.
- **Element-wise arithmetic between different metric names uses ES|QL, not
  native PromQL.** Elasticsearch's `PROMQL` command includes the metric name in
  the implicit vector-matching key, so `A / B` over two different metrics never
  matches and returns no rows, where Prometheus aligns the operands on their
  shared labels. Panels of that shape are therefore translated to the ES|QL
  per-key form (`STATS a = …, b = … BY <labels>, TBUCKET | EVAL result = a / b`)
  and reported as **migrated with warnings**, carrying the same-bucket
  approximation warning plus a panel note naming the reason. Without a
  `legendFormat` / `by()` the fallback is a bucket-level ratio of aggregates,
  not a per-series join. This covers the operands wrapped in a function too —
  `rate(A[5m]) / rate(B[5m])` keeps the metric name on this target even though
  Prometheus drops it. Ratios whose operands are *aggregated* (`sum(A) / sum(B)`,
  `avg by (ns) (A) / avg by (ns) (B)`), mixed aggregation against a bare metric
  (`sum(A) / B`, which Elasticsearch rejects with a 400 rather than returning
  empty), ratios of the *same* metric under two selectors
  (`rate(http_requests_total{code=~"5.."}[5m]) / rate(http_requests_total[5m])`)
  and vector-times-scalar arithmetic (`A * 100`) are unaffected and stay
  native — aggregation drops the metric name, so those operands still match.
  Alert rules of the same distinct-metric shape stay automated through ES|QL
  when the translator can emit a query; untranslatable functions (`changes()`,
  `absent()`, `predict_linear()`) and control-bound matchers
  (`{namespace=~"$namespace"}`, which an alert has nothing to bind) go
  `manual_required` rather than advertising a query-less rule. `{__name__=~"..."}`
  is a loud 400 on this target ("regex label selectors on __name__ are not
  supported") and is left on the native path for that reason; exact
  `{__name__="A"} / B` is detected and rerouted.
- **PromQL `#` comments are removed before anything reads the expression.** A
  comment runs to the end of its line, and both translation paths collapse
  whitespace, so comments are stripped first, while that extent is still exact.
  Otherwise a comment swallowed the rest of the expression and the truncated
  text became the emitted query — Kibana reported "Couldn't parse Elasticsearch
  ES|QL query" on a panel the run had scored as migrated. A `#` inside a string
  literal is a label value, not a comment, and is preserved in all three PromQL
  string forms (`"…"`, `'…'`, and backquoted `` `…` ``). Comment text never
  decides routing either: prose mentioning `or`, `topk(` or
  `histogram_quantile(` no longer disqualifies a panel from the native path, and
  a comment can no longer hide a distinct-metric ratio from the vector-matching
  rule above. A comment *inside* an otherwise native-eligible expression is
  likewise not a reason to decline it: a comment between `on`/`ignoring` and its
  label list is removed before the shape check runs, so the expression takes the
  same routing decision as its comment-free spelling and still reaches the native
  `PROMQL` path on a capable target — the requirement is that the matcher is
  *seen*, not that it is refused. An expression that is nothing but comments has
  no query to emit and is reported `not_feasible` rather than shipping an empty
  selector.
- **Range-vector windows and counter typing.** Passing `--es-url` adds
  validation and schema discovery; it does not change which translation strategy
  a range-vector panel gets. `rate()` / `irate()` / `increase()` stay on the
  native `PROMQL` path with their `[window]` intact even when the target types
  the metric as a gauge, because only the rule pack's
  `metric_kinds: <metric>: gauge` pin selects the ES|QL gauge analogue
  (`AVG_OVER_TIME` / `MAX_OVER_TIME`). A metric the target types as a gauge
  keeps native translation. On Elasticsearch before 9.6 (or when the version
  cannot be read, as on Serverless) it is reported as **migrated with warnings**
  with a panel note: those versions evaluate a gauge rate only while the lookback
  window stays large relative to the dashboard range's bucket step, so such a
  panel renders at narrow dashboard ranges and errors at wider ones until the
  ingest mapping types the field as a counter. A `metric_kinds: counter` pin
  (curated packs pin many exporter counters) does not suppress the note, because
  it describes the source, not what the target stores. Verify those panels at the
  ranges the dashboard is actually used at; a correctly counter-typed field
  renders at every range and stays clean. Elasticsearch 9.6 and later evaluate
  these gauge rates at every range, so no note is added there.
- On the ES|QL path (`--translation-mode esql`, or a target without the `PROMQL`
  command) `RATE` / `IRATE` / `INCREASE` are computed over the query's time
  bucket, so the source `[window]` is deliberately dropped — carrying a fixed
  window alongside an adaptive `TBUCKET` over-reads by several times as the
  dashboard range grows. How long a window survives depends on the bucket the
  panel actually gets. With the adaptive bucket used for dashboard panels,
  windows an ordinary view can reproduce are translated silently and a longer
  authored window (over an hour, e.g. `[1d]`, `[1w]`, `[1h30m]`, `[7200]`) is
  reported as a semantic loss, because panels differing only by such a window
  collapse into the same query. With a fixed bucket — an explicit Grafana panel
  `interval`, or a rule pack setting `ts_bucket` — the exact width is known, so
  any lookback longer than the bucket is reported (a `[1h]` window on a `5m`
  interval really does become a 5-minute rate). Step macros (`$__rate_interval`,
  `$__interval`) already meant "follow the view", so they stay silent, but the
  `$__range` family is the whole view rather than a step and is always reported.
  `avg_over_time` and the rest of the `*_OVER_TIME` family take their window as a
  genuine lookback and keep it.
- `--source api` (or unified `--input-mode api`) pulls dashboard documents over
  HTTP basic auth. Connection details are **flag-first with env fallback**:
  `--grafana-url` / `--grafana-user` / `--grafana-pass` default to `GRAFANA_URL`
  / `GRAFANA_USER` / `GRAFANA_PASS`; `--grafana-token` (env `GRAFANA_TOKEN`) is
  the bearer-token alternative.
- `--ca-cert <path>` (env `OBS_MIGRATE_CA_CERT`) and `--insecure` (env
  `OBS_MIGRATE_INSECURE`) control TLS verification for all outbound connections
  (Grafana, Elasticsearch, Kibana, and the Node upload step). Prefer `--ca-cert`
  for private CAs; `--insecure` disables verification for testing only.
- `--dataset-filter` and `--logs-dataset-filter` control the emitted dashboard
  filters when you need non-default dataset wiring.
- All 10 standard Grafana threshold operators are supported when translating a
  single-condition threshold alert: `gt` (Is above), `lt` (Is below), `eq` (Is
  equal to), `ne` (Is not equal to), `gte` (Is above or equal to), `lte` (Is
  below or equal to), `within_range` / `outside_range` (exclusive bounds), and
  `within_range_included` / `outside_range_included` (inclusive bounds). The
  emitted ES|QL `WHERE` clause fires on exactly the same values as the Grafana
  source, preserving the exclusive-vs-inclusive range distinction.
- `--create-alert-rules` runs after an alert-capable asset selection and writes
  `<output-dir>/alerts/alert_rule_upload_results.json`. If it was requested but
  no rules were created (no `--kibana-api-key`, unreachable alerting preflight)
  the run exits non-zero and records the reason under `alerts.rule_creation` in
  `run_summary.json`; a missing `--kibana-url` or non-alert `--assets` is
  rejected up front with exit `2`. Created rules are disabled, have empty
  `actions` (Grafana notification policies are not mapped to Kibana connectors;
  tagged `obs-migration-no-actions`), and a second run skips existing
  `[migrated]` names instead of duplicating them.
- LogQL / Loki unified alerts are always `manual_required`, even when the same
  LogQL expression translates as a dashboard panel. Alert evaluation, reduce,
  and threshold mapping stay on a higher confidence bar than panel translation;
  the mapping `payload_status_reason` says so explicitly.
- `--rules-file` / `--plugin` extend deterministic translation without editing
  core code.
- `--preflight`, `--polish-metadata`, and `--review-explanations` remain
  Grafana-specific workflow helpers; use the canonical command doc for the
  audited CLI surfaces around upload, smoke, and shared target management.
- Dashboard-level `links[]` of type `"link"` (a concrete external URL) are
  synthesized into a real native Kibana `links` panel appended at the end of
  the dashboard (see `docs/targets/kibana.md#links-and-image-panels`).
  Tag-driven `type: "dashboards"` links, relative URLs, and URLs containing
  inline Grafana variables have no safely resolvable destination at translation
  time and are only surfaced as manual-navigation notes in the migration
  report. External links that request `includeVars` or `keepTime` are emitted
  with a migration warning because Kibana links panels cannot append Grafana
  variables or inherit the dashboard time range automatically. The `dashlist`
  *panel* type (a dynamic, search-driven widget with no fixed link list) is
  unaffected and still skipped -- see `GRAFANA_SKIPPED_PANEL_TYPES`.

For overlay-driven authoring before exporting YAML, a matching starter CUE file
is available at `examples/cue/grafana-rule-pack.cue`.

## Current Boundaries

- `topk(k, expr)` and `bottomk(k, expr)` have two translation modes. Non-XY targets (for example `barchart`, `stat`, table-like snapshots) translate to an ES|QL `SORT value DESC/ASC | LIMIT k` over the latest bucket per group. XY targets (`graph`, `timeseries`, `trend`) keep the full time-series breakdown instead, because ES|QL has no subquery form that can both preserve time buckets and rank groups across the whole window; those panels therefore warn that all series are shown and the top-N filter is only approximated. Ungrouped forms still collapse to a single-series ranking with a `preferred_group_labels` hint. When a `drop_rate` metric_map entry remaps the inner metric to a gauge, both `topk`/`bottomk` and scaled-rate expressions (`sum(rate(...)) * scalar`) switch to `FROM` source automatically — using `TS` source on a gauge field would query the wrong index and inflate averages.
- Nested aggregations (`max(sum by (ns) (metric))`, `quantile(0.99, sum(metric) by (instance))`) lower to a two-stage `STATS`: the inner aggregation groups by the time bucket plus the inner `by()` labels, and the outer aggregation collapses that intermediate column per bucket. Because the inner aggregation is evaluated per instant in PromQL, the time bucket is part of the inner grouping even on a scalar panel, and a scalar panel then reduces the per-bucket series through the shared summary collapse rather than with the outer aggregation — collapsing with the outer aggregation reported the window's extreme instead of the panel's current value. As on every other summary path, that collapse honours the panel's declared `reduceOptions.calcs` for `lastNotNull`/`last` (Grafana's default for stat/gauge/bargauge), `mean`/`avg` and `min`, and falls back to `max` for any other reducer. Source selection follows the same policy as the single-level `sum(metric)` form: counter-typed metrics use `TS` + `LAST_OVER_TIME` (issue #380, because ES|QL rejects `SUM`/`AVG`/`MIN`/`MAX`/`PERCENTILE` directly on `counter_long` / `counter_double`), and gauges use `TS` when they are provably (or, per `assume_tsds_gauges`, presumably) TSDS gauges, since `FROM` would aggregate every per-sample document in a bucket. When the metric kind cannot be verified (no reachable `--es-url` and no rule-pack `metric_kinds` pin) the query is still emitted, with the same counter-typing warning the single-level path uses. The inner `count` variant (`max(count by (ns) (metric))`) counts documents rather than series and keeps its existing approximation.
- Some PromQL families still degrade to `not_feasible` or manual review, especially subqueries, `count_values`, known-wrong histogram field types (for example `aggregate_metric_double`), generic `sum(A/B)` that is not a `_sum`/`_count` pair, `__name__` introspection, and multi-branch join/or cases that cannot fuse.
- `histogram_quantile` translates to ES|QL `PERCENTILE()` for both the common `sum(rate(bucket[w])) by (le)` shape and the bare `rate(bucket[w])` shape (no outer aggregation — `rate()` preserves `le` implicitly). An outer aggregation that explicitly drops `le` — e.g. `sum by (instance) (rate(bucket[w]))` — stays `not_feasible` because the bucket boundaries are destroyed. The target field must be a histogram or exponential_histogram; unknown types assume exponential_histogram and warn. When field caps prove the base field is absent and the `*_bucket` series is an ordinary counter, the panel is `not_feasible` instead of `PERCENTILE()` — classic Prometheus buckets are not an Elasticsearch histogram. Prefer ES ≥ 9.5 native `histogram_quantile` when available; `PERCENTILE` is approximate (t-digest).
- Explicit vector matching (`on(...)`, `ignoring(...)`, `group_left`, `group_right`) reaches the native `PROMQL` path only when **both** halves of the decision agree, and otherwise keeps the ES|QL translation described in the next bullet. (1) The target must evaluate it: Elasticsearch gained it on Serverless and Stack 9.6 (elastic/elasticsearch#155634), and migration probes for it rather than reading `version.number` so Serverless is detected correctly. The probe fails closed — an older stack, an auth error, or an unreachable cluster all keep ES|QL — and its verdict is reported as `PROMQL vector matching (on/ignoring/group_*)` under `Target PromQL profile`. (2) The operand shapes must be plannable: Elasticsearch only matches operands whose label set it can determine statically, so **both sides must be aggregations** — `sum by (instance) (...)`, or a bare `sum(...)`/`avg(...)` whose result has no labels — optionally wrapped in functions or arithmetic (`abs(sum by (d) (A))`, `histogram_quantile(0.9, sum by (d,le) (A))`, `sum by (d) (A) * 1`), or `vector(n)`. A raw selector, a `rate()`/`*_over_time()` over one, and `without (...)` are all indeterminate; matching against them fails analysis with `vector matching requires operands with concrete label sets`, which in Kibana is a hard panel error rather than an empty result — so `node_hwmon_temp_celsius * on(chip) group_left(chip_name) node_hwmon_chip_names` stays on ES|QL even on 9.6. Panels that stay on ES|QL say which half declined in their notes. `or` / `and` / `unless` combined with `on`/`ignoring` are never emitted natively (elasticsearch#158181). Panels that do go native record `minimum_kibana_version: 9.6.0`, because the artifact is portable and the emitted query needs a 9.6 target.
- Label-enrichment info-metric joins (`metric * on(k) group_left(extra_labels) metric_info`) whose outer `by()` references the enrichment labels are now feasible for `*_info` metrics: the join is dropped and the outer aggregation runs directly on the primary metric with the enrichment labels as additional `BY` dimensions. A schema-check warning is added when the dimensions cannot be confirmed from live field capabilities. This ES|QL path is what a matched expression falls back to when either vector-matching condition above is unmet.
- `label_join(v, dst, separator, src1, src2, ...)` translates to a post-`STATS` `| EVAL dst = CONCAT(src1, "separator", src2, ...)` when all source labels appear in the inner expression's `by()` clause. If any source label is absent from the `by()` clause, the panel stays `not_feasible` (the column would not exist in the `STATS` output and `CONCAT` cannot reference it).
- `label_replace(v, dst, replacement, src, regex)` follows the same rule when the replacement references the source label (a `$1`-style capture): the post-`STATS` `| EVAL`/`| GROK` can only read `src` if the inner expression's result still carries it, so forms that aggregate it away stay `not_feasible` rather than emitting a query that fails on an unknown column. This includes nested aggregations, whose grouping comes from the source's own `by()` clauses (issue #382) and whose outer `STATS` drops the inner grouping regardless — `label_replace(max(sum by (namespace) (m)), "ns", "$1", "namespace", "(.*)")` is not feasible even though `namespace` appears in an inner `by()`. Forms that read no source column are unaffected: a literal replacement emits `EVAL dst = "literal"`, and an identity copy (`dst` resolving to the same target field as `src`) emits nothing at all.
- Histogram mean idioms `sum(increase|rate(m_sum) / increase|rate(m_count))` approximate as a ratio of aggregates (`sum(m_sum)/sum(m_count)`) with an explicit warning; unrelated per-element ratios stay `not_feasible`.
- An aggregation **wrapping** a binary operator (`agg(A op B)`) is only feasible when a rewrite can prove the operator survives, because PromQL evaluates `A op B` per matching series pair — matching on the operands' full label set — before the aggregation reduces the survivors, and ES|QL has no equivalent stage. The rewrites are: `sum(A ± B)` push-down (`sum` is linear), scalar hoisting (`max(A * 8)`, `avg(A / 100)`), the histogram mean idiom above, and the co-located per-document renderer (`count(A + B)` → `COUNT((A + B))`, for `+ - * /` over operands that share a label set). When live field co-occurrence proves those operands never share a document (Prometheus remote_write and similar one-sample-per-document layouts), the same shape is instead rendered as independent same-bucket `STATS` aggregations combined with `EVAL`, then the outer aggregation — per-document `WHERE A AND B` would match no rows and ship an empty panel. Offline, or when co-occurrence is unknown, the per-document renderer is kept. Everything else stays `not_feasible` with a warning naming the operator and the aggregation: set operators `and` / `unless` (`count(A and B >= threshold)` — issue #377), comparisons between two series (`count(A < B)`; compare against a scalar threshold instead), and arithmetic the renderer does not cover (`%`, `^`, `atan2`, or operands that carry their own `by()` reduction). The refusal is an allowlist of operators that are handed on rather than a list of operators that are refused, so an operator nobody enumerated fails closed instead of silently reaching the fallback. Previously these fell through to the generic single-metric fallback, which rebuilt `agg(<first metric>)` and shipped a plausible but wrong number as `migrated_with_warnings`.
- A comparison operator (`==`, `!=`, `>`, `<`, `>=`, `<=`) is a **filter**, not arithmetic, and translates by which form it takes. Against a scalar threshold it becomes a `| WHERE` clause, before the `STATS` when an aggregation wraps it (`sum(phase == 1)`) and after it otherwise (`node_load1 > 0.5`). Between two vectors it becomes `| EVAL computed_value = CASE(<lhs> <op> <rhs>, <value>, NULL)` plus `| WHERE computed_value IS NOT NULL`, so the elements that satisfy it keep the *vector* operand's own value (the left one, or the right one when the scalar is on the left) and the rest are dropped, as PromQL does. Previously this emitted `(<lhs> <op> <rhs>)`, labelling every series `true`/`false` instead of filtering (issue #375). The explicit `bool` modifier asks for the opposite and still renders `CASE(cond, 1, 0)`, NULL-guarded to `CASE(cond, 1, NULL)` when the indicator is a divisor. When a `bool` comparison's own operand is a bare comparison (`(a > b) > bool 0`), the indicator is guarded on that operand too: the inner filter leaves NULL for an element it dropped, and a NULL condition would otherwise fall through to `CASE`'s default and report it as a real `0`. A `0` that came from a *surviving* element is still reported. When both operands are filters the guard requires both to have survived, and the same drop carries through when such an indicator is used as a divisor. The residual approximation is the same one the same-bucket arithmetic caveat already names: PromQL matches operands on their full label set per instant, ES|QL per shared time bucket and surviving `BY` dimensions, so a panel whose series collapsed to one line compares two aggregates rather than per-series pairs. An aggregation *wrapping* a two-series comparison (`count(A < B)`) stays `not_feasible` — see the bullet above.
- `agg(A or B)` is decided one stage later, during classification, because `or` carries two reductions that need live field capabilities the parser does not have: the same-metric range-window fallback (`max_over_time(M[$interval]) or max_over_time(M[5m])`, `rate(M[$interval]) or irate(M[5m])`) and the drop of an operand whose metric is **provably absent** from the target. When either reduction elects a single surviving operand the panel translates as before, and the dropped operand is now named in a warning — the same disclosure the bare (unaggregated) chain already emitted. When neither applies, the panel is `not_feasible` (issue #434). `or` is a set *union*, so an aggregation cannot be distributed over it (`agg(A or B)` is not `agg(A) or agg(B)`), which is why the `COALESCE` / unified `WHERE ... OR` rewrites that keep both operands in the bare form are unavailable under an aggregation. Before this, `count(node_a or node_b)` emitted `COUNT(node_a)` as clean `migrated` with no warning at all, while the bare `node_a or node_b` kept both operands — the wrapper inverted the verdict on the same expression. The refusal covers `by()` grouping, longer `or` chains, every outer aggregation, enclosing wrappers such as `clamp_max(...)`, nested aggregations (`sum(count(A or B))`, `max(sum(A or B))`), `label_replace`/`label_join` around an inner union, comparisons against a scalar (`avg(A or B) > 5`), and `topk`/`bottomk` over a union (`topk(3, A or B)`). Offline (no `--es-url` / no reachable field capabilities) nothing is disprovable, so a cross-metric fallback chain refuses rather than silently reporting only its left operand; re-run with target field capabilities reachable to let the absent-operand reduction apply.
- Multi-target XY panels fuse when series share a compatible ES|QL shape. Summary panels (`stat` / `singlestat` / `gauge` / `bargauge` / table) use the same compatibility group and approximate multi-series stats as a summary table when needed. Grouping mismatches where a bare aggregation (no `by()`, e.g. `min`/`avg`/`max`/`sum`) shares its metric field with a grouped sibling target — the disk-graphs "IO Wait per core" Min/Avg/Max-over-CPUs shape (issue #355) — render as two separate ES|QL layers instead of unioning the `BY` fields: one layer keeps the grouped target's own dimensions, the other re-aggregates the bare target across every group (time-bucket only), matching what Grafana always draws as a single cross-series line. When the bare target instead broadcasts an *unrelated* metric alongside a grouped breakdown (e.g. QoS `by (qos_class)` + an ungrouped fleet-wide total) there is no shared per-series computation to split out, so that target's `BY` fields still union with the grouped target's, but the warning now names the changed semantics (which series is affected, the fields it is now grouped by) instead of only describing the mechanism; an unrelated bare target sharing the panel does not disable the split for the pair that *does* share a metric. A lone bare target with no Min/Avg/Max siblings still gets its own summary layer, aliased to its own `legendFormat` text (not the raw metric field name); the same split applies within a data stream even when another fused target lands on a different index partition. Divergent label filters on otherwise identical measures CASE-inline into the shared `STATS` (including window-less `LAST_OVER_TIME`, used by Express-style status-class counters). `legendFormat` `{{label}}` placeholders on `rate`/`irate`/`increase` (and other TS paths covered by issue #99) are display hints — they become series aliases, not `BY` dimensions — so overlays like Redis in/out rates can share one panel. When fused targets carry *different* multi-placeholder `legendFormat` templates (issue #354), the composite `EVAL legend` expression is suppressed so the `STATS` column name carries series identity instead of mislabelling every series with the first target's literal text; targets whose templates agree, or that use only a single placeholder, are unaffected. Targets that remain incompatible (Windows vs Linux metrics, complex `or`/`label_replace` trees) still keep the largest compatible group and warn; Windows-specific drop wording only applies when every dropped target is a `windows_*` metric.
- Grafana **stat/gauge tiles are one-per-series** (a status grid). Translation preserves the source PromQL expression's grouping and cardinality rather than inferring `BY` dimensions from `legendFormat` text alone. An ungrouped `up` (or similar) that Grafana would still fan out per scrape target is migrated **with a warning**; outer aggregations such as `sum(rate(...))` stay scalars even when the legend contains `{{job}}`. The same rule governs **nested aggregations** on every panel type: the grouping of `max(sum(m))` comes from the source's own `by()` clauses and nothing else — legend placeholders, legacy table column patterns, and dashboard-wide label inference are all display hints. In a nested aggregation the inner grouping additionally decides what the *outer* aggregation reduces over, so a hint-derived inner `BY` made `max(sum(m))` report the largest single label value instead of the collapsed total, and a hint-derived outer `BY` turned the scalar `count(count by (cpu) (m))` into a constant `1` per CPU (issue #382).
- Composite/multi-target series (a fused native-PROMQL `value` column, the general ES|QL translator's scalar-expression `computed_value` column, or a curated-pack override that folds several source metrics into one `value` column with a `series_group` breakdown) never surface that internal column name to the operator. An unambiguous static `legendFormat` shared by every visible target takes priority; mixed or templated legends fall back to the panel title as the metric's label. A single such metric with a breakdown uses that label as the Y-axis title when Grafana left the axis unnamed and no uniform unit title (`%`, `Bytes`, …) can be inferred (issue #351). An explicit Grafana axis label still wins; opaque aliases such as `percentage` are ignored so a unit title can apply. A panel with no usable title/legend text falls back to the prior hidden-title behavior.
- Preflight `datasource_audit.non_migratable` resolves Grafana datasource **template variables** from `templating.list` (`type: datasource`, `query` is the type filter, e.g. `influxdb`) and from `__inputs` (`name` → `pluginId`) used by Grafana's "Export for sharing externally" `${DS_*}` placeholders. A panel that already has a concrete `datasource.type` (for example `prometheus` with `uid: ${DS_PROM}`) keeps that type — a templated uid is not an unresolved blocker. An unresolved `$datasource` / `${DS_*}` with no concrete type and no resolvable declaration is recorded in `unresolved_datasource_variables` and treated as a blocker — do not read `non_migratable: []` as a clean bill when those fields are populated.
- Kibana ES|QL visualizations are still mostly single-query / single data layer; the panel-level multi-layer mechanisms above (distinct data streams, the bare/grouped aggregation-scope split) are the two narrow, targeted exceptions. Beyond those, independent Grafana queries that cannot fuse into one wide ES|QL statement cannot be overlaid the way Grafana does; that is a platform limit, not a silent drop.
- Mixed-datasource and mixed-query-language panels are still weaker than single-source Prometheus or Loki paths.
- Verification is strongest when live Prometheus/Loki and Elasticsearch are available, but full measured source-vs-target comparison is still partial.
- Grafana notification policies are extracted for inventory but are **not** mapped onto Kibana rule `actions`. Emitted Kibana rules have empty `actions` and are tagged `obs-migration-no-actions`. Enabling a migrated rule without attaching a connector evaluates the query and pages no one.
- LogQL / Loki unified alerts stay `manual_required` by policy even when the same LogQL expression translates as a dashboard panel. Alert evaluation, reduce, and threshold mapping keep a higher confidence bar than panel translation; `payload_status_reason` states that explicitly.
- Live API extraction is dashboard-first today; broader Grafana asset families are not first-class migration inputs, and the current search request is capped at 500 dashboards.

## Adapter Location

`observability_migration/adapters/source/grafana/`

Important modules:

- `adapter.py`: adapter registration for the unified CLI.
- `cli.py`: end-to-end migration orchestration.
- `extract.py`: dashboard extraction from files or the Grafana API.
- `panels.py`: panel translation, layout normalization, `DashboardIR` assembly, and the derived native payload.
- `translate.py`, `promql.py`, `rules.py`, `schema.py`: query translation core.
- `preflight.py`, `verification.py`: readiness and verification artifacts.
- `observability_migration/adapters/source/grafana/smoke.py` and `observability_migration/adapters/source/grafana/validate_uploaded_dashboards.py`: post-upload saved-object validation.

---

**See also:** [Grafana Pipeline Trace](grafana-trace.md) — auto-generated per-dashboard translation traces | [Shared Pipeline Overview](../pipeline-trace.md)
