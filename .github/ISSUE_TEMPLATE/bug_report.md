---
name: Bug report
about: Report a bug in migration behavior, docs, or repo structure
title: "[Bug] "
labels: ["bug"]
assignees: []
---

<!--
Use this public template by default. If reproducing needs customer dashboards,
real telemetry, internal hostnames or anything sensitive, do NOT paste it here:
file in the private repo instead (Elastic staff / invited collaborators):
https://github.com/elastic/observability-migration-platform-tools/issues/new?template=migration_bug.yml
Either way, remove API keys, tokens and customer data before attaching anything.
-->

## Summary
Which dashboard and panel, and what is wrong (verbatim error text if any).

## Source type
- [ ] Grafana
- [ ] Datadog
- [ ] Docs / repo structure

## Symptom
- [ ] Runtime error in a panel
- [ ] Panel empty / "No results found"
- [ ] Wrong values
- [ ] "Migration Required" / panel fails to load
- [ ] Control or variable does nothing / has no options
- [ ] Layout, axis, colour or format
- [ ] Upload rejected or failed
- [ ] Reported migrated/Green but renders wrong

## Reproduction
1.
2.
3.

## Expected behavior

## Actual behavior

## Command and versions
- Exact `obs-migrate` command, all flags (redact secrets):
- `obs-migrate doctor` output:
- Kibana / Elasticsearch version (build if snapshot):
- Grafana / Datadog version:

## Target data
- How metrics reach Elasticsearch (Prometheus remote write / Fleet / Metricbeat / OTel / Datadog / other):
- Data stream or index:
- Did data exist when `migrate`/`upload` ran?
- `_field_caps` for the fields the failing panel uses, and one redacted sample document:

## Evidence
- Source: dashboard JSON (or Grafana.com ID + revision), source panel screenshot, panel value with time range and control selections:
- Migration output: the whole output directory (`native/*.native.json`, `ir/*.ir.json`, `migration_summary.md`, `uploaded_dashboard_smoke_report.json`) plus console output:
- Kibana: screenshot from a fresh view-mode session, and the failing panel's query run directly against `POST /_query` with its result or error:

## Logs
Kibana / Elasticsearch logs for upload failures (check the containers weren't OOM-killed first).
