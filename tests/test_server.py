"""devtrack serve 시험: 웹 비밀번호 · 출처 검사 · 오류 응답. python3 test_server.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import http.client, json, os, threading
import util
from util import Box, eq
from devtrack import access, server


class WebBox(Box):
    def __init__(self):
        Box.__init__(self); self.store.create_task("하나", instruction="x", status="queued", created_by="user", agent="Claude")
        self.httpd = server._Server(("127.0.0.1", 0), server.make_handler(self.store, os.path.join(util.REPO, "web")))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start(); self.port = self.httpd.server_address[1]
    def req(self, method, path, body=None, **h):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20); h = {k.replace("_", "-"): v for k, v in h.items()}
        c.putrequest(method, path, skip_host="Host" in h); data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        if method == "POST": h.setdefault("Content-Type", "application/json"); h["Content-Length"] = str(len(data))
        for k, v in h.items(): c.putheader(k, v)
        c.endheaders(data); r = c.getresponse(); out = r.read(); self.head = dict(r.getheaders()); c.close(); return r.status, out.decode("utf-8", "replace")
    def close(self): self.httpd.shutdown(); self.httpd.server_close(); Box.close(self)


def t_password(b):
    """비밀번호가 있으면 주소를 어떻게 바꿔 적어도 기록이 열리지 않음"""
    eq(b.req("GET", "/data/index.json")[0], 200); b.store.set_password("correct horse"); b.put("data/tasks/T-0001/x.md", "SECRET")
    for p in ("/data/index.json", "/./data/index.json", "//data/index.json", "/%64ata/index.json", "/js/../data/tasks/T-0001/x.md", "/js/%2e%2e/data/tasks/T-0001/x.md",
              "/data%2findex.json", "/x/..//data/index.json", "/data/./tasks/T-0001/x.md?v=1", "/%2564ata/index.json"):
        for m in ("GET", "HEAD"): s, t = b.req(m, p); assert s in (403, 404) and "SECRET" not in t and '"tasks"' not in t, (m, p, s, t[:80])
    eq(b.req("POST", "/api/tasks", {"title": "x"})[0], 403); eq(b.req("GET", "/index.html")[0], 200); eq(b.req("GET", "/data/.auth.json")[0], 403)


def t_origin(b):
    """다른 사이트의 페이지 · 다른 이름(DNS 바꿔치기)으로는 지시도 읽기도 안 됨, 터널의 다른 포트는 됨"""
    ok = lambda **h: b.req("POST", "/api/tasks/T-0001/comments", {"message": "m"}, **h)[0]; here = "127.0.0.1:%d" % b.port
    eq(ok(), 201); eq(ok(Origin="http://" + here), 201); eq(ok(Host="localhost:8766", Origin="http://localhost:8766"), 201)
    eq(ok(Origin="https://evil.example"), 403); eq(ok(Origin="null"), 403); eq(ok(Content_Type="text/plain"), 403); eq(ok(Content_Type="application/x-www-form-urlencoded"), 403)
    eq(ok(Host="evil.example", Origin="http://evil.example"), 403); eq(b.req("GET", "/data/index.json", Host="evil.example:8765")[0], 403); eq(b.req("GET", "/api/agents", Host="evil.example")[0], 403)
    eq(len([e for e in b.task()["log"] if e["message"] == "m"]), 3)


def t_errors(b):
    """이상한 값 · 저장 실패도 까닭이 있는 응답으로 (끊지 않음)"""
    for body in ({"title": 123}, [1], b"{", {"title": "x", "related": 5}): s, t = b.req("POST", "/api/tasks", body); eq(s, 400, body); assert "error_en" in json.loads(t)
    def full(*a, **k): raise OSError(122, "Disk quota exceeded")
    b.store.create_task = full; s, t = b.req("POST", "/api/tasks", {"title": "x"}); eq(s, 500); assert "Disk quota" in json.loads(t)["error_en"]
    eq(b.req("POST", "/api/nope", {})[0], 404); eq(b.req("POST", "/api/tasks/T-0001/delete", {"confirm": "T-0002"})[0], 400)


def t_sandbox(b):
    """결과물 HTML · SVG 는 새 탭에서도 이 화면과 다른 출처로"""
    b.put("data/tasks/T-0001/r.html", "<script>1</script>"); eq(b.req("GET", "/data/tasks/T-0001/r.html")[0], 200); assert "sandbox" in b.head["Content-Security-Policy"] and "same-origin" not in b.head["Content-Security-Policy"]
    b.req("GET", "/index.html"); assert "Content-Security-Policy" not in b.head


def t_wide(b):
    """--host 0.0.0.0 이면 이 컴퓨터의 IP · 이름도, 남의 도메인은 여전히 거절"""
    import socket
    h = server._Server(("127.0.0.1", 0), server.make_handler(b.store, os.path.join(util.REPO, "web"), host="0.0.0.0")); threading.Thread(target=h.serve_forever, daemon=True).start()
    keep, b.port = b.port, h.server_address[1]
    try: eq([b.req("GET", "/data/index.json", Host=x)[0] for x in ("10.1.2.3:8765", socket.gethostname(), "evil.example")], [200, 200, 403])
    finally: b.port = keep; h.shutdown(); h.server_close()


if __name__ == "__main__": util.main(globals(), WebBox)
