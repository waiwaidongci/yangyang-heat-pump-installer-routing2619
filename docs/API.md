# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`；冲突时可能另带 `details`（如批次采纳的逐户
`blockers`、改派的原约与拟上门时间）。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

批次勘测排期相关动作：

| 动作 | 说明 |
| --- | --- |
| `schedule-survey-batch` | 按 `request_ids` 生成批次方案快照（`batch_id` 必填） |
| `survey-batch` | 按 `batch_id` 回读快照，可加 `plan_id` 读取任一方案 |
| `adopt-survey-batch` | 采纳快照中的一套方案（`adoption_id`、`batch_id`、`plan_id`） |
| `survey-adoption` | 按 `adoption_id` 回读采纳回执 |
| `reassign-survey` | 改派单笔未确认保留（`reassignment_id`、`commitment_id`、`item_id`） |
| `survey-reassignment` | 按 `reassignment_id` 回读改派回执 |
| `household-schedule` | 按 `request_ids` 或 `batch_id` 回读各户当前安排 |

