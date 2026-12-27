# Dalton Data Jobs Assets (`plugins/dalton_data/`)

Everflow deployment data-job manifests, default parameters, and custom builders/evaluators live under `plugins/dalton_data/data_jobs/`:

- `data_jobs/manifest.yaml`: scheduled data-task definitions (overrides `src/dalton/data_jobs/manifest.yaml` when present).
- `data_jobs/workspace.dalton.yaml`: deployment workspace routing defaults for data tasks.
- `data_jobs/everflow_defaults.yaml`: Everflow non-personal defaults such as host runner overrides (read when present; overridden by environment variables or `config/data_tasks.env`). Real personal account and notification target IDs are intentionally omitted and must be configured in `config/data_tasks.env` or environment variables.
- `data_jobs/builders.py` & `data_jobs/evaluators.py`: deployment-specific message builders and evaluators loaded by `src/dalton/data_jobs/`.
- `report_skills.yaml`: Everflow report-skill declarations (profiles, labels, radar, owner-watchlist flag, and `requires_capabilities`) read by `src/dalton/report_skills.py` when a skill is absent from the built-in skills directory.

This directory is excluded from Standalone Core releases (`scripts/standalone/release_exclusions.py`) and is skipped by built-in plugin discovery because it declares neither `plugin.json` nor `mcp.json`.

> Note: Public SEC EDGAR XBRL facts (`dalton_sec`) ship in the standalone Apache-2.0 plugin `plugins/dalton_sec/`.
