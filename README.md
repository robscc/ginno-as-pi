# ginno-as-pi

把 [Ginno](https://github.com/robscc/ginno)（桌面智能体）伪装成 **pi coding agent**，让 Multica 派单或在 Orca 的原生聊天中运行 Ginno。

```
Multica 平台 ──领任务──▶ multica daemon ──pi 协议──▶ ~/.local/bin/pi (wrapper)
                                                      │
                                                 ginno-pi (shim)
                                                      │ HTTP/WS
                                              Ginno runtime :8787
```

## Orca 原生聊天

1. 启动 Ginno 桌面应用。适配器默认连接本机 `http://127.0.0.1:8787`，可在 Orca 的 Pi 环境变量里用 `GINNO_PI_URL` 指定同机的另一个 Runtime。
2. 在 Orca 的 **Settings → Agents → Pi** 中将 **Command** 设为 `/绝对路径/ginno-as-pi/ginno-pi --orca`，并选 **Chat**。Orca 会添加 `--mode rpc` 和会话参数。接入只需调整这个代理条目。
3. 在目标工作树新开 Pi 聊天。工作目录和显式传入的技能随新会话挂载。Orca 的启动说明作为首次普通消息的上下文传给 Ginno。

Orca 可发现 Ginno 模型、打开和续接同一工作树的会话、接收流式文本和工具进度、停止回合、切换模型和回答 Ginno 的审批或提问。适配器用 Pi v3 JSONL 保存会话和消息，实际上下文由绑定的 Ginno 会话维护。

接入面向 Orca 的本机原生聊天。Pi 终端界面、跨工作树 fork、Pi JavaScript 扩展及 Orca Bots 的只读/禁用工具模式需要各自的运行时支持。要重新使用原生 Pi，恢复 Orca 的 Pi Command。

## Multica 能力

| 能力 | 实现 |
|---|---|
| 任务目录 | daemon cwd → `context_folders` + `primary_folder` |
| 技能 | `~/.pi/agent/skills` + cwd `.pi/skills` + `--skill` → 会话级 `skill_paths`（不拼 user query） |
| MCP | 静态解析 Multica `mcp-extension.mjs`（不执行 JS）→ 会话级 `mcp_servers` |
| 带认证 MCP | 默认使用 Runtime 的本机信任配置。可指定 `GINNO_PI_MCP_TRUST_DIR`，由 Runtime 读取凭据文件。 |
| 非凭据头 | 透传 grant 的 `passthrough_headers` 已授权头。未知头只记录名称。 |
| 信任目录升级 | `GINNO_PI_MCP_PROMOTE=1` 时，任务未声明但信任目录里已登记（且声明了 `passthrough_headers`）的服务会被补成会话级连接；透传头的值只从任务 env 取（目前仅 `x-multica-task-id ← MULTICA_TASK_ID`），无映射或缺值则跳过。默认关闭。 |
| 模型 | 清单来自 Ginno `/api/model_configs`；支持 `--provider X --model Y` 与 `provider/model` |
| 会话续接 | Pi `--session` 文件持久绑定 Ginno 会话。上下文变化或查询绑定会话返回 HTTP 404 时，新建 Ginno 会话并更新原 Pi 会话的绑定。 |
| 会话 MCP | 遇到 `pending` 时重连。续接时用当前任务刷新追踪头，也会清除已省略的头。重连和刷新都核对原端点与信任目录。 |
| Code Mode | 按当前回合的审批 ID 发送决定。内层 `bash` 上传回执提供 Markdown 或链接时，shim 自动补到回复。仅返回附件 ID 的智水 CLI 通过服务端任务关联显示附件卡片。 |
| 任务环境 | 通过本机 WebSocket 给当前回合的 bash 交付任务身份、CLI 路径、任务配置、调度参数、临时目录及 `mat_` 凭据。 |
| 旧 runtime | 支持 `env_passthrough` v2 的 Runtime 继续使用原白名单。shim 按名称提示无法传递的字段。 |

## 安装

```bash
git clone <repo> && cd ginno-as-pi
ln -s "$PWD/ginno-pi" ~/.local/bin/ginno-pi
ln -s "$PWD/pi-wrapper.sh" ~/.local/bin/pi      # 回切真 pi: GINNO_PI_REAL=1 或 touch ~/.config/pi-shim/off
```

shim shebang 指向 Ginno runtime venv（需 `websockets`），换机改第一行。

## 运维：带认证的 MCP（一次性）

信任目录由 Ginno 的 `session-trust.json` 中 `directories` 白名单放行（路径见 Ginno 文档 `docs/session-mcp-api.md`）。然后：

```bash
# 登记 server + 生成 0600 凭据占位
GINNO_PI_MCP_TRUST_DIR=<allowlisted-dir> ginno-pi --trust-init "KMC-MCP=https://host/mcp" \
    --trust-init-auth-header "Knowledge-Token" --trust-init-passthrough "X-Multica-Task-Id"
# 把令牌写进 <allowlisted-dir>/session-credentials/<ref>（chmod 600），不要发到任何对话里
# daemon 环境注入 GINNO_PI_MCP_TRUST_DIR（launchd plist EnvironmentVariables）
```

## 会话级 stdio MCP

`ginno-pi` 可把扩展里 `type: "stdio"`、`transport: "stdio"`，或由 `command` 推断的本地配置交给 Ginno Runtime。启动命令、参数及环境须在 Ginno 本机全局 `mcp/session-trust.json` 中精确审批。用 Ginno 的「设置 → MCP 服务器 → 添加本地 MCP server」生成并核对条目。`--trust-init` 仍用于 HTTP 信任目录。Runtime 需发布 `x-ginno-session-mcp-stdio: 1`，且需要 macOS 或 Linux。

适配器只解析扩展里的数据。命令由授权后的 Runtime 启动。原生 Pi 的扩展和用户级 MCP 配置仍由 Pi 管理。续接文件保存启动配置摘要。[Ginno 会话 MCP 契约](https://github.com/robscc/ginno/blob/main/docs/session-mcp-api.md)

## 测试

```bash
python3 -m unittest test_cli test_contract test_orca_pi  # CLI 与会话契约测试
python3 e2e_session_mcp.py                           # 真实 runtime + 回环 MCP
python3 e2e_trust_dir.py                             # 带认证 + 信任目录
# Multica oracle：用 daemon 自己的 pi backend 当裁判，见 oracle/README.md
```

## 安全模型

MCP 从扩展静态取配置，按服务器名称和 URL 核对本机授权。认证值由 Runtime 读本机信任文件所引用的凭据。`MULTICA_TOKEN` 走独立的本机回合通道，仅供该任务的 bash 使用。
详见 `oracle/README.md` 与各 commit message。
