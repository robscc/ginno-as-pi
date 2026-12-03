# ginno-as-pi

把 [Ginno](https://github.com/robscc/ginno)（桌面智能体）伪装成 **pi coding agent**，让 Multica daemon 把它当成一个本地 agent 队友来派活。

```
Multica 平台 ──领任务──▶ multica daemon ──pi 协议──▶ ~/.local/bin/pi (wrapper)
                                                      │
                                                 ginno-pi (shim)
                                                      │ HTTP/WS
                                              Ginno runtime :8787
```

## 能力

| 能力 | 实现 |
|---|---|
| 任务目录 | daemon cwd → `context_folders` + `primary_folder` |
| 技能 | `~/.pi/agent/skills` + cwd `.pi/skills` + `--skill` → 会话级 `skill_paths`（不拼 user query） |
| MCP | 静态解析 Multica `mcp-extension.mjs`（不执行 JS）→ 会话级 `mcp_servers` |
| 带认证 MCP | 凭据走运维信任目录 `mcp_trust_dir`；**令牌值永不转发**（结构保证） |
| 非凭据头 | 仅 grant `passthrough_headers` 声明的头名透传（默认拒绝，无内置名单） |
| 模型 | 清单来自 Ginno `/api/model_configs`；支持 `--provider X --model Y` 与 `provider/model` |
| 会话续接 | Pi `--session` 文件持久绑定 Ginno 会话。上下文变化或查询绑定会话返回 HTTP 404 时，新建 Ginno 会话并更新原 Pi 会话的绑定。 |
| 会话 MCP | 遇到 `pending` 时重连。续接时用当前任务刷新追踪头，也会清除已省略的头。重连和刷新都核对原端点与信任目录。 |
| Code Mode | 按当前回合的审批 ID 发送决定。内层 `bash` 上传回执提供 Markdown 或链接时，shim 自动补到回复。仅返回附件 ID 的智水 CLI 通过服务端任务关联显示附件卡片。 |
| 任务环境 | 7 个 `MULTICA_*` → `env_passthrough`，`multica chat upload` 据此关联附件 |
| 旧 runtime | 每个能力有 OpenAPI marker 探测，缺失即 fail-closed，不留半成品 |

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

## 测试

```bash
python3 -m unittest test_cli test_contract          # CLI 与续接契约测试
python3 e2e_session_mcp.py                           # 真实 runtime + 回环 MCP
python3 e2e_trust_dir.py                             # 带认证 + 信任目录
# Multica oracle：用 daemon 自己的 pi backend 当裁判，见 oracle/README.md
```

## 安全模型

任务载荷（Multica 下发的任何内容）永远不能让自己获得权限：不执行 JS、令牌值在解析时丢弃、
每个 MCP 按 (name, url) 本机预登记、透传头默认拒绝、能力缺失即停止。
详见 `oracle/README.md` 与各 commit message。
