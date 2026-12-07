"""Pi JSONL RPC server for Orca's native chat, backed by Ginno sessions."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

_APPROVAL_FIELDS = ("runId", "parentToolCallId", "innerCallId", "approvalId")
_USAGE_FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_tokens",
    "cacheWrite": "cache_creation_tokens",
}
_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_MAX_FRAME = 1_048_576  # Ginno's WebSocket request limit.
_BACKGROUND_EXTENSION = "orca-background-work.ts"


def emit(record: dict) -> None:
    print(json.dumps(record, ensure_ascii=False), flush=True)


def reply(request: dict, data=None, *, error: str | None = None) -> None:
    frame = {
        "type": "response",
        "id": request.get("id"),
        "command": request.get("type"),
        "success": error is None,
    }
    if error is not None:
        frame["error"] = error
    elif data is not None:
        frame["data"] = data
    emit(frame)


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def write_frame(payload: dict) -> str:
    frame = json.dumps(payload, ensure_ascii=False)
    if len(frame.encode("utf-8")) > _MAX_FRAME:
        raise ValueError("Message and attachments exceed Ginno's 1 MiB WebSocket limit")
    return frame


class Journal:
    """A Pi v3 transcript and its Ginno binding, scoped to one worktree."""

    def __init__(self, directory: Path, cwd: Path, runtime: str, source: str | None = None):
        self.entries: list[dict] = []
        self.session: str | None = None
        self.lock = None
        self.file = None
        if source:
            path = Path(source).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("Pi session must be a transcript file")
        else:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            identity = str(uuid4())
            path = directory / f"{timestamp().replace(':', '-').replace('.', '-')}_{identity}.jsonl"
        self.path = path
        self.lock = open(path.with_name(path.name + ".ginno.lock"), "a", opener=_private_file)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if source:
                with path.open(encoding="utf-8") as stream:
                    header = json.loads(stream.readline(8192))
                    if (
                        header.get("type") != "session"
                        or header.get("ginnoClient") != "orca"
                        or header.get("version") != 3
                        or header.get("cwd") != str(cwd)
                        or header.get("ginnoRuntime") != runtime
                        or not header.get("id")
                    ):
                        raise ValueError("Session belongs to another worktree, runtime or Pi client")
                    for line in stream:
                        row = json.loads(line)
                        if row.get("parentId") != self.leaf or not row.get("id"):
                            raise ValueError("Ginno's Pi transcript has an invalid entry chain")
                        if row.get("type") == "custom" and row.get("customType") == "ginno-session":
                            identity = row.get("data", {}).get("sessionId")
                            if self.session or not isinstance(identity, str) or not identity:
                                raise ValueError("Ginno's Pi transcript has an invalid session binding")
                            self.session = identity
                        self.entries.append(row)
            else:
                header = {
                    "type": "session",
                    "version": 3,
                    "id": identity,
                    "timestamp": timestamp(),
                    "cwd": str(cwd),
                    "ginnoClient": "orca",
                    "ginnoRuntime": runtime,
                }
            self.id = header["id"]
            self.file = open(path, "a" if source else "x", encoding="utf-8", opener=_private_file)
            if not source:
                self.write(header)
        except BaseException:
            self.close()
            raise

    @property
    def leaf(self) -> str | None:
        return self.entries[-1]["id"] if self.entries else None

    @property
    def messages(self) -> list[dict]:
        return [entry["message"] for entry in self.entries if entry["type"] == "message"]

    def write(self, row: dict) -> None:
        self.file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.file.flush()

    def append(self, kind: str, **fields) -> None:
        row = {
            "type": kind,
            "id": uuid4().hex[:16],
            "parentId": self.leaf,
            "timestamp": timestamp(),
            **fields,
        }
        self.write(row)
        self.entries.append(row)

    def bind(self, session_id: str) -> None:
        self.append("custom", customType="ginno-session", data={"sessionId": session_id})
        self.session = session_id

    def close(self) -> None:
        if self.file:
            self.file.close()
        if self.lock:
            self.lock.close()


def _private_file(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


class Turn:
    def __init__(self, request: dict, payload: dict):
        self.request = request
        self.payload = payload
        self.id = uuid4().hex
        self.ws = None
        self.accepted = False
        self.active = False
        self.stopping = False
        self.error: str | None = None
        self.task: asyncio.Task | None = None
        self.dialogs: dict[str, tuple] = {}
        self.approvals: dict[str, tuple[str, ...]] = {}
        self.turn_ids = {self.id}
        self.steers: dict[str, tuple[dict, dict]] = {}
        self.tools: dict[str, dict] = {}
        self.blocks: list[dict] = []
        self.usage = dict.fromkeys(_USAGE_FIELDS, 0)
        self.assistant_started = False


class Bridge:
    def __init__(self, args, cli: dict):
        self.cli = cli
        self.cwd = Path.cwd().resolve()
        self.runtime = cli["BASE"].rstrip("/")
        self.ws_base = cli["WS_BASE"].rstrip("/")
        self.folder_id = None
        self.skill_dirs = []
        self.instructions = ""
        self.instructions_sent = False
        self.model = None
        self.meta: dict = {}
        self.journal: Journal | None = None
        self.turn: Turn | None = None
        self.queued: deque[tuple[dict, dict]] = deque()
        self.closing = False
        self.compaction: asyncio.Task | None = None
        self.context_usage = None
        self.dialog_sequence = 0
        agent_home = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
        encoded_cwd = re.sub(r"[/\\:]", "-", str(self.cwd).lstrip("/\\"))
        self.directory = (
            Path(args.session_dir or agent_home / "sessions" / f"--{encoded_cwd}--")
            .expanduser()
            .resolve()
        )
        self.effort = args.thinking or "off"
        self.ginno_effort = args.thinking
        for extension in args.extension:
            probe = os.environ.get("ORCA_PI_BACKGROUND_WORK_DIR")
            path = Path(extension).resolve()
            if not probe or path != Path(probe).resolve().parent.parent / _BACKGROUND_EXTENSION:
                raise ValueError(f"Pi extension is unavailable with Ginno: {path.name}")
        if (
            args.tools is not None
            or args.no_tools
            or args.no_builtin_tools
            or args.no_mcp
            or args.exclude_tools
        ):
            raise ValueError(
                "Orca's Pi tool and MCP restrictions cannot be enforced by this Ginno bridge"
            )
        if args.fork:
            raise ValueError(
                "Pi transcript forks are unavailable with Ginno. Start a new chat in the target worktree"
            )
        if args.no_session and args.session:
            raise ValueError("--no-session cannot be combined with --session")
        self.models, default = cli["model_catalog"]()
        if args.model or args.provider:
            self.model = cli["resolve_model"](args.model, args.provider) or default
        else:
            self.model = default
        if args.no_session:
            return
        for name in args.append_system_prompt:
            with Path(name).expanduser().open(encoding="utf-8") as file:
                self.instructions += file.read(100_001) + "\n"
            if len(self.instructions.encode()) > 100_000:
                raise ValueError("Orca instructions exceed 100,000 bytes")
        self.instructions = self.instructions.strip()
        if not args.no_skills and args.skill:
            self.skill_dirs = cli["collect_skill_dirs"](args.skill, include_defaults=False)
            cli["require_skill_paths_support"]()
        self.switch_journal(args.session)

    def http(self, path: str, body=None, method: str | None = None) -> dict:
        return self.cli["http_json"](path, body, method=method)

    def session_path(self, session_id: str | None = None) -> str:
        return "/api/sessions/" + quote(session_id or self.journal.session, safe="")

    def switch_journal(self, source: str | None) -> None:
        if self.journal and source and Path(source).expanduser().resolve() == self.journal.path:
            return
        journal = Journal(self.directory, self.cwd, self.runtime, source)
        try:
            session = self.http(self.session_path(journal.session)) if journal.session else {}
            if journal.session:
                bound = session.get("primary_folder")
                scope = {
                    "folder_id": bound,
                    "cwd": str(self.cwd),
                    "skill_dirs": self.skill_dirs,
                }
                if (
                    session.get("id") != journal.session
                    or not bound
                    or session.get("primary_path") != str(self.cwd)
                    or not self.cli["session_context_matches"](session, scope)
                ):
                    raise ValueError("Ginno session context changed; cannot resume in this worktree")
        except BaseException:
            journal.close()
            raise
        if self.journal:
            self.journal.close()
        self.journal = journal
        self.meta = session
        self.instructions_sent = False
        self.context_usage = None
        if session:
            self.update_model(session)

    def update_model(self, session: dict) -> None:
        provider = session.get("provider") or session.get("model_provider")
        name = session.get("model_name") or session.get("model")
        if isinstance(provider, str) and isinstance(name, str):
            self.model = next(
                (
                    model
                    for model in self.models
                    if (model["provider"], model["id"]) == (provider, name)
                ),
                {"provider": provider, "id": name, "name": name},
            )
        effort = session.get("thinking_effort")
        if effort in _EFFORTS or effort == "auto":
            self.ginno_effort = effort
            self.effort = effort if effort != "auto" else "off"

    async def ensure_session(self) -> str:
        if self.journal.session:
            return self.journal.session
        if not self.folder_id:
            self.folder_id = await asyncio.to_thread(self.cli["mount_cwd_folder"], str(self.cwd))
        if not self.folder_id:
            raise ValueError("Ginno could not mount Orca's working directory")
        body = {
            "project_slug": "default",
            "workspace": "main",
            "context_folders": [self.folder_id],
            "primary_folder": self.folder_id,
            "skill_paths": self.skill_dirs,
        }
        if self.model:
            body.update(provider=self.model["provider"], model=self.model["id"])
        if self.ginno_effort:
            body["thinking_effort"] = self.ginno_effort
        if title := self.meta.get("title"):
            body["title"] = title
        session = await asyncio.to_thread(self.http, "/api/sessions", body)
        session_id = session.get("id") or session.get("session_id")
        scope = {
            "folder_id": self.folder_id,
            "cwd": str(self.cwd),
            "skill_dirs": self.skill_dirs,
        }
        if not isinstance(session_id, str) or not self.cli["session_context_matches"](session, scope):
            raise ValueError("Ginno did not retain the requested worktree or skills")
        self.journal.bind(session_id)
        self.meta = session
        self.update_model(session)
        return session_id

    async def change_session(self, patch: dict) -> None:
        if self.turn or self.compaction:
            raise ValueError("Wait for the active turn before changing session options")
        if self.journal.session:
            result = await asyncio.to_thread(self.http, self.session_path(), patch, "PATCH")
            if result.get("ok") is not True or not isinstance(result.get("session"), dict):
                raise ValueError("Ginno did not save the requested session options")
            self.meta = result["session"]
            self.update_model(self.meta)
        else:
            self.meta.update(patch)
            self.update_model(self.meta)

    def state(self) -> dict:
        journal = self.journal
        state = {
            "model": self.model,
            "thinkingLevel": self.effort,
            "isStreaming": self.turn is not None,
            "isCompacting": self.compaction is not None,
            "pendingMessageCount": len(self.queued) + (len(self.turn.steers) if self.turn else 0),
            "messageCount": len(journal.messages) if journal else 0,
            "steeringMode": "all",
            "followUpMode": "one-at-a-time",
        }
        if journal:
            state.update(sessionFile=str(journal.path), sessionId=journal.id)
            if title := self.meta.get("title"):
                state["sessionName"] = title
        return state

    def emit_message(self, message: dict) -> None:
        self.journal.append("message", message=message)
        emit({"type": "message_end", "message": message})

    def emit_user(self, payload: dict) -> None:
        text = payload["message"]
        content = ([{"type": "text", "text": text}] if text else []) + [
            {"type": "image", "mimeType": image["media_type"], "data": image["data"]}
            for image in payload.get("images", [])
        ]
        self.emit_message({"role": "user", "content": content, "timestamp": int(time.time() * 1000)})

    def append_delta(self, turn: Turn, kind: str, text: str) -> None:
        if not turn.assistant_started:
            emit(
                {
                    "type": "message_start",
                    "message": {"role": "assistant", "content": []},
                }
            )
            turn.assistant_started = True
        blocks = turn.blocks
        if not blocks or blocks[-1]["type"] != kind:
            blocks.append({"type": kind, kind: ""})
        blocks[-1][kind] += text
        emit(
            {
                "type": "message_update",
                "assistantMessageEvent": {
                    "type": kind + "_delta",
                    "contentIndex": len(blocks) - 1,
                    "delta": text,
                },
            }
        )

    def tool_event(self, turn: Turn, kind: str, event: dict) -> None:
        tool_id = event.get("id")
        if not tool_id:
            return
        if kind == "tool.start":
            name = event.get("name") or "tool"
            tool = turn.tools[tool_id] = {"name": name, "args": {}}
            emit(
                {
                    "type": "tool_execution_start",
                    "toolCallId": tool_id,
                    "toolName": name,
                    "args": tool["args"],
                }
            )
            return
        tool = turn.tools.setdefault(tool_id, {"name": event.get("name") or "tool", "args": {}})
        if kind == "tool.args":
            tool["args"] = event.get("args") or {"preview": event.get("preview", "")}
            emit(
                {
                    "type": "tool_execution_update",
                    "toolCallId": tool_id,
                    "toolName": tool["name"],
                    "args": tool["args"],
                }
            )
            return
        value = event.get("content", "")
        content = [
            {
                "type": "text",
                "text": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False),
            }
        ]
        tool["result"] = {
            "role": "toolResult",
            "toolCallId": tool_id,
            "toolName": tool["name"],
            "content": content,
            "isError": bool(event.get("is_error") or event.get("error")),
            "timestamp": int(time.time() * 1000),
        }
        emit(
            {
                "type": "tool_execution_end",
                "toolCallId": tool_id,
                "toolName": tool["name"],
                "result": {"content": content},
                "isError": tool["result"]["isError"],
            }
        )

    async def open_socket(self, session_id: str):
        from websockets.asyncio.client import connect

        ws = await connect(
            f"{self.ws_base}/api/ws/sessions/{quote(session_id, safe='')}",
            open_timeout=6,
            close_timeout=1,
        )
        try:
            await ws.send(write_frame({"type": "turn_state", "include_reasoning_summaries": False}))
            async with asyncio.timeout(5):
                async for line in ws:
                    event = json.loads(line)
                    if event.get("event") != "turn.state":
                        continue
                    if event.get("running") or event.get("compacting"):
                        raise ValueError("This Ginno session already has active work")
                    return ws
            raise ValueError("Ginno closed the connection during the session check")
        except BaseException:
            await ws.close()
            raise

    async def run_turn(self, turn: Turn) -> None:
        ws = None
        try:
            session_id = await self.ensure_session()
            if turn.stopping:
                raise ValueError("Prompt cancelled before submission")
            ws = turn.ws = await self.open_socket(session_id)
            if turn.stopping:
                raise ValueError("Prompt cancelled before submission")
            prompt = turn.payload["message"]
            attach_instructions = (
                self.instructions and not self.instructions_sent and not prompt.lstrip().startswith("/")
            )
            if attach_instructions:
                prompt = f"<orca_session_instructions>\n{self.instructions}\n</orca_session_instructions>\n\n{prompt}"
            await ws.send(
                write_frame(
                    {
                        **turn.payload,
                        "type": "invoke",
                        "message": prompt,
                        "turn_id": turn.id,
                    }
                )
            )
            async for line in ws:
                event = json.loads(line)
                kind = event.get("event")
                frame_turn = event.get("turn_id")
                if kind == "permission.ack" and event.get("approvalId") in turn.approvals:
                    if event.get("accepted") is not True:
                        raise ValueError("Ginno rejected the Code Mode approval")
                    continue
                if frame_turn not in turn.turn_ids:
                    receipt = tuple(event.get(key) for key in _APPROVAL_FIELDS[:-1])
                    if (
                        kind != "repl.inner.end"
                        or not frame_turn
                        or event.get("frame_session") != session_id
                        or receipt not in turn.approvals.values()
                    ):
                        continue
                    turn.turn_ids.add(frame_turn)
                if kind == "error" or (
                    kind == "notice" and str(event.get("i18n_key", "")).startswith("stream.busy_wait")
                ):
                    turn.error = event.get("message") or "Ginno could not complete the prompt"
                    break
                if not turn.accepted and kind in {
                    "turn.start",
                    "notice",
                    "message.end",
                    "token.delta",
                    "turn.stopped",
                }:
                    self.begin_turn(turn)
                    if attach_instructions:
                        self.instructions_sent = True
                    if turn.stopping and kind not in {"message.end", "turn.stopped"}:
                        await ws.send(write_frame({"type": "stop", "turn_id": turn.id}))
                if kind in {"message.end", "turn.stopped"}:
                    if kind == "turn.stopped":
                        turn.stopping = True
                    break
                await self.handle_event(turn, kind, event)
            else:
                turn.error = "Ginno connection closed before the turn finished"
        except (OSError, ValueError, TimeoutError) as error:
            turn.error = str(error)
        except Exception as error:
            turn.error = f"Ginno session connection failed: {error}"
        finally:
            turn.active = False
            if ws:
                await ws.close()
            self.finish_turn(turn)

    def begin_turn(self, turn: Turn) -> None:
        turn.accepted = turn.active = True
        if turn.request:
            reply(turn.request, {"disposition": "started", "agentInvoked": True})
        emit({"type": "agent_start"})
        emit({"type": "turn_start"})
        self.emit_user(turn.payload)

    def finish_turn(self, turn: Turn) -> None:
        if not turn.accepted:
            if turn.request:
                reply(turn.request, error=turn.error or "Ginno did not accept the prompt")
        else:
            tools = [
                {
                    "type": "toolCall",
                    "id": key,
                    "name": tool["name"],
                    "arguments": tool["args"],
                }
                for key, tool in turn.tools.items()
                if "result" in tool
            ]
            stop_reason = "error" if turn.error else "aborted" if turn.stopping else "stop"
            message = {
                "role": "assistant",
                "content": turn.blocks + tools,
                "timestamp": int(time.time() * 1000),
                "stopReason": stop_reason,
                "usage": {**turn.usage, "totalTokens": sum(turn.usage.values())},
                "provider": (self.model or {}).get("provider", "ginno"),
                "model": (self.model or {}).get("id", "ginno-default"),
                "api": "openai-completions",
            }
            if turn.error:
                message["errorMessage"] = turn.error
            self.emit_message(message)
            for tool in turn.tools.values():
                if result := tool.get("result"):
                    self.journal.append("message", message=result)
            emit({"type": "turn_end", "message": message})
            emit({"type": "agent_end", "messages": []})
        for request, _ in turn.steers.values():
            if request:
                reply(
                    request,
                    error="Ginno ended the turn before accepting the steering message",
                )
        self.turn = None
        # Orca probes get_state immediately on settlement. Any queued input is
        # already represented in its pending-message count at that point.
        if self.queued and not self.closing and not turn.stopping and not turn.error:
            _, payload = self.queued.popleft()
            self.start_turn({}, payload)
        else:
            self.queued.clear()
        if turn.accepted:
            emit({"type": "agent_settled"})

    async def handle_event(self, turn: Turn, kind: str, event: dict) -> None:
        if kind in {"token.delta", "thinking.delta"}:
            text = event.get("content") or event.get("delta")
            if isinstance(text, str) and text:
                self.append_delta(turn, "text" if kind == "token.delta" else "thinking", text)
        elif kind in {"tool.start", "tool.args", "tool.end"}:
            self.tool_event(turn, kind, event)
        elif kind == "usage":
            usage = event.get("turn") or {}
            sample = {key: usage.get(field, 0) or 0 for key, field in _USAGE_FIELDS.items()}
            # Ginno input includes cached tokens. Pi reports them separately.
            sample["input"] = max(0, sample["input"] - sample["cacheRead"] - sample["cacheWrite"])
            for key, count in sample.items():
                turn.usage[key] += count
            context = event.get("context") or {}
            if context.get("window") and context.get("tokens") is not None:
                self.context_usage = {
                    "contextWindow": context["window"],
                    "tokens": context["tokens"],
                }
        elif kind == "notice" and isinstance(event.get("message"), str) and not turn.blocks:
            self.append_delta(turn, "text", event["message"])
        elif kind == "permission.request":
            target = {key: event[key] for key in _APPROVAL_FIELDS if key in event}
            if target and (
                len(target) != len(_APPROVAL_FIELDS)
                or not all(isinstance(v, str) and v for v in target.values())
            ):
                raise ValueError("Ginno sent an incomplete approval request")
            detail = event.get("args_preview") or event.get("preview") or event.get("args") or ""
            if target.get("approvalId") in turn.approvals:
                return
            self.dialog(
                turn,
                ("permission", target, event["turn_id"]),
                "confirm",
                f"Allow Ginno tool {event.get('tool') or 'call'}?",
                str(detail)[:2400],
            )
        elif kind == "user.question":
            questions = event.get("questions") if event.get("multi") else [event]
            if questions:
                self.question(turn, questions, bool(event.get("multi")), [])
        elif kind in {"steer.accepted", "steer.answered", "steer.absorbed"}:
            if pending := turn.steers.pop(event.get("steer_id"), None):
                request, payload = pending
                if request:
                    reply(request, {"disposition": "queued"})
                if kind == "steer.accepted":
                    turn.steers[event["steer_id"]] = ({}, payload)
                else:
                    self.emit_user(payload)

    def dialog(
        self,
        turn: Turn,
        data: tuple,
        method: str,
        title: str,
        message: str = "",
        **extra,
    ) -> None:
        if data[0] == "permission" and data in turn.dialogs.values():
            return
        self.dialog_sequence += 1
        key = f"ginno-{turn.id}-{self.dialog_sequence}"
        turn.dialogs[key] = data
        emit(
            {
                "type": "extension_ui_request",
                "id": key,
                "method": method,
                "title": title,
                "message": message,
                **extra,
            }
        )

    def question(self, turn: Turn, questions: list, multi: bool, answers: list, *, free=False) -> None:
        q = questions[len(answers)]
        question = q.get("question") or "Ginno needs your input"
        options = q.get("options") or []
        other = "其他（自由输入）"
        while other in options:
            other += "…"
        if options and not free:
            labels = [*options, *([other] if q.get("allow_free_text", True) else [])]
            self.dialog(
                turn,
                ("question", questions, multi, answers, options, other),
                "select",
                question,
                options=labels,
            )
        else:
            self.dialog(
                turn,
                ("question", questions, multi, answers, [], None),
                "input",
                question,
            )

    async def resolve_dialog(self, request: dict) -> None:
        turn = self.turn
        if not turn or not turn.active or turn.stopping:
            return
        data = turn.dialogs.pop(request.get("id"), None)
        if not data:
            return
        if data[0] == "permission":
            decision = (
                "allow" if request.get("confirmed") is True and not request.get("cancelled") else "deny"
            )
            _, target, frame_turn = data
            if target:
                turn.approvals[target["approvalId"]] = tuple(
                    target[key] for key in _APPROVAL_FIELDS[:-1]
                )
            payload = {
                "type": "permission_response",
                "turn_id": frame_turn,
                "decision": decision,
                **target,
            }
        else:
            _, questions, multi, answers, options, other = data
            value = request.get("value")
            answer = {"skip": True}
            if not request.get("cancelled") and isinstance(value, str) and value:
                if other is not None and value == other:
                    self.question(turn, questions, multi, answers, free=True)
                    return
                if not options or value in options:
                    answer = {
                        "answer": value,
                        "option_index": options.index(value) if options else None,
                    }
            answers = [*answers, answer]
            if len(answers) < len(questions):
                self.question(turn, questions, multi, answers)
                return
            payload = (
                {"type": "user_answer", "multi": True, "answers": answers}
                if multi
                else {"type": "user_answer", **answer}
            )
        await turn.ws.send(write_frame(payload))

    @staticmethod
    def prompt_payload(request: dict) -> dict:
        text = request.get("message", "")
        if not isinstance(text, str):
            raise ValueError("Prompt message must be text")
        images = []
        for image in request.get("images") or []:
            if (
                not isinstance(image, dict)
                or not isinstance(image.get("data"), str)
                or image.get("mimeType") not in {"image/png", "image/jpeg", "image/gif", "image/webp"}
            ):
                raise ValueError("Unsupported Pi image attachment")
            images.append({"data": image["data"], "media_type": image["mimeType"]})
        if not text.strip() and not images:
            raise ValueError("Prompt is empty")
        payload = {"message": text, **({"images": images} if images else {})}
        write_frame(payload)
        return payload

    def start_turn(self, request: dict, payload: dict) -> None:
        turn = self.turn = Turn(request, payload)
        turn.task = asyncio.create_task(self.run_turn(turn))

    async def submit(self, request: dict) -> None:
        payload = self.prompt_payload(request)
        if self.compaction:
            raise ValueError("Ginno is compacting this session")
        if not self.turn:
            self.start_turn(request, payload)
            return
        turn = self.turn
        command = request["type"]
        behavior = request.get("streamingBehavior")
        if turn.stopping:
            raise ValueError("Wait for the current turn to stop")
        if command == "follow_up" or behavior == "followUp":
            if len(self.queued) >= 20:
                raise ValueError("Ginno follow-up queue is full")
            self.queued.append((request, payload))
            reply(request, {"disposition": "queued"})
        elif command == "steer" or behavior == "steer":
            if not turn.active or payload["message"].lstrip().startswith("/"):
                raise ValueError(
                    "Wait for Ginno to start streaming before steering with a regular message"
                )
            steer_id = uuid4().hex
            frame = write_frame({**payload, "type": "steer", "steer_id": steer_id, "turn_id": turn.id})
            turn.steers[steer_id] = (request, payload)
            try:
                await turn.ws.send(frame)
            except Exception:
                turn.steers.pop(steer_id, None)
                raise
        else:
            raise ValueError("A Ginno turn is already running")

    async def abort(self) -> None:
        self.queued.clear()
        if turn := self.turn:
            if not turn.stopping:
                turn.stopping = True
                if turn.active:
                    await turn.ws.send(write_frame({"type": "stop", "turn_id": turn.id}))

    async def compact(self, request: dict) -> None:
        ws = None
        try:
            session_id = await self.ensure_session()
            ws = await self.open_socket(session_id)
            turn_id = uuid4().hex
            await ws.send(write_frame({"type": "invoke", "message": "/compact", "turn_id": turn_id}))
            async for line in ws:
                event = json.loads(line)
                if event.get("turn_id") != turn_id:
                    continue
                outcome = event.get("compaction_outcome")
                if outcome == "saved":
                    reply(request, {"summary": event.get("message", "")})
                    return
                if outcome == "skipped":
                    raise ValueError("Nothing to compact (session too small)")
                if outcome == "failed" or event.get("event") == "error":
                    raise ValueError(event.get("message") or "Ginno compaction failed")
            raise ValueError("Ginno connection closed before compaction finished")
        except Exception as error:
            reply(request, error=str(error))
        finally:
            if ws:
                await ws.close()
            self.compaction = None

    async def dispatch(self, request: dict) -> None:
        command = request.get("type")
        if command == "get_state":
            reply(request, self.state())
        elif command == "get_available_models":
            reply(request, {"models": self.models})
        elif command == "get_commands":
            reply(request, {"commands": []})
        elif command == "get_available_thinking_levels":
            reply(request, {"levels": list(_EFFORTS)})
        elif not self.journal:
            raise ValueError("This Pi child is only available for discovery")
        elif command in {"prompt", "steer", "follow_up"}:
            await self.submit(request)
        elif command == "abort":
            await self.abort()
            reply(request)
        elif command == "extension_ui_response":
            await self.resolve_dialog(request)
        elif command == "get_entries":
            entries = self.journal.entries
            since = request.get("since")
            if since is not None:
                index = next((i for i, entry in enumerate(entries) if entry["id"] == since), None)
                if index is None:
                    raise ValueError(f"Entry not found: {since}")
                entries = entries[index + 1 :]
            reply(request, {"entries": entries, "leafId": self.journal.leaf})
        elif command == "get_messages":
            reply(request, {"messages": self.journal.messages})
        elif command == "get_session_stats":
            reply(
                request,
                {"contextUsage": self.context_usage} if self.context_usage else {},
            )
        elif command == "get_last_assistant_text":
            message = next(
                (entry for entry in reversed(self.journal.messages) if entry["role"] == "assistant"),
                {},
            )
            reply(
                request,
                {
                    "text": "".join(
                        block["text"] for block in message.get("content", []) if block["type"] == "text"
                    )
                },
            )
        elif command == "clear_queue":
            reply(
                request,
                {
                    "steering": [],
                    "followUp": [payload["message"] for _, payload in self.queued],
                },
            )
            self.queued.clear()
        elif command == "set_model":
            model = next(
                (
                    entry
                    for entry in self.models
                    if entry["provider"] == request.get("provider")
                    and entry["id"] == request.get("modelId")
                ),
                None,
            )
            if not model:
                raise ValueError("The selected model is unavailable in Ginno")
            await self.change_session({"provider": model["provider"], "model": model["id"]})
            reply(request, self.model)
        elif command == "set_thinking_level":
            level = request.get("level")
            if level not in _EFFORTS:
                raise ValueError("Invalid Pi thinking level")
            await self.change_session({"thinking_effort": level})
            reply(request)
        elif command == "set_session_name":
            name = request.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Session name must be text")
            await self.change_session({"title": name.strip()})
            reply(request)
        elif command in {"new_session", "switch_session"}:
            if self.turn or self.compaction:
                raise ValueError("Wait for the active turn before switching sessions")
            source = request.get("sessionPath") if command == "switch_session" else None
            if (command == "switch_session" and not isinstance(source, str)) or request.get(
                "parentSession"
            ):
                raise ValueError("Use an existing Ginno transcript to switch to a saved session")
            await asyncio.to_thread(self.switch_journal, source)
            reply(request, {"cancelled": False})
        elif command == "compact":
            if request.get("customInstructions"):
                raise ValueError("Ginno manual compaction does not accept custom instructions")
            if self.turn or self.compaction:
                raise ValueError("Wait for the active turn before compacting")
            self.compaction = asyncio.create_task(self.compact(request))
        else:
            raise ValueError(f"Pi RPC command is unavailable with Ginno: {command}")

    async def serve(self) -> int:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=2 * _MAX_FRAME)
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
        )
        try:
            while line := await reader.readline():
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict) or not isinstance(request.get("type"), str):
                        raise ValueError("Expected a Pi RPC command object")
                except (ValueError, UnicodeError) as error:
                    reply({"type": "parse"}, error=str(error))
                    continue
                if request["type"] == "exit":
                    reply(request)
                    break
                try:
                    await self.dispatch(request)
                except Exception as error:
                    reply(request, error=str(error))
        finally:
            transport.close()
            self.closing = True
            if turn := self.turn:
                try:
                    await self.abort()
                    await asyncio.wait_for(turn.task, timeout=7)
                except (OSError, TimeoutError):
                    turn.task.cancel()
                    await asyncio.gather(turn.task, return_exceptions=True)
            if self.compaction:
                self.compaction.cancel()
                await asyncio.gather(self.compaction, return_exceptions=True)
        return 0


def main(argv: list[str], cli: dict) -> int:
    parser = argparse.ArgumentParser(prog="ginno-pi --orca")
    parser.add_argument("--orca", action="store_true")
    parser.add_argument("--mode", choices=("rpc",), default="rpc")
    parser.add_argument("--version", action="version", version=cli["VERSION"])
    parser.add_argument("--append-system-prompt", action="append", default=[])
    parser.add_argument("-s", "--session")
    parser.add_argument("--session-dir")
    parser.add_argument("--fork")
    parser.add_argument("-m", "--model")
    parser.add_argument("--provider")
    parser.add_argument("--thinking", choices=_EFFORTS)
    parser.add_argument("--skill", action="append", default=[])
    parser.add_argument("-e", "--extension", action="append", default=[])
    parser.add_argument("--no-session", action="store_true")
    parser.add_argument("--no-skills", action="store_true")
    parser.add_argument("--no-prompt-templates", action="store_true")
    parser.add_argument("--no-context-files", action="store_true")
    parser.add_argument("--no-mcp", action="store_true")
    parser.add_argument("-t", "--tools")
    parser.add_argument("-nt", "--no-tools", action="store_true")
    parser.add_argument("-nbt", "--no-builtin-tools", action="store_true")
    parser.add_argument("-xt", "--exclude-tools")
    args = parser.parse_args(argv)
    bridge = None
    try:
        bridge = Bridge(args, cli)
        return asyncio.run(bridge.serve())
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"[ginno-pi --orca] {error}", file=sys.stderr, flush=True)
        return 2
    finally:
        if bridge and bridge.journal:
            bridge.journal.close()
