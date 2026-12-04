# 热泵安装转介线索操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-installer` | revision, changed |
| 2 | `publish-installer` | revision |
| 3 | `publish-lead` | revision, status |
| 4 | `route-referral` | item_ids, exclusions |
| 5 | `check-postcode-coverage` | prefix_length |
| 6 | `hold-survey` | error |
| 7 | `hold-survey` | state, request_revision, item_revision |
| 8 | `publish-installer` | error |
| 9 | `confirm-referral` | state, item_id |
| 10 | `report-survey` | changed, item_revision |
| 11 | `installer-performance` | samples, codes |
| 12 | `decision-drift` | request_changed, stale_items, expired |
| 13 | `set-installer-status` | status, revision |
| 14 | `route-referral` | item_ids, exclusions |
| 15 | `route-referral` | error |

## 批量勘测排期演示

`python3 -m service --db state/batches.sqlite3 demo --scenario fixtures/batches.json`
另有一组按步骤演示批次排期、采纳、改派与回读，下表列出动作与预期字段。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-installer` | revision, changed |
| 2 | `publish-installer` | revision |
| 3–5 | `publish-lead` | revision, status |
| 6 | `route-referral` | item_ids |
| 7 | `hold-survey` | state, item_id, units |
| 8 | `schedule-survey-batch` | households, plan_id, exclusions |
| 9 | `schedule-survey-batch` | households, exclusions, unplaced |
| 10 | `adopt-survey-batch` | state, households, moved, kept |
| 11 | `household-schedule` | at |
| 12 | `survey-adoption` | state, plan_id, moved, kept |
| 13 | `survey-batch` | plan_id, households, total_score |
| 14 | `publish-installer` | revision |
| 15 | `reassign-survey` | error（晚于原约，`promise_later`） |
| 16 | `reassignment-receipt` | error（回执不存在） |
| 17 | `adopt-survey-batch` | error（标识已绑定另一方案） |
| 18 | `household-schedule` | at |
