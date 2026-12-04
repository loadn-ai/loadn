# 消息流竞态 harness（`npm run race-test`）

真实跑 `src/stores/sessions.ts`（zustand store），mock `fetch` + 假 `EventSource`
驱动 SSE 事件，逐场景断言 messages/turns 的最终形态。**每个场景独立进程**
（`resync` 有 5s 模块级冷却）。

| 组 | 场景 | 断言 |
|---|---|---|
| 吞消息（2026-10-26） | S1-S10 | resync/终态回填/切会话/撤回/失败回滚等路径下乐观消息**恰好 1 条**且 `turn_id` 回填 |
| 重复回显（2026-12-04） | D1 普通发送→turn_done 回填；D2 长会话（head 拼接生效） | 服务端副本到达后乐观副本让位，**恰好 1 条**；更早历史不丢 |

**何时必须跑**：任何改动 `sendMessage` / `mergeServerMsgs` / `applyServerWindow` /
`mergeServerTurns` / `resync` / `handleEvent` 中 messages 覆盖点的提交。
教训：10-26 的 S1-S10 在同一 commit 后半段加入 `applyServerWindow` head 拼接后未复跑，
负 id 乐观消息被当「更早历史」拼回 → 用户气泡持久双条在生产潜伏 5 周。

依赖：ui 自带 rolldown（`node_modules/.bin/rolldown`），无额外安装。
