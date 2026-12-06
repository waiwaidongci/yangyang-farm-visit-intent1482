# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 两场活动对照投票

| 动作 | 作用 |
| --- | --- |
| `create-comparison-trial` | 建立一次对照，给定两场活动与每组配额（每臂配额数） |
| `register-trial-family` | 登记家庭可参加的场次，自然键幂等 |
| `hand-recommendation-card` | 为家庭开单：配对的两户分别拿到正序、倒序推荐 |
| `record-trial-response` | 记录收藏哪场或放弃；配对两户都回答后才计票 |
| `read-trial-status` | 回读每臂配额、已开单/已回答数、还差几户与当前票数 |

四个写动作都在同一写事务内提交并支持 Idempotency-Key 重放。只有能同时参加
两场活动的家庭才能进入配对；只参加一场的家庭开单时返回 422。收藏的场次必须是
该户卡片上展示过的场次，迟到回答按其当时拿到的卡片计，重试不重复计票。
`read-trial-status` 是只读动作，不使用 Idempotency-Key。
