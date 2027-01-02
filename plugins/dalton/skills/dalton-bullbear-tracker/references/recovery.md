# 未完成运行的恢复细则

文中的「第 1 节」「第 2 步」等指 SKILL.md 的章节与步骤。

## `failure_text` 恢复说明

`review.json` 的 `content_kind` 为 `failure_text` 时，**绝不读取 `card.json`**，也不要本地提交（`commit --material yes`）。这条记录可以没有 `packet.json`；没有数据包时不要补造。确认送达的条件：返回里的 `report_run_id` 必须与 `review.json` 完全一致，`content_kind` 明确为 `failure_text`，且 `ok` 为 `true`、`delivery_confirmed` 为 `true`、`status` 为 `sent`。确认送达后，只把 `review.json` 的 `send_status` 更新为 `sent`（`seen.json` 保持原状）；此时该记录不再阻挡后续研究或采集，但也不表示原研究轮已完成。尚未确认送达时，用同一个 `report_run_id` 重新提交（`submit`）一次失败文本，`submit` 的返回满足上述条件即为送达，不必再查 `status`；标识不一致或缺字段时保持原状，不更新为 `sent`。

## 卡片文件已经存在时

卡片文件已经存在（`content_kind` 为 `cards`）时，保持原卡片文件字节。结合第 2 步 `automation_report` `status` 的查询结果，按 `review.json` 重新提交或本地提交：

- 卡片文件已在，但这一份报告的 `delivery_confirmed` 不为 `true`，或 `status` 为 `pending`、`unknown`、`failed`：保留数据包、工作底稿和原卡片字节，用当前有效的报告标识（已有 `rebuild_report_run_id` 时用它，否则用 `report_run_id`）和对应卡片重新提交（`submit`）一次，并用 `status` 核查。
- 接受卡片确认的条件：返回里的 `report_run_id` 必须与当前有效的报告标识完全一致，`content_kind` 明确为 `cards`，且 `ok` 为 `true`、`delivery_confirmed` 为 `true`、`status` 为 `sent`。满足后保留原卡片字节并本地提交（`commit --material yes`）；缺 `report_run_id`、标识不一致或 `content_kind` 不是 `cards` 时，保持原状，留待下一轮核查，`seen.json` 不变。
- 本地把 `send_status` 记为 `sent`，但尚未取得上述同一份报告的确认结果时，只调用 `status`，暂缓本地提交。
- 工具返回的 `code` 为 `not_automation_run`：本次是手动运行。保持本地文件原状，最终回复说明本次不是自动化运行并结束本轮，不附卡片正文。

## 卡片格式或内容被拒时的恢复

重发原卡片仍失败时，仅依据 `status`（或 `submit`）返回里已有的错误字段（`results` 中各目标的 `platform_error_code`（平台错误码）、`error_message`（错误原文）、`error_code`（错误码）以及顶层错误字段）区分两类失败。判断时**先看 `platform_error_code` 和 `error_message` 原文，再看 `error_code` 中的 `unavailable`**（服务暂不可用；网关会把飞书 `200621` 归类为 `unavailable`，并在平台错误码或错误原文里保留详情）：

- **明确的卡片格式或内容被拒（永久被拒）**：仅当所有未送达目标都出现以下明确拒收证据之一时生效：`card_invalid`（卡片校验未通过）、`card_limit_exceeded`（卡片超过字节或元素上限）、飞书错误码 `200621`，或错误原文包含 `parse card json err`（卡片 JSON 解析错误）。
- **可重试失败**：除上述明确拒收证据外的其余情况一律按可重试处理，包括网络超时、连接失败、只有 `unavailable`、缺少错误详情、`invalid_request`（请求无效）、单独的 `http_400`、`230001`（权限不足）、`pending`、`unknown`、`delivery_uncertain`（投递结果不确定）、`http_429`、`http_5xx` 等。遇到可重试失败时保持原状，留给下一轮继续重试。

确认属于明确的卡片格式或内容被拒后，按以下顺序处理：

1. 若尚未重生成过卡片（`review.json` 里没有 `rebuild_report_run_id`）：用当前渲染器从本轮已保存的 `research/tracker/<run_id>/card.md` 重新生成一份卡片到新文件 `research/tracker/<run_id>/card-rebuild.json`（保留原 `card.json` 字节），并以新报告标识 `<原report_run_id>-rebuild` 登记：
   ```bash
   python3 .agents/skills/dalton-bullbear-tracker/scripts/tracker_card.py \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --file research/tracker/<run_id>/card.md \
     --output research/tracker/<run_id>/card-rebuild.json

   python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --material yes \
     --summary "<一句话>" \
     --report-run-id <原report_run_id> \
     --card-json research/tracker/<run_id>/card.json \
     --send-status pending \
     --content-kind cards \
     --rebuild-report-run-id <原report_run_id>-rebuild \
     --rebuild-card-json research/tracker/<run_id>/card-rebuild.json
   ```
   按第 1 节「首次提交规则」提交新卡片：
   - 若本轮已保存原报告、存在状态未知记录，或提交返回 `execution_batch_conflict`，保留 `rebuild_report_run_id` 与新卡片文件，留给下一轮首次提交。
   - 否则读出 `card-rebuild.json`（单个对象包成列表 `[CARD]`，数组直接传入），调用 `automation_report(action="submit", report_run_id="<原report_run_id>-rebuild", material="yes", cards=...)`。
   - `submit` 直接返回明确拒收证据时，不必再查 `status`，直接按第 2 条处理；未给出明确送达或拒收结果时再用 `status` 核查。
   - 确认送达后，把 `send_status` 更新为 `sent`，用原 `run_id` 执行 `commit --material yes` 并结束本轮；核查后再次返回明确拒收证据按第 2 条处理，其余未送达情况按第 3 条处理。
2. 仅当重生成后的新卡片**再次返回上述明确拒收证据**，或缺少 `card.md` / 渲染器报错导致**无法重新生成**时：本地记录未送达说明（`send_status=failed`，命令参数 `--send-status failed --send-error "<原因>"`），随后按 `material=yes`、使用原 `run_id` 正常执行SKILL.md「## 6. 提交」（`collect.py commit --material yes`），让这一轮正常结束并写入 `updates.log`，保证后续每天的采集继续推进：
   ```bash
   python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --material yes \
     --summary "<一句话>" \
     --report-run-id <原report_run_id> \
     --card-json research/tracker/<run_id>/card.json \
     --send-status failed \
     --send-error "<卡片被拒原因>" \
     --content-kind cards
   ```
3. 重生成后的新卡片若属于可重试失败（未返回明确拒收证据），保留原状，下一轮继续查询并重试 `<原report_run_id>-rebuild`。
