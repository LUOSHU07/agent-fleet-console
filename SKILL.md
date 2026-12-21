---
name: agent-fleet-console
description: 本机 AI Agent 观测控制台（Agent Fleet）的状态诊断技能：发现本机多 Agent（Hermes / Codex / MiMo / Llama / WorkBuddy / Trae 等）运行状态，汇总健康检查、告警、安全基线、24h Token 用量与待审批队列。用户要求“看看本机 Agent 状态 / 哪个 Agent 挂了 / 查告警与 token 用量 / 做安全巡检”时使用。不用于远程机器监控、修改 Agent 配置或代替审批决策。
---

# Agent Fleet 状态诊断

本技能把 `agent-fleet-console` 的只读观测能力收拢为可执行的诊断入口：一次采集快照并给出健康项、告警、安全基线、Token 用量摘要，也可以启动完整控制台。

## 快速诊断（推荐，一次性）

```bash
python diagnose.py            # 人类可读摘要
python diagnose.py --json     # 机器可读 JSON，供 agent / 脚本解析
python diagnose.py --full     # 附带全部告警、健康项与安全检查项
```

- 退出码：`0` 无 error 级告警/安全错误；`1` 存在 error；`2` 快照采集失败。
- `--json` 输出 `{"ok": bool, "summary": {...}}`；`summary` 含 `health{ok,total,failed}`、`alerts{errors,warns,top}`、`security{score,level,errors,warns}`、`tokens_24h{in,out,total,top_model}`、`processes`。
- 采集只读，不改任何 Agent 数据；扫描只报告密钥痕迹的「存在与条数」，不输出明文。

## 完整控制台

```bash
python server_v3.py          # 默认监听 http://127.0.0.1:8787（仅回环）
```

| 路由 | 用途 |
|---|---|
| `GET /api/health` | 健康项与快照状态 |
| `GET /api/snapshot` | 完整快照（agents / tokens / security / alerts / approvals） |
| `GET /api/ready` | 预热是否完成（预热前 ready=false） |
| `GET /api/stream` | SSE 实时推送 |
| `POST /api/approve` | Hermes 审批写回（需本机令牌 + 二次确认，见 `hermes_control.py`） |

服务仅绑定回环地址；写操作需本机随机令牌与回环 Origin 校验，不要对外暴露。

## 判读规则

- 健康项 `ok=false`：先排除「预期关闭」（如 Llama 服务未启动），其余列为异常；
- 告警按 `level` 处理：`error` 优先（Cron 连续失败、安全错误），`warn` 次之；
- `security.score` 越低风险越高，`error` 项须先处理；
- `approvals_control` 为待审批队列；审批决定由人工做出，本技能只报告。

## 跨平台探测

平台差异统一封装在 `platform_probe.py`：

| 接口 | 用途 | Windows | Linux / macOS |
|---|---|---|---|
| `list_processes_raw` | Agent 进程扫描 | PowerShell CIM | `ps` |
| `file_acl_issues` | 密钥文件权限过宽检查 | PowerShell `Get-Acl` | `stat` 权限位 |
| `list_listening_ports` | 监听端口检查 | `Get-NetTCPConnection` | `ss` / `lsof` |
| `gateway_pipe_path` | Hermes 控制管道路径 | 命名管道 | 占位路径（不可用） |

新增平台能力只改这一处，不在上层散落平台判断。

## 验证

```bash
python test_platform_probe.py   # 跨平台探测适配层
python test_agent_registry.py   # 注册表 / 自动发现 / API 端点识别
python test_approve_endpoint.py # 审批写端点 HTTP 层
python test_hermes_control.py   # Hermes 控制管道客户端
```
