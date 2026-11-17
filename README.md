# ginno-as-pi — 把 Ginno 伪装成 pi 接入 Multica

让 Multica daemon 把 Ginno 桌面智能体当成一个本地 coding agent 队友来派活。

## 架构

```
Multica 平台(multica.sf-express.com, Multica SF fork)
        │ 领任务(WebSocket)
        ▼
multica daemon(本机) ──► pi 协议契约:
        │   argv:  pi -p --mode json|rpc --session P [--model M] [--skill S] [--extension E]
        │   stdin: prompt 文本(json) / JSONL 命令(rpc)
        │   stdout: 每行一个 JSON 事件
        ▼
~/.local/bin/pi (→ pi-wrapper.sh, 开关可回切真 pi)
        ▼
ginno-pi (shim) ──► Ginno runtime http://127.0.0.1:8787
        POST /api/sessions          建会话
        WS   /api/ws/sessions/{id}  invoke + 事件流
        GET/PUT /api/mcp            MCP 配置合并
```

## pi 协议契约要点(源自 multica 源码 server/pkg/agent/pi.go)

- 事件类型: `session(v3)` `agent_start` `turn_start` `message_update`(assistantMessageEvent:
  text_delta/thinking_delta) `tool_execution_start/end` `turn_end`(message.usage/stopReason)
  `agent_end` `agent_settled` `error`
- `--session` 文件由 daemon 预建并 flock，shim 只追加
- turn_end 的 stopReason=="error" 有 10 分钟宽限(自动重试语义)，非终态
- `--list-models` 输出 `provider/model` 行
- `--extension` 是 multica 写的临时 JS(registerMcpServer)，shim 正则抠出 server 定义
- prompt 永远不走 argv(Windows shim 重分词问题)，json 模式 stdin 读到 EOF

## ~/.pi 接管

| pi 资源 | shim 行为 |
|---|---|
| `~/.pi/agent/skills/*/SKILL.md` | 原生发现 + `--skill` 显式路径 → 注入 Ginno prompt preamble |
| `~/.pi/agent/mcp.json` + `--extension` JS | 抠 server 定义 → read-merge-write 进 Ginno `/api/mcp` |
| `~/.pi/agent/settings.json` defaultModel | 作为会话模型偏好上报 |

## 开关

- 回切真 pi: `export GINNO_PI_REAL=1` 或 `touch ~/.config/pi-shim/off`
- 无头权限自动放行: `GINNO_PI_AUTO_ALLOW=0` 改为拒绝
- Ginno 地址: `GINNO_PI_URL`(默认 http://127.0.0.1:8787)

## 已部署状态(2026-11-17)

- `~/.local/bin/pi` → `pi-wrapper.sh`(真 pi 移回 `/opt/homebrew/bin/pi` 直达)
- `~/.local/bin/ginno-pi` → 本仓 shim(symlink)
- daemon 已重新探测(pi runtime online, 本机 SF01379849MACXY)
- IBU-ADES 空间已建 agent「Ginno ()」(3b014368-0d8a-41c8-bbb2-6fdce01a0547)
- 冒烟: json/rpc 双模式 + `--list-models` 全通
- ⏳ 板上真实需求派发: issue 创建被 SF fork 闸到治水 MCP(`Please use multica_mcp
  to create requirements`)，需走产品空间 633 建链路(原始→用户→系统需求)

## 已知边界

- steer(RPC 补充)只回执 queued，不真正注入运行中 turn(Ginno steer 通道待接)
- usage 事件字段按 engine.py 的 `turn` 口径累加，token 统计可能为 0(网关不回 usage 时)
- shim 依赖 ginno runtime venv 的 python(websockets 15)做 shebang，换机需改路径
