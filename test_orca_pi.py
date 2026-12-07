import argparse
import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orca_pi import Bridge, Journal


class FakeSocket:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.incoming = asyncio.Queue()

    async def send(self, line):
        await self.sent.put(json.loads(line))

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return json.dumps(item)


class OrcaRpcTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.models = [
            {"provider": "local", "id": "demo", "name": "demo"},
            {"provider": "local", "id": "second", "name": "second"},
        ]
        self.instances = {}
        self.calls = []
        self.sockets = asyncio.Queue()
        self.cli = {
            "BASE": "http://127.0.0.1:8787",
            "WS_BASE": "ws://127.0.0.1:8787",
            "model_catalog": lambda: (self.models, self.models[0]),
            "mount_cwd_folder": lambda cwd: "folder-1",
            "session_context_matches": lambda session, scope: (
                session["primary_folder"] == scope["folder_id"]
            ),
            "http_json": self.http,
        }
        self.bridge = self.build()

    def http(self, path, body, *, method):
        self.calls.append((path, body, method))
        if path == "/api/sessions":
            sid = f"ginno-{len(self.instances) + 1}"
            self.instances[sid] = {
                "id": sid,
                "primary_path": str(Path.cwd().resolve()),
                **body,
            }
            return self.instances[sid]
        sid = path.rsplit("/", 1)[1]
        if method == "PATCH":
            self.instances[sid].update(body)
            return {"ok": True, "session": self.instances[sid]}
        return self.instances[sid]

    def build(self, **values):
        args = argparse.Namespace(
            **{
                "session_dir": str(self.directory),
                "thinking": None,
                "extension": [],
                "tools": None,
                "no_tools": False,
                "no_builtin_tools": False,
                "no_mcp": False,
                "exclude_tools": None,
                "fork": None,
                "no_session": False,
                "session": None,
                "model": None,
                "provider": None,
                "append_system_prompt": [],
                "no_skills": False,
                "skill": [],
                **values,
            }
        )
        bridge = Bridge(args, self.cli)
        if bridge.journal:
            self.addCleanup(bridge.journal.close)

        async def open_socket(_):
            ws = FakeSocket()
            await self.sockets.put(ws)
            return ws

        bridge.open_socket = open_socket
        return bridge

    def events(self, *, kind=None, request_id=None):
        output = [json.loads(line) for line in self.output.getvalue().splitlines()]
        return [
            e
            for e in output
            if (not kind or e["type"] == kind) and (not request_id or e.get("id") == request_id)
        ]

    async def send(self, command, request_id="request", **fields):
        await self.bridge.dispatch({"type": command, "id": request_id, **fields})

    async def pending_socket(self):
        ws = await asyncio.wait_for(self.sockets.get(), 2)
        invoke = await asyncio.wait_for(ws.sent.get(), 2)
        self.assertEqual(invoke["type"], "invoke")
        return ws, invoke

    async def settle(self, ws, invoke, *events):
        running = self.bridge.turn.task
        for event, fields in events:
            await ws.incoming.put({"event": event, "turn_id": invoke["turn_id"], **fields})
        await asyncio.wait_for(running, 2)

    async def test_orca_can_open_before_first_prompt_and_discover_without_mounting(
        self,
    ):
        await self.send("get_state")
        state = self.events(request_id="request")[0]["data"]
        self.assertTrue(Path(state["sessionFile"]).is_absolute())
        self.assertFalse(state["isStreaming"])
        self.assertFalse(state["isCompacting"])
        self.assertEqual(self.calls, [])
        probe = self.build(no_session=True)
        self.assertNotIn("sessionFile", probe.state())
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, "only available for discovery"):
            await probe.dispatch({"type": "prompt", "message": "probe must not execute"})

    async def test_stream_tools_and_resume_original_ginno_session(self):
        await self.send("prompt", "first", message="hello")
        ws, invoke = await self.pending_socket()
        await self.settle(
            ws,
            invoke,
            ("turn.start", {}),
            ("thinking.delta", {"content": "think"}),
            ("tool.start", {"id": "tool-1", "name": "bash"}),
            ("tool.args", {"id": "tool-1", "preview": "printf hello"}),
            ("tool.end", {"id": "tool-1", "content": "hello"}),
            (
                "usage",
                {
                    "turn": {
                        "input_tokens": 21,
                        "output_tokens": 3,
                        "cache_read_tokens": 10,
                        "cache_creation_tokens": 4,
                    },
                    "context": {"window": 128000, "tokens": 21},
                },
            ),
            ("token.delta", {"content": "done"}),
            ("message.end", {}),
        )
        self.assertEqual(self.events(request_id="first")[0]["data"]["disposition"], "started")
        self.assertEqual(
            self.events(kind="tool_execution_end")[0]["result"]["content"][0]["text"],
            "hello",
        )
        self.assertEqual(len(self.events(kind="agent_settled")), 1)
        journal = self.bridge.journal
        self.assertEqual([m["role"] for m in journal.messages], ["user", "assistant", "toolResult"])
        self.assertEqual(journal.messages[1]["content"][1]["text"], "done")
        self.assertEqual(
            journal.messages[1]["usage"],
            {"input": 7, "output": 3, "cacheRead": 10, "cacheWrite": 4, "totalTokens": 24},
        )
        self.assertEqual(self.bridge.context_usage, {"contextWindow": 128000, "tokens": 21})
        await self.send("get_entries", "tail", since=journal.entries[-2]["id"])
        entries = self.events(request_id="tail")[0]["data"]
        self.assertEqual(entries, {"entries": [journal.entries[-1]], "leafId": journal.leaf})
        journal.close()
        self.bridge = self.build(session=str(journal.path))
        self.assertEqual(self.bridge.journal.id, journal.id)
        self.assertEqual(self.bridge.journal.session, journal.session)
        await self.send("set_model", provider="local", modelId="second")
        await self.send("prompt", "second", message="continue")
        ws, invoke = await self.pending_socket()
        await self.settle(
            ws,
            invoke,
            ("turn.start", {}),
            ("token.delta", {"content": "continued"}),
            ("message.end", {}),
        )
        self.assertEqual(len(self.instances), 1)
        self.assertEqual(self.bridge.model["id"], "second")
        self.assertEqual(self.bridge.journal.messages[-1]["content"][0]["text"], "continued")

    async def test_abort_and_approval_can_be_answered_while_turn_streams(self):
        await self.send("prompt", "start", message="request tool")
        ws, invoke = await self.pending_socket()
        turn_id = invoke["turn_id"]
        target = {
            "runId": "run-1",
            "parentToolCallId": "outer-1",
            "innerCallId": "inner-1",
            "approvalId": "approve-1",
        }
        await ws.incoming.put({"event": "turn.start", "turn_id": turn_id})
        await ws.incoming.put(
            {
                "event": "permission.request",
                "turn_id": turn_id,
                "tool": "bash",
                **target,
            }
        )
        await asyncio.sleep(0)
        prompt = self.events(kind="extension_ui_request")[0]
        self.assertEqual(prompt["method"], "confirm")
        self.assertTrue(ws.sent.empty())
        await self.send("extension_ui_response", "wrong-id", confirmed=True)
        self.assertTrue(ws.sent.empty())
        await self.send("extension_ui_response", prompt["id"], confirmed=True)
        self.assertEqual(
            await ws.sent.get(),
            {
                "type": "permission_response",
                "turn_id": turn_id,
                "decision": "allow",
                **target,
            },
        )
        await self.send("abort", "stop")
        self.assertEqual(await ws.sent.get(), {"type": "stop", "turn_id": turn_id})
        self.assertTrue(self.events(request_id="stop")[0]["success"])
        await self.settle(ws, invoke, ("turn.stopped", {}))
        self.assertEqual(self.bridge.journal.messages[-1]["stopReason"], "aborted")
        self.assertFalse(self.bridge.state()["isStreaming"])

    async def test_steering_and_followup_use_the_original_conversation(self):
        await self.send("prompt", "first", message="initial question")
        ws, invoke = await self.pending_socket()
        turn_id = invoke["turn_id"]
        await ws.incoming.put({"event": "turn.start", "turn_id": turn_id})
        await asyncio.sleep(0)
        await self.send("steer", "steer", message="add this constraint")
        steer = await ws.sent.get()
        self.assertEqual(steer["type"], "steer")
        self.assertEqual(steer["turn_id"], turn_id)
        self.assertEqual(self.events(request_id="steer"), [])
        await self.send("follow_up", "follow", message="check afterwards")
        self.assertEqual(self.events(request_id="follow")[0]["data"]["disposition"], "queued")
        await self.settle(
            ws,
            invoke,
            ("steer.accepted", {"steer_id": steer["steer_id"]}),
            ("steer.absorbed", {"steer_id": steer["steer_id"]}),
            ("token.delta", {"content": "refined"}),
            ("message.end", {}),
        )
        self.assertEqual(self.events(request_id="steer")[0]["data"]["disposition"], "queued")
        ws, follow_invoke = await self.pending_socket()
        self.assertEqual(follow_invoke["message"], "check afterwards")
        self.assertNotEqual(follow_invoke["turn_id"], turn_id)
        await self.settle(ws, follow_invoke, ("turn.start", {}), ("message.end", {}))
        self.assertEqual(len(self.instances), 1)
        prompts = [
            message["content"][0]["text"]
            for message in self.bridge.journal.messages
            if message["role"] == "user"
        ]
        self.assertEqual(prompts, ["initial question", "add this constraint", "check afterwards"])

    async def test_compaction_waits_for_ginno_receipt(self):
        await self.send("compact", "compact")
        ws, invoke = await self.pending_socket()
        running = self.bridge.compaction
        self.assertEqual(invoke["message"], "/compact")
        await ws.incoming.put({"event": "message.end", "turn_id": invoke["turn_id"]})
        await asyncio.sleep(0)
        self.assertEqual(self.events(request_id="compact"), [])
        self.assertTrue(self.bridge.state()["isCompacting"])
        await ws.incoming.put(
            {
                "event": "notice",
                "turn_id": invoke["turn_id"],
                "compaction_outcome": "saved",
                "message": "Conversation compacted",
            }
        )
        await asyncio.wait_for(running, 2)
        self.assertEqual(
            self.events(request_id="compact")[0]["data"]["summary"], "Conversation compacted"
        )
        self.assertFalse(self.bridge.state()["isCompacting"])

    async def test_foreign_turn_does_not_consume_prompt(self):
        await self.send("prompt", "start", message="only this turn")
        ws, invoke = await self.pending_socket()
        await ws.incoming.put({"event": "message.end", "turn_id": "other"})
        await ws.incoming.put({"event": "permission.request", "turn_id": "other", "tool": "bash"})
        await self.settle(
            ws,
            invoke,
            ("turn.start", {}),
            ("token.delta", {"content": "ok"}),
            ("message.end", {}),
        )
        self.assertEqual(self.bridge.journal.messages[-1]["content"][0]["text"], "ok")
        self.assertEqual(self.events(kind="extension_ui_request"), [])

    async def test_startup_instructions_are_used_once_and_own_bridge_extension_is_accepted(
        self,
    ):
        prompt = self.directory / "instructions.md"
        prompt.write_text("Use the selected Orca worktree.")
        extension = self.directory / "orca-background-work.ts"
        probe = self.directory / "probes" / "child"
        with patch.dict("os.environ", {"ORCA_PI_BACKGROUND_WORK_DIR": str(probe)}):
            self.bridge = self.build(append_system_prompt=[str(prompt)], extension=[str(extension)])
            with self.assertRaisesRegex(ValueError, "Pi extension is unavailable"):
                self.build(extension=[str(self.directory / "another.ts")])
        await self.send("prompt", "first", message="hello")
        ws, invoke = await self.pending_socket()
        self.assertIn("Use the selected Orca worktree.", invoke["message"])
        self.assertTrue(invoke["message"].endswith("hello"))
        await self.settle(ws, invoke, ("turn.start", {}), ("message.end", {}))
        self.assertEqual(self.bridge.journal.messages[0]["content"][0]["text"], "hello")
        await self.send("prompt", "next", message="continue")
        ws, invoke = await self.pending_socket()
        self.assertEqual(invoke["message"], "continue")
        await self.settle(ws, invoke, ("turn.start", {}), ("message.end", {}))

    async def test_limited_launch_and_resume_in_different_worktree_fail_before_execution(
        self,
    ):
        with self.assertRaisesRegex(ValueError, "cannot be enforced"):
            self.build(no_tools=True, no_mcp=True)
        source = str(self.bridge.journal.path)
        self.bridge.journal.close()
        with self.assertRaisesRegex(ValueError, "another worktree"):
            Journal(self.directory, self.directory, self.bridge.runtime, source)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
