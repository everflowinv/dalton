# Market Digest

Sales email digest system with Gemini embedding semantic search. Fetches investment bank sales emails (GS, Jefferies, BofA, etc.), outputs structured market summaries, and maintains a searchable vector memory of all past digests.

## Features

- **Dual-layer indexing**: Raw email chunks (fine-grained) + AI-synthesized digest summaries (coarse-grained)
- **Semantic search**: Cross-language queries (e.g., Chinese query → English emails) via Gemini embeddings
- **MBOX backfill**: Bulk-index years of historical emails with streaming parser (no OOM)
- **Cron-ready**: Schedule AM/PM digest runs with any cron system

## Prerequisites

- 飞书两个邮箱（个人邮箱 + 公共邮箱，由宿主通过 `--mail-proxy-stdin` 只读代理接入）
- `GEMINI_API_KEY` environment variable

## Quick Start

生产环境下晨晚报班次（`AM` / `PM`）由后端定时任务经研究宿主触发（通过 `--mail-proxy-stdin` 只读代理读取飞书个人与公共两个邮箱），不在本地直接运行 `run.sh digest`。日常排查与班次结果查看见 `docs/dalton/OPERATIONS.md` §9。

```bash
# 1. Copy and configure
cp config.example.json config.json
# Edit config.json: set your output channel, priority senders, etc.

# 2. Search your memory
bash run.sh search --query "semiconductor supply chain"

# 3. Backfill historical emails from MBOX
bash run.sh backfill --file export.mbox --all --batch-size 100
```

## Configuration

See `config.example.json` for all available options:

- **email_sources.domains**: Email domains to monitor
- **email_sources.priority_senders**: Names to flag as high-priority
- **output.discord_channel_id**: Discord channel for digest output (optional)
- **embedding.model**: Gemini embedding model (`gemini-embedding-2-preview`, also the cache and index label; mapped to `gemini-embedding-2` at call time since the preview name was retired)
- **sections**: Customizable digest sections

## OpenClaw Skill

This is an [OpenClaw](https://github.com/openclaw/openclaw) skill. See `SKILL.md` for agent integration details.

## License

MIT
