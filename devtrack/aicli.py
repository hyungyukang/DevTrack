"""세 AI CLI(Claude Code · Codex · Muse)를 대화창 없이 한 번 부르는 공통 호출부.

devtrack ask · council 이 쓴다 (ask.py). 하는 일: CLI 찾기 · 명령 조립 · 표준입력 닫기 · 시간 제한 · 일시적 실패에만 1회 재시도 ·
답과 토큰 사용량 읽기. 부르는 쪽은 call_many([{"ai", "prompt", "model", "effort"}, …]) 하나만 알면 된다.

- 질문은 명령줄에 싣지 않는다 (공용 로그인 노드에서는 ps 로 남에게 보이고, 길이 제한도 있다). Claude · Codex 는 질문 파일을
  표준입력으로, Muse 는 --prompt-file 로 받는다. 파일이라 끝이 있으므로 표준입력을 기다리다 멈추지 않는다.
- 자문은 읽기 전용이고 도구도 끈다: 빈 임시 폴더에서 새 대화로 실행하고 (저장소의 CLAUDE.md · AGENTS.md 를 읽지 않음), 대화 기록을
  남기지 않는다 — usage.py 가 재는 대화 기록에 없으므로 사용량은 여기서 읽은 값을 작업에 바로 적는다.
- 시간 제한(timeout)은 재시도까지 합친 전체 시간이다.
"""

import contextlib
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from . import DevTrackError, models, usage

AIS = ("Claude", "Codex", "Muse")
TIMEOUT = 120       # 초: 자문 한 번의 제한 시간 (재시도 포함)
RETRY_WAIT = 3      # 초: 일시적 실패 뒤 다시 부르기 전에 쉬는 시간
RETRY_MIN_LEFT = 10  # 초: 남은 시간이 이보다 짧으면 다시 부르지 않는다
STOP_GRACE = 5      # 초: 제한 시간을 넘긴 CLI 에 SIGTERM 뒤 SIGKILL 까지
SESSION_ENV = ("DEVTRACK_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")  # 지금 명령을 실행한 AI 의 대화

MUSE_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")  # muse exec --reasoning-effort (1.5.1)


# ---------------------------------------------------------------- CLI 찾기
CODEX_BUNDLED = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "~/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
    "~/Applications/Codex.app/Contents/Resources/codex",
    "~/.vscode/extensions/openai.chatgpt-*/bin/*/codex",
    "~/.vscode-server/extensions/openai.chatgpt-*/bin/*/codex",  # VS Code 원격(SSH) 서버 — HPC 에서 Codex 확장만 쓸 때
)


def _codex_version(path, end, cancel=None):
    try:
        with tempfile.TemporaryFile() as fh:
            if _over(end, cancel):
                return None
            proc = subprocess.Popen([path, "--version"], stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            if _wait(proc, end, cancel, grace=1):
                return None
            fh.seek(0)
            out = fh.read(65536).decode("utf-8", "replace")
    except OSError:
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else None


def find_codex(end=None, cancel=None):
    """Codex CLI 찾기: $DEVTRACK_CODEX > PATH 의 codex > 앱에 들어 있는 CLI 중 가장 새 버전. (경로, 버전) 을 돌려준다.
    end · cancel: 종료 시각(time.monotonic)과 취소 신호 — 넘으면 남은 후보의 버전은 확인하지 않는다."""
    def version(path):
        limit = time.monotonic() + 10
        return _codex_version(path, limit if end is None else min(limit, end), cancel)
    for c in (os.environ.get("DEVTRACK_CODEX"), shutil.which("codex")):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c, version(c)
    found = []
    for pat in CODEX_BUNDLED:
        for c in sorted(glob.glob(os.path.expanduser(pat))):
            if os.path.isfile(c) and os.access(c, os.X_OK):
                found.append((version(c) or (0,), c))
    if found:
        ver, c = max(found)
        return c, ver if ver != (0,) else None
    raise DevTrackError("codex 명령을 찾을 수 없습니다 — Codex CLI 를 설치하거나 DEVTRACK_CODEX 에 경로를 지정하세요")


def find_claude():
    """Claude Code CLI 찾기: $DEVTRACK_CLAUDE > PATH 의 claude > 기본 설치 위치."""
    for c in (os.environ.get("DEVTRACK_CLAUDE"), shutil.which("claude"), "~/.local/bin/claude",
              "~/.claude/local/claude"):
        if c:
            c = os.path.expanduser(c)
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return c
    raise DevTrackError("claude 명령을 찾을 수 없습니다 — Claude Code CLI 를 설치하거나 DEVTRACK_CLAUDE 에 경로를 지정하세요")


def find_muse():
    """Muse Code CLI 찾기: $DEVTRACK_MUSE > PATH 의 muse > 기본 설치 위치."""
    for c in (os.environ.get("DEVTRACK_MUSE"), shutil.which("muse"), "~/.local/bin/muse"):
        if c:
            c = os.path.expanduser(c)
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return c
    raise DevTrackError("muse 명령을 찾을 수 없습니다 — Muse Code CLI 를 설치하거나 DEVTRACK_MUSE 에 경로를 지정하세요")


def find(ai, end=None, cancel=None):
    if ai == "Codex":
        return find_codex(end, cancel)[0]
    return {"Claude": find_claude, "Muse": find_muse}[ai]()


# ---------------------------------------------------------------- 누구를 · 어떤 모델로
def ai_name(value):
    """'codex' → 'Codex'. 부를 수 없는 이름이면 오류."""
    for name in AIS:
        if (value or "").strip().lower() == name.lower():
            return name
    raise DevTrackError("부를 수 있는 AI 는 {} 입니다: {}".format(" · ".join(AIS), value),
                        en="The AI must be one of {}: {}".format(", ".join(AIS), value))


def pick(table, ai, tier=None, model=None, effort=None, default="small"):
    """(모델, 강도): 선택표(routing.load)의 등급 값, 또는 직접 적은 모델 · 강도 (안 적은 쪽은 기본 등급의 값)."""
    if tier and (model or effort):
        raise DevTrackError("--tier 는 --model · --effort 와 함께 쓸 수 없습니다",
                            en="--tier cannot be combined with --model or --effort")
    cell = table["tiers"][tier or default][ai]
    return check_spec(ai, models.normalize_model(model) or cell["model"], models.normalize_effort(effort) or cell["effort"])


def check_spec(ai, model, effort):
    """그 AI 가 받을 수 있는 (모델, 강도) 로 다듬는다. 안 되면 오류."""
    model, effort = models.normalize_model(model), models.normalize_effort(effort)
    if ai == "Muse":
        if effort not in MUSE_EFFORTS:
            raise DevTrackError("Muse 의 추론 강도는 {} 중 하나여야 합니다: {}".format(", ".join(MUSE_EFFORTS), effort),
                                en="Muse effort must be one of {}: {}".format(", ".join(MUSE_EFFORTS), effort))
    else:
        models.check_effort(ai, model, effort)
    return model, effort


# ---------------------------------------------------------------- 명령 조립
def command(ai, exe, model, effort, prompt_path):
    """읽기 전용 자문 명령 → (명령, 표준입력으로 줄 파일 또는 None)."""
    if ai == "Claude":
        # --tools= · --setting-sources= 는 빈 값 (도구 없음 · 사용자 설정과 CLAUDE.md 를 읽지 않음) — 고정 입력이 약 2.8만 → 0.4만 토큰
        return [exe, "-p", "--output-format", "json", "--model", model, "--effort", effort, "--tools=",
                "--setting-sources=", "--strict-mcp-config", "--no-session-persistence"], prompt_path
    if ai == "Codex":
        return [exe, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                "--disable", "shell_tool", "-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0",
                "-m", model, "-c", 'model_reasoning_effort="{}"'.format(effort), "-"], prompt_path
    # Muse: 기여자 모드는 늘 끈다. --preset empty 는 토큰이 적게 들지만 쓰기 · 셸 도구가 목록에 나타나 쓰지 않는다
    return [exe, "exec", "--json", "--model", model, "--reasoning-effort", effort, "--contributor-mode", "off",
            "--disable-shell", "--disable-write", "--disable-web-tools", "--disable-reminders",
            "--no-foreign-personal-context", "--no-session-log", "--prompt-file", prompt_path], None


def worker_command(ai, exe, model, effort, prompt_path, cwd, write, caps=()):
    """카드 일꾼의 명령 (cards.py) → (명령, 표준입력). write: none 은 읽기만, folder · worktree 는 cwd 안에 쓰고 셸도 쓴다.
    Codex · Muse 는 자기 보호 장치가 cwd 밖 쓰기를 막는다 (Codex 는 사용자 설정의 추가 쓰기 폴더 · MCP 서버와, 샌드박스 밖 실행을 허락하는 규칙을
    읽지 않게 한다 — /tmp 는 쓸 수 있음). caps: 예산을 넘으면 막는 옵션 (routing.caps). Claude 는 폴더로 막는 장치가 없어 자동 모드의 판단과 지시서에 맡긴다."""
    ro = write == "none"
    if ai == "Claude":
        tools = "Read,Grep,Glob" + ("" if ro else ",Edit,Write,Bash")
        return [exe, "-p", "--output-format", "json", "--model", model, "--effort", effort, "--tools=" + tools,
                "--allowedTools=Read,Grep,Glob", "--setting-sources=", "--strict-mcp-config", "--no-session-persistence"] \
            + ([] if ro else ["--permission-mode", "auto"]) + list(caps), prompt_path
    if ai == "Codex":
        return [exe, "exec", "--json", "--sandbox", "read-only" if ro else "workspace-write", "--skip-git-repo-check", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "-c", 'approval_policy="never"', "-c", "sandbox_workspace_write.writable_roots=[]",
                "-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0", "-C", cwd,
                "-m", model, "-c", 'model_reasoning_effort="{}"'.format(effort), "-"], prompt_path
    return [exe, "exec", "--json", "--workspace", cwd, "--model", model, "--reasoning-effort", effort, "--approval-mode", "never",
            "--contributor-mode", "off", "--disable-request-user-input", "--disable-web-tools", "--no-foreign-personal-context",
            "--no-session-log"] + (["--disable-shell", "--disable-write"] if ro else []) + list(caps) + ["--prompt-file", prompt_path], None


def clean_env():
    """부른 AI 의 대화 ID · 작업 지정을 넘기지 않는다 (watch 가 띄운 AI 안에서 불러도 새 대화로)."""
    drop = SESSION_ENV + ("CLAUDE_EFFORT",)
    return {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("DEVTRACK_")}


# ---------------------------------------------------------------- 출력 읽기: {"text", "usage", "error", "status", "done"}
def _blank():
    return {"text": "", "usage": None, "error": None, "status": None, "done": False}


def _events(raw):
    """JSONL 의 이벤트들 (JSON 이 아닌 줄은 건너뜀)."""
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield ev


def _dict(value):
    return value if isinstance(value, dict) else {}


def parse_claude(raw):
    """claude -p --output-format json 의 결과 하나."""
    out = _blank()
    data = next((ev for ev in _events(raw) if "result" in ev or ev.get("type") == "result"), None)
    if data is None:
        out["error"] = raw.strip() or None
        return out
    text = str(data.get("result") or "").strip()
    u = _dict(data.get("usage"))
    if any(u.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")):
        out["usage"] = usage.claude_call(u)
    else:  # 예산에 걸려 멈추면(error_max_budget_usd) usage 가 0 이고 모델별 합계에만 남는다
        rows = [m for m in _dict(data.get("modelUsage")).values() if isinstance(m, dict)]
        n = {k: sum(m.get(k) or 0 for m in rows) for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
                                                           "cacheCreationEphemeral1hInputTokens")}
        if any(n.values()):
            out["usage"] = usage.claude_call({
                "input_tokens": n["inputTokens"], "output_tokens": n["outputTokens"], "cache_read_input_tokens": n["cacheReadInputTokens"],
                "cache_creation_input_tokens": n["cacheCreationInputTokens"], "cache_creation": {
                    "ephemeral_1h_input_tokens": n["cacheCreationEphemeral1hInputTokens"],
                    "ephemeral_5m_input_tokens": n["cacheCreationInputTokens"] - n["cacheCreationEphemeral1hInputTokens"]}})
    status = data.get("api_error_status")
    out["status"] = status if isinstance(status, int) else None
    if data.get("is_error"):
        sub = str(data.get("subtype") or "")
        out["error"] = sub if sub == "error_max_budget_usd" else text or str(data.get("terminal_reason") or sub or "error")
    else:
        out.update(text=text, done=True)
    return out


def parse_codex(raw):
    """codex exec --json: 마지막 agent_message 가 답, turn.completed 에 사용량, 실패는 turn.failed."""
    out, last_error = _blank(), None
    for ev in _events(raw):
        kind, item = ev.get("type"), _dict(ev.get("item"))
        if kind == "item.completed" and item.get("type") == "agent_message":
            out["text"] = str(item.get("text") or "").strip()
        elif kind == "turn.completed":
            u = _dict(ev.get("usage"))
            out.update(done=True, usage=usage.openai_call(u.get("input_tokens"), u.get("cached_input_tokens"),
                                                          u.get("output_tokens")))
        elif kind == "turn.failed":
            out["error"] = str(_dict(ev.get("error")).get("message") or "turn failed")
        elif kind == "error":  # 다시 연결하는 중에도 나온다 — 끝난 까닭(turn.failed)이 없을 때만 쓴다
            last_error = str(ev.get("message") or "error")
    if not out["done"] and not out["error"]:
        out["error"] = last_error
    return out


def parse_muse(raw):
    """muse exec --json: run.terminal.completed 의 text 가 답, run.usage 에 모델별 사용량."""
    out = _blank()
    for ev in _events(raw):
        kind, p = str(ev.get("payload_type") or ""), _dict(ev.get("payload"))
        if kind == "run.usage":
            rows = [m for m in p.get("models") or [] if isinstance(m, dict)]
            if rows:
                def total(key):
                    return sum(m.get(key) or 0 for m in rows)
                out["usage"] = usage.openai_call(total("input_tokens"), total("cached_tokens"), total("output_tokens"),
                                                 weights=usage.MUSE_WEIGHTS, calls=total("calls") or 1)
        elif kind == "run.terminal.completed":
            out.update(text=str(p.get("text") or "").strip(), done=True)
        elif kind.startswith("run.terminal."):
            out["error"] = str(p.get("reason") or p.get("terminal") or kind)
    return out


PARSERS = {"Claude": parse_claude, "Codex": parse_codex, "Muse": parse_muse}

# 실패의 종류 — transient 만 다시 부른다. 구독 한도(limit)는 몇 시간 뒤에 풀리므로 다시 불러도 소용없다
ERROR_KINDS = ("missing", "timeout", "budget_cap", "limit", "transient", "failed")
_LIMIT_RE = re.compile(r"you've hit your|usage limit|\b(?:5-hour|weekly|session|opus|sonnet) limit\b|quota|"
                       r"insufficient (?:credit|balance)|out of credits", re.I)
# 넓은 말(temporary · try again)은 뒤에 오는 말까지 본다: "try again with a different model" 은 다시 불러도 소용없다
_TRANSIENT_RE = re.compile(r"overloaded|rate.?limit|too many requests|timed?.?out|deadline exceeded|"
                           r"temporar(?:ily (?:un|over|limit)|y (?:failure|error|issue|problem))|try again (?:later|in|soon|shortly)|"
                           r"connection (?:reset|refused|error|closed|aborted)|network error|unable to connect|"
                           r"stream (?:disconnected|error|closed)|ECONN\w+|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|socket hang up|"
                           r"internal server error|bad gateway|service unavailable|server error|"
                           r"\b(?:http|status|error)\W{0,3}(?:code\W{0,3})?(?:408|429|5\d\d)\b", re.I)


_BUDGET_RE = re.compile(r"error_max_budget_usd|maximum budget|did not reach a terminal state within \d+ step", re.I)


def error_kind(message, status=None):
    if _BUDGET_RE.search(message or ""):  # routing.caps 로 준 상한에 걸림
        return "budget_cap"
    if _LIMIT_RE.search(message or ""):
        return "limit"
    if status:
        return "transient" if status in (408, 409, 425, 429) or status >= 500 else "failed"
    return "transient" if _TRANSIENT_RE.search(message or "") else "failed"


# ---------------------------------------------------------------- 실행
def _signal_group(pgid, sig):
    """프로세스 묶음에 신호를 보낸다 (0 은 확인만) → 묶음에 남은 프로세스가 있으면 True."""
    try:
        os.killpg(pgid, sig)
        return True
    except (OSError, AttributeError):  # 남은 것이 없음 · killpg 가 없는 시스템
        return False


def terminate(proc, grace=10, leftovers=False):
    """프로세스 묶음에 SIGTERM, grace 초 안에 **묶음 전체**가 안 끝나면 SIGKILL — 대표가 먼저 끝나고 자식만 버티는 경우까지.
    proc 은 start_new_session 으로 띄운 것. 이미 끝났으면 그대로 두고, leftovers=True 면 남은 자식을 정리한다."""
    if proc.poll() is not None and not leftovers:
        return
    if not _signal_group(proc.pid, signal.SIGTERM) and proc.poll() is None:
        proc.terminate()
    end = time.monotonic() + grace
    while proc.poll() is None or _signal_group(proc.pid, 0):
        if time.monotonic() >= end:
            if not _signal_group(proc.pid, signal.SIGKILL) and proc.poll() is None:
                proc.kill()
            break
        time.sleep(0.05)
    proc.wait()


def _read(path, limit=32 * 1024 * 1024):
    """출력 파일. 아주 크면 앞부분(대화 ID)과 뒷부분(답 · 사용량)만 — 줄 단위 JSON 이라 가운데 줄이 빠져도 읽을 수 있다."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size <= limit:
                data = fh.read()
            else:
                head = fh.read(1 << 20)
                fh.seek(size - limit)
                data = head[:head.rfind(b"\n") + 1] + fh.read().partition(b"\n")[2]
        return data.decode("utf-8", "replace")
    except OSError:
        return ""


def _over(end, cancel):
    """더 기다리거나 새로 시작하면 안 되는 까닭 → 'cancelled' · 'timeout' · None."""
    return "cancelled" if cancel is not None and cancel.is_set() else "timeout" if time.monotonic() >= end else None


def _wait(proc, end, cancel, grace=STOP_GRACE):
    """끝나기를 기다린다 → None (끝남) · 'timeout' · 'cancelled'. 어느 쪽이든 자식을 남기지 않는다."""
    try:
        while True:
            try:
                proc.wait(timeout=max(0.01, min(0.5, end - time.monotonic())))
                terminate(proc, grace, leftovers=True)
                return None
            except subprocess.TimeoutExpired:
                pass
            why = _over(end, cancel)
            if why:
                terminate(proc, grace, leftovers=True)
                return why
    except BaseException:
        terminate(proc, grace, leftovers=True)
        raise


def _execute(ai, cmd, stdin, cwd, env, opath, epath, end, cancel, on_start=None):
    """명령을 띄워 끝까지 기다리고 답을 읽는다 → parse_* 의 값 + "kind" (None 이면 성공). 시작하기 전에 시간이 지났거나 취소됐으면 None.
    on_start(proc): 띄운 바로 뒤에 부른다."""
    try:
        with open(stdin or os.devnull, "rb") as i, open(opath, "wb") as o, open(epath, "wb") as e:
            if _over(end, cancel):  # 준비를 모두 마친 뒤, 실행 바로 앞에서
                return None
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=i, stdout=o, stderr=e, start_new_session=True)
    except OSError as err:
        return dict(_blank(), error=str(err), kind="failed")
    if on_start:
        try:
            on_start(proc)
        except BaseException:
            terminate(proc, STOP_GRACE, leftovers=True)
            raise
    why = _wait(proc, end, cancel)
    got = PARSERS[ai](_read(opath))
    if got["done"] and got["text"]:
        return dict(got, error=None, kind=None)  # 답을 다 받았으면 끝내는 데 오래 걸렸거나 종료 코드가 달라도 성공
    if why:
        return dict(got, kind=why)
    if got["done"]:
        return dict(got, error="empty answer", kind="failed")
    message = got["error"] or "\n".join(_read(epath).strip().splitlines()[-5:]) or "exit {}".format(proc.returncode)
    return dict(got, error=message[:1000], kind=error_kind(message, got["status"]))


def work(ai, model, effort, prompt, folder, cwd, write, timeout, cancel=None, on_start=None, env=None, caps=()):
    """카드 일꾼을 한 번 실행한다 (다시 부르지 않음 — 폴더를 고치던 중일 수 있다) → call 과 같은 모양의 결과.
    folder: 지시서 · 출력을 두는 나만 읽는 폴더, cwd: 일꾼의 작업 폴더."""
    start = time.monotonic()
    end = start + timeout
    res = {"ai": ai, "model": model, "effort": effort, "ok": False, "text": "", "usage": None, "error": None, "message": None}
    try:
        exe = find(ai, end, cancel)
    except DevTrackError as e:
        return dict(res, error="missing", message=str(e), seconds=0.0)
    ppath, opath, epath = (os.path.join(folder, n) for n in ("prompt.md", "out", "err"))
    with open(ppath, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    cmd, stdin = worker_command(ai, exe, model, effort, ppath, cwd, write, caps)
    got = _execute(ai, cmd, stdin, cwd, dict(clean_env(), **(env or {})), opath, epath, end, cancel, on_start)
    res["seconds"] = round(time.monotonic() - start, 1)
    if got is None:
        return dict(res, error=_over(end, cancel) or "timeout")
    return dict(res, ok=got["kind"] is None, text=got["text"] if got["kind"] is None else "", usage=got["usage"], error=got["kind"],
                message=got["error"])


def _attempt(ai, exe, model, effort, prompt, end, cancel):
    """CLI 를 한 번 실행한다 → parse_* 의 값 + "kind" (None 이면 성공). 준비를 마쳤을 때 종료 시각(end)이 지났거나 취소됐으면
    실행하지 않고 None 을 돌려준다."""
    tmp = tempfile.mkdtemp(prefix="devtrack-ask-")  # 나만 읽는 폴더 (0700)
    try:
        work = os.path.join(tmp, "work")  # AI 의 작업 폴더는 빈 폴더 — 질문 · 출력 파일과 섞지 않는다
        os.mkdir(work)
        ppath, opath, epath = (os.path.join(tmp, n) for n in ("prompt.md", "out", "err"))
        with open(ppath, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        cmd, stdin = command(ai, exe, model, effort, ppath)
        return _execute(ai, cmd, stdin, work, clean_env(), opath, epath, end, cancel)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def call(ai, prompt, model, effort, timeout=TIMEOUT, retries=1, cancel=None):
    """AI 를 한 번 부른다 (일시적 실패면 남은 시간 안에서 다시 한 번). 실패해도 예외 대신 결과로 돌려준다:
    {"ai", "model", "effort", "ok", "text", "usage" (못 읽었으면 None), "seconds", "attempts", "error" (ERROR_KINDS), "message"}"""
    res = {"ai": ai, "model": model, "effort": effort, "ok": False, "text": "", "usage": None, "seconds": 0.0,
           "attempts": 0, "error": None, "message": None}
    start = time.monotonic()
    end = start + timeout  # CLI 찾기 · 준비 · 실행 · 재시도가 모두 이 시각을 함께 쓴다
    try:
        exe = find(ai, end, cancel)
    except DevTrackError as e:
        return dict(res, error="missing", message=str(e))
    while True:
        got = _attempt(ai, exe, model, effort, prompt, end, cancel)
        if got is None:  # 찾거나 쉬거나 준비하는 사이에 시간이 다 됐거나 취소됨 — 시작하지 않았다
            return dict(res, error=_over(end, cancel), seconds=round(time.monotonic() - start, 1))
        res["attempts"] += 1
        res["usage"] = usage.add_calls(res["usage"], got["usage"])
        res.update(ok=got["kind"] is None, text=got["text"] if got["kind"] is None else "", error=got["kind"],
                   message=got["error"], seconds=round(time.monotonic() - start, 1))
        if got["kind"] != "transient" or res["attempts"] > retries \
                or timeout - res["seconds"] < RETRY_WAIT + RETRY_MIN_LEFT:
            return res
        if cancel is not None and cancel.wait(RETRY_WAIT):
            return res
        if cancel is None:
            time.sleep(RETRY_WAIT)


@contextlib.contextmanager
def _sigterm_interrupts():
    """기다리는 동안 SIGTERM(부른 AI 의 명령 시간 제한 등)을 Ctrl+C 처럼 받아, 띄운 CLI 를 남기지 않고 끝낸다."""
    def stop(signum, frame):
        raise KeyboardInterrupt
    try:
        old = signal.signal(signal.SIGTERM, stop)
    except ValueError:  # 주 스레드가 아님
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old if old is not None else signal.SIG_DFL)


def call_many(specs, timeout=TIMEOUT, retries=1):
    """여러 AI 를 동시에 부른다 (서로의 답을 보지 않음). specs: [{"ai", "prompt", "model", "effort"}] → 같은 순서의 call 결과."""
    cancel = threading.Event()
    results = [None] * len(specs)
    # 끝남은 스레드마다 Event 로 안다 — Thread.join 은 기다리다 인터럽트를 받으면 도는 스레드도 끝난 것으로 표시해 (Python 3.12 에서 확인),
    # 다시 join 하면 바로 돌아온다. 그러면 SIGTERM 을 무시하는 CLI 를 SIGKILL 하기 전에 프로그램이 끝나 프로세스가 남는다
    finished = [threading.Event() for _ in specs]
    started = []

    def work(i, spec):
        try:
            results[i] = call(timeout=timeout, retries=retries, cancel=cancel, **spec)
        except Exception as e:  # noqa — 한 AI 의 오류로 다른 AI 의 답까지 잃지 않게
            results[i] = {"ai": spec["ai"], "model": spec["model"], "effort": spec["effort"], "ok": False, "text": "",
                          "usage": None, "seconds": 0.0, "attempts": 1, "error": "failed",
                          "message": "{}: {}".format(type(e).__name__, e)}
        finally:
            finished[i].set()
    with _sigterm_interrupts():
        try:
            for i, spec in enumerate(specs):
                threading.Thread(target=work, args=(i, spec), daemon=True).start()
                started.append(finished[i])
            for done in finished:
                while not done.wait(0.5):
                    pass
        except BaseException:
            cancel.set()
            for done in started:
                done.wait(STOP_GRACE + 5)
            raise
    return results
