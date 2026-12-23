# dalton-dev-ecosystem

Open-source (`Apache-2.0`) stdio MCP plugin providing anonymous, keyless public developer ecosystem queries across npm, PyPI, and GitHub.

## Tools

- `package_downloads(packages, registry='npm'|'pypi', start=None, end=None, granularity='day'|'week', include_mirrors=False)` — Query daily or weekly download series, period totals (`null` when no days observed), and within-batch share (only when all packages succeed with identical observed dates before weekly aggregation). Default `end` is UTC yesterday; UTC today is flagged in `pending_recent_dates` and excluded. PyPI names are normalized with `re.sub(r"[-_.]+", "-", name).lower()`, mirrors excluded by default, HTTP 429/403 rate limits return `rate_limited` (never 0).
- `npm_version_downloads(package)` — Fetch trailing 7-day npm downloads by version (`api.npmjs.org/versions/<package>/last-week`), separating platform-suffixed versions (including `-darwin-arm64.1` and Rust target triples like `-aarch64-apple-darwin`, `-x86_64-unknown-linux-gnu`) from base versions.
- `github_repo_stats(repos, start=None, end=None)` — Fetch GitHub repository metadata, completed-day star history/velocity (anonymous HTTPS, no `gh` or token), and recent releases via shared `github_collector.py`. `per_page` scales with the requested range (up to 100 weeks); earlier uncovered dates appear in `missing_dates` with `coverage_start`.

## Caveats

- Download counts include automated builds/CI/mirrors and do not equal user counts.
- Tools distributed through other channels (standalone binaries, Homebrew, apt, conda, etc.) are undercounted.
- Packages can depend on one another, so shared core packages are double-counted across a batch.
- Missing or incomplete dates (including UTC today) are flagged and never filled with `0`.
