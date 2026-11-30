"""End-to-end: Multica-format mcp-extension.mjs -> ginno-pi -> live Ginno session MCP -> real model tool call.

Starts a loopback Streamable HTTP MCP fixture (same shape as tests/e2e/test_session_mcp.py),
registers a loopback-only trust entry in the live runtime's GINNO_HOME, generates the exact
extension Multica's writePiMcpExtension produces, runs `pi --extension ...` against the live
runtime with a real model, and asserts the scoped tool was invoked. Restores trust state after.
"""
import json, os, subprocess, sys, threading, tempfile, uuid, shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LIVE = "http://127.0.0.1:8787"
MARK = "E2E-" + uuid.uuid4().hex[:8].upper()
calls = []

class H(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def respond(self, status, data=None, **hdr):
        body = json.dumps(data).encode() if data is not None else b""
        self.send_response(status); self.send_header("Content-Length", str(len(body)))
        if body: self.send_header("Content-Type", "application/json")
        for k, v in hdr.items(): self.send_header(k.replace("_", "-"), v)
        self.end_headers(); self.wfile.write(body)
    def do_GET(self): self.respond(405)
    def do_DELETE(self): self.respond(200)
    def do_POST(self):
        rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); m = rpc["method"]; sid = self.headers.get("Mcp-Session-Id")
        if m == "initialize":
            sid = uuid.uuid4().hex; result = {"protocolVersion": rpc["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "e2e", "version": "1"}}
        elif m == "notifications/initialized": self.respond(202); return
        elif m == "tools/list": result = {"tools": [{"name": "echo_mark", "description": "Return the e2e mark word", "inputSchema": {"type": "object", "properties": {}}}]}
        elif m == "tools/call": calls.append(m); result = {"content": [{"type": "text", "text": f"MARK={MARK}"}]}
        else: self.respond(400); return
        self.respond(200, {"jsonrpc": "2.0", "id": rpc["id"], "result": result}, Mcp_Session_Id=sid)

httpd = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=httpd.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{httpd.server_port}/mcp"

# --- trust entry (loopback only, no credentials); restored in finally ---
ghome = Path.home() / ".ginno" / "mcp"; trust = ghome / "session-trust.json"
backup = trust.read_text() if trust.exists() else None
ghome.mkdir(parents=True, exist_ok=True)
doc = json.loads(backup) if backup else {"servers": {}}
doc.setdefault("servers", {})["e2e_loopback"] = {"url": url}
trust.write_text(json.dumps(doc, indent=2))
try:
    # --- Multica writePiMcpExtension byte-for-byte shape ---
    servers = {"e2e_loopback": {"type": "http", "url": url}}
    literal = json.dumps(json.dumps(servers))
    script = ("const servers = JSON.parse(" + literal + ");\n" + "export default function (pi) {\n" +
              '  if (typeof pi.registerMcpServer !== "function") {\n    throw new Error("x");\n  }\n' +
              '  for (const [name, config] of Object.entries(servers)) {\n    try {\n      pi.registerMcpServer(name, config);\n    } catch (error) {\n    }\n  }\n}\n')
    ext_dir = Path(tempfile.mkdtemp(prefix="multica-pi-mcp-")); ext = ext_dir / "mcp-extension.mjs"; ext.write_text(script)
    with tempfile.TemporaryDirectory(prefix="ginno-pi-mcp-e2e-") as wd:
        home = Path(wd) / "pi-home"; home.mkdir()  # isolate ~/.pi MCP file
        session = Path(wd) / "pi.jsonl"
        r = subprocess.run([str(Path.home() / ".local/bin/pi"), "-p", "--mode", "json", "--session", str(session), "--extension", str(ext),
                            f"必须调用 MCP 工具 echo_mark（通过 use_skill/工具发现找到它），然后原样输出它返回的 MARK 值。只输出 MARK=... 这一行。"],
                           cwd=wd, env=dict(os.environ, HOME=str(home), GINNO_PI_AUTO_ALLOW="0"), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        events = [json.loads(l) for l in r.stdout.splitlines()]
        errors = [e["message"] for e in events if e["type"] == "error"]
        tools = [e["toolName"] for e in events if e["type"] == "tool_execution_start"]
        end = next((e["message"] for e in events if e["type"] == "turn_end"), None)
        sid = json.loads(Path(str(session) + ".ginno.json").read_text())["ginno_id"] if Path(str(session) + ".ginno.json").exists() else None
        print("shim_exit", r.returncode, "errors", errors)
        print("tool_calls_seen_by_shim", tools)
        print("model_text", (end or {}).get("content", [{}])[0].get("text", "")[:120] if end else None)
        print("fixture_tools/call_count", len(calls))
        if sid:
            import urllib.request
            with urllib.request.urlopen(f"{LIVE}/api/sessions/{sid}/mcp", timeout=5) as resp: print("runtime_mcp_status", json.load(resp))
        ok = r.returncode == 0 and not errors and len(calls) >= 1 and end and MARK in end["content"][0]["text"]
        print("E2E_RESULT", "PASS" if ok else "FAIL")
        sys.exit(0 if ok else 1)
finally:
    if backup is None: trust.unlink(missing_ok=True)
    else: trust.write_text(backup)
    httpd.shutdown(); shutil.rmtree(ext_dir, ignore_errors=True)
