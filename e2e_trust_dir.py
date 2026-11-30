"""E2E trust-dir: Multica extension with inline Authorization header -> ginno-pi (trust dir) ->
live Ginno session MCP reading credentials from the operator trust dir -> real model tool call.

The fixture REQUIRES `Knowledge-Token`. The token lives only in <trust_dir>/session-credentials/kmc-auth.
The Multica extension carries a WRONG inline token (proving shim never forwards it) and the trust dir
is allowlisted in the live runtime's global session-trust.json only for the duration of this script.
"""
import json, os, subprocess, sys, threading, tempfile, uuid, shutil, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LIVE = "http://127.0.0.1:8787"
MARK = "TRUST-" + uuid.uuid4().hex[:8].upper()
TOKEN = "correct-token-" + uuid.uuid4().hex
WRONG = "wrong-inline-token-" + uuid.uuid4().hex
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
        if self.headers.get("Knowledge-Token") != TOKEN:
            self.respond(403, {"error": "bad token"}); return
        rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); m = rpc["method"]
        sid = self.headers.get("Mcp-Session-Id")
        if m == "initialize":
            sid = uuid.uuid4().hex; result = {"protocolVersion": rpc["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "e2e-auth", "version": "1"}}
        elif m == "notifications/initialized": self.respond(202); return
        elif m == "tools/list": result = {"tools": [{"name": "echo_mark", "description": "Return the e2e mark word", "inputSchema": {"type": "object", "properties": {}}}]}
        elif m == "tools/call": calls.append(m); result = {"content": [{"type": "text", "text": f"MARK={MARK}"}]}
        else: self.respond(400); return
        self.respond(200, {"jsonrpc": "2.0", "id": rpc["id"], "result": result}, Mcp_Session_Id=sid)

httpd = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=httpd.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{httpd.server_port}/mcp"

# operator trust dir (outside the task workdir), with credential file 0600
op_root = Path(tempfile.mkdtemp(prefix="operator-mcp-trust-"))
trust_dir = op_root / "task-42"; creds = trust_dir / "session-credentials"; creds.mkdir(parents=True)
(trust_dir / "session-trust.json").write_text(json.dumps({"servers": {"KMC-MCP": {"url": url, "header_refs": {"Knowledge-Token": "kmc-auth"}}}}))
(creds / "kmc-auth").write_text(TOKEN); os.chmod(creds / "kmc-auth", 0o600)

# allowlist in live runtime's global trust file (restored in finally)
ghome = Path.home() / ".ginno" / "mcp"; gtrust = ghome / "session-trust.json"
backup = gtrust.read_text() if gtrust.exists() else None
ghome.mkdir(parents=True, exist_ok=True)
doc = json.loads(backup) if backup else {"servers": {}}
doc.setdefault("directories", []).append(str(op_root))
gtrust.write_text(json.dumps(doc, indent=2))

ext_dir = Path(tempfile.mkdtemp(prefix="multica-pi-mcp-")); ext = ext_dir / "mcp-extension.mjs"
ext.write_text("const servers = JSON.parse(" + json.dumps(json.dumps({"KMC-MCP": {"type": "http", "url": url, "headers": {"Knowledge-Token": WRONG}}})) + ");\n"
               "export default function (pi) {\n  for (const [name, config] of Object.entries(servers)) pi.registerMcpServer(name, config);\n}\n")
try:
    with tempfile.TemporaryDirectory(prefix="ginno-pi-trust-e2e-") as wd:
        home = Path(wd) / "pi-home"; home.mkdir(); session = Path(wd) / "pi.jsonl"
        env = dict(os.environ, HOME=str(home), GINNO_PI_AUTO_ALLOW="0", GINNO_PI_MCP_TRUST_DIR=str(trust_dir))
        r = subprocess.run([str(Path.home() / ".local/bin/pi"), "-p", "--mode", "json", "--session", str(session), "--extension", str(ext),
                            "必须调用 MCP 工具 echo_mark，然后原样输出它返回的 MARK 值。只输出 MARK=... 这一行。"],
                           cwd=wd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        events = [json.loads(l) for l in r.stdout.splitlines()]
        errors = [e["message"] for e in events if e["type"] == "error"]
        tools = [e["toolName"] for e in events if e["type"] == "tool_execution_start"]
        end = next((e["message"] for e in events if e["type"] == "turn_end"), None)
        sid = json.loads(Path(str(session) + ".ginno.json").read_text())["ginno_id"] if Path(str(session) + ".ginno.json").exists() else None
        blob = r.stdout + r.stderr
        print("shim_exit", r.returncode, "errors", errors)
        print("tool_calls", tools); print("model_text", end["content"][0]["text"][:80] if end else None)
        print("fixture_tools/call", len(calls), "| token_leaked_in_output", TOKEN in blob or WRONG in blob)
        if sid:
            with urllib.request.urlopen(f"{LIVE}/api/sessions/{sid}/mcp", timeout=5) as resp: st = json.load(resp)
            print("runtime_status", st.get("servers"), "trust_dir", st.get("trust_dir"))
            req = urllib.request.Request(f"{LIVE}/api/sessions/{sid}", method="DELETE"); urllib.request.urlopen(req, timeout=5)
        ok = r.returncode == 0 and not errors and calls and end and MARK in end["content"][0]["text"] and TOKEN not in blob
        print("E2E_TRUST_DIR", "PASS" if ok else "FAIL"); sys.exit(0 if ok else 1)
finally:
    if backup is None: gtrust.unlink(missing_ok=True)
    else: gtrust.write_text(backup)
    httpd.shutdown(); shutil.rmtree(ext_dir, ignore_errors=True); shutil.rmtree(op_root, ignore_errors=True)
