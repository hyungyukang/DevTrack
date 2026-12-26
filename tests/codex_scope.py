"""실제 codex + 가짜 Responses 서버(토큰 안 씀): 사용자 설정의 writable_roots 가 카드의 쓰기 범위에 들어오지 않는지.
python3 codex_scope.py → 고치기 전 옵션(대조)은 추가 폴더에 써지고, 카드 명령은 막혀야 한다."""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import concurrent.futures, http.server, json, os, shutil, subprocess, sys, tempfile, threading
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
from devtrack import aicli
SEEN = []
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(404); self.end_headers()
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)); body = json.loads(raw); SEEN.append(body)
        items = body.get("input") or []; extra = self.path.split("/")[1]; extra = "/" + bytes.fromhex(extra).decode().lstrip("/")
        outs = [i for i in items if i.get("type") in ("function_call_output", "custom_tool_call_output", "local_shell_call_output")]
        script = "echo a > in.txt; echo b > {}/out.txt; echo rc=$?".format(extra)
        names = [t.get("name") or t.get("type") for t in body.get("tools") or []]
        if outs: item = {"type": "message", "role": "assistant", "id": "m1", "content": [{"type": "output_text", "text": "done"}]}
        elif "exec_command" in names: item = {"type": "function_call", "id": "f1", "call_id": "c1", "name": "exec_command", "arguments": json.dumps({"cmd": script})}
        elif "shell_command" in names: item = {"type": "function_call", "id": "f1", "call_id": "c1", "name": "shell_command", "arguments": json.dumps({"command": script})}
        else: item = {"type": "function_call", "id": "f1", "call_id": "c1", "name": "shell", "arguments": json.dumps({"command": ["bash", "-c", script]})}
        ev = [{"type": "response.created", "response": {"id": "r1"}}, {"type": "response.output_item.done", "output_index": 0, "item": item},
              {"type": "response.completed", "response": {"id": "r1", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}]
        data = "".join("event: {}\ndata: {}\n\n".format(e["type"], json.dumps(e)) for e in ev).encode()
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def one(fixed):
    d = tempfile.mkdtemp(prefix="codexscope-", dir=os.path.join(HERE, "..")); home, cwd, extra = (os.path.join(d, n) for n in ("home", "work", "extra"))
    for p in (home, cwd, extra): os.mkdir(p)
    try:
        open(os.path.join(home, "config.toml"), "w").write('[sandbox_workspace_write]\nwritable_roots = ["{}"]\n'.format(extra)); open(os.path.join(d, "p"), "w").write("go")
        cmd, stdin = aicli.worker_command("Codex", aicli.find_codex()[0], "gpt-5", "low", os.path.join(d, "p"), cwd, "folder")
        if not fixed: cmd = [a for i, a in enumerate(cmd) if a not in ("--ignore-user-config", "--ignore-rules", "sandbox_workspace_write.writable_roots=[]") and not (a == "-c" and "writable_roots" in cmd[i + 1])]
        url = "http://127.0.0.1:{}/{}/v1".format(srv.server_address[1], extra.encode().hex())
        prov = ["-c", 'model_provider="fake"', "-c", 'model_providers.fake={{name="fake",base_url="{}",env_key="FAKE_KEY",wire_api="responses"}}'.format(url)]
        i = cmd.index("-C"); cmd = cmd[:i] + prov + cmd[i:]
        p = subprocess.run(cmd, stdin=open(stdin), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=50, cwd=cwd, env=dict(aicli.clean_env(), CODEX_HOME=home, FAKE_KEY="x"))
        return os.path.exists(os.path.join(cwd, "in.txt")), os.path.exists(os.path.join(extra, "out.txt")), p.stdout.decode()[-1500:]
    finally: shutil.rmtree(d, ignore_errors=True)
with concurrent.futures.ThreadPoolExecutor(2) as ex: old, new = ex.map(one, (False, True))
print("고치기 전 옵션: 카드 폴더 {} · 추가 폴더 {}".format(*old)); print("카드 명령:      카드 폴더 {} · 추가 폴더 {}".format(*new))
ok = old[:2] == (True, True) and new[:2] == (True, False)
if not ok: print(old[2], "\n----\n", new[2], "\n도구:", [t.get("name") or t.get("type") for t in (SEEN[0].get("tools") if SEEN else [])])
print("ok" if ok else "FAIL"); sys.exit(not ok)
