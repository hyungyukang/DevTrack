"""GitHub 이슈 우편함 — 정적 웹(공개 폴더)에서 보낸 지시 · 메시지 · 결정을 이 컴퓨터의 DevTrack 으로 가져온다.

정적 웹은 기록을 쓸 수 없으므로, 웹의 'GitHub 이슈로 보내기' 가 내용을 채운 새 이슈 페이지를 열고 사용자가 제출한다.
여기서는 비공개 저장소의 이슈 · 댓글을 읽어(사용자 본인 계정이 쓴 것만) 웹의 실시간 모드와 같은 Store 기록으로 옮기고,
처리 결과를 이슈에 답한다. `devtrack watch` · `inbox --wait` 가 기다리는 동안 몇십 초마다 확인한다 (Poller).

- 설정: 기록 폴더의 .mailbox.json (저장소 · 계정 — 비밀 아님). 토큰은 ~/.config/devtrack/github-token (0600) 또는
  $DEVTRACK_GITHUB_TOKEN — 기록 폴더(웹에 공개될 수 있음)에는 두지 않는다.
- 상태: 기록 폴더의 .agent/mailbox-state.json (처리한 이슈 · 댓글, 이슈 ↔ 작업, 마지막 확인 시각).
- 이슈 하나가 새 작업이면 그 작업의 '대화 이슈'로 남겨, 댓글 = 그 작업에 보내는 메시지, 승인 요청은 댓글로 알리고,
  작업이 끝나면 닫는다. 작업 번호(T-0041)로 시작하는 이슈는 한 번 처리하고 닫는다.
- 작업 삭제는 이슈로 하지 않는다 (되돌릴 수 없음).
- 파일: GitHub 의 끌어다 놓기 첨부(user-attachments)는 비공개 저장소에서 토큰으로 내려받을 수 없다 (API · body_html 모두 확인).
  그래서 파일은 우편함 저장소에 올린다 — 정적 웹의 '파일 올리기' 가 GitHub 업로드 화면을 지시 전용 폴더(inbox/<날짜>-<무작위>)로 열고,
  이슈 본문의 <!-- devtrack-files: 폴더 --> 로 그 폴더를 알린다. 새 작업 이슈는 그 폴더(없으면 inbox/issue-<번호>)를 작업이 끝날 때까지,
  메시지 이슈는 FOLDER_WAIT 동안 지켜보며 새로 올라온 파일을 그 작업의 '보낸 파일' 결과물로 올린다 (브랜치 머리가 바뀔 때만 폴더를 본다).
  글 속 저장소 파일 링크(…/blob/<브랜치>/<경로>)도 받는다. 토큰에 Contents: Read 필요.
"""

import calendar
import datetime
import json
import os
import re
import shlex
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from . import DevTrackError, TaskMissing
from . import lang as _lang, models, runs

CONFIG_FILE = ".mailbox.json"
STATE_FILE = os.path.join(".agent", "mailbox-state.json")
TOKEN_ENV = "DEVTRACK_GITHUB_TOKEN"
API_ENV = "DEVTRACK_GITHUB_API"          # 시험용 (가짜 GitHub 서버)
DEFAULT_INTERVAL = 30                    # 초 — 시간당 120번 정도, GitHub 한도(5,000)에 한참 못 미친다
BOT_MARK = "<!-- devtrack-bot -->"       # devtrack 이 단 댓글 (토큰이 사용자 것이라 작성자로는 구분할 수 없다)
SITE_RE = re.compile(r"<!--\s*devtrack-site:\s*(\S+?)\s*-->")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)   # 웹이 넣은 표시 · 붙여 넣을 자리 (GitHub 화면에는 안 보임)
PASTE_HERE = "devtrack-paste-here"                  # 긴 본문을 클립보드로 보낸 이슈의 '여기에 붙여 넣기' 자리
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_KEEP = 2000                          # 기억해 둘 처리한 댓글 ID 수
ATTACH_MAX = 25 * 1024 * 1024            # 보낸 파일 하나의 최대 크기 (GitHub 웹에서 올릴 수 있는 크기와 같음)
ATTACH_COUNT = 10                        # 이슈 · 댓글 하나에서 받는 파일 수
MD_LINK_RE = re.compile(r"!?\[([^\]\n]*)\]\(\s*<?(https?://[^\s)>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
FOLDER_RE = re.compile(r"<!--\s*devtrack-files:\s*(inbox/[A-Za-z0-9._-]+)\s*-->")
# GitHub 의 이슈 · 댓글 목록은 늦게 반영될 때가 있다 (2026-12-02: 새 이슈 둘이 1시간 반 넘게 목록에 안 나옴 — 번호로는 바로 보임).
# 그래서 목록에 없는 이슈 번호는 직접 보고, 댓글 목록은 지난번 시각보다 LIST_LAG 만큼 앞에서부터 다시 읽는다 (ID 로 중복을 거름).
LIST_LAG = 6 * 3600                      # 초
GAP_WINDOW = 50                          # 아는 가장 큰 번호 아래로 빠진 번호를 찾아볼 범위
PROBE_MAX = 10                           # 한 번 확인할 때 가장 큰 번호 다음으로 직접 볼 번호 수
FOLDER_WAIT = 2 * 3600                   # 메시지 이슈의 파일 폴더를 더 지켜보는 시간 (초) — 이슈를 먼저 보내고 파일을 나중에 올려도 받게
RETRY = "*"                              # 폴더에서 본 파일 표시 가운데 '받을 것이 남음'
FOLDER_TRIES = 10                        # 잠깐의 오류로 못 받은 파일을 다시 받아 보는 횟수
FOLDER_MAX = 20                          # 폴더 하나에서 한 번에 받는 파일 수
LEASE = 900                              # 초: 확인 중 표시 — 기록 잠금을 기다리는 시간(store._LOCK_SPIN 600초)보다 길게
RESEND_FOR = 24 * 3600                   # 초: 보내지 못한 답글 · 닫기를 다시 보내 보는 기간
GH_ATTACH_RE = re.compile(r"^https://github\.com/(?:user-attachments/(?:files|assets)/|[^/]+/[^/]+/(?:files|assets)/\d+/)",
                          re.I)


def token_path():
    """cli.config_path() 와 같은 폴더 ($XDG_CONFIG_HOME/devtrack 또는 ~/.config/devtrack)."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "devtrack", "github-token")


def load_token():
    """(토큰, 출처) — 없으면 (None, None)."""
    if os.environ.get(TOKEN_ENV, "").strip():
        return os.environ[TOKEN_ENV].strip(), "$" + TOKEN_ENV
    try:
        with open(token_path(), encoding="utf-8") as fh:
            tok = fh.read().strip()
    except OSError:
        return None, None
    return (tok, token_path()) if tok else (None, None)


def save_token(token):
    _write(token_path(), token.strip() + "\n", 0o600)


def forget_token():
    try:
        os.remove(token_path())
        return True
    except OSError:
        return False


def _write(path, text, mode):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else default
    except (OSError, ValueError):
        return default


def load_config(root):
    """기록 폴더의 우편함 설정 (없으면 None)."""
    cfg = _read_json(os.path.join(root, CONFIG_FILE), None)
    if not cfg or not REPO_RE.match(str(cfg.get("github") or "")):
        return None
    return cfg


def save_config(root, cfg):
    _write(os.path.join(root, CONFIG_FILE), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", 0o644)


def remove_config(root):
    for name in (CONFIG_FILE, STATE_FILE):
        try:
            os.remove(os.path.join(root, name))
        except OSError:
            pass


def load_state(root):
    st = _read_json(os.path.join(root, STATE_FILE), {})
    st.setdefault("issues", {})       # "12": {task, kind: thread|oneoff, closed, notified: [A-1]}
    st.setdefault("comments", [])     # 처리했거나 건너뛴 댓글 ID
    st.setdefault("posted", [])       # devtrack 이 단 댓글 ID
    st.setdefault("ignored", [])      # 다른 사람이 쓴 이슈 번호 (한 번만 알린다)
    st.setdefault("unsent", [])       # 보내지 못한 답글 · 닫기 [{n, text | close, at}] — 다음 확인 때 다시
    st.setdefault("folders", {})      # "inbox/…": {task, issue, seen: {경로: sha}, n(보낸 횟수), until(메시지 이슈) · error}
    return st


def save_state(root, st):
    st["comments"] = st["comments"][-MAX_KEEP:]
    st["posted"] = st["posted"][-MAX_KEEP:]
    st["ignored"] = st["ignored"][-MAX_KEEP:]
    _write(os.path.join(root, STATE_FILE), json.dumps(st, ensure_ascii=False, indent=1) + "\n", 0o644)


def iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------------------------- GitHub
class GitHubError(DevTrackError):
    def __init__(self, message, status=None):
        DevTrackError.__init__(self, message)
        self.status = status


class _GitHubOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """다른 곳으로 넘겨질 때 토큰(Authorization)은 GitHub 주소에만 따라 보낸다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)
        host = (urllib.parse.urlsplit(newurl).hostname or "").lower()
        if new is not None and not (host == "github.com" or host.endswith((".github.com", ".githubusercontent.com"))):
            new.remove_header("Authorization")
        return new


class GitHub(object):
    """GitHub REST API (urllib 만). 토큰은 Authorization 헤더로만 보낸다."""

    def __init__(self, token, repo, api=None, timeout=20):
        self.token = token
        self.repo = repo
        self.api = (api or os.environ.get(API_ENV) or "https://api.github.com").rstrip("/")
        self.timeout = timeout

    def _req(self, method, path, params=None, body=None):
        url = self.api + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "devtrack",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw.decode("utf-8")) if raw else None, r.headers
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("message") or ""
            except (ValueError, OSError, AttributeError):
                msg = ""
            raise GitHubError("GitHub {} {} — {} {}".format(method, path, e.code, msg).strip(), e.code)
        except (urllib.error.URLError, OSError) as e:
            raise GitHubError("GitHub 에 연결하지 못했습니다: {}".format(getattr(e, "reason", e)))
        except ValueError:
            raise GitHubError("GitHub 응답을 읽지 못했습니다 ({} {})".format(method, path))

    def _pages(self, path, params, limit=5):
        out = []
        params = dict(params, per_page=100)
        for page in range(1, limit + 1):
            params["page"] = page
            items, _ = self._req("GET", path, params)
            items = items or []
            out.extend(items)
            if len(items) < 100:
                break
        return out

    def _raw(self, path, params, limit):
        """파일 내용 (bytes) — limit 보다 크면 413 으로 본다."""
        url = self.api + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github.raw+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "devtrack",
        })
        try:
            with urllib.request.build_opener(_GitHubOnlyRedirect).open(req, timeout=max(self.timeout, 60)) as r:
                size = r.headers.get("Content-Length") or ""
                if size.isdigit() and int(size) > limit:
                    raise GitHubError("파일이 너무 큽니다", 413)
                data = r.read(limit + 1)
        except urllib.error.HTTPError as e:
            raise GitHubError("GitHub GET {} — {}".format(path, e.code), e.code)
        except (urllib.error.URLError, OSError) as e:
            raise GitHubError("GitHub 에 연결하지 못했습니다: {}".format(getattr(e, "reason", e)))
        if len(data) > limit:
            raise GitHubError("파일이 너무 큽니다", 413)
        return data

    def download_path(self, path, ref, limit=None):
        return self._raw("/repos/{}/contents/{}".format(self.repo, urllib.parse.quote(path)), {"ref": ref}, limit or ATTACH_MAX)

    def download(self, rest, limit=None):
        """저장소 파일 → (경로, bytes). rest: 링크에서 뗀 [브랜치 …, 경로 …] — 브랜치 이름에 / 가 있을 수 있어 짧은 것부터 해 본다."""
        last = None
        for i in range(1, min(4, len(rest))):
            ref, path = "/".join(rest[:i]), "/".join(rest[i:])
            try:
                return path, self.download_path(path, ref, limit)
            except GitHubError as e:
                if e.status != 404:
                    raise
                last = e
        raise last or GitHubError("파일을 찾지 못했습니다", 404)

    def list_dir(self, path, ref, depth=2):
        """저장소 폴더의 파일 [{path, name, sha, size}] — 하위 폴더는 depth 단계까지. 폴더가 아직 없으면 []."""
        try:
            items = self._req("GET", "/repos/{}/contents/{}".format(self.repo, urllib.parse.quote(path)), {"ref": ref})[0]
        except GitHubError as e:
            if e.status == 404:
                return []
            raise
        out = []
        for it in items if isinstance(items, list) else [items]:
            if it.get("type") == "file":
                out.append({"path": it["path"], "name": it["name"], "sha": it.get("sha"), "size": it.get("size") or 0})
            elif it.get("type") == "dir" and depth > 1:
                out.extend(self.list_dir(it["path"], ref, depth - 1))
        return out

    def branch_head(self, branch):
        b = self._req("GET", "/repos/{}/branches/{}".format(self.repo, urllib.parse.quote(branch, safe="")))[0] or {}
        return (b.get("commit") or {}).get("sha")

    def can_read_files(self):
        """토큰에 저장소 파일 읽기(Contents: Read) 권한이 있는지 — 모르면 None (빈 저장소 등)."""
        try:
            self._req("GET", "/repos/{}/contents/".format(self.repo))
            return True
        except GitHubError as e:
            return False if e.status in (401, 403) else None

    def user(self):
        return self._req("GET", "/user")[0]

    def repo_info(self):
        return self._req("GET", "/repos/" + self.repo)[0]

    def issues_since(self, since):
        return self._pages("/repos/{}/issues".format(self.repo),
                           {"state": "all", "since": since, "sort": "updated", "direction": "asc"})

    def comments_since(self, since):
        return self._pages("/repos/{}/issues/comments".format(self.repo),
                           {"since": since, "sort": "updated", "direction": "asc"})

    def issue(self, number):
        return self._req("GET", "/repos/{}/issues/{}".format(self.repo, number))[0]

    def comment(self, number, body):
        return self._req("POST", "/repos/{}/issues/{}/comments".format(self.repo, number),
                         body={"body": body.rstrip() + "\n\n" + BOT_MARK})[0]

    def close(self, number, reason="completed"):
        return self._req("PATCH", "/repos/{}/issues/{}".format(self.repo, number),
                         body={"state": "closed", "state_reason": reason})[0]

    def reopen(self, number):
        return self._req("PATCH", "/repos/{}/issues/{}".format(self.repo, number), body={"state": "open"})[0]

    def react(self, comment_id, content="eyes"):
        return self._req("POST", "/repos/{}/issues/comments/{}/reactions".format(self.repo, comment_id),
                         body={"content": content})[0]

    def ensure_label(self, name, color, description):
        try:
            self._req("POST", "/repos/{}/labels".format(self.repo),
                      body={"name": name, "color": color, "description": description})
            return True
        except GitHubError as e:
            if e.status == 422:  # 이미 있음
                return False
            raise


# ---------------------------------------------------------------------------------------------- 읽기 규칙
DECISION_WORDS = (("수정 요청", "changes"), ("수정요청", "changes"), ("승인", "approve"), ("거절", "reject"),
                  ("request changes", "changes"), ("approve", "approve"), ("changes", "changes"),
                  ("reject", "reject"))
_DEC = "|".join(re.escape(w) for w, _ in DECISION_WORDS)
DECISION_RE = re.compile(r"^(?:({0})\s+(A-?\d+)|(A-?\d+)\s+({0}))\s*(?:[:：]\s*(.*))?$".format(_DEC), re.I)
WORD_CMD_RE = re.compile(r"^(완료|done|취소|cancel|재개|resume|삭제|delete|모델|model|새\s*대화|fresh)\s*(?:[:：]\s*(.*))?$",
                         re.I)
# 작업 번호는 T-41 · T0041 처럼 — 'T2m 편차' · 'T850 온도' 같은 기상 변수로 시작하는 새 작업 제목을 번호로 읽지 않게
TITLE_TASK_RE = re.compile(r"^\s*\[?\s*(T-\d{1,6}|T\d{4,6})(?![0-9A-Za-z.])\s*\]?\s*[:\-—·]?\s*(.*)$", re.I)
# 결정처럼 보이는 짧은 글 (번호가 없거나 말이 붙어 결정으로 읽지 않은 것)
VERDICT_LIKE_RE = re.compile(r"^\s*(?:A-?\d+\s*)?(?:승인|거절|수정\s*요청|approved?|reject(?:ed)?|lgtm)[^\n]{0,20}\s*$", re.I)
HEADER_RE = re.compile(r"^\s*([^:：\n]{1,24}?)\s*[:：]\s*(.*?)\s*$")
NEW_ARGS_RE = re.compile(r"\(devtrack new 에 (.+)\)\s*$")
# 웹 메시지 보내기 창의 '다음 입력은 새 대화로' 체크 → 메시지 끝 문단 (app.js FRESH_TRAILER 와 같은 첫머리)
FRESH_TRAILER = "이 메시지는 새 대화에서 처리합니다"
TRAILERS = ("위 결정을 기록하고", "이 작업을 취소로 기록하고", "이 작업을 재개로 기록하고", "사용자가 이 작업을 완료로 처리했습니다", "이 작업을 삭제하고",
            "이 지정을 기록해 주세요", "devtrack 으로 작업을 등록하고", FRESH_TRAILER)
PRIORITY_WORDS = {"높음": "high", "high": "high", "낮음": "low", "low": "low", "보통": "normal", "normal": "normal"}
CLEAR_WORDS = ("해제", "없음", "지정 해제", "clear", "none", "-")

# 이슈 본문 맨 위의 '키: 값' 줄 (웹의 붙여 넣기 메시지 · 손으로 쓴 이슈 둘 다)
HEADER_KEYS = {
    "제목": "title", "title": "title",
    "담당": "agent", "담당ai": "agent", "agent": "agent", "ai": "agent",
    "유형": "type", "type": "type", "종류": "type",
    "저장소": "repo", "repo": "repo", "repository": "repo",
    "브랜치": "branch", "branch": "branch",
    "우선순위": "priority", "priority": "priority",
    "관련작업": "related", "related": "related", "연결": "related",
    "모델": "model", "model": "model",
    "감독모드": "orchestrate", "orchestrate": "orchestrate", "supervisormode": "orchestrate",
    "전용대화": "dedicated", "전용": "dedicated", "dedicated": "dedicated",
    "강도": "effort", "추론강도": "effort", "effort": "effort",
    "리뷰": "review", "심사": "review", "review": "review", "리뷰어": "review", "reviewer": "review",
    "리뷰횟수": "review_rounds", "reviewrounds": "review_rounds",
    "리뷰모델": "review_model", "reviewmodel": "review_model",
    "리뷰강도": "review_effort", "revieweffort": "review_effort",
    "심사원고": "review_doc", "원고": "review_doc", "reviewdoc": "review_doc",
    "투고처": "review_venue", "venue": "review_venue",
    "결과물": "artifact", "artifact": "artifact",
    "선택": "selected", "select": "selected", "selected": "selected",
}


MESSAGE_KEYS = ("artifact",)  # 메시지에서 쓰는 머리말


def _key(k):
    return re.sub(r"\s+", "", k).lower()


def split_header(text, only=None):
    """맨 위의 알려진 '키: 값' 줄들 → (dict, 나머지 글). 알 수 없는 줄을 만나면 거기서 멈춘다.
    only: 읽을 키 — 메시지에서는 쓰지 않는 키의 줄('제목: … 로 바꿔 주세요')까지 떼면 내용이 사라진다."""
    lines = (text or "").split("\n")
    head = {}
    i = 0
    while i < len(lines):
        m = HEADER_RE.match(lines[i])
        if not m or _key(m.group(1)) not in HEADER_KEYS or only and HEADER_KEYS[_key(m.group(1))] not in only:
            break
        head[HEADER_KEYS[_key(m.group(1))]] = m.group(2)
        i += 1
    return head, "\n".join(lines[i:]).strip("\n")


def strip_trailer(text):
    """붙여 넣기 메시지의 AI 용 안내 문단을 뗀다 → (본문, 안내 문단). 보통 맨 끝이지만, 그 뒤에 파일 링크 · 덧붙인 말을
    적어 보내기도 하므로 끝에서 두 문단 안에 있으면 뗀다 (지시 내용 속의 같은 문장은 건드리지 않게 맨 끝 쪽만)."""
    paras = re.split(r"\n\s*\n", (text or "").strip())
    for i in range(len(paras) - 1, max(len(paras) - 3, -1), -1):
        if paras[i].strip().startswith(TRAILERS):
            return "\n\n".join(paras[:i] + paras[i + 1:]).strip(), paras[i]
    return (text or "").strip(), ""


def _task_id(s):
    m = re.match(r"^T-?(\d{1,6})$", s.strip(), re.I)
    return "T-{:04d}".format(int(m.group(1))) if m else None


def _item_id(s, prefix):
    m = re.match(r"^{}-?(\d+)$".format(prefix), s.strip(), re.I)
    return "{}-{}".format(prefix, int(m.group(1))) if m else None


def _decision(word):
    w = re.sub(r"\s+", " ", word.strip().lower())
    for k, v in DECISION_WORDS:
        if w == k.lower():
            return v
    return None


def _new_args(value):
    """'… (devtrack new 에 --model x --effort y)' 의 옵션 → dict."""
    m = NEW_ARGS_RE.search(value or "")
    if not m:
        return None
    try:
        words = shlex.split(m.group(1))
    except ValueError:
        return {}
    out, i = {}, 0
    names = {"--related": "related", "--model": "model", "--effort": "effort", "--review-by": "review",
             "--review-rounds": "review_rounds", "--review-model": "review_model", "--review-effort": "review_effort",
             "--review-doc": "review_doc", "--review-venue": "review_venue"}
    while i < len(words):
        w = words[i]
        if w in ("--dedicated", "--orchestrate"):
            out[w[2:]] = True
            i += 1
            continue
        if w == "--related":
            ids = []
            i += 1
            while i < len(words) and not words[i].startswith("--"):
                ids.append(words[i])
                i += 1
            out["related"] = ids
            continue
        if w in names and i + 1 < len(words):
            out[names[w]] = words[i + 1]
            i += 2
            continue
        i += 1
    return out


AI_MODEL_RE = re.compile(r"^(claude|opus|sonnet|haiku|fable|gpt|codex|o\d|muse|gemini)", re.I)


def _model_name(value):
    """머리말의 모델 값 → AI 모델 이름, AI 모델로 보이지 않으면 None ('모델: E3SM v3 QU240' 은 기후 모델 이야기다).
    'Opus 5.6' 처럼 띄어 쓴 이름은 통째로, 뒤에 말이 붙었으면('opus 로') 첫 낱말만."""
    v = re.sub(r"\s*\(.*?\)\s*$", "", (value or "").strip())
    if not AI_MODEL_RE.match(v):
        return None
    m = re.match(r"^\S+(?:\s+\d+(?:\.\d+)?(?=\s|$))?", v)  # 이름 + 판 번호
    for cand in (v, m.group(0)):
        try:
            if re.match(r"^\S+$", models.normalize_model(cand) or ""):
                return cand
        except DevTrackError:
            pass
    return v.split()[0]


def task_fields(head, task_types):
    """'키: 값' 머리말 → create_task 인자. 웹의 붙여 넣기 메시지(괄호 속 devtrack new 옵션)와 손으로 쓴 값 둘 다."""
    f = {}
    for k in ("related", "model", "review"):
        args = _new_args(head.get(k, ""))
        if args:
            f.update(args)
    if "agent" in head:
        f["agent"] = head["agent"].strip()
    for k in ("dedicated", "orchestrate"):
        if k in head and k not in f:
            f[k] = _on(head[k])
    if "type" in head:
        v = head["type"].strip()
        m = re.search(r"\((\w+)\)\s*$", v)
        cand = m.group(1) if m else v
        rev = {label: key for key, label in task_types.items()}
        f["type"] = cand.lower() if cand.lower() in task_types else rev.get(cand, rev.get(v, v))
    if "repo" in head:
        m = re.match(r"^(.*?)(?:\s+\(브랜치\s+(.+)\))?$", head["repo"].strip())
        f["repo"] = m.group(1).strip()
        if m.group(2):
            f["branch"] = m.group(2).strip()
    if head.get("branch"):
        f["branch"] = head["branch"].strip()
    if "priority" in head:
        f["priority"] = PRIORITY_WORDS.get(head["priority"].strip().lower(), head["priority"].strip())
    if "related" in head and "related" not in f:
        f["related"] = re.findall(r"T-?\d{1,6}", head["related"], re.I)
    if "model" in head and "model" not in f:
        v = head["model"].strip()
        if v and v.lower() not in CLEAR_WORDS and _model_name(v):
            f["model"] = _model_name(v)
    if "effort" in head and "effort" not in f and head["effort"].strip():
        f["effort"] = head["effort"].strip().lower()
    if "review" in head and "review" not in f:
        f["review"] = head["review"].strip().split()[0] if head["review"].strip() else ""
    for k in ("review_rounds", "review_model", "review_effort", "review_doc", "review_venue"):
        if k in head and k not in f and head[k].strip():
            f[k] = head[k].strip()
    if "related" in f:
        f["related"] = [t for t in (_task_id(x) for x in f["related"]) if t]
    return f


ON_WORDS = ("켬", "켜기", "예", "네", "on", "yes", "true", "1", "--dedicated", "--orchestrate")


def _on(text):
    """'전용 대화: 켬' 같은 값 → True (괄호 속 설명은 무시)."""
    v = re.sub(r"\(.*?\)\s*$", "", text or "").strip().lower()
    return v.split()[0] in ON_WORDS if v else False


def _selected(text):
    return [s for s in re.split(r"[\s,]+", text or "") if s]


def _paste(text, task_types):
    """웹의 붙여 넣기 메시지 ('[DevTrack …]' 로 시작) → 할 일. 해당하지 않으면 None."""
    text = (text or "").strip()
    first, _, rest = text.partition("\n")
    first = first.strip()
    if not first.startswith("[DevTrack "):
        return None
    body, trailer = strip_trailer(rest)
    if first.startswith("[DevTrack 새 작업 지시]"):
        head, remain = split_header(body)
        remain = re.sub(r"^\s*지시 내용\s*[:：]\s*\n?", "", remain).strip()
        f = task_fields(head, task_types)
        return dict(kind="new_task", title=(head.get("title") or "").strip(), instruction=remain, **f)
    m = re.match(r"^\[DevTrack 결정\]\s*(T-?\d+)\s*/\s*(A-?\d+)\b.*→\s*(\S.*?)\s*$", first)
    if m:
        sel, comment = None, ""
        lines = body.split("\n")
        for i, ln in enumerate(lines):
            if ln.startswith("선택:"):
                sel = _selected(ln[3:])
            elif ln.startswith("코멘트:"):
                comment = "\n".join([ln[4:].strip()] + lines[i + 1:]).strip()
                break
        return dict(kind="decide", task=_task_id(m.group(1)), approval=_item_id(m.group(2), "A"),
                    decision=_decision(m.group(3)), comment=comment, selected=sel)
    m = re.match(r"^\[DevTrack 작업 (취소|완료|재개|삭제)\]\s*(T-?\d+)", first)
    if m:
        what, tid = m.group(1), _task_id(m.group(2))
        if what == "삭제":
            return dict(kind="refuse", task=tid, reason="작업 삭제는 GitHub 이슈로 하지 않습니다 — 되돌릴 수 없어 웹(실시간)이나 "
                                                          "터미널에서만 합니다 (devtrack delete {})".format(tid),
                        reason_en="Tasks are not deleted from GitHub issues — it cannot be undone, so it is done "
                                  "only on the web (live) or in a terminal (devtrack delete {})".format(tid))
        label = "사유:" if what == "취소" else "메모:"
        note = body[len(label):].strip() if body.startswith(label) else body.strip()
        return dict(kind={"취소": "cancel", "완료": "complete", "재개": "resume"}[what], task=tid, note=note)
    m = re.match(r"^\[DevTrack 새 대화\]\s*(T-?\d+)", first)
    if m:
        return dict(kind="fresh", task=_task_id(m.group(1)))
    m = re.match(r"^\[DevTrack 메시지\]\s*(T-?\d+)(?:\s*·\s*결과물\s*(F-?\d+))?", first)
    if m:
        return dict(kind="comment", task=_task_id(m.group(1)),
                    artifact=_item_id(m.group(2), "F") if m.group(2) else None, message=body.strip(),
                    fresh=trailer.startswith(FRESH_TRAILER))
    m = re.match(r"^\[DevTrack 모델 지정\]\s*(T-?\d+)", first)
    if m:
        c = re.search(r"\(devtrack model (.+?) --by-user\)", trailer or text)
        model = effort = None
        if c:
            try:
                words = shlex.split(c.group(1))[1:]
            except ValueError:
                words = []
            if "--clear" not in words:
                if "--effort" in words:
                    j = words.index("--effort")
                    effort = words[j + 1] if j + 1 < len(words) else None
                    words = words[:j] + words[j + 2:]
                model = words[0] if words else None
        return dict(kind="model", task=_task_id(m.group(1)), model=model, effort=effort)
    m = re.match(r"^\[DevTrack 담당 지정\]\s*(T-?\d+)", first)
    if m:
        c = re.search(r"\(devtrack assign (.+?) --by-user\)", trailer or text)
        agent = dedicated = None
        if c:
            try:
                words = shlex.split(c.group(1))[1:]
            except ValueError:
                words = []
            dedicated = True if "--dedicated" in words else False if "--shared" in words else None
            rest = [w for w in words if not w.startswith("--")]
            agent = rest[0] if rest else None
        if agent is None and dedicated is None:
            return dict(kind="refuse", task=_task_id(m.group(1)), reason="담당 지정 메시지에서 바꿀 내용을 찾지 못했습니다",
                        reason_en="Found nothing to change in the assignment message")
        return dict(kind="assign", task=_task_id(m.group(1)), agent=agent, dedicated=dedicated)
    return dict(kind="unknown", reason="알 수 없는 DevTrack 메시지: {}".format(first[:60]),
                reason_en="Unknown DevTrack message: {}".format(first[:60]))


def _command(line, rest, task):
    """첫 줄이 명령이면 그 할 일 (승인 A-2 · 수정 요청 A-2: … · 완료 · 취소 · 삭제 · 모델), 아니면 None."""
    line = line.strip()
    m = DECISION_RE.match(line)
    if m:
        word = m.group(1) or m.group(4)
        aid = m.group(2) or m.group(3)
        head, remain = split_header(rest)
        comment = "\n".join(x for x in [(m.group(5) or "").strip(), remain.strip()] if x)
        return dict(kind="decide", task=task, approval=_item_id(aid, "A"), decision=_decision(word),
                    comment=comment, selected=_selected(head["selected"]) if head.get("selected") else None)
    m = WORD_CMD_RE.match(line)
    if m:
        word = m.group(1).lower()
        note = "\n".join(x for x in [(m.group(2) or "").strip(), (rest or "").strip()] if x)
        if word in ("삭제", "delete"):
            return dict(kind="refuse", task=task, reason="작업 삭제는 GitHub 이슈로 하지 않습니다 — 되돌릴 수 없어 웹(실시간)이나 "
                                                          "터미널에서만 합니다 (devtrack delete {})".format(task),
                        reason_en="Tasks are not deleted from GitHub issues — it cannot be undone, so it is done "
                                  "only on the web (live) or in a terminal (devtrack delete {})".format(task))
        if word in ("모델", "model"):
            head, _ = split_header(rest)
            model = (m.group(2) or head.get("model") or "").strip()
            effort = (head.get("effort") or "").strip().lower() or None
            if not model and not effort:
                return dict(kind="refuse", task=task, reason="모델 지정은 본문에 `모델: <이름>` · `강도: <강도>` 를 적어 주세요 "
                                                              "(해제는 `모델: 해제`)",
                            reason_en="To set the model, write `Model: <name>` · `Effort: <level>` in the body "
                                      "(to clear it, `Model: none`)")
            return dict(kind="model", task=task, model=(_model_name(model) or model) if model and model.lower() not in CLEAR_WORDS else None,
                        effort=effort)
        if word == "fresh" or word.startswith("새"):  # 실행기의 다음 입력을 새 대화로 (watch --fresh)
            # 뒤에 글이 있으면 ('새 대화: 3장 써 주세요' · 다음 줄들) 새 대화로 처리할 메시지
            return dict(kind="comment", task=task, message=note, fresh=True) if note else dict(kind="fresh", task=task)
        kind = "complete" if word in ("완료", "done") else "resume" if word in ("재개", "resume") else "cancel"
        return dict(kind=kind, task=task, note=note)
    return None


def parse_issue(title, body, labels=(), task_types=None, default_agent="Claude"):
    """새 이슈 → 할 일 dict (kind: new_task · comment · decide · complete · cancel · resume · model · refuse · unknown)."""
    task_types = task_types or {}
    empty_paste = PASTE_HERE in (body or "")
    body = HTML_COMMENT_RE.sub("", body or "").strip()
    if empty_paste and not body:
        return dict(kind="refuse", reason="본문이 비어 있습니다 — 웹이 클립보드에 복사한 내용을 붙여 넣지 않고 제출했습니다. "
                                          "보내기 창에서 다시 'GitHub 이슈로 보내기' 를 눌러 새 이슈로 보내 주세요",
                    reason_en="The body is empty — the issue was submitted without pasting what the web copied to the "
                              "clipboard. Press 'Send as a GitHub issue' again in the send window and send a new issue")
    act = _paste(body, task_types)
    if act:
        if act["kind"] == "new_task" and not act.get("title"):
            act["title"] = (title or "").strip()
        return _with_defaults(act, labels, task_types, default_agent)
    m = TITLE_TASK_RE.match(title or "")
    if m and _task_id(m.group(1)):
        tid, rest = _task_id(m.group(1)), m.group(2).strip()
        act = _command(rest, body, tid)
        if act:
            return act
        head, remain = split_header(body, MESSAGE_KEYS)
        msg = remain.strip() or re.sub(r"^(메시지|message)\s*[:：]?\s*", "", rest, flags=re.I).strip()
        if not msg:
            return dict(kind="refuse", task=tid, reason="보낼 내용이 없습니다 — 본문에 메시지를 적어 주세요",
                        reason_en="There is nothing to send — write the message in the body")
        return dict(kind="comment", task=tid, message=msg,
                    artifact=_item_id(head["artifact"], "F") if head.get("artifact") else None)
    head, remain = split_header(body)
    f = task_fields(head, task_types)
    if "model" in head and "model" not in f and head["model"].strip().lower() not in CLEAR_WORDS + ("",):  # AI 모델이 아니면 지시의 일부
        remain = "{}: {}\n{}".format("Model" if _lang.detect(body) == "en" else "모델", head["model"], remain)
    act = dict(kind="new_task", title=(head.get("title") or title or "").strip(), instruction=remain.strip(), **f)
    return _with_defaults(act, labels, task_types, default_agent)


def _with_defaults(act, labels, task_types, default_agent):
    if act["kind"] != "new_task":
        return act
    names = [str(x).strip() for x in labels or ()]
    low = [n.lower() for n in names]
    if not act.get("agent"):
        for n in names:
            if n.lower() in ("claude", "codex", "muse", "누구나", "anyone"):
                act["agent"] = {"claude": "Claude", "codex": "Codex", "muse": "Muse", "anyone": "누구나"}.get(n.lower(), n)
                break
        else:
            act["agent"] = default_agent
    if not act.get("type"):
        act["type"] = next((n for n in low if n in task_types), "other")
    return act


def parse_comment(body, task, task_types=None):
    """대화 이슈의 댓글 → 할 일."""
    task_types = task_types or {}
    body = HTML_COMMENT_RE.sub("", body or "").strip()
    if not body:
        return dict(kind="refuse", task=task, reason="댓글이 비어 있습니다", reason_en="The comment is empty")
    act = _paste(body, task_types)
    if act:
        return act
    first, _, rest = body.partition("\n")
    act = _command(first, rest, task)
    if act:
        return act
    head, remain = split_header(body, MESSAGE_KEYS)
    return dict(kind="comment", task=task, message=remain.strip() or body,
                artifact=_item_id(head["artifact"], "F") if head.get("artifact") else None)


# ---------------------------------------------------------------------------------------------- 보낸 파일
def repo_file(url, repo):
    """우편함 저장소의 파일 링크면 [브랜치 …, 경로 …] 조각, 아니면 None.
    github.com/<저장소>/blob|raw/<브랜치>/<경로> 와 raw.githubusercontent.com/<저장소>/[refs/heads/]<브랜치>/<경로>."""
    u = urllib.parse.urlsplit(url)
    parts = [urllib.parse.unquote(p) for p in u.path.split("/") if p]
    host = (u.hostname or "").lower()
    own = repo.lower().split("/")
    if host in ("github.com", "www.github.com") and len(parts) >= 5 and [p.lower() for p in parts[:2]] == own \
            and parts[2] in ("blob", "raw"):
        rest = parts[3:]
    elif host == "raw.githubusercontent.com" and len(parts) >= 4 and [p.lower() for p in parts[:2]] == own:
        rest = parts[2:]
        if rest[:2] == ["refs", "heads"] and len(rest) >= 4:
            rest = rest[2:]
    else:
        return None
    return rest


def find_links(text):
    """글 속 링크 → [(글에서 바꿀 부분, 이름, 주소)] — 마크다운 링크는 통째로, 맨 주소는 주소만."""
    text = text or ""
    out, spans = [], []
    for m in MD_LINK_RE.finditer(text):
        out.append((m.group(0), m.group(1).strip(), m.group(2)))
        spans.append(m.span())
    for m in URL_RE.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        url = m.group(0).rstrip(".,;:!?")
        out.append((url, "", url))
    return out


def file_links(text, repo):
    """받을 파일 링크와 받을 수 없는 GitHub 첨부 링크 → [(바꿀 부분, 이름, 주소, 조각 또는 None)]."""
    seen, out = set(), []
    for match, label, url in find_links(text):
        rest = repo_file(url, repo)
        if (rest or GH_ATTACH_RE.match(url)) and url not in seen:
            seen.add(url)
            out.append((match, label, url, rest))
    return out


def _file_error(e, en=False):
    if e.status in (401, 403):
        return ("The token cannot read repository files (Contents: Read) — add it in the token settings" if en else
                "토큰에 저장소 파일 읽기 권한(Contents: Read)이 없습니다 — 토큰 설정에서 더해 주세요")
    if e.status == 404:
        return "File not found (deleted, or the link is wrong)" if en else "파일을 찾지 못했습니다 (지워졌거나 링크가 틀림)"
    if e.status == 413:
        return ("Larger than {}MB" if en else "{}MB 를 넘습니다").format(ATTACH_MAX // (1024 * 1024))
    return str(e)


def _failed(match, url, name, ko, en):
    return dict(match=match, url=url, name=name, reason=ko, reason_en=en)


def fetch_files(gh, text, out_dir):
    """글 속 우편함 저장소 파일 링크를 out_dir 에 내려받는다 → (받은 것, 못 받은 것).
    받은 것 = {match, url, filename, path, size}, 못 받은 것 = {match, url, name, reason}. 다른 사이트 링크는 건드리지 않는다."""
    got, failed = [], []
    for match, label, url, rest in file_links(text, gh.repo):
        name = os.path.basename(rest[-1]) if rest else (label or urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1]))
        if not rest:
            failed.append(_failed(match, url, name, "GitHub 첨부(끌어다 놓기)는 비공개 저장소라 내려받을 수 없습니다 — "
                                                    "웹 보내기 창의 '파일 올리기' 나 작업 이슈 첫 답글의 파일 올리기 링크로 보내 주세요",
                                  "GitHub attachments (drag and drop) cannot be downloaded from a private repository — send "
                                  "the file with 'Upload files' in the web's send window or the upload link in the task issue's "
                                  "first reply"))
            continue
        if len(got) >= ATTACH_COUNT:
            failed.append(_failed(match, url, name, "한 번에 {}개까지 받습니다".format(ATTACH_COUNT),
                                  "Up to {} files at a time".format(ATTACH_COUNT)))
            continue
        try:
            fpath, data = gh.download(rest)
        except GitHubError as e:
            failed.append(_failed(match, url, name, _file_error(e), _file_error(e, True)))
            continue
        fname = os.path.basename(fpath) or name
        d = os.path.join(out_dir, str(len(got) + 1))
        os.makedirs(d)
        dest = os.path.join(d, fname)
        with open(dest, "wb") as fh:
            fh.write(data)
        got.append(dict(match=match, url=url, filename=fname, path=dest, size=len(data)))
    return got, failed


def upload_url(repo, branch, folder):
    """GitHub 의 '파일 올리기' 화면 — 아직 없는 폴더면 올릴 때 그 이름으로 만들어진다."""
    return "https://github.com/{}/upload/{}/{}".format(repo, urllib.parse.quote(branch, safe=""), urllib.parse.quote(folder))


def thread_folder(number):
    """웹을 거치지 않고 쓴 새 작업 이슈의 파일 폴더."""
    return "inbox/issue-{}".format(number)


def fetch_folder(gh, folder, ref, out_dir, known=None, last=False, n=0):
    """폴더에 새로 올라온 파일(처음 보거나 바뀐 것)을 내려받는다 → (받은 것, 못 받은 것, 본 파일 {경로: sha}, 남은 것이 있는지).
    남은 것 = 잠깐의 오류로 못 받았거나 한 번에 받는 수를 넘은 파일 — 본 것으로 적지 않아 다음에 다시 받는다 (last 면 더 기다리지 않고 못 받은 것으로).
    받은 것의 mail = 이 파일의 이름. n(이 폴더에서 보낸 횟수)이 들어 있어, 보내 놓고 끊긴 파일은 다시 보내지 않고 예전 내용을 다시 올린 것은 새로 보낸다."""
    known = dict(known or {})
    got, failed, more = [], [], False
    for f in sorted(gh.list_dir(folder, ref), key=lambda x: x["path"]):
        if known.get(f["path"]) == f["sha"]:
            continue
        old = known.get(f["path"])
        known[f["path"]] = f["sha"]
        name = f["name"]
        if name.startswith("."):  # .gitkeep 같은 숨은 파일
            continue
        if len(got) >= FOLDER_MAX:
            known[f["path"]], more = old, True
            continue
        if f["size"] > ATTACH_MAX:
            failed.append(_failed(None, f["path"], name, _file_error(GitHubError("", 413)),
                                  _file_error(GitHubError("", 413), True)))
            continue
        try:
            data = gh.download_path(f["path"], ref)
        except GitHubError as e:
            if _transient(e) and not last:
                known[f["path"]], more = old, True
                continue
            failed.append(_failed(None, f["path"], name, _file_error(e), _file_error(e, True)))
            continue
        d = os.path.join(out_dir, "d{}".format(len(got) + 1))
        os.makedirs(d)
        dest = os.path.join(d, name)
        with open(dest, "wb") as fh:
            fh.write(data)
        got.append(dict(match=None, url=f["path"], filename=name, path=dest, size=len(data), mail="{}/file/{}@{}#{}".format(gh.repo, f["path"], f["sha"], n)))
    return got, failed, known, more


def link_files(text, tid, got, arts, failed, lang="ko"):
    """글 속 링크를 결과물 링크(📎 F-1 이름)로 바꾼다. 글에 없던 링크(머리말 등에 있던 것)는 끝에 모아 붙인다 (작업 언어로)."""
    out, extra = text or "", []
    for g, a in zip(got, arts):
        ref = "[📎 {} {}](#/artifact/{}/{})".format(a["id"], a.get("filename") or g["filename"], tid, a["id"])
        if g.get("match") and g["match"] in out:
            out = out.replace(g["match"], ref)
        else:
            extra.append(ref)
    for f in failed:
        note = _t(lang, "file_note", name=f["name"] or f["url"])
        if f.get("match") and f["match"] in out:
            out = out.replace(f["match"], note)
        else:
            extra.append(note)
    if extra:
        out = "{}\n\n{}".format(out.rstrip(), _t(lang, "sent_files", list=" · ".join(extra))).strip()
    return out


def files_summary(arts, failed, lang="ko"):
    """답글에 붙일 보낸 파일 결과 (없으면 빈 글, 작업 언어로)."""
    lines = []
    if arts:
        lines.append(_t(lang, "files_up", n=len(arts), list=" · ".join(
            "{} {}{}".format(a["id"], a.get("filename"), " (v{})".format(a["version"]) if a.get("version", 1) > 1 else "")
            for a in arts)))
    for f in failed:
        why = f.get("reason_en") if lang == "en" and f.get("reason_en") else f["reason"]
        lines.append(_t(lang, "file_failed", name=f["name"] or f["url"], why=why))
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------- 기록에 반영
def _err(e, lang):
    """답글에 쓸 오류 문구 — 영어 답글이면 오류의 영어 문구(DevTrackError.en)가 있을 때 그것."""
    return e.en if lang == "en" and getattr(e, "en", None) else str(e)


# ---------------------------------------------------------------------------------------------- 답글 문구 (작업 언어)
# 이슈 답글은 그 작업의 언어로 쓴다 (lang.task_lang — 영어 작업이면 영어). 작업을 모르면 이슈 글의 언어 (_issue_lang).
# 한쪽을 고치면 다른 쪽도 고칠 것. 명령 낱말은 두 언어 모두 읽는다 (DECISION_WORDS · WORD_CMD_RE · HEADER_KEYS 의 select).
HELP = ("이 이슈에 댓글을 달면 이 작업에 보내는 메시지가 됩니다 — `승인 A-1` · `수정 요청 A-1: <이유>` · `거절 A-1: <이유>` · "
        "`완료` · `취소` 도 됩니다. `새 대화` 는 실행기(devtrack watch)의 다음 입력을 이전 대화 대신 인계 메모부터 읽는 새 대화로 "
        "시작하게 합니다 (긴 작업의 토큰 절약 — 다음 줄에 메시지를 함께 적으면 그 메시지를 새 대화에서 처리). 작업이 끝나면 이 이슈를 닫습니다 (취소로 닫힌 뒤 `재개` 댓글을 달면 다시 엽니다).")
HELP_EN = ("Comment on this issue to send a message to this task — `approve A-1` · `changes A-1: <reason>` · "
           "`reject A-1: <reason>` · `done` · `cancel` also work. `fresh` makes the runner (devtrack watch) start the next "
           "input in a new conversation that reads the handoff note instead of continuing the old one (saves tokens on "
           "long tasks — write a message on the next lines to have it handled in that new conversation). This issue is closed when the task ends (if it was closed by a cancellation, comment `resume` "
           "to reopen it).")
TEXT = {
    "fail": ("⚠️ 처리하지 못했습니다: {e}", "⚠️ Could not process it: {e}"),
    "registered": ("✅ **{tid}** 로 등록했습니다 — 담당: {agent} · 유형: {type}{ded}",
                   "✅ Registered as **{tid}** — assigned AI: {agent} · type: {type}{ded}"),
    "ded_mark": (" · 전용 대화", " · dedicated conversation"),
    "orch_mark": (" · 감독 모드", " · supervisor mode"),
    "sent": ("✅ **{tid}** 에 메시지를 보냈습니다{art}", "✅ Message sent to **{tid}**{art}"),
    "sent_art": (" (결과물 {a})", " (artifact {a})"),
    "sent_fresh": ("🔄 새 대화에서 처리합니다 — 실행기(devtrack watch)가 인계 메모를 먼저 최신으로 고치고 그 메모부터 읽는 "
                   "새 대화를 엽니다",
                   "🔄 It is handled in a new conversation — the runner (devtrack watch) first brings the handoff note "
                   "up to date, then opens a new conversation that starts from it"),
    "decided": ("✅ **{tid} {aid}** — {word} 으로 기록했습니다", "✅ **{tid} {aid}** — recorded as {word}"),
    "completed": ("✅ **{tid}** 를 완료로 처리했습니다", "✅ **{tid}** marked as done"),
    "cancelled": ("✅ **{tid}** 를 취소했습니다", "✅ **{tid}** cancelled"),
    "resumed": ("✅ **{tid}** 를 다시 시작했습니다 — {ai} 이(가) 지난 기록에 이어서 진행합니다",
                "✅ **{tid}** restarted — {ai} carries on from the earlier records"),
    "assigned": ("✅ **{tid}** 담당: {agent}{ded}", "✅ **{tid}** assigned AI: {agent}{ded}"),
    "fresh": ("✅ **{tid}** 의 다음 입력은 새 대화로 시작합니다 — 실행기(devtrack watch)가 이전 대화 대신 인계 메모부터 읽습니다 "
              "(메모가 최신이 아니면 이전 대화가 먼저 정리)",
              "✅ **{tid}** starts its next input in a new conversation — the runner (devtrack watch) reads the handoff note "
              "instead of continuing the old conversation (if the note is out of date, the old conversation updates it first)"),
    "anyone": ("누구나", "anyone"),
    "model": ("✅ **{tid}** 의 모델을 {spec} 로 정했습니다", "✅ **{tid}** model set to {spec}"),
    "model_clear": ("지정 해제", "none (any model)"),
    "upload": ("📎 이 작업에 파일을 보내려면 [파일 올리기]({url}) 로 파일을 끌어다 놓고 **Commit changes** 를 누르세요 — "
               "올라온 파일은 이 작업에 메시지로 들어갑니다.",
               "📎 To send files to this task, drag them onto [Upload files]({url}) and press **Commit changes** — "
               "the uploaded files arrive in this task as a message."),
    "files_only": ("📎 파일은 새 작업 · 메시지에서만 받습니다 — 파일은 메시지로 다시 보내 주세요",
                   "📎 Files are only taken with a new task or a message — send them again with a message"),
    "more_in_thread": ("이어서 보낼 내용은 이 작업의 이슈 #{n} 에 댓글로 달아도 됩니다.",
                       "You can also send follow-ups as comments on this task's issue #{n}."),
    "files_up": ("📎 보낸 파일 {n}개를 결과물로 올렸습니다: {list}", "📎 Added {n} sent file(s) as artifacts: {list}"),
    "file_failed": ("⚠️ 받지 못한 파일 **{name}** — {why}", "⚠️ Could not get **{name}** — {why}"),
    "file_note": ("📎 {name} (받지 못함)", "📎 {name} (not received)"),
    "recovered": ("✅ **{tid}** 에 기록했습니다 (앞선 확인이 도중에 끊겨 답글이 늦었습니다)",
                  "✅ Recorded in **{tid}** (this reply is late because the earlier check was interrupted)"),
    "dead_issue": ("⚠️ 이 이슈는 처리하지 못해 닫힌 이슈라 댓글을 받지 않습니다 — 새 이슈로 보내 주세요",
                   "⚠️ This issue could not be processed and is closed, so comments here are not taken — please open a new issue"),
    "decision_hint": ("ℹ️ 결정이 아니라 메시지로 보냈습니다. 결정하려면 `승인 {aid}` · `수정 요청 {aid}: <이유>` · `거절 {aid}: <이유>` 라고만 적어 주세요",
                      "ℹ️ This was sent as a message, not as a decision. To decide, write only `approve {aid}` · `changes {aid}: <reason>` · "
                      "`reject {aid}: <reason>`"),
    "sent_files": ("보낸 파일: {list}", "Sent files: {list}"),
    "folder_failed": ("⚠️ 올린 파일을 받지 못했습니다 ({folder}) — {why}", "⚠️ Could not get the uploaded files ({folder}) — {why}"),
    "files_came": ("**{tid}** 에 파일이 왔습니다{link}\n{summary}", "Files arrived for **{tid}**{link}\n{summary}"),
    "reopened": ("↻ **{tid}** 를 다시 시작했습니다{note} — 이 이슈에서 이어서 주고받습니다{link}",
                 "↻ **{tid}** restarted{note} — carry on in this issue{link}"),
    "reopen_note": (" (메모: {note})", " (note: {note})"),
    "deleted": ("🗑 **{tid}** 이(가) 삭제되어 이 이슈를 닫습니다.", "🗑 **{tid}** was deleted, so this issue is closed."),
    "approval": ("🔔 **{aid}** 승인 요청: {title}{link}{pick}\n\n답글로 `승인 {aid}` · `수정 요청 {aid}: <이유>` · `거절 {aid}: <이유>`",
                 "🔔 **{aid}** approval request: {title}{link}{pick}\n\n"
                 "Reply with `approve {aid}` · `changes {aid}: <reason>` · `reject {aid}: <reason>`"),
    "pick": ("\n선택할 항목: {items}\n고를 때는 두 번째 줄에 `선택: {ex}` 처럼 적습니다.",
             "\nItems to choose from: {items}\nTo choose, write `Select: {ex}` on the second line."),
    "done": ("**{tid}** 이(가) 완료되었습니다 🏁{link}", "**{tid}** is done 🏁{link}"),
    "cancel_closed": ("**{tid}** 이(가) 취소되었습니다 — 다시 시작하려면 이 이슈에 `재개` 라고 댓글을 다세요{link}",
                      "**{tid}** was cancelled — to restart it, comment `resume` on this issue{link}"),
    # 전용 대화 안내 (dedicated_hint)
    "ded_head": ("🔒 **전용 대화로 진행하는 작업입니다** — 지금 켜 둔 대기 모드 대화와 기본 실행기(`devtrack watch`)는 이 작업을 받지 않습니다. "
                 "맡을 대화를 따로 열어야 시작됩니다.",
                 "🔒 **This task runs in a dedicated conversation** — the conversations already in wait mode and the default runner "
                 "(`devtrack watch`) do not take it. It starts only when you open a conversation for it."),
    "ded_open": ("1. 작업할 컴퓨터에서 새 대화를 엽니다 (예: tmux 새 창에서 `{launch}`{named}).",
                 "1. Open a new conversation on the machine where the work runs (e.g. `{launch}` in a new tmux window{named})."),
    "ded_named": (" — 담당이 **{agent}** 이므로 이 이름으로 열어야 맡을 수 있습니다",
                  " — the assigned AI is **{agent}**, so open it under that name"),
    "ded_ask": ("2. 그 대화에 `{ask}` 라고 보냅니다 — 그 대화가 이 작업만 맡습니다.",
                "2. Send `{ask}` — that conversation then works on this task only."),
    "ded_wait": ("3. 이어서 `웹 지시 기다려줘` — {what}.", "3. Then send `Wait for web instructions` — {what}."),
    "ded_wait_thread": ("이 이슈에 다는 댓글(메시지 · `승인 A-1` …)을 그 대화가 받습니다",
                        "that conversation receives the comments on this issue (messages, `approve A-1` …)"),
    "ded_wait_task": ("이 작업에 보내는 메시지 · 승인 결정을 그 대화가 받습니다",
                      "that conversation receives the messages and approval decisions for this task"),
    "ded_runner": ("사람 없이 돌리려면 대신 이 작업 하나만 맡는 실행기를 켜 두세요: `{cmd}`",
                   "To run it unattended instead, start a runner for this task only: `{cmd}`"),
    "ded_runner_only": ("작업할 컴퓨터에서 이 작업 하나만 맡는 실행기를 켜 두세요: `{cmd}`",
                        "On the machine where the work runs, start a runner for this task only: `{cmd}`"),
    "ded_model": ("모델이 **{spec}** 로 정해진 작업이라 대화도 그 모델이어야 합니다 (`/model` · `/effort`) — 실행기는 그 모델로 띄웁니다.",
                  "The model is set to **{spec}**, so the conversation must use that model (`/model` · `/effort`) — "
                  "the runner starts it with that model."),
    "ded_moved": ("대화가 닫히면 새 대화에서 같은 말(`{ask}`)을 보내면 그 대화로 옮겨 이어 갑니다.",
                  "If the conversation closes, send the same line (`{ask}`) in a new conversation and the task moves there."),
    "ded_ask_text": ("{tid} 전용으로 진행해줘", "Work on {tid} in this conversation only (dedicated)"),
    "ai_cmd": ("<AI 실행 명령>", "<AI command>"),
}
DECISION_LABEL = {"approve": ("승인", "approve"), "changes": ("수정 요청", "request changes"), "reject": ("거절", "reject")}


def _t(lang, key, **kw):
    ko, en = TEXT[key]
    return (en if lang == "en" else ko).format(**kw)


def _task_lang(store, tid):
    """작업의 언어 (ko · en) — 작업이 없으면 None."""
    if not tid:
        return None
    try:
        return _lang.task_lang(store.load(tid))
    except DevTrackError:
        return None


def _issue_lang(store, act, title, body):
    """오류 답글의 언어: 그 작업의 언어 → 새 작업 지시면 제목 · 지시의 언어 → 이슈 글의 언어."""
    got = _task_lang(store, act.get("task"))
    if got:
        return got
    if act.get("kind") == "new_task":
        return _lang.detect("{} {}".format(act.get("title") or "", act.get("instruction") or ""))
    return _lang.detect("{} {}".format(title or "", HTML_COMMENT_RE.sub("", body or "")))


def apply(store, act, issue_no, user, got=None, failed=None, mail=None):
    """할 일을 Store 에 기록한다 (웹의 실시간 모드와 같은 호출). → (작업 ID, 답글 — 작업 언어로).
    got · failed: fetch_files 의 결과 — 새 작업 · 메시지면 '보낸 파일' 결과물로 올리고 글의 링크를 결과물 번호로 바꾼다.
    mail: 이 지시의 이름 — 기록과 함께 적어, 끊긴 뒤 이미 기록했는지 알게 한다 (_record)."""
    got, failed, arts = got or [], failed or [], []
    from .store import TASK_TYPES, PRIORITIES
    kind = act.get("kind")
    tid = act.get("task")
    if kind in ("refuse", "unknown"):
        raise DevTrackError(act.get("reason") or "처리할 수 없는 내용입니다", en=act.get("reason_en") or "This could not be processed")
    if kind == "new_task":
        if not act.get("title"):
            raise DevTrackError("제목이 없습니다", en="There is no title")
        if act.get("type") not in TASK_TYPES:
            raise DevTrackError("알 수 없는 유형: {} — {} 중 하나".format(act.get("type"), ", ".join(TASK_TYPES)),
                          en="Unknown type: {} — one of {}".format(act.get("type"), ", ".join(TASK_TYPES)))
        if act.get("priority", "normal") not in PRIORITIES:
            raise DevTrackError("우선순위는 높음 · 보통 · 낮음 중 하나", en="Priority must be high, normal or low")
        review = None
        if act.get("review"):
            rounds = act.get("review_rounds")
            review = {"reviewer": act["review"], "rounds": int(rounds) if str(rounds or "").isdigit() else None,
                      "model": act.get("review_model"), "effort": act.get("review_effort"),
                      "doc": act.get("review_doc"), "venue": act.get("review_venue")}

        def linked(task, made):
            arts.extend(made)
            return link_files(act.get("instruction") or "", task["id"], got, made, failed, lang=_lang.task_lang(task))
        t = store.create_task(act["title"], instruction=act.get("instruction") or "", type=act["type"],
                              agent=act.get("agent") or "Claude", repo=act.get("repo") or None,
                              branch=act.get("branch") or None, priority=act.get("priority") or "normal",
                              status="queued", created_by=user, related=act.get("related") or [],
                              model=act.get("model") or None, effort=act.get("effort") or None, review=review,
                              tags=["issue-{}".format(issue_no)], dedicated=bool(act.get("dedicated")),
                              orchestrate=bool(act.get("orchestrate")), mail=mail, blind=bool(act.get("blind")),
                              sent={"files": got, "issue": issue_no, "text": linked} if got or failed else None)
        lg = _lang.task_lang(t)
        return t["id"], "\n".join(x for x in [_t(
            lg, "registered", tid=t["id"], agent=t.get("agent") or "-",
            type=t["type"] if lg == "en" else TASK_TYPES.get(t["type"], t["type"]),
            ded=(_t(lg, "orch_mark") if t.get("orchestrate") else "") + (_t(lg, "ded_mark") if t.get("dedicated") else "")),
            files_summary(arts, failed, lg), dedicated_hint(t)] if x)
    if not tid:
        raise DevTrackError("작업 번호를 찾지 못했습니다", en="No task number was found")
    lg = _task_lang(store, tid)
    if not lg:
        raise DevTrackError("{} 작업을 찾지 못했습니다".format(tid), en="Task {} was not found".format(tid))
    if kind == "comment":
        if not (act.get("message") or "").strip():
            raise DevTrackError("보낼 내용이 없습니다", en="There is nothing to send")
        # 새 대화로 처리할 메시지면 표시를 먼저 (실행기가 메시지를 보기 전에) — 끝난 작업이면 메시지만
        fresh = bool(act.get("fresh")) and store.load(tid).get("status") not in ("done", "cancelled")
        if fresh:
            store.set_fresh(tid, on=True, author=user)
        def linked(task, made):
            arts.extend(made)
            return link_files(act["message"], tid, got, made, failed, lang=lg)
        store.add_user_comment(tid, act["message"], artifact=act.get("artifact"), mail=mail,
                               sent={"files": got, "issue": issue_no, "text": linked} if got or failed else None)
        return tid, "\n".join(x for x in [_t(lg, "sent", tid=tid, art=_t(lg, "sent_art", a=act["artifact"])
                                             if act.get("artifact") else ""),
                                          _t(lg, "sent_fresh") if fresh else "",
                                          files_summary(arts, failed, lg)] if x)
    if kind == "decide":
        if not act.get("decision"):
            raise DevTrackError("결정을 읽지 못했습니다 (승인 · 수정 요청 · 거절)",
                          en="Could not read the decision (approve · changes · reject)")
        if act["decision"] == "changes" and not (act.get("comment") or "").strip():
            raise DevTrackError("수정 요청에는 무엇을 고칠지 적어 주세요 (`수정 요청 A-1: <이유>`)",
                          en="Say what to change in a change request (`changes A-1: <reason>`)")
        store.decide(tid, act["approval"], act["decision"], comment=act.get("comment") or "", by=user,
                     selected=act.get("selected"), mail=mail)
        word = DECISION_LABEL[act["decision"]][1 if lg == "en" else 0]
        return tid, _t(lg, "decided", tid=tid, aid=act["approval"], word=word)
    if kind == "complete":
        store.complete_task(tid, note=act.get("note") or "", author=user)
        return tid, _t(lg, "completed", tid=tid)
    if kind == "cancel":
        store.cancel_task(tid, reason=act.get("note") or "", author=user)
        return tid, _t(lg, "cancelled", tid=tid)
    if kind == "fresh":
        if store.load(tid).get("status") in ("done", "cancelled"):
            raise DevTrackError("끝난 작업에는 새 대화를 정하지 않습니다",
                                en="A new conversation is only set for tasks that are still open")
        store.set_fresh(tid, on=True, author=user)
        return tid, _t(lg, "fresh", tid=tid)
    if kind == "resume":
        t = store.resume_task(tid, note=act.get("note") or "", author=user)
        return tid, _t(lg, "resumed", tid=tid, ai=t.get("agent") or "AI")
    if kind == "assign":
        t = store.load(tid)
        if act.get("agent"):
            t = store.set_agent(tid, act["agent"], author=user)
        if act.get("dedicated") is not None:
            t = store.set_dedicated(tid, on=act["dedicated"], author=user)
        return tid, "\n".join(x for x in [_t(lg, "assigned", tid=tid, agent=t.get("agent") or _t(lg, "anyone"),
                                             ded=_t(lg, "ded_mark") if t.get("dedicated") else ""),
                                          dedicated_hint(t, thread=False) if act.get("dedicated") else ""] if x)
    if kind == "model":
        store.set_model(tid, act.get("model"), act.get("effort"), author=user)
        return tid, _t(lg, "model", tid=tid, spec=" · ".join(x for x in (act.get("model"), act.get("effort")) if x)
                       or _t(lg, "model_clear"))
    raise DevTrackError(act.get("reason") or "처리할 수 없는 내용입니다", en=act.get("reason_en") or "This could not be processed")


class Poller(object):
    """`devtrack watch` · `inbox --wait` 가 기다리는 동안 부르는 우편함 확인 (설정이 없으면 아무것도 하지 않는다).
    여러 대기 프로세스가 함께 켜져 있어도 상태 파일의 시각으로 한 번만 확인한다. 오류는 같은 내용이면 한 번만 알린다."""

    def __init__(self, store, user="user", out=None, interval=None):
        self.store = store
        self.user = user
        self.out = out or (lambda s: sys.stderr.write(s + "\n"))
        self.interval = interval
        self._next = 0
        self._said = None

    def maybe(self):
        if time.time() < self._next:
            return None
        cfg = load_config(self.store.root)
        if not cfg:
            self._next = time.time() + 60
            return None
        every = int(self.interval or cfg.get("interval") or DEFAULT_INTERVAL)
        self._next = time.time() + every
        try:
            r = poll(self.store, cfg=cfg, user=self.user, every=every)
        except Exception as e:  # 대기는 계속되어야 한다
            r = {"error": str(e)}
        if r is None:
            return None
        err = r.get("error")
        if err and err != self._said:
            self.out("[devtrack] GitHub 우편함 확인 실패: {}".format(err))
        elif not err and self._said:
            self.out("[devtrack] GitHub 우편함 다시 연결됨")
        self._said = err
        for line in r.get("done", []):
            self.out("[devtrack] GitHub 우편함: {}".format(line))
        return r


def _busy(st, now):
    """다른 프로세스가 지금 확인하는 중인가. 확인하던 프로세스가 이 컴퓨터에서 죽었으면 기한을 기다리지 않는다."""
    if now >= st.get("busy_until", 0):
        return False
    by = st.get("busy_by")
    if isinstance(by, dict) and by.get("host") == socket.gethostname() and by.get("pid"):
        return runs.proc_alive(by) is not False
    return True


def _due(st, every, force, now):
    return (force or now - st.get("last_poll", 0) >= every - 1) and not _busy(st, now)


# 우편함의 지시를 기록하는 방법의 판. 1 (기록 없음): 2026-12-25 전의 코드 — 지시의 이름을 작업에 적지도 보지도 않는다. 상태 파일은 함께 쓰므로, 새 코드가 기록하다
# 끊긴 지시를 예전 코드가 이어받으면 두 번 기록된다. 그래서 한때에 한 판만 확인한다: 예전 판의 실행기 · 대기 대화가 하나라도 켜져 있으면 새 판은 나서지 않고(그쪽이
# 하던 대로), 모두 꺼지면 이어받는다. 예전 판이 모두 일하는 중이라 한참 확인하지 않아도 대신하지 않는다 — 그쪽이 돌아와 다시 확인하는 것을 막을 수 없다.
PROTOCOL = 2


def _left_to_older(store):
    return any((x.get("mailbox") or 1) < PROTOCOL for x in store.listeners(seen=False))


def _lease(store, every, force):
    """이번에 확인할 차례인지 (다른 대기 프로세스가 방금 확인했거나 확인 중이면 False).
    차례가 아닌 것은 잠금 없이 상태 파일만 읽고 안다 (상태 파일은 통째로 바꿔 쓰므로 반쯤 쓴 내용을 읽지 않는다).
    예전에는 대기 프로세스마다 30초마다 기록 잠금을 잡았는데, OLCF ~/www(NFS v3)에서는 잠금을 넘겨받는 데 한 번에
    1분 넘게 걸려(2026-12-15: watch 5개가 켜진 채로 76초) 우편함 확인 · 기록이 함께 밀렸다 — 이슈가 기록되기까지 1.5–4분.
    차례로 보일 때만 잠금을 잡고 그 안에서 다시 확인한다."""
    st = load_state(store.root)
    if not _due(st, every, force, time.time()) or _left_to_older(store):
        return False
    with store.locked():
        st = load_state(store.root)
        now = time.time()
        if not _due(st, every, force, now):
            return False
        st["last_poll"] = now
        st["busy_until"] = now + LEASE
        st["busy_by"] = {"host": socket.gethostname(), "pid": os.getpid(), "ns": runs.pid_space()}
        save_state(store.root, st)
    return True


def poll(store, cfg=None, user="user", every=DEFAULT_INTERVAL, force=False, gh=None):
    """우편함을 한 번 확인한다. → {"done": [한 줄 …], "error": …} · 차례가 아니면 None (force 는 간격만 건너뛴다 —
    다른 프로세스가 확인하는 중이면 역시 None. 함께 돌면 같은 지시가 두 번 기록된다)."""
    cfg = cfg or load_config(store.root)
    if not cfg:
        return None
    token, _ = load_token()
    if not token and gh is None:
        return {"error": "GitHub 토큰이 없습니다 — devtrack mailbox {} 로 다시 설정하세요".format(cfg["github"]), "done": []}
    if not _lease(store, every, force):
        return None
    gh = gh or GitHub(token, cfg["github"])
    st = load_state(store.root)
    done = []
    err = None
    try:
        _poll(store, cfg, st, gh, user, done)
    except Exception as e:  # 디스크가 찼거나 GitHub 이 답하지 않음 등 — 다음 확인에서 이어서
        err = str(e) if isinstance(e, DevTrackError) else "{}: {}".format(type(e).__name__, e)
    finally:
        _save(store, st, busy=False, error=err or (st["unsent"][-1].get("error") if st["unsent"] else None))
    return {"error": err, "done": done} if err else {"done": done}


def _save(store, st, busy=True, error=False):
    """지금까지 처리한 것을 바로 적는다 — 도중에 끊겨도 같은 지시를 다시 기록하지 않게. 확인 중 표시(busy)도 늘린다."""
    with store.locked():
        st["last_poll"] = load_state(store.root).get("last_poll", st.get("last_poll"))
        st["busy_until"] = time.time() + LEASE if busy else 0
        if not busy:
            st.pop("busy_by", None)
        if error is not False:
            st["last_error"] = error
            if error:
                st["last_error_at"] = iso_now()
        save_state(store.root, st)


# 지시 하나를 기록하는 순서: 작업에 기록(보낸 파일도 같은 저장에, 지시의 이름과 함께) → 처리했다고 저장 → 답글.
# 기록과 저장 사이에서 끊기면 다음 확인이 같은 지시를 또 받으므로, 기록하기 전에 언제나 그 이름이 작업에 있는지 본다 — 잠금 안에서도(MailRecorded).
# 글이나 시각으로 짐작하지 않고(같은 때 웹에서 온 다른 메시지를 이 지시로 알고 버림), 따로 적어 둔 '하던 것' 표시에 기대지도 않는다(다른 지시가 먼저 처리되면 덮임).
# (예전에는 확인이 끝날 때 한 번만 저장해서, 할당량이 찬 2026-12-21 에 같은 메시지가 30초마다 다시 기록됐다)
def _record(store, act, mail, run):
    """act 를 한 번만 기록한다. mail: 이 지시의 이름 (저장소 + 이슈 번호 · 댓글 ID). run() → (작업 ID, 답글, 폴더에서 본 파일).
    처리했다는 표시와 저장은 부른 쪽이 곧바로 한다."""
    from .store import MailRecorded
    tid = act.get("task")
    if not tid or act.get("kind") == "new_task" or not store.mail_done(tid, mail):
        try:
            return run()
        except MailRecorded as e:
            tid = e.args[0]
    return tid, _t(_task_lang(store, tid) or "ko", "recovered", tid=tid), None


def _site(cfg, st):
    s = (cfg.get("site") or st.get("site") or "").strip()
    return s if s.endswith("/") or not s else s + "/"


def dedicated_hint(t, thread=True):
    """전용 대화로 정했고 아직 맡은 대화가 없는 작업이면, 맡을 대화를 여는 방법 (답글에 붙임 — 작업 언어로). 아니면 빈 글.
    지금 켜 둔 대기 모드 대화 · 기본 실행기는 이 작업을 받지 않으므로 사용자가 따로 열어야 시작된다.
    thread: 이 이슈가 그 작업의 대화 이슈 (새 작업 이슈) — 아니면(담당 지정 같은 한 번짜리 이슈) 댓글 안내를 빼고 말한다."""
    from .store import dedicated_launch, dedicated_runner, dedication
    d = dedication(t)
    if not d or d.get("key"):
        return ""
    lg = _lang.task_lang(t)
    tid, agent = t["id"], t.get("agent") or "Claude"
    watch = dedicated_runner(agent, tid, _t(lg, "ai_cmd"))
    launch = dedicated_launch(agent)
    ask = _t(lg, "ded_ask_text", tid=tid)
    lines = ["", _t(lg, "ded_head")]
    if launch:
        lines += [_t(lg, "ded_open", launch=launch, named="" if launch == "claude" else _t(lg, "ded_named", agent=agent)),
                  _t(lg, "ded_ask", ask=ask),
                  _t(lg, "ded_wait", what=_t(lg, "ded_wait_thread" if thread else "ded_wait_task")),
                  "",
                  _t(lg, "ded_runner", cmd=watch)]
    else:
        lines.append(_t(lg, "ded_runner_only", cmd=watch))
    spec = models.spec_label(*models.task_spec(t))
    if spec:
        lines.append(_t(lg, "ded_model", spec=spec))
    if launch:
        lines.append(_t(lg, "ded_moved", ask=ask))
    return "\n".join(lines)


def _link(cfg, st, tid, page=""):
    s = _site(cfg, st)
    return " — {}#/task/{}{}".format(s, tid, page) if s else ""


def _linked(msg, link):
    """답글의 첫 줄(처리 결과) 끝에 웹 링크를 붙인다 — 그 아래 줄은 보낸 파일 결과."""
    first, sep, rest = msg.partition("\n")
    return first + link + sep + rest


def _earlier(iso, seconds, floor=None):
    """ISO 시각(…Z)에서 seconds 만큼 앞 (floor 보다 앞으로는 가지 않음). 읽지 못하는 값이면 그대로."""
    try:
        t = calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) - seconds
    except (TypeError, ValueError):
        return iso
    out = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    return max(out, floor) if floor else out


def _missed_issues(gh, cfg, st, listed):
    """목록에 안 나온 이슈를 번호로 직접 본다: 아는 가장 큰 번호 아래의 빠진 번호(GAP_WINDOW 안)와 그다음 번호들(없을 때까지).
    처음 켠 우편함(아는 번호가 없음)은 건너뛴다 — 예전 이슈를 훑지 않게. 볼 필요가 없는 번호(지워짐 · 옮겨짐 · PR ·
    우편함을 켜기 전 이슈)는 ignored 에 적어 다시 보지 않는다."""
    known = {int(k) for k in st["issues"] if str(k).isdigit()} | {n for n in st["ignored"] if isinstance(n, int)}
    listed_n = {i.get("number") for i in listed}
    if not known and not listed_n:
        return []
    top = max(known | listed_n)
    out = []

    def take(n, missing_ok):
        try:
            it = gh.issue(n)
        except GitHubError as e:
            if e.status == 404 and not missing_ok:
                return False  # 아직 없는 번호
            if e.status in (404, 410):  # 지워진 이슈
                st["ignored"].append(n)
                return True
            raise
        if (it or {}).get("number") != n or "pull_request" in it or (it.get("created_at") or "") < (cfg.get("since") or ""):
            st["ignored"].append(n)  # 다른 저장소로 옮겨짐 · PR · 우편함을 켜기 전 이슈
        else:
            out.append(it)
        return True

    for n in range(max(1, top - GAP_WINDOW), top):
        if n not in known and n not in listed_n:
            take(n, True)
    for n in range(top + 1, top + 1 + PROBE_MAX):
        if not take(n, False):
            break
    return out


def _poll(store, cfg, st, gh, user, done):
    from .store import TASK_TYPES, MailUnsure
    login = cfg.get("login") or ""
    waiting, hold = st.setdefault("waiting", {}), []  # 읽지 못한 작업이 있어 등록을 미룬 새 이슈 {번호: 처음 미룬 때}
    since_i = st.get("since_issues") or cfg.get("since") or iso_now()
    since_c = st.get("since_comments") or cfg.get("since") or iso_now()
    listed = gh.issues_since(since_i)
    issues = [i for i in listed + _missed_issues(gh, cfg, st, listed) if "pull_request" not in i]
    comments = gh.comments_since(_earlier(since_c, LIST_LAG, cfg.get("since")))
    ignored = set(st["ignored"])
    _resend(gh, st)
    for it in sorted(issues, key=lambda i: i.get("number", 0)):
        key = str(it["number"])
        st["since_issues"] = max(st.get("since_issues") or "", it.get("updated_at") or "")
        if key in st["issues"]:
            if it.get("state") == "closed" and st["issues"][key].get("kind") == "thread":  # 사용자가 GitHub 에서 닫았으면 더 알리지 않는다
                st["issues"][key]["closed"] = True
                _drop_folders(st, key)
            continue
        if it["number"] in ignored:
            continue
        if ((it.get("user") or {}).get("login") or "") != login:
            st["ignored"].append(it["number"])
            done.append("#{} 는 다른 계정({})이 쓴 이슈라 건너뜀".format(it["number"], (it.get("user") or {}).get("login")))
            continue
        if it.get("state") == "closed":
            st["ignored"].append(it["number"])
            continue
        m = SITE_RE.search(it.get("body") or "")
        if m:
            st["site"] = m.group(1)
        labels = [(x.get("name") if isinstance(x, dict) else x) for x in it.get("labels") or []]
        fm = FOLDER_RE.search(it.get("body") or "")
        folder = fm.group(1) if fm else None
        act = {}
        try:
            act = _parsed(lambda: parse_issue(it.get("title"), it.get("body"), labels, TASK_TYPES, cfg.get("default_agent") or "Claude"))
            act["blind"] = time.time() - waiting.get(key, time.time()) >= UNREAD_WAIT
            mail = "{}/issue/{}".format(gh.repo, key)
            tid, msg, seen = _record(store, act, mail, lambda: _apply_with_files(
                store, gh, act, it["number"], user, it.get("body"), mail, branch=_branch(cfg, st, gh) if folder else None, folder=folder))
        except MailUnsure as e:
            if key not in waiting:
                done.append("#{} 등록을 미룸: 읽지 못한 작업({})이 있어 이미 등록했는지 알 수 없음 — 다음 확인에서 다시".format(it["number"], e))
            waiting.setdefault(key, time.time())
            hold.append(it.get("updated_at") or "")
            continue
        except DevTrackError as e:
            waiting.pop(key, None)
            st["issues"][key] = {"task": act.get("task"), "kind": "error", "closed": True}
            _save(store, st)
            lg = _issue_lang(store, act, it.get("title"), it.get("body"))
            _say(gh, st, it["number"], _t(lg, "fail", e=_err(e, lg)))
            _close(gh, st, it["number"], "not_planned")
            done.append("#{} 처리 실패: {}".format(it["number"], e))
            continue
        waiting.pop(key, None)
        lg = _task_lang(store, tid) or "ko"
        again = {RETRY: True} if folder else {}  # 폴더에서 무엇을 받았는지 모르면(기록한 뒤 끊김) 곧바로 다시 본다 — 이미 넣은 파일은 이름으로 걸러진다
        if act["kind"] == "new_task":
            st["issues"][key] = {"task": tid, "kind": "thread", "closed": False, "notified": [], "lang": lg}
            tf = folder or thread_folder(it["number"])
            if cfg.get("files") is not False:
                st["folders"][tf] = {"task": tid, "issue": it["number"], "seen": seen or again}
            _save(store, st)
            _say(gh, st, it["number"], "{}\n\n{}".format(_linked(msg, _link(cfg, st, tid)), _help(cfg, st, gh, tf, lg)))
        else:
            if act["kind"] == "resume":
                _mark_resumed(st, tid)
            st["issues"][key] = {"task": tid, "kind": "oneoff", "closed": True}
            if folder and act["kind"] == "comment" and cfg.get("files") is not False:
                st["folders"][folder] = {"task": tid, "issue": it["number"], "seen": seen or again,
                                         "until": time.time() + FOLDER_WAIT}
            thread = next((n for n, v in st["issues"].items() if v.get("task") == tid and v.get("kind") == "thread"
                           and not v.get("closed")), None)
            _save(store, st)
            more = "\n\n" + _t(lg, "more_in_thread", n=thread) if thread else ""
            _say(gh, st, it["number"], "{}{}".format(_linked(msg, _link(cfg, st, tid)), more))
            _close(gh, st, it["number"], "completed")
        done.append("#{} → {}".format(it["number"], msg.replace("✅ ", "").replace("**", "")))
    if hold:  # 미룬 이슈가 다음 목록에도 나오게
        st["since_issues"] = min(hold + [st["since_issues"]])
    seen = set(st["comments"]) | set(st["posted"])
    for c in sorted(comments, key=lambda c: c.get("created_at") or ""):
        st["since_comments"] = max(st.get("since_comments") or "", c.get("updated_at") or "")
        cid = c.get("id")
        if cid in seen or BOT_MARK in (c.get("body") or ""):
            continue
        seen.add(cid)
        num = (c.get("issue_url") or "").rstrip("/").rsplit("/", 1)[-1]
        info = st["issues"].get(num)
        if not info:
            st["comments"].append(cid)
            continue
        if ((c.get("user") or {}).get("login") or "") != login:
            st["comments"].append(cid)
            done.append("#{} 의 댓글은 다른 계정이 써서 건너뜀".format(num))
            continue
        lg = _task_lang(store, info.get("task")) or info.get("lang") or _lang.detect(c.get("body") or "")
        if info.get("kind") == "error" or not info.get("task"):  # 작업으로 이어지지 않은 이슈 — 조용히 버리지 않고 알린다
            st["comments"].append(cid)
            _say(gh, st, num, _t(lg, "dead_issue"))
            done.append("#{} 댓글: 처리하지 못한 이슈라 받지 않음".format(num))
            continue
        act = {}
        try:
            act = _parsed(lambda: parse_comment(c.get("body"), info["task"], TASK_TYPES))
            hint = _decision_hint(store, act, lg)
            mail = "{}/comment/{}".format(gh.repo, cid)
            tid, msg, _ = _record(store, act, mail, lambda: _apply_with_files(store, gh, act, num, user, c.get("body"), mail))
            info.pop("unread", None)
            st["comments"].append(cid)
            _save(store, st)
        except DevTrackError as e:
            if _unread(e, info):  # 이어진 작업을 잠깐 못 읽음 — 버리지 않고 다음 확인에서 (목록은 LIST_LAG 만큼 겹쳐 읽는다)
                continue
            st["comments"].append(cid)
            _save(store, st)
            _say(gh, st, num, _t(lg, "fail", e=_err(e, lg)))
            done.append("#{} 댓글 처리 실패: {}".format(num, e))
            continue
        if act["kind"] == "resume":
            _mark_resumed(st, tid)
        try:
            gh.react(cid, "+1")
            if "\n" in msg or hint:  # 보낸 파일 결과 · 안내는 반응만으로는 알 수 없다
                _say(gh, st, num, "\n\n".join(x for x in (msg, hint) if x))
        except GitHubError:
            _say(gh, st, num, msg)
        done.append("#{} 댓글 → {}".format(num, msg.replace("✅ ", "").replace("**", "")))
    _watch_folders(store, cfg, st, gh, done)
    _follow_up(store, cfg, st, gh, done)


def _apply_with_files(store, gh, act, number, user, body, mail, branch=None, folder=None):
    """apply + 보낸 파일 → (작업 ID, 답글, 폴더에서 본 파일 {경로: sha} 또는 None).
    새 작업 · 메시지면 글 속 저장소 파일 링크와 폴더(파일 올리기)의 파일을 내려받아 함께 넘기고, 다른 할 일이면 파일은 받지 않는다고 덧붙인다."""
    text = HTML_COMMENT_RE.sub("", body or "")
    links = file_links(text, gh.repo)
    if act.get("kind") not in ("new_task", "comment"):
        tid, msg = apply(store, act, number, user, mail=mail)
        if folder or any(rest for _, _, _, rest in links):
            msg += "\n" + _t(_task_lang(store, tid) or "ko", "files_only")
        return tid, msg, None
    if not links and not folder:
        tid, msg = apply(store, act, number, user, mail=mail)
        return tid, msg, None
    tmp = tempfile.mkdtemp(prefix="devtrack-mail-")
    try:
        got, failed = fetch_files(gh, text, tmp) if links else ([], [])
        seen = None
        if folder:
            try:
                more, bad, seen, left = fetch_folder(gh, folder, branch or "main", tmp)
                got, failed = got + more, failed + bad
                if left:
                    seen[RETRY] = True
            except GitHubError as e:
                if _transient(e):  # 폴더 지켜보기가 이어서 받는다
                    seen = {RETRY: True}
                else:
                    failed.append(_failed(None, folder, folder + "/", _file_error(e), _file_error(e, True)))
        tid, msg = apply(store, act, number, user, got=got, failed=failed, mail=mail)
        return tid, msg, seen
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _branch(cfg, st, gh):
    """우편함 저장소의 기본 브랜치 (설정 → 지난번에 알아 둔 것 → GitHub 에 물어봄)."""
    b = cfg.get("branch") or st.get("branch")
    if not b:
        try:
            b = (gh.repo_info() or {}).get("default_branch") or "main"
        except GitHubError:
            return "main"
        st["branch"] = b
    return b


def _help(cfg, st, gh, folder, lang="ko"):
    """새 작업 이슈의 첫 답글 — 댓글로 할 수 있는 일과, 이 작업에 파일을 보내는 '파일 올리기' 주소 (작업 언어로)."""
    help_text = HELP_EN if lang == "en" else HELP
    if cfg.get("files") is False:
        return help_text
    return help_text + "\n\n" + _t(lang, "upload", url=upload_url(gh.repo, _branch(cfg, st, gh), folder))


def _drop_folders(st, number):
    for k in [k for k, v in st["folders"].items() if str(v.get("issue")) == str(number)]:
        del st["folders"][k]


def _watch_folders(store, cfg, st, gh, done):
    """지켜보는 폴더(파일 올리기)에 새로 올라온 파일을 그 작업에 메시지로 보낸다. 저장소의 브랜치 머리가 바뀌었을 때만 폴더를 본다."""
    folders = st["folders"]
    for k in [k for k, v in folders.items() if v.get("until") and v["until"] < time.time()]:
        del folders[k]
    active = [(k, v) for k, v in folders.items() if not v.get("error")]
    if not active:
        return
    branch = _branch(cfg, st, gh)
    head = gh.branch_head(branch)
    if head and head == st.get("head"):  # 바뀐 것이 없으면 받을 것이 남은 폴더만
        active = [(k, v) for k, v in active if (v.get("seen") or {}).get(RETRY)]
    for folder, info in active:
        tmp = tempfile.mkdtemp(prefix="devtrack-mail-")
        try:
            try:
                old = {k: v for k, v in (info.get("seen") or {}).items() if k != RETRY}
                info["tries"] = info.get("tries", 0) + 1 if len(old) != len(info.get("seen") or {}) else 0
                got, failed, seen, left = fetch_folder(gh, folder, branch, tmp, old, last=info["tries"] >= FOLDER_TRIES, n=info.get("n", 0))
                if left:
                    seen[RETRY] = True
            except GitHubError as e:
                if e.status not in (401, 403) or _transient(e):
                    raise
                info["error"] = _file_error(e)
                lg = _task_lang(store, info["task"]) or "ko"
                _say(gh, st, info["issue"], _t(lg, "folder_failed", folder=folder, why=_file_error(e, lg == "en")))
                continue
            if not got and not failed:
                info["seen"] = seen
                continue
            tid, arts = info["task"], []
            lg = _task_lang(store, tid) or "ko"

            def linked(task, made):
                arts.extend(made)
                return link_files("", tid, got, made, failed, lang=lg)
            try:
                have = store.mailed_files(tid)  # 앞선 확인이 보내 놓고 끊긴 것
                late = [g for g in got if g["mail"] in have]
                got = [g for g in got if g["mail"] not in have]
                if got or failed:
                    store.add_user_comment(tid, "", sent={"files": got, "issue": info["issue"], "text": linked})
            except DevTrackError as e:  # 작업이 지워진 경우 등
                if _unread(e, info):
                    head = None  # 다음 확인에서 다시 보게
                else:
                    info["error"] = str(e)
                continue
            info.pop("unread", None)
            info.update(seen=seen, n=info.get("n", 0) + 1)  # 작업에 넣은 뒤에만 본 것으로 — 먼저 적으면 넣지 못했을 때 그 파일을 다시 보지 않는다
            _save(store, st)
            if late and not arts and not failed:
                _say(gh, st, info["issue"], _t(lg, "recovered", tid=tid))
                continue
            summary = files_summary(arts, failed, lg)
            _say(gh, st, info["issue"], _t(lg, "files_came", tid=tid, link=_link(cfg, st, tid), summary=summary))
            done.append("#{} 폴더 {} → {}: {}".format(info["issue"], folder, tid, summary.replace("**", "")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    st["head"] = head


def _parsed(f):
    """글을 읽다가 나는 뜻밖의 오류(버그)는 그 글 하나의 실패로 — 밖으로 나가면 우편함 전체가 그 글에서 멈춘다."""
    try:
        return f()
    except DevTrackError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DevTrackError("글을 읽지 못했습니다 ({}: {}) — 다르게 적어 다시 보내 주세요".format(type(e).__name__, e),
                            en="Could not read this text ({}: {}) — write it differently and send it again".format(type(e).__name__, e))


UNREAD_WAIT = 3600  # 초: 작업을 읽지 못할 때 이만큼은 다시 해 본다 (그 뒤에는 없는 작업으로 보고 알린다)


def _unread(e, info):
    """작업이 지워진 것이 아니라 기록 폴더가 잠깐 답하지 않은 것인지. info(그 이슈 · 폴더의 상태)에 처음 못 읽은 때를 적어 둔다."""
    return isinstance(e, TaskMissing) and not e.deleted and time.time() - info.setdefault("unread", time.time()) < UNREAD_WAIT


def _decision_hint(store, act, lg):
    """'승인합니다' 처럼 번호 없이 쓴 결정은 메시지로만 들어간다 — 결정을 기다리는 요청이 있으면 쓰는 법을 답글로."""
    if act.get("kind") != "comment" or not VERDICT_LIKE_RE.match(act.get("message") or ""):
        return ""
    wait = [a["id"] for a in store.load(act["task"]).get("approvals", []) if a.get("status") == "pending"]
    return _t(lg, "decision_hint", aid=wait[-1]) if wait else ""


def _transient(e):
    """잠시 뒤 다시 하면 될 수 있는 GitHub 오류 — 연결 실패 · 서버 오류 · 호출 한도(429, 한도로 거절한 403)."""
    return e.status is None or e.status >= 500 or e.status == 429 or e.status == 403 and "rate limit" in str(e).lower()


def _send(gh, st, item):
    if item.get("close"):
        gh.close(item["n"], item["close"])
        return
    c = gh.comment(item["n"], item["text"])
    if c and c.get("id"):
        st["posted"].append(c["id"])


def _try(gh, st, item):
    """답글 · 닫기를 보낸다. 잠깐의 오류면 적어 두었다가 다음 확인 때 다시 (같은 이슈의 앞 것이 밀려 있으면 차례를 지켜 뒤에)."""
    if not any(str(x.get("n")) == str(item["n"]) for x in st["unsent"]):
        try:
            return _send(gh, st, item)
        except GitHubError as e:
            if not _transient(e):
                st["unsent_lost"] = {"n": item["n"], "error": str(e), "at": time.time()}  # devtrack doctor 가 보여 준다
                return None
            item["error"] = str(e)
    st["unsent"].append(dict(item, at=time.time()))
    return None


def _resend(gh, st):
    left, stuck = [], set()
    for item in st["unsent"]:
        if str(item["n"]) not in stuck:
            try:
                _send(gh, st, item)
                continue
            except GitHubError as e:
                if not _transient(e) or time.time() - item.get("at", 0) > RESEND_FOR:
                    continue
                item["error"] = str(e)
                stuck.add(str(item["n"]))
        left.append(item)
    st["unsent"] = left


def _say(gh, st, number, text):
    _try(gh, st, {"n": number, "text": text})


def _close(gh, st, number, reason):
    _try(gh, st, {"n": number, "close": reason})


def _mark_resumed(st, tid):
    """우편함으로 재개한 작업의 닫힌 대화 이슈를 다시 열 대상으로 (취소로 닫은 표시가 없던 예전 이슈 포함)."""
    for info in st["issues"].values():
        if info.get("task") == tid and info.get("kind") == "thread" and info.get("closed"):
            info["closed_for"] = "cancelled"


def _reopen_if_resumed(store, cfg, st, gh, num, info, done):
    """취소로 닫았던 대화 이슈: 그 작업을 재개했으면 이슈를 다시 열고 대화를 잇는다. 삭제됐거나 아직 취소 상태면 그대로."""
    try:
        t = store.load(info["task"])
    except TaskMissing as e:
        if not e.deleted:  # 기록 폴더가 잠깐 답하지 않음 — 다음 확인에서
            return
        info.pop("closed_for", None)
        info.pop("folders", None)
        return
    if t.get("status") in ("done", "cancelled"):
        return
    try:
        gh.reopen(num)
    except GitHubError as e:
        done.append("#{} 을(를) 다시 열지 못함: {}".format(num, e))
        return
    info["closed"] = False
    info.pop("closed_for", None)
    st["folders"].update(info.pop("folders", None) or {})
    note = (t.get("resumed") or {}).get("note")
    lg = _lang.task_lang(t)
    _say(gh, st, num, _t(lg, "reopened", tid=info["task"], note=_t(lg, "reopen_note", note=note) if note else "",
                         link=_link(cfg, st, info["task"])))
    done.append("#{} 다시 엶 ({} 재개)".format(num, info["task"]))


def _follow_up(store, cfg, st, gh, done):
    """대화 이슈: 새 승인 요청은 댓글로 알리고, 작업이 끝나면 닫는다."""
    for num, info in st["issues"].items():
        if info.get("kind") != "thread":
            continue
        if info.get("closed"):
            if info.get("closed_for") == "cancelled":
                _reopen_if_resumed(store, cfg, st, gh, num, info, done)
            continue
        tid = info["task"]
        try:
            t = store.load(tid)
        except TaskMissing as e:
            if not e.deleted:  # 기록 폴더가 잠깐 답하지 않은 것을 지워진 것으로 보고 이슈를 닫지 않는다
                continue
            _say(gh, st, num, _t(info.get("lang") or "ko", "deleted", tid=tid))
            _close(gh, st, num, "not_planned")
            info["closed"] = True
            _drop_folders(st, num)
            continue
        lg = _lang.task_lang(t)
        info["lang"] = lg  # 작업이 지워진 뒤 알릴 때 쓴다
        notified = info.setdefault("notified", [])
        for a in t.get("approvals", []):
            if a.get("status") != "pending" or a["id"] in notified:
                continue
            notified.append(a["id"])
            choices = a.get("choices") or []
            pick = _t(lg, "pick", items=", ".join("{}{}".format(x.get("id"), " ({})".format(x.get("label") or x.get("title"))
                                                              if x.get("label") or x.get("title") else "")
                                                for x in choices if isinstance(x, dict)),
                      ex=", ".join(x.get("id") for x in choices[:2] if isinstance(x, dict))) if choices else ""
            _say(gh, st, num, _t(lg, "approval", aid=a["id"], title=a.get("title") or "",
                                 link=_link(cfg, st, tid, "/approvals"), pick=pick))
            done.append("#{} 에 {} 승인 요청을 알림".format(num, a["id"]))
        if t.get("status") in ("done", "cancelled"):
            _say(gh, st, num, _t(lg, "done" if t["status"] == "done" else "cancel_closed", tid=tid,
                                 link=_link(cfg, st, tid)))
            _close(gh, st, num, "completed" if t["status"] == "done" else "not_planned")
            info["closed"] = True
            if t["status"] == "cancelled":  # 재개하면 다시 연다 — 지켜보던 폴더도 그때 되살린다
                info["closed_for"] = "cancelled"
                info["folders"] = {k: v for k, v in st["folders"].items() if str(v.get("issue")) == str(num)}
            _drop_folders(st, num)
            done.append("#{} 닫음 ({} {})".format(num, tid, t["status"]))
