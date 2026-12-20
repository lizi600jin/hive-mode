<div align="center">

**简体中文** | [English](./README.en.md)

# 🐝 Hive Mode — 豆包 CLI 蜂巢模式

**面向 ByteDance Doubao CLI 与豆包桌面版的零依赖 `/swarm` 多智能体编排插件**

*一条 `hive mode` 命令，拉起隔离并行的 AI 研发团队 · 85%+ 轮次仅 0.01x 积分 · 原生支持 Windows / macOS / Linux，无需 tmux 或 Orca*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Dependencies: 0](https://img.shields.io/badge/Dependencies-Zero-brightgreen.svg)](#30-秒快速上手)
[![Platform](https://img.shields.io/badge/OS-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#30-秒快速上手)
[![Cost](https://img.shields.io/badge/Worker%20Cost-0.01x%20Credits-10b981.svg)](#模型分层与积分实测)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](#30-秒快速上手)

</div>

> **v2.1 实时交互控制台**：执行 `hive serve -p . --daemon --open` 打开 Mission Control 看板（深浅双主题、**🎀 Q版娘化 ↔ ⚡ 官方模型 Logo** 一键切肤、轻量分步 `--light-steps`、2–4 线交叉核验、实扣积分核对、战报卡片导出与 `git merge-tree` 冲突雷达）｜🌐 官网文档：[lizi600jin.github.io/hive-mode](https://lizi600jin.github.io/hive-mode/)

<div align="center">
<table>
  <tr>
    <td align="center"><img src="./assets/avatars/deepseek.png" width="84" /><br/><sub><b>DeepSeek</b> · 大肥鱼</sub></td>
    <td align="center"><img src="./assets/avatars/glm.png" width="84" /><br/><sub><b>GLM</b> · 嘎啦嘛</sub></td>
    <td align="center"><img src="./assets/avatars/qwen.png" width="84" /><br/><sub><b>Qwen</b> · 千问大小姐</sub></td>
    <td align="center"><img src="./assets/avatars/kimi.png" width="84" /><br/><sub><b>Kimi</b> · 月之暗面</sub></td>
    <td align="center"><img src="./assets/avatars/doubao.png" width="84" /><br/><sub><b>Doubao</b> · 豆包</sub></td>
  </tr>
</table>
</div>

---

## 为什么选择 Hive Mode？

- **💰 0.01x 超低积分主力 + 旗舰终审**：85%+ 的并行编码、调研与首轮验证由 `DeepSeek V4.1 Flash 1214 (0.01x)` 完成，疑难返工与跨模块总装终审交由 `Kimi K3.1 Pro (0.95x)` 把关，综合成本降低近一个数量级。
- **🪶 零第三方依赖，无需 tmux / Orca**：纯 Python 标准库实现，Windows 豆包桌面版、macOS 豆包桌面版、Linux / macOS / Windows 普通 Doubao CLI 开箱即用，支持多窗口同时运行不同项目（端口自动递增 + `/api/health` 身份校验）。
- **🎛️ 全中文交互式 Web 控制台 + 模型分工侧边栏**：实时查看成员花名册、任务分工条、Markdown 黑板流、SVG 通信拓扑回放，点击顶栏 **`⚙ 模型与积分`** 随时切换预设、设置积分上限、自定义模型外号，支持单 Worker 暂停/恢复、`git merge-tree` 跨分支冲突预检与非破坏性安全清理。

## 30 秒快速上手

请先安装豆包桌面版（或独立 Doubao CLI），并确保本机有 Python 3.10+（Windows 安装脚本在系统没有 Python 时会复用桌面版内置 Python 运行时）。克隆或下载本仓库，进入含 `SKILL.md` 的目录执行安装脚本。**桌面版已适配**：`hive doctor --fix` 或 `hive run` 在未检测到 Doubao CLI 时，会复用桌面版内置 Node.js 18+（含 npm）自动安装官方 `@bytedance/doubao-cli`，之后只需一次扫码登录；其他命令（如 `hive doctor`、`hive init`）不会触发联网安装。使用独立工作树还需要 Git 和已有提交的仓库。

### macOS / Linux / WSL（复制一行即装）
```bash
git clone https://github.com/lizi600jin/hive-mode.git ~/.hive-mode-src && ~/.hive-mode-src/install.sh
```
> 已克隆本仓库的用户直接执行 `./install.sh` 即可；内置**积分护栏 `budget_cap`** 与**非破坏性 `clean`**，初次试用零风险。

### Windows（PowerShell，无需管理员权限）
自动扫描 **Windows 豆包桌面版** 与 **独立 Doubao CLI** 的 `.user_skills` 目录创建 NTFS 联接，并将 `hive.cmd` 加入用户 PATH（系统没有 Python 时自动复用桌面版内置 Python 运行时）：
```powershell
git clone https://github.com/lizi600jin/hive-mode.git "$env:USERPROFILE\.hive-mode-src"; powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.hive-mode-src\install.ps1"
```
首次登录桌面版或 CLI 并创建工作区后运行安装脚本。重启终端和豆包，执行 `hive doctor -p .` 检查环境。脚本保留同名的普通目录和文件。移动源码后请从新位置重新安装。

### 豆包桌面版零配置接入
豆包桌面版负责加载技能并运行本插件的命令，但其界面不提供可供并发 Workers 调用的无头模型接口，因此插件会在桌面版内自动补齐官方 CLI 作为模型派发后端，全程无需用户手动敲命令：

1. `hive doctor -p .`：环境自检，展示桌面版版本、技能目录、Python/Node 运行时、Doubao CLI 与登录状态（`--json` 输出机器可读 JSON；`--json --login` 时交互提示与 `QR_IMAGE=` 走 stderr，stdout 仅输出最终 JSON）。退出码：`0` 就绪、`1` 未安装 CLI、`2` 未登录（或 `--login` 未完成）、`3` 登录态无法确认（超时/异常，请勿直接当未登录处理）、`4` 显式配置的 CLI 路径环境变量无效。
2. `hive doctor --fix`：未检测到 Doubao CLI 时，复用桌面版 `sandbox_runtime` 内置的 Node.js 18+ 自动安装固定版本的 `@bytedance/doubao-cli@2.41.1`（安装到 `~/.hive-mode/doubao-cli`，原生运行时落在系统标准的 `doubao_cli/app/current` 目录），并写入 `~/.hive-mode/cli-state.json`。默认只使用 npm 官方源，不提供第三方镜像回退；确需自定义时设置 `HIVE_NPM_REGISTRY`（必须是合法的 `https://` URL，不允许以 `-` 开头或携带认证信息）。
3. `hive login`：未登录时向豆包请求二维码并输出 `QR_IMAGE=<路径>` 与 `HIVE_LOGIN_QR=<路径>`，在桌面对话中把该图片直接展示给用户扫码即可；二维码过期会自动刷新，以最后一次 `HIVE_LOGIN_QR=` 为准。CLI 登录与桌面版账号互相独立，只需扫码一次。
4. 就绪后正常执行 `hive run -p .` 或直接对豆包说 `hive mode <目标>`；`hive run` 在缺少 CLI 时也会自动安装，并在未登录时给出明确指引。若 `HIVE_DOUBAO_BIN` / `DOUBAO_BIN` / `DOUBAO_EXE` 已显式设置但路径不可执行，所有命令都会直接报错，**不会**触发自动安装覆盖你的配置。

- **命令路径**。macOS / Linux 请把 `~/.local/bin` 加入 PATH，也可以安装时设置 `HIVE_BIN_DIR`。Windows 支持 `-BinDir`。找不到豆包时，将 `DOUBAO_BIN` / `DOUBAO_EXE` 或 `HIVE_DOUBAO_BIN` 设为 CLI 可执行文件的完整路径，确保启动豆包的进程也能读到该变量。
- **工作区路径**。脚本会检查当前用户的桌面版配置和独立 CLI 工作区。非标准目录可以在安装前将 `HIVE_SKILL_DIR` 指向实际的 `.user_skills` 目录。Linux 支持 `XDG_DATA_HOME`。
- **模型分工**。看板保存到 `.hive/config.json` 并同步已有的 `.hive/plan.json`，下次运行生效。勾选全局默认后才会写入 `~/.hive-mode/config.json`。命令行显式预设和计划中的配置优先于默认值。模型列表读取失败时展示内置目录，可用性与价格以实际账号为准。
- **超时设置**。Worker、单任务验收与 @mention 唤醒共用 `timeout_sec`（默认 600 秒，可用环境变量 `HIVE_TIMEOUT_SEC` 配置）；跨模块终审使用独立的 `final_audit_timeout_sec`（默认 1200 秒，环境变量 `HIVE_FINAL_AUDIT_TIMEOUT_SEC`，且不会短于 `timeout_sec`），可在 `.hive/plan.json` 或 `.hive/config.json` 中覆盖，避免长上下文终审被短超时误判为失败。

### 运行你的第一个蜂巢任务（3 个开箱即用模板）
在任意 Git 项目目录打开 Doubao CLI（或豆包桌面版），直接复制下面任意一条指令即可体验多模型并行协作：

- **功能开发 + 单元测试并行**：
  ```text
  hive mode 重构项目鉴权模块，拆分为核心逻辑与边界单元测试两个并行子任务，最后输出中文评审报告
  ```
- **多模型交叉 Code Review（只读零改动，最适合初次试跑）**：
  ```text
  hive mode 对当前仓库最近 5 次提交做多视角交叉审查（安全边界、性能瓶颈、可维护性），汇总为可执行修复清单
  ```
- **旧模块重构 + 文档同步更新**：
  ```text
  hive mode 梳理核心模块接口，并行补齐缺失的异常处理与 README/API 使用文档，确保现有测试全部通过
  ```

## 与同类多智能体方案对比

| 能力维度 | **Hive Mode** | tmux Agent Teams | 重型 Node/Docker 框架 | 单 Agent 循环 |
| :--- | :---: | :---: | :---: | :---: |
| **第三方依赖** | **0（纯标准库）** | 需 tmux / iTerm2 | 需 Node/Docker/数据库 | 0 |
| **Windows 原生支持** | **✅ 桌面版 + CLI** | ❌ 依赖 POSIX tmux | ⚠️ 配置繁琐 | ✅ |
| **默认省积分分层路由** | **✅ 0.01x + 0.95x 终审** | ❌ 全员同价 | ⚠️ 需手工配网关 | ❌ |
| **内置实时 Web 看板与模型抽屉** | **✅ 单文件即开** | ❌ 纯终端分屏 | ⚠️ 需另起服务 | ❌ |
| **Git Worktree 隔离 + `@mention` 唤醒** | **✅ 内置** | ⚠️ 部分支持 | ✅ | ❌ |

## 模型分层与积分实测

| 预设档位 | 并行 Workers | 单任务快速验收 (`@verifier`) | 疑难返工 / 跨模块终审 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **`balanced`（默认）** | DeepSeek V4.1 Flash 1214 (`0.01x`, `high`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | **Kimi K3.1 Pro** (`0.95x`, `high`) | 日常主力：TB4.1 第一梯队 + 最低幻觉率（5.4%） |
| **`eco`** | DeepSeek V4.1 Flash 1214 (`0.01x`, `high`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `max`) | 极致省分，全程 `0.01x` |
| **`max`** | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | **Qwen 4 Max** (`0.47x`, `high`) | **Kimi K3.1 Pro** (`0.95x`, `max`) | 双家族高可靠审查（Qwen4 Max 可靠性 134 最高） |
| **`custom`** | 网页端侧边栏自由指定 | 网页端侧边栏自由指定 | 网页端侧边栏自由指定 | 勾选「设为全局默认」写入 `~/.hive-mode/config.json` |

### 轻量分步

可以直接说「用 Hive Mode 轻量分步完成这个任务」，也可以在看板「模型与积分」中勾选「轻量分步」。该模式默认关闭，可以与任何模型预设及多线核验搭配。手写计划示例

```json
{
  "goal": "改进配置校验",
  "light_steps": true,
  "tasks": [{
    "id": "A", "worker": "config", "title": "处理空配置",
    "instructions": "保持现有接口和错误码",
    "owned_paths": ["config.py", "tests/test_config.py"],
    "steps": ["处理空配置并做最小自检", "补充空配置与正常配置的回归测试"]
  }]
}
```

协调者在规划时拆分工作。已有计划开启此模式后按 `steps` 顺序执行，没写步骤时只用精简提示执行一次。每步使用独立会话和同一个任务工作区，传递上一步简报，逐步检查预算、记账并保存进度。所有步骤完成后统一验收，若被打回则针对意见返工。拆分可以减少单次上下文，但会增加调用次数，实际节省和免单情况以账单为准。

命令行可用 `hive run -p . --light-steps` 或 `hive resume -p . --light-steps`，用 `--no-light-steps` 切回单次执行。动态任务可重复传入 `--step`。恢复时保留已吸纳的动态任务及其依赖、账目与工作树。保持相同任务定义和工作区即可从未完成的步骤继续。

### 核对实扣积分

看板左上角的「已核对实扣」只合计账单中已确认的扣款。当前 CLI 返回的执行结果没有逐笔扣款字段。任务结束或暂停后，点击「核对账单」，按调用结束时间、模型、任务号和执行阶段匹配豆包「额度消耗明细」。点击「免费」记为 0，也可以填入实扣金额并保存。清空金额后保存可撤销核对。旧版估算和未核对记录都不计入实扣。续跑保留本次账单，重新运行会开始一份新账单。

预算护栏单独计算。已核对的调用按实扣计入，待核对的调用暂按模型倍率和耗时估算，派发前还会预留并发调用的估算费用。该护栏无法保证平台扣款低于设定值。旧版 `free_quota` 配置不再生效。

### 多线交叉核验与恢复

在「模型与积分」里确认开启后，蜂巢会将任务分配到 2 至 4 条工作流。手写计划时需要同时设置 `"cross_verify": true`、`"cross_verify_ack": true` 和 `"lane_count": 3`（示例为三条）。金色实线表示中枢调度，紫色虚线表示相邻工作流之间的交叉核验。单簇视图从协调核心向外排列。修改配置后，已有任务保留原模型与核验记录，续跑时会重新分配工作流。

调度器意外退出后，项目锁随进程释放。下次查看看板或执行 `hive board` 时，蜂巢会将中断的运行标成暂停。先检查工作区和平台账单，再执行 `hive resume -p .`。中断前尚未返回的调用可能没有本地记录。

### 合并条件

真实任务全部完成、启用的交叉核验通过，且终审返回明确的 JSON `PASS` 才能合并。终审记录审核过的分支提交。如果分支发生变化、旧版只有“终审已完成”记录或本次使用了 `--no-verify`，请核对工作区并执行 `hive resume -p .` 重新审核。模拟运行不授权合并。

## 架构一览

```mermaid
flowchart LR
  U["用户: hive mode <目标>"] --> C["@coordinator 拆单 & 边界隔离"]
  C --> W1["Worker 1 (0.01x · Worktree)"]
  C --> W2["Worker 2 (0.01x · Worktree)"]
  C --> W3["Worker 3 (0.01x · Worktree)"]
  W1 <--> B[".hive/board.jsonl 共享黑板 & @mention 唤醒"]
  W2 <--> B
  W3 <--> B
  B --> V["@verifier 快速验收 / 返工"]
  V --> F["Kimi K3.1 Pro 跨模块终审"]
  B <--> UI["交互式 Web 控制台 + 模型分工抽屉"]
```

## 常用命令与安全声明

- `hive doctor -p . [--fix] [--login] [--json] [--timeout 300]`：环境自检 / 自动安装豆包 CLI / 直接进入扫码登录 / JSON 输出 / 登录等待秒数
- `hive login [-p .] [--timeout 300]`：豆包 CLI 扫码登录（输出 `HIVE_LOGIN_QR=<二维码图片路径>`，桌面版对话中可直接展示图片）
- `hive serve -p . --daemon --open`：跨平台后台启动看板并打开浏览器（SSH 远程可用 `ssh -L 8765:127.0.0.1:8765 user@host`）
- `hive board -p . --watch`：纯命令行实时刷新进度
- `hive resume -p .` / `hive stop -p .`：断点续跑 / 停止当前项目看板
- `hive merge -p . && hive clean -p .`：合并通过终审的分支并清理 Worktree
- **隐私与安全**：无任何遥测、无云端中转；看板默认仅绑定 `127.0.0.1`，项目状态和日志保存在 `.hive/`（CLI 状态文件位于 `~/.hive-mode/`），请勿提交。模型任务通过本机 Doubao CLI 调用模型服务；`hive doctor --fix` 只会从 npm 官方源（`https://registry.npmjs.org/`），或明确配置且通过校验的 `HIVE_NPM_REGISTRY`，以固定版本安装字节跳动官方包 `@bytedance/doubao-cli@2.41.1`，不提供任何第三方镜像默认回退。安装 npm 子进程使用最小化环境变量白名单，只保留 `PATH`、用户目录、临时目录、系统目录与代理变量，剥离豆包桌面版凭证（如 `DOUBAO_OFFICE_USER_ACCESS_TOKEN`）及所有名称含 `TOKEN`/`SECRET`/`KEY`/`COOKIE` 等敏感变量。插件不会在 `--ignore-scripts` 之后手动执行包内 `scripts/install.cjs` 来绕过 npm 生命周期保护。

## 开源协议

[MIT License](./LICENSE)

## Star History

<a href="https://www.star-history.com/#lizi600jin/hive-mode&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date" />
 </picture>
</a>
