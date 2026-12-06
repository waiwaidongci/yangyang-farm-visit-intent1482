# 社区农场体验项目检索意图操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `recommend-farm-sessions` | reason, count |
| 8 | `explain-visit-intent` | tokens, intent |
| 9 | `recommend-farm-sessions` | count, reason |
| 10 | `record-signal` | HTTP 409 |
| 11 | `record-signal` | inserted |
| 12 | `recommend-farm-sessions` | count, reason |
| 13 | `read-rest-schedule` | sessions |

## 两场活动对照投票

在新数据库中运行
`python3 -m service --db state/trial.sqlite3 demo --scenario fixtures/trial-demo.json`。
该回放演示一个配对（pair）的完整生命周期：

1. 建立含 `sheep-feeding` 与 `canopy-tour` 两场活动、每臂配额 2 的对照。
2. 登记两户两场都能参加的家庭，以及一户只能参加一场的家庭。
3. 两户开单：同一配对内一户拿到正序、另一户拿到倒序推荐；重复开单返回原卡片。
4. 只能参加一场的家庭开单被拒（422），不进入配对。
5. 一户先收藏、另一户后放弃：两户都回答后该配对才计票；重复提交不重复计票。
6. `read-trial-status` 回读每个推荐组（arm）的配额、已开单数、还差几户与票数。

并发的两个前台对同一家庭开单时，写事务与 `(trial, family)` 自然键保证双方拿到
完全相同的场次和顺序，且只插入一条分配。
