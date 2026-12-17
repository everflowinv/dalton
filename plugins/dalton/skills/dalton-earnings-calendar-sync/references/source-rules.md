# 财报发布日来源判定口径与字段规范

## 1. 检索范围

- 每家公司通过 `WebSearch` 核查最近 180 天内的官方公告与新闻稿：`start_date` 为美东今天减 180 天，`end_date` 为美东今天，每次查询聚焦一家公司。
- 官方文件核实可结合市场对应通道（`start` 为今天减 180 天，`end` 为今天）：
  - **美股**：`dalton_sec.list_filings(ticker="<US_TICKER>", forms="8-K")`
  - **港股与 A 股**：<!-- DALTON_CAP:cn_hk -->调用 `dalton_cnhk.filings(ticker="<CODE_5_OR_6>", start="<START>", end="<END>")`，其中港股代码去掉 `.HK` 并补足 5 位数字（如 `<XXXX>.HK` → `"0XXXX"`），A 股去掉 `.SH` / `.SZ` 写 6 位数字；查不到或需要英文公告时，再用 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、上交所/深交所或巨潮资讯官网正式公告。<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、上交所/深交所或巨潮资讯官网的正式公告与业绩预约披露。<!-- /DALTON_CAP -->写入 `inbox/<ticker>.json` 与调用 `record` 时保持 `list` 返回的原始代码。

## 2. 状态与置信度判定

- **`announced` + `confidence="high"`**：官方 IR 新闻稿、SEC 文件、HKEX 董事会会议通告/公司公告，或上交所/深交所预约披露与正式公告明确写明一个不早于美东今天的业绩发布日。
- **`announced` + `confidence="medium"`**：至少 2 家独立权威聚合站给出一致的具体未来业绩发布日。仅有单家聚合站或彼此日期冲突时记为 `not_announced`。
- **`already_reported`**：本季业绩已正式发布。
- **`not_announced`**：尚未确定具体未来业绩发布日。
- **`scan_failed`**：检索接口报错或被拒绝时使用，并在 `notes` 记录失败原因。

## 3. 日期、时段与财季标签

- **`earnings_date`**：记录业绩发布日（earnings release date），格式 `YYYY-MM-DD`，且不早于美东今天；电话会日期仅作参考。无明确日期时写 `null`。
- **`timing`**：
  - `BMO`：美东盘前（Before Market Open）。
  - `AMC`：美东盘后（After Market Close）。
  - `unknown`：已公布日期但未说明盘前/盘后，或 A 股仅公布预约披露日；同步计划传给后端时会自动映射为 `TBD`（全天日程）。
  - `status` 为 `announced` 时 `timing` 取 `BMO` / `AMC` / `unknown`；其他状态无时段时填 `null`。
- **`quarter_label`**：对照 `list` 返回的 `note`（财年结账月）以及账本 `pending` 中的下一期提示填写：
  - 日历季度用 `Q1 2027`、`Q2 2027`；非日历财年用 `FQ1 FY2027`、`Q4 FY2027`。
  - 港股以董事会会议通告或公司公告原文为准，常见为 `2026 中期`、`2026 全年业绩`；季度经营数据或业务更新按普通经营公告处理，待正式业绩通告后再记为财报日。
  - A 股以公司公告及交易所预约披露为准（如 `2026 年报`、`2027 一季报`、`2027 中报`、`2027 三季报`）。

## 4. `record` 输入 JSON 字段

```json
{
  "ticker": "<TICKER>",
  "name": "<COMPANY_NAME>",
  "status": "announced",
  "earnings_date": "2027-01-28",
  "timing": "AMC",
  "quarter_label": "Q4 2026",
  "confidence": "high",
  "source_url": "https://investor.example.com/press-release",
  "evidence": "Official IR press release announcing earnings release date",
  "notes": null,
  "group": "<与 list 返回一致的分组，例如 A/B/C/D>"
}
```

- `ticker` 与 `group` 必须与 `list` 返回的对应条目完全一致。
- 所有 11 个键均须存在；无值字段写 `null`。
