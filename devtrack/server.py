"""로컬 웹 서버: 정적 웹 화면 + data 디렉토리 + 쓰기용 API.

정적 호스팅(예: 웹 서버의 공개 폴더)에서는 이 서버 없이 화면이 '읽기 전용' 모드로 동작하고,
이 서버로 열면 웹에서 바로 승인/피드백/작업 지시를 저장할 수 있다.

API
  GET  /api/health
  POST /api/tasks                               {title, instruction, type, agent, repo, branch, priority}
  POST /api/tasks/<T>/comments                  {message, artifact?: F-ID, fresh?: bool}  (artifact = 결과물 화면에서 보낸 수정 요청 · 추가 지시,
                                                 fresh = 이 메시지를 실행기의 새 대화에서 처리 — watch --fresh 를 먼저)
  POST /api/tasks/<T>/approvals/<A>/decision    {decision: approve|changes|reject, comment, selected?: [ID]}
  POST /api/tasks/<T>/cancel                     {reason}
  POST /api/tasks/<T>/complete                   {note}   끝나지 않은 작업을 사용자가 완료로 처리
  POST /api/tasks/<T>/resume                     {note}   취소한 작업을 다시 시작 ('대기' → 담당 AI 가 [재개] 로 받음)
  POST /api/tasks/<T>/fresh                      {on}     실행기(watch)의 다음 입력을 새 대화로 (인계 메모부터) · on=false 는 취소
  POST /api/tasks/<T>/agent                      {agent?, dedicated?: bool}  담당 AI 바꾸기 · 전용 대화 켜기/끄기
  POST /api/tasks/<T>/delete                     {confirm: "<작업 ID>"}  (ID 가 일치해야 삭제)
  POST /api/tasks/<T>/cards/<C>/stop              카드(devtrack delegate) 중지 — 시작 전이면 바로 닫고, 도는 중이면 중지 요청
  POST /api/tasks/<T>/runs/<R>/stop               실행(devtrack run) 중지 요청 — 실행기가 몇 초 안에 멈춘다

웹 비밀번호(devtrack password)가 있으면 data/ · api/ 는 비밀번호를 넣은 브라우저의 쿠키가 있어야 열린다 (access.py).
/auth.json 은 비밀번호가 있는지와, 화면이 비밀번호를 물을 때 쓰는 값(salt · 반복 횟수)을 준다.
"""

import http.server
import ipaddress
import json
import os
import posixpath
import re
import socket
import socketserver
import sys
import threading
import urllib.parse
import webbrowser

from . import DevTrackError, __version__, access
from .store import USER

TEXT_TYPES = {
    ".md": "text/markdown", ".markdown": "text/markdown", ".tex": "text/plain", ".bib": "text/plain",
    ".diff": "text/plain", ".patch": "text/plain", ".log": "text/plain", ".txt": "text/plain",
    ".csv": "text/plain", ".tsv": "text/plain", ".py": "text/plain", ".f90": "text/plain",
    ".c": "text/plain", ".cpp": "text/plain", ".h": "text/plain", ".java": "text/plain",
    ".jl": "text/plain", ".r": "text/plain", ".sh": "text/plain", ".yaml": "text/plain",
    ".yml": "text/plain", ".toml": "text/plain", ".ipynb": "application/json",
    ".json": "application/json", ".js": "text/javascript", ".css": "text/css", ".html": "text/html",
    ".svg": "image/svg+xml",
}

MAX_BODY = 1 << 20
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")


def clean_path(raw):
    """요청 주소 → 정리한 경로 (퍼센트 풀기 · ./ · ../ 정리). 어디에서든 이것으로만 판단한다 — 비밀번호 검사와 파일 찾기가
    서로 다른 경로를 보면 `/./data/…` · `/%64ata/…` 로 비밀번호를 지나친다."""
    p = posixpath.normpath("/" + urllib.parse.unquote(urllib.parse.urlsplit(raw).path).lstrip("/"))
    return p


def host_name(value):
    """Host 머리말 · 주소의 호스트 부분 (포트 · [] 를 떼고 소문자로)."""
    return (urllib.parse.urlsplit("//" + (value or "").strip()).hostname or "").lower()


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _error(e):
    """오류 응답 — 영어 웹 화면은 error_en 을 쓴다 (DevTrackError.en 이 없으면 한국어만)."""
    out = {"error": str(e)}
    if getattr(e, "en", None):
        out["error_en"] = e.en
    return out


NOT_HERE = {"error": "이 서버의 화면에서 온 요청이 아니라 받지 않습니다 — serve 가 알려 준 주소로 여세요",
            "error_en": "Refused: the request did not come from this server's own page — open the address printed by serve"}


def make_handler(store, web_root, verbose=False, host="127.0.0.1"):
    names = {host_name(host)} - {""}
    wide = host in ("", "0.0.0.0", "::")  # 모든 주소로 열었으면 이 컴퓨터의 IP · 이름도
    data_root = store.root
    write_lock = threading.Lock()

    class Handler(http.server.SimpleHTTPRequestHandler):
        server_version = "DevTrack/" + __version__

        def __init__(self, *a, **kw):
            super().__init__(*a, directory=web_root, **kw)

        # ------------------------------------------------------------ 정적 파일
        def translate_path(self, path):
            p = clean_path(path)
            if p == "/data" or p.startswith("/data/"):
                base, rel = data_root, p[len("/data"):]
            else:
                base, rel = web_root, p
            parts = [x for x in rel.split("/") if x and x not in (".", "..") and not x.startswith(".")]
            return os.path.join(base, *parts)

        # ------------------------------------------------------------ 웹 비밀번호
        def _authorized(self):
            try:
                auth = store.auth()
            except DevTrackError:
                return False  # 망가진 설정 — 풀린 채로 두지 않고 막는다 (devtrack password 로 다시 정하면 열림)
            return not auth or access.cookie_ok(self.headers.get("Cookie"), auth)

        def _host_ok(self):
            """이 서버를 부르는 이름인가 — 이 컴퓨터(로컬 주소 · ssh 터널, 포트는 무엇이든)나 --host 로 연 이름 · IP 주소만.
            다른 사이트가 자기 도메인을 이 컴퓨터 주소로 돌려 놓고(DNS rebinding) 기록을 읽거나 지시하는 것을 막는다."""
            name = host_name(self.headers.get("Host"))
            if name in LOCAL_NAMES or name in names:
                return True
            if not wide:
                return False
            try:
                ipaddress.ip_address(name)
                return True
            except ValueError:
                return name.split(".")[0] == socket.gethostname().split(".")[0].lower()

        def _own_page(self):
            """쓰기 요청이 이 화면에서 왔는가. 다른 사이트의 페이지는 브라우저가 Origin 을 붙이고, JSON 으로는 허락 없이 보내지 못한다."""
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").strip().lower():
                return False
            return (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json"

        def send_head(self):  # GET · HEAD 의 정적 파일 — data/ 는 비밀번호를 넣은 브라우저만
            p = clean_path(self.path)
            if not self._host_ok():
                self.send_error(403, "Unknown host")
                return None
            if (p == "/data" or p.startswith("/data/")) and not self._authorized():
                self.send_error(403, "Password required")
                return None
            return super().send_head()

        def list_directory(self, path):
            self.send_error(404, "Not Found")
            return None

        def guess_type(self, path):
            ext = os.path.splitext(path)[1].lower()
            if ext in TEXT_TYPES:
                t = TEXT_TYPES[ext]
                return t + "; charset=utf-8" if t.startswith("text/") or t.endswith("json") else t
            return super().guess_type(path)

        def end_headers(self):
            p = clean_path(getattr(self, "path", "/"))  # 요청 줄이 깨졌으면 path 가 없다
            if p.startswith(("/data/", "/api/")):
                self.send_header("Cache-Control", "no-store")
            else:  # 웹 화면 파일: 매번 변경 여부를 확인 (업데이트 후 예전 화면이 남지 않게, 바뀌지 않았으면 304)
                self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            if p.startswith("/data/") and p.lower().endswith((".html", ".htm", ".svg", ".xhtml", ".xml")):
                # 결과물 HTML · SVG 를 새 탭에서 열어도 이 화면 · 쓰기 API 와 다른 출처로 — 결과물 속 스크립트가 승인 · 지시를 못 하게
                self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-forms allow-modals allow-downloads")
            if re.search(r"/cards/[^/]+/files/", p):  # 카드의 일꾼이 만든 파일 — 언제나 내려받기
                self.send_header("Content-Disposition", "attachment")
            super().end_headers()

        def log_message(self, fmt, *args):
            if verbose:
                sys.stderr.write("[devtrack] %s - %s\n" % (self.address_string(), fmt % args))

        # ------------------------------------------------------------ API
        def do_GET(self):
            path = clean_path(self.path)
            if not self._host_ok():
                return self._json(NOT_HERE, 403)
            if path == "/auth.json":
                try:
                    auth = store.auth()
                except DevTrackError as e:
                    return self._json(_error(e), 500)
                return self._json(access.site_info(auth))
            if path == "/api/health":
                ok = self._authorized()
                return self._json(dict({"ok": True, "mode": "live", "version": __version__, "locked": not ok},
                                       **({"data": data_root} if ok else {})))
            if path.startswith("/api/") and not self._authorized():
                return self._json({"error": "비밀번호가 필요합니다 — 화면을 새로고침해 비밀번호를 넣으세요",
                                   "error_en": "A password is needed — reload the page and enter it"}, 403)
            if path == "/api/agents":
                # 지금 웹 입력을 기다리는 AI (devtrack inbox --wait · devtrack watch) — 대기 중인 작업 화면에 표시
                ls = store.listeners()
                return self._json({"listeners": ls, "live": store.live_state(ls)})
            if path.startswith("/api/"):
                return self._json({"error": "not found"}, 404)
            return super().do_GET()

        def do_POST(self):
            path = clean_path(self.path)
            if not self._host_ok() or not self._own_page():
                return self._json(NOT_HERE, 403)
            if not self._authorized():
                return self._json({"error": "비밀번호가 필요합니다 — 화면을 새로고침해 비밀번호를 넣으세요",
                                   "error_en": "A password is needed — reload the page and enter it"}, 403)
            try:
                body = self._body()
                with write_lock:
                    if path == "/api/tasks":
                        related = body.get("related") or []
                        if isinstance(related, str):
                            related = [related]
                        t = store.create_task(
                            (body.get("title") or "").strip() or _need("title"),
                            instruction=body.get("instruction") or "",
                            type=body.get("type") or "code",
                            agent=(body.get("agent") or "Claude").strip(),
                            repo=(body.get("repo") or "").strip() or None,
                            branch=(body.get("branch") or "").strip() or None,
                            priority=body.get("priority") or "normal",
                            status="queued", created_by=USER, related=[r for r in related if r],
                            model=(body.get("model") or "").strip() or None,
                            effort=(body.get("effort") or "").strip() or None,
                            dedicated=bool(body.get("dedicated")), orchestrate=bool(body.get("orchestrate")),
                            review={"reviewer": (body.get("review_by") or "").strip(),
                                    "rounds": body.get("review_rounds") or None,
                                    "model": (body.get("review_model") or "").strip() or None,
                                    "effort": (body.get("review_effort") or "").strip() or None,
                                    "doc": (body.get("review_doc") or "").strip() or None,
                                    "venue": (body.get("review_venue") or "").strip() or None}
                            if (body.get("review_by") or "").strip() else None,
                        )
                        return self._json({"ok": True, "task": {"id": t["id"]}}, 201)
                    m = re.match(r"^/api/tasks/(T-\d+)/comments$", path)
                    if m:
                        if body.get("fresh"):  # 새 대화 표시를 먼저 (실행기가 메시지를 보기 전에)
                            if store.load(m.group(1)).get("status") in ("done", "cancelled"):
                                raise DevTrackError("끝난 작업에는 새 대화를 정하지 않습니다",
                                                    en="A new conversation is only set for tasks that are still open")
                            if not (body.get("message") or "").strip():
                                raise DevTrackError("메시지가 비어 있습니다", en="The message is empty")
                            store.set_fresh(m.group(1), on=True, author=USER)
                        e = store.add_user_comment(m.group(1), body.get("message") or "",
                                                   artifact=(body.get("artifact") or "").strip() or None)
                        return self._json({"ok": True, "entry": e}, 201)
                    m = re.match(r"^/api/tasks/(T-\d+)/note$", path)
                    if m:  # 인계 메모를 사용자가 고침 (빈 글이면 지움)
                        t, _ = store.set_note(m.group(1), body.get("text") or "", author=USER)
                        return self._json({"ok": True, "note": t.get("note")})
                    m = re.match(r"^/api/tasks/(T-\d+)/model$", path)
                    if m:
                        t = store.set_model(m.group(1), (body.get("model") or "").strip() or None,
                                            (body.get("effort") or "").strip() or None, author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "model": t.get("model"),
                                                                "effort": t.get("effort")}})
                    m = re.match(r"^/api/tasks/(T-\d+)/agent$", path)
                    if m:  # 담당 AI 바꾸기 · 전용 대화 켜기/끄기 (사용자)
                        t = store.load(m.group(1))
                        if (body.get("agent") or "").strip():
                            t = store.set_agent(t["id"], body["agent"], author=USER)
                        if "dedicated" in body:
                            t = store.set_dedicated(t["id"], on=bool(body["dedicated"]), author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "agent": t.get("agent"),
                                                                "dedicated": t.get("dedicated")}})
                    m = re.match(r"^/api/tasks/(T-\d+)/cancel$", path)
                    if m:
                        t = store.cancel_task(m.group(1), reason=body.get("reason") or "", author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "status": t["status"]}})
                    m = re.match(r"^/api/tasks/(T-\d+)/resume$", path)
                    if m:
                        t = store.resume_task(m.group(1), note=body.get("note") or "", author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "status": t["status"]}})
                    m = re.match(r"^/api/tasks/(T-\d+)/fresh$", path)
                    if m:
                        on = body.get("on", True) is not False
                        if on and store.load(m.group(1)).get("status") in ("done", "cancelled"):
                            raise DevTrackError("끝난 작업에는 새 대화를 정하지 않습니다",
                                                en="A new conversation is only set for tasks that are still open")
                        t = store.set_fresh(m.group(1), on=on, author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "fresh": t.get("fresh")}})
                    m = re.match(r"^/api/tasks/(T-\d+)/complete$", path)
                    if m:
                        t = store.complete_task(m.group(1), note=body.get("note") or "", author=USER)
                        return self._json({"ok": True, "task": {"id": t["id"], "status": t["status"]}})
                    m = re.match(r"^/api/tasks/(T-\d+)/delete$", path)
                    if m:
                        if str(body.get("confirm") or "").strip().upper() != m.group(1):
                            raise DevTrackError("확인용 작업 ID 가 일치하지 않아 삭제하지 않았습니다")
                        r = store.delete_task(m.group(1), author=USER)
                        return self._json({"ok": True, "deleted": r})
                    m = re.match(r"^/api/tasks/(T-\d+)/runs/(R-\d+)/stop$", path)
                    if m:
                        run = store.request_run_stop(m.group(1), m.group(2), author=USER)
                        return self._json({"ok": True, "run": {"id": run["id"], "status": run["status"]}})
                    m = re.match(r"^/api/tasks/(T-\d+)/cards/(C\d+)/stop$", path)
                    if m:
                        return self._json({"ok": True, "card": {"id": m.group(2), "status": store.stop_card(m.group(1), m.group(2), author=USER)}})
                    m = re.match(r"^/api/tasks/(T-\d+)/approvals/(A-\d+)/decision$", path)
                    if m:
                        selected = body.get("selected")
                        if selected is not None and not isinstance(selected, list):
                            raise DevTrackError("selected 는 항목 ID 목록이어야 합니다")
                        ap = store.decide(m.group(1), m.group(2), body.get("decision") or "",
                                          comment=body.get("comment") or "", by=USER, selected=selected)
                        return self._json({"ok": True, "approval": ap})
                return self._json({"error": "not found"}, 404)
            except DevTrackError as e:
                return self._json(_error(e), 400)
            except (ValueError, TypeError, AttributeError) as e:  # JSON 이 아니거나, 글이 올 자리에 다른 것이 옴
                sys.stderr.write("[devtrack] 잘못된 요청 {}: {}: {}\n".format(path, type(e).__name__, e))
                return self._json({"error": "잘못된 요청 본문 (JSON)", "error_en": "Invalid request body (JSON)"}, 400)
            except OSError as e:  # 디스크 · 할당량이 가득 참 등 — 응답 없이 끊으면 화면은 까닭을 모른다
                return self._json({"error": "기록을 저장하지 못했습니다: {}".format(e.strerror or e),
                                   "error_en": "Could not save the record: {}".format(e.strerror or e)}, 500)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise DevTrackError("요청 본문이 너무 큽니다")
            raw = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError
            return data

        def _json(self, obj, status=200):
            payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def _need(field):
    raise DevTrackError("'{}' 항목이 필요합니다".format(field))


def serve(store, web_root, host="127.0.0.1", port=8765, open_browser=False, verbose=False):
    store.ensure()
    httpd = _Server((host, port), make_handler(store, web_root, verbose=verbose, host=host))
    url = "http://{}:{}/".format("localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host, port)
    sys.stderr.write("DevTrack 서버 실행 중: {}\n  데이터: {}\n  종료: Ctrl+C\n".format(url, store.root))
    try:
        locked = bool(store.auth())
    except DevTrackError as e:
        locked = True
        sys.stderr.write("  ⚠ {} — 고칠 때까지 기록을 열지 않습니다.\n".format(e))
    if locked:
        sys.stderr.write("  웹 비밀번호: 켜짐 (devtrack password)\n")
    elif host not in LOCAL_NAMES:
        sys.stderr.write("  ⚠ 웹 비밀번호가 없으므로 신뢰할 수 있는 네트워크에서만 외부 바인딩하세요 (devtrack password).\n")
    else:
        sys.stderr.write("  ⚠ 웹 비밀번호 없음 — 여럿이 쓰는 컴퓨터(로그인 노드)면 다른 사용자도 이 포트로 기록을 보고 지시할 수 있습니다 "
                         "(정하기: devtrack password).\n")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
