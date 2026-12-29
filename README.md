# Agent Fleet · 本机中控台 v3

本机 AI Agent 观测控制台：自动发现并监控本机安装的多个 AI Agent（Hermes / Codex / MiMo / Llama / WorkBuddy / Trae 等），提供运行状态、会话、审批、告警与 Token 用量的一站式只读观测。

## 特性

- **Agent 自动发现**：`agents.json` 目录 + 核心 Agent 探测；安装即自动出现，卸载后连续多次无证据自动标记「已卸载」。
- **API 接入识别**：从各 Agent 的配置文件解析接入的 AI 端点（OpenAI / Anthropic / Gemini / DeepSeek / DashScope / MiMo / NVIDIA 等），在卡片上展示。
- **深数据源接入**：Hermes（REST + 网关实时会话）、MiMo（SQLite 会话库）、Codex（rollouts / 执行）、Llama（llama.cpp 运行时）、WorkBuddy / Trae（进程与路径）。
- **Hermes 审批治理**：实时待审批队列（网关 WebSocket RPC），支持批准/拒绝 + 二次确认。
- **安全基线**：密钥痕迹扫描、配置文件 ACL 检查、只读观测。
- **告警与用量**：Token 24h 汇总、快照新鲜度、降级源提示、自适应轮询 + SSE 实时推送。

## 技术栈

- 后端：Python 标准库 `ThreadingHTTPServer`（无第三方依赖），仅回环监听（默认 `127.0.0.1:8788`）。
- 前端：单文件 `index.html`（无构建、无框架），深色控制台主题。

## 快速开始

要求 Python 3.10+。Windows 为完整功能平台；macOS/Linux 可运行状态诊断（进程、监听端口、权限位探测），Hermes 审批控制管道（Windows 命名管道）仅 Windows 可用。

```powershell
# 1) 配置数据源路径（可选；缺省则用内置探测回退）
Copy-Item config.example.json config.json
# 编辑 config.json：把 <USERNAME> 换成你的用户名，按需调整各 Agent 路径

# 2) 一次性状态诊断（不启动服务，适合 agent / 脚本）
python diagnose.py
python diagnose.py --json

# 3) 启动完整控制台
python server_v3.py
# 或
powershell -File start.ps1
```

Agent 接入方式见 `SKILL.md`。

打开 http://127.0.0.1:8788/ （`localhost` / `[::1]` 亦可）。

`start.ps1` 通过 `AGENT_FLEET_PYTHON` 环境变量指定 Python 解释器，否则按 `$env:LOCALAPPDATA` 下的常见路径与 PATH 自动查找。

## 配置

- `config.json`（由 `config.example.json` 复制而来）：端口、各数据源路径、WorkBuddy / Trae 探测路径、每日 Token 阈值。
- `agents.json`：可发现 Agent 目录，`paths` 支持 `~` / `{appdata}` / `{localappdata}` 占位，`processes` 为进程名/命令行正则，`api_configs` 为用于解析 API 端点的配置文件路径。
- 密钥从各 Agent 自身的 `.env` / 配置文件读取（如 Hermes 的 `API_SERVER_KEY`），**不写死在本仓库**。

## 安全说明

- 服务仅绑定本机回环，不对外监听。
- 写操作（Hermes 审批）采用本机随机令牌 + 回环 Origin 校验 + 二次确认；令牌经 `HttpOnly; SameSite=Strict` Cookie 承载。
- 密钥痕迹扫描只报告「存在与条数」，不展示内容。
- 本工具为**只读观测 + 审批写回**，不修改任何被监控 Agent 的数据。

## 测试

```powershell
python test_platform_probe.py   # 跨平台探测适配层（进程 / ACL / 端口 / 管道路径）
python test_agent_registry.py   # 注册表/自动发现/API 端点识别
python test_approve_endpoint.py # 审批写端点 HTTP 层（进程内 8799 实例）
python test_hermes_control.py   # Hermes 控制管道客户端（故障注入/降级）
```

## 目录结构

```
SKILL.md                 Agent 技能入口（状态诊断）
server_v3.py             后端（快照、各数据源采集、审批写端点、SSE）
diagnose.py              一次性状态诊断 CLI（--json / --full）
platform_probe.py        跨平台探测适配层（进程 / ACL / 监听端口 / 命名管道）
index.html               前端单页
agents.json              可发现 Agent 目录
config.example.json      配置模板（复制为 config.json 使用）
adapters.py              Agent 数据源适配器
hermes_control.py        Hermes 网关控制管道客户端
start.ps1 / watchdog.ps1 启动与看门狗脚本
test_*.py                单元测试
```

## 许可证

木兰宽松许可证第 2 版（Mulan PSL v2），见 [LICENSE](LICENSE)。
