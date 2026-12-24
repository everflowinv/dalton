# dalton-dev-ecosystem

Open-source (`Apache-2.0`) stdio MCP plugin providing anonymous, keyless public developer ecosystem queries across npm, PyPI (pypistats and ClickHouse public tables), GitHub, Homebrew, Docker Hub, and Conda.

## Tools

- `package_downloads(packages, registry='npm'|'pypi', start=None, end=None, granularity='day'|'week', include_mirrors=False)` — Query daily or weekly download series, period totals, within-batch share, and daily-derived `metrics` (`last_28d`, `prior_28d`, `change_28d_pct`, `median_day_change_28d_pct`, `same_28d_year_ago`, `change_yoy_pct`, `peak_day`, `peak_day_share_pct`, batch share deltas). For `registry='pypi'` and `start` earlier than 179 days before today, the whole batch comes from `clickhouse_public_pypi` (2017+, mirrors included, echoed as `include_mirrors: true`); otherwise from `pypistats` (~180d). Top-level `provider` reports `npm`, `pypistats`, or `clickhouse_public_pypi`.
- `pypi_download_breakdown(package, by, start=None, end=None)` — Query ClickHouse public PyPI breakdown tables by `installer`, `system`, `country`, or `version`. Default window is 30 days ending UTC yesterday. Returns top 20 rows (`value`, `downloads`, `share_pct`), `total` across all groups, and `rows_truncated`; empty values are mapped to `"unknown"`.
- `npm_version_downloads(package)` — Fetch trailing 7-day npm downloads by version, separating platform-suffixed builds from `base_versions` (`base_total` avoids double-counting).
- `install_channel_stats(names, channel)` — Query `homebrew` (formula then cask on 404, non-overlapping 30d / 31–90d / 91–365d monthly averages), `docker` (cumulative pull count, default `library/`), `conda` (cumulative downloads and top 10 versions, default `conda-forge/`), or `github_release` (latest 30 releases, top 5 assets per release, `downloads_total_listed`, `top_asset_share_pct`). Supports partial batch success.
- `github_repo_stats(repos, start=None, end=None)` — Fetch GitHub repository metadata, completed-day star history/velocity (anonymous HTTPS), and recent releases via shared `github_collector.py`.

## Reading guide and known breaks

Every response attaches only the source-relevant `reading` object (`reflects`, `value`, `limits`) from `reading_guide.py`. Known breaks in `KNOWN_BREAKS` emit a warning when a query window contains the break date (currently PyPI `2026-08-24`, when metadata requests stopped being counted: https://blog.pypi.org/posts/2026-08-31-download-counts/).
