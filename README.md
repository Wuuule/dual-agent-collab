# dual-agent-collab

> Antigravity (AGY) ⇄ Codex ⇄ DSH 三方协作引擎：把「人类来回传话」变成「Agent 之间自动接力」。

`dual-agent-collab` 为每个项目目录建立**独立隔离**的协作空间，让 Antigravity 与 Codex 在同一份 `plan.md` 上完成 *提案 → 质疑 → 修订 → 执行 → 验收* 的自治闭环，并可按需把机械性、大批量的工作零接触地交给 DSH assistant worker。

- 传输层：MCP server（`dual_collab`，12 个 `collab_*` 工具）＋ CLI fallback（`collab.py`）
- 状态层：`state.json` / `plan.md` / `board.jsonl` / `registry.json`
- 唤醒层：热唤醒（`wait_inbox.py` 常驻 watcher）＋ 冷唤醒（AGY HTTP API / Codex queue）
- 容错层：额度耗尽静默等待 ＋ 零 token `quota_watchdog.py` 自动恢复

核心实现只依赖 Python 标准库，Windows / macOS / Linux 均可运行。

---

## 一、核心特性

### 1. 多项目、按目录隔离（Multi-project per-dir isolation）

每次调用都显式传入 `project_dir`，引擎对绝对路径做 `normcase + normpath` 后取 `sha256[:8]`，生成形如 `myproj-1a2b3c4d` 的 `project_key`：

```
~/.dual_collab/
├── registry.json                 # 所有项目索引
└── projects/
    ├── myproj-1a2b3c4d/          # 项目 A（完全隔离）
    │   ├── state.json
    │   ├── plan.md
    │   ├── board.jsonl
    │   └── inbox_agy.signal.json
    └── other-9f8e7d6c/           # 项目 B（互不串扰）
```

多个项目可**并行**推进；A 项目的消息、计划、额度状态绝不会泄漏到 B 项目。

### 2. 自治状态机（无用户确认门禁）

```
DRAFTING ──PROPOSE──▶ CHALLENGING ──CHALLENGE/REJECT──▶ REVISING
    ▲                     │                                 │
    └────────REVISE───────┘                                 │
                          │ APPROVE (auto_execute=True)     │
                          ▼                                 │
                     EXECUTING ◀────────────────────────────┘
                          │ HANDOFF
                          ▼
                     VERIFYING ──APPROVE_IMPL──▶ DONE
                          │
                          └──REJECT_IMPL──▶ EXECUTING
```

- `reviewer` 一旦 `APPROVE`，立即进入 `EXECUTING`，**不需要用户再点确认**（`auto_execute=True`）。
- 超过 `max_rounds`（默认 5）自动进入 `DEADLOCKED`，避免无限争论。
- 任意阶段可 `PAUSE` → `PAUSED`，`RESUME` 精确恢复 `prev_phase`、`write_owner`、`next_actor`。
- `write_owner` 严格串行写权限：只有 owner 能改源码，讨论阶段禁止动代码。

### 3. 双向热唤醒 + 冷唤醒（Bidirectional hot + cold wake-up）

| 模式 | 触发 | 机制 |
| --- | --- | --- |
| **热唤醒 / hot** | 对端 watcher 在线 | `wait_inbox.py` 轮询 `inbox_<agent>.signal.json`，毫秒级返回并唤醒当前会话 |
| **冷唤醒 / cold** | 对端 watcher 离线 | AGY：调用本地 LS `ConversationService/CreateConversation`（携带 CSRF，15s 超时）；Codex：`codex queue --thread …`，失败回退 `codex exec resume` |

`wake_peer()` 永远先写入 signal 文件（防止 watcher 竞争漏唤醒），再判断 watcher PID 是否存活，决定走热路径还是冷路径。

### 4. 额度耗尽静默等待 + 零 token 看门狗（Quota silent wait）

- 任一方命中 429 / `usage limit` / `quota` / 限流等错误（含 Codex SQLite 日志、wake 日志、CLI 输出），自动转入 `QUOTA_WAIT`。
- **静默策略**：进入 `QUOTA_WAIT` 后不写主动唤醒信号、不唤醒沉默方，避免双端空转烧 token；`wake_peer()` 直接返回 `skipped=quota_wait`。
- `quota_watchdog.py` 作为后台进程按 `180/300/600/900/1800` 秒退避探测（探测命令可自定义，默认对 Codex 执行只读 `codex exec`）。
- 恢复后 `QUOTA_RECOVERED` 精确还原 `prev_phase` / `prev_write_owner` / `prev_next_actor`，并同时唤醒双方。

### 5. 零接触 DSH 助理（Zero-touch DSH assistant worker）

- `collab_delegate_assistant(...)` 把样板代码、批量重构、日志归纳、重复测试等工作交给 DSH headless。
- API Key 从 `$DSH_HOME/.credentials.yaml` **只在内存中注入**子进程环境，绝不写入 `state.json` / `board.jsonl` / job 产物。
- 异步任务由 `assistant_runner.py` 后台执行；完成后自动 `ASSISTANT_DONE` 唤醒请求方，结果落在 `projects/<key>/assistant/<job_id>/output.md`。
- 没有 DSH / 没有 Key 时自动降级：Suite 8 打印 `[SKIP]`，不会让整个测试失败。

---

## 二、目录结构

```
dual-agent-collab/
├── README.md
├── LICENSE
├── install.py                     # 纯标准库跨平台安装器
├── .gitignore
├── templates/
│   ├── agy_hooks.json             # SessionStart / Stop 钩子模板（<PYTHON_EXE> / <COLLAB_HOME>）
│   └── agy_mcp_config.json        # mcpServers.dual_collab 模板
├── skills/
│   ├── antigravity/dual-agent-collab/SKILL.md
│   └── codex/dual-agent-collab/SKILL.md
└── src/
    ├── collab_core.py             # 核心引擎（状态机/唤醒/额度/助理）
    ├── mcp_server.py              # MCP stdio server（12 个 collab_* 工具）
    ├── collab.py                  # CLI 入口
    ├── wait_inbox.py              # 零 token 热 watcher
    ├── quota_watchdog.py          # 零 token 额度看门狗
    ├── assistant_runner.py        # DSH / shell 助理后台执行器
    ├── agy_session_hook.py        # Antigravity SessionStart 钩子
    ├── agy_stop_hook.py           # Antigravity Stop 钩子（捕获额度错误）
    └── test_collab.py             # 8 组端到端自测
```

安装在 `~/.dual_collab/`（Windows 为 `%USERPROFILE%\.dual_collab\`）之后的运行期结构：

```
~/.dual_collab/
├── *.py                           # 从 src/ 复制
├── registry.json
├── runtime/agy_server.json        # LS 地址、CSRF、conversation 绑定（敏感，勿提交）
└── projects/<project_key>/
    ├── state.json                 # phase / round / roles / write_owner / quota_wait …
    ├── plan.md                    # 当前方案
    ├── plan_history/v*.md         # 方案版本历史
    ├── board.jsonl                # 追加式消息板（seq 单调递增）
    ├── inbox_{agy,codex}.signal.json
    ├── assistant/<job_id>/{job.json,prompt.txt,output.md,stderr.log}
    └── logs/
```

---

## 三、安装

### 环境要求

- Python 3.9+（推荐 3.10+，仅用标准库）
- 可选：Codex CLI（`codex` 在 PATH 中）
- 可选：DSH（DeepSeek headless CLI）与 `$DSH_HOME/.credentials.yaml`

### 一键安装（推荐）

```bash
python install.py
```

安装器会：

1. 复制 `src/*.py` 到 `~/.dual_collab/`；
2. 安装两份技能：
   - `~/.gemini/config/skills/dual-agent-collab/SKILL.md`
   - `~/.codex/skills/dual-agent-collab/SKILL.md`
3. **安全合并** `~/.gemini/config/hooks.json`（`SessionStart` → `agy_session_hook.py`，`Stop` → `agy_stop_hook.py`）；
4. **安全合并** `~/.gemini/config/mcp_config.json`（`mcpServers.dual_collab`）；
5. 打印 Codex MCP 注册命令（加 `--register-codex` 则直接执行）。

已有 hooks / MCP servers 会被保留，只覆盖 `dual-collab-session-sync` 组与本工具的 `dual_collab` server。

常用参数：

```bash
python install.py --dry-run                                   # 只演示，不写文件
python install.py --python "C:/Python312/python.exe"          # 指定解释器
python install.py --home "C:/collab/.dual_collab"             # 指定协作根目录（任意路径均可）
python install.py --register-codex                            # 装完直接注册 Codex MCP
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--python` | `sys.executable` | 钩子与 MCP server 使用的解释器 |
| `--home` | `~/.dual_collab` | 协作根目录（`COLLAB_HOME`） |
| `--dry-run` | 关闭 | 只打印将执行的操作 |
| `--register-codex` | 关闭 | 执行 `codex mcp add dual_collab …` |
| `--gemini-dir` | `~/.gemini/config` | Antigravity 配置目录 |
| `--codex-dir` | `~/.codex` | Codex home 目录 |

### 注册 Codex MCP server

```bash
codex mcp add dual_collab -- "<PYTHON_EXE>" "<COLLAB_HOME>/mcp_server.py"
```

Windows PowerShell 示例（`<PYTHON_EXE>` 用 `python -c "import sys; print(sys.executable)"` 查到的真实路径替换）：

```powershell
codex mcp add dual_collab -- "<PYTHON_EXE>" "$env:USERPROFILE\.dual_collab\mcp_server.py"
```

确认：

```bash
codex mcp list
```

### 手动安装（不使用 install.py）

1. 复制 `src/*.py` 到 `~/.dual_collab/`（Windows：`%USERPROFILE%\.dual_collab\`）。
2. 把 `skills/antigravity/dual-agent-collab/SKILL.md` 与 `skills/codex/dual-agent-collab/SKILL.md` 分别放入对应 skills 目录。
3. 复制 `templates/agy_hooks.json` 到 `~/.gemini/config/hooks.json`，把 `<PYTHON_EXE>`、`<COLLAB_HOME>` 换成实际值（若已有 hooks，请只合并 `dual-collab-session-sync` 组）。
4. 复制 `templates/agy_mcp_config.json` 到 `~/.gemini/config/mcp_config.json`，同样替换占位符（只合并 `mcpServers.dual_collab`）。
5. 重启 Antigravity，使其加载新的 MCP server 与 hooks。

---

## 四、使用指南

### 1. 新建项目并邀请 Codex

在 Antigravity 中直接说需求即可（技能会自动调用），或手动：

```bash
python ~/.dual_collab/collab.py init \
  --project "<PROJECT_DIR>" \
  --task "实现 xxx 功能并补齐测试" \
  --architect codex --reviewer agy --executor codex \
  --init-by agy
```

MCP 等价调用：

```python
collab_init_project(
    project_dir="<PROJECT_DIR>",
    task="实现 xxx 功能并补齐测试",
    architect="codex",
    reviewer="agy",
    executor="codex",
    init_by="agy",
)
```

返回值中的 `invite_prompt` 可直接发给 Codex（已包含 `project_key`、角色分工与 `plan.md` 路径）。

### 2. Codex 加入项目（绑定 thread）

```bash
python ~/.dual_collab/collab.py join \
  --project "<PROJECT_DIR>" --agent codex --session-id "<CODEX_THREAD_ID>"
```

MCP 等价调用：

```python
collab_join_project(project_dir="<PROJECT_DIR>", agent="codex", session_id="<CODEX_THREAD_ID>")
```

绑定 `codex_thread_id` 后，Antigravity 才能用 `codex queue --thread …` 冷唤醒这个精确会话。

### 3. 并行多项目工作流

```bash
# 项目 A：Codex 架构 + AGY 执行
python ~/.dual_collab/collab.py init --project "D:/work/projA" --task "重构鉴权模块" --executor agy
# 项目 B：AGY 架构 + Codex 执行
python ~/.dual_collab/collab.py init --project "D:/work/projB" --task "补齐 E2E 测试" --architect agy --executor codex
# 总览
python ~/.dual_collab/collab.py projects
```

两项目各自持有独立的 `state.json`、`plan.md`、`board.jsonl`、信号文件与 watcher；互不阻塞、互不串消息。每个会话只需带上自己的 `project_dir`。

### 4. “继续今天的任务” 互相唤醒

用户对任一端说「继续今天的任务」时：

1. 该端读取 `collab_get_status` / `collab_read_board`；
2. 调用 `collab_wake_peer(project_dir, target="<对端>", prompt="用户已请求继续今天的任务…")`；
3. 对端若是热 watcher 则立即被唤醒；否则走冷唤醒（AGY HTTP / Codex queue）；
4. 双方各自按 `next_actor` 继续自己的角色，然后重新挂起 `wait_inbox.py`。

重挂 watcher（零 token 常驻）：

```powershell
# Windows
python "$env:USERPROFILE\.dual_collab\wait_inbox.py" --project "<PROJECT_DIR>" --agent agy --timeout 3600
```

```bash
# macOS / Linux
python ~/.dual_collab/wait_inbox.py --project "<PROJECT_DIR>" --agent agy --timeout 3600
```

### 5. 额度耗尽与自动恢复

- 自动：AGY `Stop` 钩子（`agy_stop_hook.py`）或 `wait_inbox.py` / wake 日志 / Codex SQLite 检测到额度错误 → 项目进入 `QUOTA_WAIT` 并拉起 `quota_watchdog.py`。
- 手动上报：

```bash
python ~/.dual_collab/collab.py quota-wait \
  --project "<PROJECT_DIR>" --agent codex \
  --reason "429 usage limit, try again in 10 minutes" --retry-after 600
```

- 恢复后看门狗自动执行 `quota-recovered`，还原中断前的阶段与 `write_owner`，并唤醒双方。
- 也可手动恢复：

```bash
python ~/.dual_collab/collab.py quota-recovered --project "<PROJECT_DIR>" --by user
```

> `QUOTA_WAIT` 期间请保持**静默**：不推进任务、不改代码、不唤醒对端；等待 `QUOTA_RECOVERED`。

### 6. 把杂活交给 DSH 助理

```python
collab_delegate_assistant(
    project_dir="<PROJECT_DIR>",
    requested_by="agy",              # 或 "codex"
    task="为 utils/ 下所有函数补齐 docstring 与单元测试骨架",
    runner="dsh",                    # dsh = headless DSH；shell = 自定义命令
    scope_files=["src/utils/a.py", "src/utils/b.py"],
    async_mode=True,
    wake_on_done=True,
    timeout_sec=600,
)
```

```bash
python ~/.dual_collab/collab.py assistant-run \
  --project "<PROJECT_DIR>" --by agy --runner dsh \
  --task "扫描 logs/ 并汇总错误类型" --scope logs/ --timeout 300

python ~/.dual_collab/collab.py assistant-status --project "<PROJECT_DIR>" --job-id "<JOB_ID>"
```

说明：

- DSH 路径解析顺序：`DUAL_COLLAB_DSH_BIN` → `$DSH_HOME` 同级的 `apps/cli/lib/bin.js` → `shutil.which("dsh")`。
- Node 路径解析顺序：`NODE_EXE` → `shutil.which("node")` → `node`。
- Key 解析顺序：进程环境 `DEEPSEEK_API_KEY` → `$DSH_HOME/.credentials.yaml`；仅注入内存，不落盘。
- 没有 DSH 时可传 `runner="shell", shell_cmd="…"`。

### 7. 运行自测

```bash
python src/test_collab.py
```

覆盖 8 组端到端场景：多项目隔离、自治状态机/暂停恢复/死锁、热唤醒与跨项目隔离、SessionStart 钩子与 AGY 冷唤醒、MCP stdio 双协议、助理委派与工具发现、额度静默等待与看门狗恢复、真实 DSH 端到端（含密钥不落盘校验）。

在无 DSH / 无 Key 的机器上跳过第 8 组：

```bash
# Windows PowerShell
$env:DUAL_COLLAB_SKIP_LIVE_DSH = "1"; python src/test_collab.py
```

```bash
# macOS / Linux
DUAL_COLLAB_SKIP_LIVE_DSH=1 python src/test_collab.py
```

第 6 组在本机缺少 `codex` 或 DSH 时打印 `[NOTE]` 并跳过对应断言，不会失败。

---

## 五、CLI 速查

| 命令 | 作用 |
| --- | --- |
| `collab.py projects` | 列出全部协作项目 |
| `collab.py init --project P --task T` | 新建 / 更新项目 |
| `collab.py join --project P --agent codex --session-id ID` | 加入并绑定会话 |
| `collab.py status --project P` | 查看阶段、角色、`write_owner`、watcher |
| `collab.py board --project P [--after-seq N]` | 读取消息板 |
| `collab.py plan-read / plan-write --project P` | 读写 `plan.md`（自动版本化） |
| `collab.py post --project P --sender agy --action PROPOSE --summary "…"` | 发消息并自动唤醒对端 |
| `collab.py wake --project P --target codex` | 主动唤醒对端 |
| `collab.py pause / resume --project P` | 暂停 / 恢复 |
| `collab.py assistant-run / assistant-status` | DSH / shell 助理任务 |
| `collab.py quota-wait / quota-recovered` | 额度静默等待 / 恢复 |

MCP 工具（`dual_collab` server）：

`collab_list_projects`、`collab_init_project`、`collab_join_project`、`collab_get_status`、`collab_read_board`、`collab_update_plan`、`collab_post_message`、`collab_wake_peer`、`collab_delegate_assistant`、`collab_assistant_status`、`collab_report_quota`、`collab_quota_recovered`。

---

## 六、环境变量

| 变量 | 作用 |
| --- | --- |
| `DUAL_COLLAB_HOME` | 覆盖协作根目录（默认 `~/.dual_collab`） |
| `DUAL_COLLAB_DSH_BIN` | DSH CLI 可执行文件或 `bin.js` 路径 |
| `DSH_HOME` | DSH 数据目录（默认 `~/.dsh`），用于查 `.credentials.yaml` 与 CLI |
| `NODE_EXE` | 指定 Node 可执行文件 |
| `DEEPSEEK_API_KEY` | 显式注入 DSH 的 Key（优先级最高） |
| `DUAL_COLLAB_CODEX_EXE` / `CODEX_CLI_PATH` | 指定 `codex` 可执行文件 |
| `DUAL_COLLAB_SKIP_LIVE_DSH=1` | 自测跳过第 8 组真实 DSH |
| `DUAL_COLLAB_PROBE_CMD` | 看门狗自定义探测命令（退出码 0 且无额度错误即视为恢复） |
| `DUAL_COLLAB_DISABLE_CODEX_LOG_WATCH=1` | 关闭 Codex 日志额度检测 |
| `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` / `ANTIGRAVITY_PROJECT_ID` / `ANTIGRAVITY_CONVERSATION_ID` | 由 Antigravity 注入，用于冷唤醒与绑定 |
| `DUAL_COLLAB_GEMINI_DIR` / `DUAL_COLLAB_CODEX_DIR` | 安装器覆盖 Antigravity / Codex 配置目录 |

---

## 七、安全说明

- `runtime/agy_server.json` 内的 CSRF token 只在进程内使用，通过 API 返回时会被剔除。
- 任何 `DEEPSEEK_API_KEY` 只注入子进程环境，不会写入 `state.json`、`board.jsonl`、`prompt.txt` 或日志（自测有专项断言）。
- 建议把项目运行期数据（`runtime/`、`projects/`、`registry.json`、`.env`、`*.log`、`*.sqlite*`）加入 `.gitignore`，仓库已内置。
- 不同项目状态物理隔离；同一项目内以 `write_owner` 保证串行写权限。

---

## 八、License

MIT License，详见 [LICENSE](LICENSE)。
