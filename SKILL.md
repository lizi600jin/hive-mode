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
3. **内存与并发护栏（严禁凑数叠蜂！）**：
   - `max_workers` 默认 `3`（硬上限 `5`），**按实际独立并行度动态收缩**：`1` 个紧耦合任务直接建 **1 条单蜂快轨**，不强拆！
   - 推荐拆成 **3–8 个边界清晰、互不重叠的任务**（禁止为显得“壮观”硬拆 10–30 个微碎任务，否则协同税与验收成本反而拖慢进度）。
   - 每个任务可选填 `"colony"`（分工巢穴名，如 `"工蜂巢 · 后端"`）与 `"division"`（`scout` 侦察 / `build` 工蜂 / `guard` 守卫 / `audit` 酿蜜）；省略时引擎会自动归巢。
   - **代码任务尽量填写 `verify_cmd`**：引擎先跑 0 积分的本地确定性检查与路径越界拦截，通过后才调用 LLM `@verifier`。
4. **全中文分工与汇报**：`plan.json` 里的 `goal`、`title`、`instructions`、`acceptance_criteria` 以及所有 Worker 的黑板留言与交付报告，**统一使用简洁清晰的中文**，方便用户在 Web 控制台直接审阅。
5. **严格目录隔离 & 0 积分体检**：每个任务写清 `owned_paths` 与 `forbidden_paths`，共享文件只分给一个任务（或用 `depends_on` 串行）。写入 `.hive/plan.json` 后**先跑 `hive lint -p .`** 检查路径重叠、串行瓶颈与过度拆分预警！

## 你必须自动执行的完整流水线

0. **环境自检与桌面版零配置接入（先做，别让用户手动敲命令）**：
   - 先执行 `hive doctor -p .`（需要程序化解析时可加 `--json`，stdout 只输出纯 JSON），按输出标签与退出码处理：
     - `状态：就绪`（退出码 0）→ 直接进入第 1 步。
     - `Doubao CLI：未安装`（退出码 1）→ 自动执行 `hive doctor --fix`（复用豆包桌面版内置 Node.js 安装官方 `@bytedance/doubao-cli` 固定版本），无需用户参与。
     - `登录状态：未登录`（退出码 2）→ 执行 `hive login` 并保持该进程运行直到扫码完成：从输出中提取 `HIVE_LOGIN_QR=`（或 `QR_IMAGE=`）后面的二维码图片路径，把该 PNG 以图片形式直接展示给用户（豆包桌面版对话中必须真正显示出二维码图片，而不是只贴路径或链接），提示用户用豆包移动端扫码并在手机上确认；二维码过期会自动刷新，**以最后一次出现的 `HIVE_LOGIN_QR=` 为准**，旧二维码图片路径可能已被清理；扫码期间继续读取 `hive login` 进程输出，进程成功退出后再继续。
     - `登录状态：无法确认`（退出码 3，超时/网络异常/探测失败）→ **不要触发扫码登录**；先运行 `hive doctor` 或检查网络后重试，仍无法确认时再告知用户。
     - `Doubao CLI：配置无效`（退出码 4，显式设置的 `HIVE_DOUBAO_BIN` / `DOUBAO_BIN` / `DOUBAO_EXE` 指向不可执行路径）→ 直接向用户报告配置错误并请其修正或清空该环境变量；**禁止**执行 `hive doctor --fix` 或自动安装覆盖用户配置。
     - 若用 `hive doctor --json --login`：交互提示与 `QR_IMAGE=` 行输出到 stderr，stdout 仅在登录结束后输出一份最终合法 JSON。
   - 禁止在未就绪时直接 `hive run`；禁止让用户自己装 CLI 或自己敲 `hive login`。
1. **极速初始化并拆单（严禁主豆包自己重度调研！）**：
   - **第 1 条命令**立刻运行 `hive init -p .`（非 Git 仓库自动降级为路径隔离；**严禁**去翻读 `hive_cli.py` 等插件源码）。
   - 主豆包最多只做 **2–3 次轻量目录扫描**，然后立刻把调研、分析、编码、测试全部拆成并行子任务写入 `.hive/plan.json`（用户未指定时省略 `preset` 和 `max_workers`，沿用项目或全局配置），把重活交给 `0.01x` 的并发 Workers。
   - **轻量分步（独立选项，默认关闭）**。用户指定“轻量分步”“细化分工省积分”时，在计划顶层写入 `"light_steps": true`。已有项目或全局配置启用时也按此模式规划。先看项目 `.hive/config.json`，无项目配置时看 `~/.hive-mode/config.json`。沿用用户的模型预设、并发和核验设置。
   - 轻量分步开启时，把互不依赖、文件互不重叠的工作分成独立任务。对需要共用文件的复杂任务，在 `instructions` 中只写共同约束，用 `steps` 列出有自然边界的短步骤，例如 `["实现空值处理并自测", "补充空值和正常输入的回归测试"]`。通常 2–4 步即可。每步只给必要路径、目标和可核对的结果。需要传给后一步的信息写在上一步简报中。简单任务无需拆分。不要额外调用模型做拆分，不要假设平台有固定免单门槛。动态任务也可用多次 `--step` 传入步骤。
   - **0 积分体检**：写完 `.hive/plan.json` 后运行 `hive lint -p .`；若提示并行 `owned_paths` 重叠、串行瓶颈或任务偏臃肿，先收敛拆分或补充 `depends_on` / `verify_cmd`，再启动看板和运行。
   - 多线交叉核验独立配置。只有用户确认后才在计划中写入 `"cross_verify": true`、`"cross_verify_ack": true` 并指定 2–4 条工作流。轻量分步本身不启用多线核验。
2. **跨平台后台拉起看板并第一时间露出 URL（硬性规则！）**：
   - 运行 `hive serve -p . --daemon --open`（Linux / macOS / Windows 通用，自动避开已占用端口并写入 `.hive/server.json`，无需 `nohup`）。
   - **重要**：若你接下来要调用阻塞式的 `hive run -p .`，**必须先在给用户的消息里把控制台 URL（`HIVE_DASHBOARD_URL`）和中文任务分工表发出来**，或者先输出提示再执行，严禁静默阻塞导致用户看不到网址！
3. **全自动运行与中断恢复**：
   - 执行 `hive run -p .`（若中途中断用 `hive resume -p .` 断点续跑；停止本项目看板用 `hive stop -p .`）。`hive run` 在缺少 CLI 时会自动安装，并在未登录时明确提示先 `hive login`。
   - 桌面版补充说明：插件已内置桌面版适配层（`hive doctor` 可查看桌面版版本、技能目录、桌面内置 Python/Node 运行时、Doubao CLI 与登录状态），模型派发实际由插件自动补齐的官方 Doubao CLI 完成；桌面版账号与 CLI 登录相互独立，只需扫码一次。
   - 引擎自动完成：Worktree 隔离 → 并发派发命名 Workers → 路由 Worker 间 `@mention` 实时唤醒 → 吸纳动态 `hive spawn` → 独立 `@verifier` 验收与返工 → `Kimi K3.1 Pro` 跨模块终审。
4. **汇报并一键收尾**：
   - 读取 `.hive/state.json` 和 `.hive/board.jsonl` 最后的 `final_audit` 与 `summary`，清晰汇报各模块成果、返工记录与终审结论。仅在真实运行全部完成、`final_audit_verdict` 为 `PASS` 且已启用的交叉核验通过后，征得用户确认再执行 `hive merge -p . && hive clean -p .`。失败或审核记录缺失时先报告原因。
