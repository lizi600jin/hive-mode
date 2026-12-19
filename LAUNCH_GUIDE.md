# Hive Mode v2.0.0 开源发布与增长执行手册

## 1. GitHub 仓库元数据（复制即用）

- **About 一句话描述（EN）**：
  `Zero-dependency /swarm multi-agent plugin for Doubao CLI & Desktop. 0.01x DeepSeek V4.1 Flash workers + Kimi K3.1 Pro audit + Mission Control v2 dashboard.`
- **Topics 标签（16 个，覆盖中英文搜索长尾）**：
  `doubao-cli`, `doubao-desktop`, `multi-agent`, `agent-swarm`, `swarm`, `ai-coding`, `claude-code-alternative`, `deepseek`, `kimi`, `qwen`, `glm`, `git-worktree`, `model-routing`, `zero-dependency`, `dashboard`, `python`

## 2. 首屏高转化待补项（最高 ROI）

1. **录 20–30 秒无声动图 `assets/demo.gif` 放 README 顶部**：`hive mode` 派单 → Mission Control v2 看板展示 5 位 Q 版模型娘并行干活 → 一键切肤（Q 版 ↔ 官方 Logo / 暗黑 ↔ 亮色）→ `git merge-tree` 冲突雷达预检通过。
2. **提交 Awesome 清单 PR**：向活跃的 `awesome-ai-agents`、`awesome-ai-coding`、`awesome-multi-agent` 提交收录，强调 `Zero-dependency Python stdlib /swarm for Doubao CLI & Desktop (Windows native, no tmux)`。

## 3. 分平台即发宣发文案（复制即发）

### A. Linux.do（资源荟萃 / 开发调优）

**标题**：`[开源] 给豆包 CLI / 桌面版写了个零依赖多 Agent 蜂群插件 Hive Mode v2.0：大肥鱼/千问/Kimi/GLM 并行写代码，85%+ 轮次仅 0.01x 积分，带看板和冲突预检`

**正文**：
用豆包 CLI / 豆包桌面版写跨模块需求时，单 Agent 串行慢且上下文容易爆，全开旗舰模型又烧积分；常见多 Agent 方案要么强依赖 tmux（Windows 劝退），要么要装 Node/Docker/数据库。

于是用 **纯 Python 标准库（0 第三方依赖）** 写了 `/swarm` 多智能体编排插件 **Hive Mode v2.0**（MIT 开源，Win/macOS/Linux 原生可用）：
- **0.01x 主力 + 旗舰终审**：85%+ 并行编码与初审走 `DeepSeek V4.1 Flash (0.01x)`，疑难返工与跨模块终审交给 `Kimi K3.1 Pro (0.95x)`，内置 **积分熔断护栏 `budget_cap`** 防烧分。
- **Git Worktree 隔离 + `git merge-tree` 冲突雷达**：独立分支干活，`.hive/board.jsonl` 共享黑板 + `@mention` 唤醒，合并前自动跨分支冲突预检，非破坏性清理。
- **Mission Control v2 看板**：`hive serve -p . --daemon --open` 单文件即开，深浅双主题，支持 **🎀 Q 版娘化（大肥鱼/嘎啦嘛/千问大小姐/月之暗面/豆包）↔ ⚡ 官方 Logo** 一键切肤与自定义外号。
- **豆包桌面版零配置接入**：`hive doctor --fix` 自动复用桌面版内置 Node.js 装好官方 CLI 并扫码登录。

一行安装（macOS / Linux / WSL）：
```bash
git clone https://github.com/lizi600jin/hive-mode.git ~/.hive-mode-src && ~/.hive-mode-src/install.sh
```
GitHub：https://github.com/lizi600jin/hive-mode （欢迎试用、提 Issue 或拍砖）

### B. V2EX（/go/create 分享创造）

**标题**：`开源了一个面向豆包 CLI / 桌面版的零依赖多 Agent 编排插件 Hive Mode v2.0（纯 Python 标准库、Git Worktree 隔离、0.01x 成本分层）`

**正文**：
日常做跨模块重构时，单 Agent 串行太慢，而不少开源 Agent Teams 方案依赖 tmux 或较重的 Node/Docker 运行时。**Hive Mode v2.0** 的核心取舍：
1. **零第三方依赖**：纯 Python 3.10+ 标准库实现，Windows 无系统 Python 时可自动复用豆包桌面版内置运行时。
2. **成本与质量解耦**：默认 `balanced` 档位用 `0.01x` DeepSeek V4.1 Flash 并行编码与初审，跨模块终审调度 `0.95x` Kimi K3.1 Pro，内置 `budget_cap` 护栏与独立终审超时 `final_audit_timeout_sec`（默认 1200s）。
3. **工程安全边界**：Worker 强隔离在独立 Git Worktree，合并前做 `git merge-tree` 预检；无遥测、看板默认仅监听 `127.0.0.1`；自动补齐 CLI 时使用最小环境变量白名单剥离本地 Token。
4. **实时可视化**：单文件 `dashboard.html` 查看进度、拓扑回放、单 Worker 暂停/恢复与动态改路由。

仓库：https://github.com/lizi600jin/hive-mode ，欢迎交流多 Agent 冲突处理与成本路由思路。

### C. B 站 / 酷安短视频脚本（45–60 秒）

- **0–5s**：直接放 Mission Control v2 看板 5 位 Q 版模型娘同时亮绿灯并行干活，字幕：“还在用单个 AI 排队写代码？一行命令把 DeepSeek/Kimi/Qwen/GLM 组成开发团队！”
- **5–20s**：终端输入 `hive mode ...` → 拆单 → 多 Worktree 并行 → 点击切换 Q 版娘化 ↔ 官方 Logo 与暗黑/亮色主题。
- **20–40s**：切侧边栏展示 0.01x 积分分层、积分护栏与 `git merge-tree` 冲突预检，口播强调 0 第三方依赖、Windows 豆包桌面版原生可用。
- **40–55s**：贴一行安装命令，引导简介/置顶评论直达 GitHub 点 Star。
