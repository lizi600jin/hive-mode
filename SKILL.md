---
name: hive-mode
description: "完全对标 Google Antigravity /swarm（蜂巢模式 v2，跨平台支持 Linux / macOS / Windows 豆包桌面版与独立 Doubao CLI，无需依赖 Orca）。当用户说 hive mode、$hive-mode、蜂巢模式 或要求并发子代理时立即触发（优先级高于 goal-mode，禁止退化为单 Agent 循环）：主豆包自动完成拆解、Worktree 隔离、并发调度、Worker 间 @mention 实时唤醒协作、分层最省积分验收与交互式 Web 控制台。"
---

# Hive Mode v2（全自动蜂巢模式）

当用户说 **`hive mode ...`**、**`$hive-mode ...`** 或要求用蜂巢模式完成任务时，你**立即进入全自动 `@coordinator` 托管状态**——用户只需下达最终目标，**不要让用户手动敲任何底层命令**。本插件原生支持 **Linux / macOS / Windows 豆包桌面版及普通 Doubao CLI**，支持多窗口同时开启不同项目的蜂巢（端口自动递增，零冲突）。

## 铁律
0. **优先级高于 `goal-mode`**：只要用户显式说了 `hive mode` / `蜂巢模式`，**必须**走本 Skill 的蜂巢并发流（先执行 `hive init -p .`），禁止落回单 Agent 循环。
1. **协调者不改业务代码**：你只负责轻量探查、拆任务、写 `.hive/plan.json`、拉起看板、调度并汇总终审结果。
2. **模型分工**（尊重用户配置和本机可用模型，以下为内置预设）：
   - 默认 `preset: "balanced"`（85%+ 轮次运行在 0.01x）：
     - **并行 Workers**：`person-deepseek-v4-1-flash-261017`（**0.01x**，1214 版 Terminal-Bench 4.1 57%–61%，SWE-sweep 13.1%）
     - **单任务快速验收**：`person-deepseek-v4-1-flash-261017`（**0.01x**，`effort: xhigh`）
     - **疑难升级返工 & 跨模块总装终审**：`person-kimi-k3-1-pro-261111`（**0.95x**，TB4.1 #14 59.7%–68.2%，AI IQ 131，Reliability 129，幻觉率最低 5.4%，免费基线可用）
   - 若用户要求极省用 `preset: "eco"`（全程 0.01x）；若用户要求旗舰双家族审查用 `preset: "max"`（Workers 0.01x + `person-qwen4-max` 0.47x 最高可靠性 134 单任务验收 + `person-kimi-k3-1-pro-261111` 0.95x `max` 终审）。
3. **内存与并发护栏**：`max_workers` 默认 `3`（可拆 10–30 个子任务由并发池滚动消化，禁止超过 5）。
4. **全中文分工与汇报**：`plan.json` 里的 `goal`、`title`、`instructions`、`acceptance_criteria` 以及所有 Worker 的黑板留言与交付报告，**统一使用简洁清晰的中文**，方便用户在 Web 控制台直接审阅。
5. **严格目录隔离**：每个任务写清 `owned_paths` 与 `forbidden_paths`，共享文件只分给一个任务。

## 你必须自动执行的完整流水线

1. **极速初始化并拆单（严禁主豆包自己重度调研！）**：
   - **第 1 条命令**立刻运行 `hive init -p .`（非 Git 仓库自动降级为路径隔离；**严禁**去翻读 `hive_cli.py` 等插件源码）。
   - 主豆包最多只做 **2–3 次轻量目录扫描**，然后立刻把调研、分析、编码、测试全部拆成并行子任务写入 `.hive/plan.json`（用户未指定时省略 `preset` 和 `max_workers`，沿用项目或全局配置），把重活交给 `0.01x` 的并发 Workers。
2. **跨平台后台拉起看板并第一时间露出 URL（硬性规则！）**：
   - 运行 `hive serve -p . --daemon --open`（Linux / macOS / Windows 通用，自动避开已占用端口并写入 `.hive/server.json`，无需 `nohup`）。
   - **重要**：若你接下来要调用阻塞式的 `hive run -p .`，**必须先在给用户的消息里把控制台 URL（`HIVE_DASHBOARD_URL`）和中文任务分工表发出来**，或者先输出提示再执行，严禁静默阻塞导致用户看不到网址！
3. **全自动运行与中断恢复**：
   - 执行 `hive run -p .`（若中途中断用 `hive resume -p .` 断点续跑；停止本项目看板用 `hive stop -p .`）。
   - 引擎自动完成：Worktree 隔离 → 并发派发命名 Workers → 路由 Worker 间 `@mention` 实时唤醒 → 吸纳动态 `hive spawn` → 独立 `@verifier` 验收与返工 → `Kimi K3.1 Pro` 跨模块终审。
4. **汇报并一键收尾**：
   - 读取 `.hive/state.json` 和 `.hive/board.jsonl` 最后的 `final_audit` 与 `summary`，清晰汇报各模块成果、返工记录与终审结论。用户确认后执行 `hive merge -p . && hive clean -p .`。
