# -*- coding: utf-8 -*-
"""작업별 AI 토큰 사용량 (devtrack usage) — Claude Code · Codex 가 남기는 대화 기록에서 잰다.

어느 대화가 어느 작업을 했는지:
- 작업 기록 명령(start · step · …)이 남기는 .agent/sessions/<대화>.json 과 watch 의 .agent/watch-sessions-<AI>.json,
- --scan 이면 모든 대화 기록 중 이 기록 폴더의 작업 명령이 든 것 (대화 ↔ 작업 기록이 없던 때의 대화).
한 대화가 여러 작업을 했으면(대기 모드 · 긴 VS Code 대화) 호출마다 그때 하던 작업으로 나눈다 — 작업 명령이 가리키는
작업이 바뀌는 곳에서 나뉜다. 첫 작업 명령 전의 호출과 done 뒤 다음 작업까지의 호출은 다음 작업에 붙이고 (그 입력을 받으러
깨어나 읽은 비용), 마지막 작업 뒤의 호출은 마지막 작업에 붙인다. 서브에이전트 호출은 그 시각에 하던 작업에 붙인다.

환산(입력 토큰으로 환산한 비용)은 API 가격 비율로 더한 값이다 — 같은 AI 끼리 비교할 때 쓴다.
캐시 다시 쓰기: 대화의 첫 호출이 아닌데 큰 문맥(REWRITE_MIN 이상)의 절반 넘게를 새로 읽은 호출 — 쉬었다 깨어나 캐시가
식었거나(대기 모드 · 띄엄띄엄 오는 웹 지시) 압축한 뒤. 긴 대화일수록 한 번이 비싸다.
"""

import bisect
import collections
import datetime as _dt
import glob
import json
import os
import re

from . import models

# 가격 비율 (입력 = 1). Claude: 입력 · 캐시 쓰기 5분 · 1시간 · 캐시 읽기 · 출력, Codex(OpenAI): 캐시 안 된 입력 · 캐시 입력 · 출력
CLAUDE_WEIGHTS = (1.0, 1.25, 2.0, 0.1, 5.0)
CODEX_WEIGHTS = (1.0, 0.1, 8.0)
MUSE_WEIGHTS = CODEX_WEIGHTS  # 임시: Muse 의 가격 비율을 몰라 Codex 와 같게 — 알게 되면 여기만 바꾼다
WEIGHTS_TEXT = ("Claude 입력 1 · 캐시 쓰기 1.25(5분)/2(1시간) · 캐시 읽기 0.1 · 출력 5, "
                "Codex 입력 1 · 캐시 입력 0.1 · 출력 8 (API 가격 비율), "
                "Muse 입력 {:g} · 캐시 입력 {:g} · 출력 {:g} (임시값)".format(*MUSE_WEIGHTS))
REWRITE_MIN = 20000
# 대화 · 작업 합계의 칸 (저장하는 기록도 같은 이름)
SUM_FIELDS = ("calls", "weighted", "input", "cache_write", "cache_read", "output", "rewrites", "rewrite_weighted",
              "compactions", "side_calls")
STOP_SUBS = ("done", "cancel")  # 이 명령 뒤로는 그 작업이 끝남 — 다음 작업 명령까지의 호출은 다음 작업에

MODES = ("chat", "wait", "watch", "ask", "card")
MODE_LABELS = {"chat": "직접 대화", "wait": "대기 모드", "watch": "watch 실행기", "ask": "자문", "card": "카드"}
ENTRY_LABELS = {"claude-vscode": "VS Code", "vscode": "VS Code", "cli": "터미널", "sdk-cli": "claude -p",
                "exec": "codex exec", "codex_vscode": "VS Code", "muse": "muse exec",
                "ask": "devtrack ask", "card": "devtrack delegate"}
WATCH_MARK = "devtrack watch"  # cli._watch_prompt 의 첫 줄 ("devtrack watch 가 이 세션을 실행했습니다")

TID_RE = re.compile(r"\bT-\d{4,}\b")
_SEP_RE = re.compile(r"&&|\|\||[;|\n]")
_DT_RE = re.compile(r"""(?:^|[\s/"'`(=])devtrack(?:\.py)?\s+(.*)""")
_DATA_ENV_RE = re.compile(r"""DEVTRACK_DATA=("[^"]*"|'[^']*'|\S+)""")
_HEREDOC_RE = re.compile(r"""<<-?\s*(['"]?)(\w+)\1""")


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(c.get("text") or "" for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def strip_heredocs(cmd):
    """heredoc 본문(<<'EOF' … EOF)을 뺀다 — 파일에 쓰는 문서 · 스크립트 속의 devtrack 예시는 실행한 명령이 아니다."""
    out, ends = [], []
    for line in (cmd or "").split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        out.append(line)
        ends.extend(m.group(2) for m in _HEREDOC_RE.finditer(line))
    return "\n".join(out)


def devtrack_refs(text, same_store=None):
    """명령 글에서 devtrack 명령마다 (하위 명령, 가리킨 작업 또는 None). 다른 기록 폴더(--data · DEVTRACK_DATA=)의 명령은 뺀다."""
    out = []
    for seg in _SEP_RE.split(strip_heredocs(text)):
        m = _DT_RE.search(seg)
        if not m:
            continue
        env = _DATA_ENV_RE.search(seg[:m.start() + 1])
        if env and same_store and not same_store(env.group(1)):
            continue
        toks = m.group(1).split()
        if same_store and any(not same_store(toks[j + 1] if tok == "--data" else tok[7:])
                              for j, tok in enumerate(toks)
                              if (tok == "--data" and j + 1 < len(toks)) or tok.startswith("--data=")):
            continue
        at, skip = None, False
        for j, tok in enumerate(toks):
            if skip:
                skip = False
            elif tok in ("--data", "--as"):
                skip = True
            elif not tok.startswith("-"):
                at = j
                break
        if at is None:
            continue
        sub = toks[at]
        tids = TID_RE.findall(" ".join(toks[at + 1:]))
        out.append((sub, tids[0] if tids else None))
    return out


def store_matcher(root, cwd):
    """--data 값이 이 기록 폴더인지 (상대 경로는 그 대화의 폴더 기준). 셸 변수는 $DEVTRACK_DATA 만 같다고 본다 —
    AI 는 평소 --data 를 쓰지 않으므로 --data "$S/demo" 같은 것은 시험용 기록 폴더다."""
    real = os.path.realpath(root)

    def same(path):
        path = (path or "").strip("\"'")
        if not path:
            return True
        if "$" in path:
            return path.strip("{}$") == "DEVTRACK_DATA" or path in ("${DEVTRACK_DATA}",)
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            if not cwd:
                return os.path.basename(path.rstrip("/")) == os.path.basename(real)
            path = os.path.join(cwd, path)
        return os.path.realpath(path) == real
    return same


# ---------------------------------------------------------------- 대화 기록 읽기
def _new_info(agent, path):
    return {"agent": agent, "path": path, "entry": None, "cwd": None, "watch": False, "calls": []}


_WAIT_RE = re.compile(r"(?<![\w-])--wait\b")


def is_wait(cmd, same_store=None):
    """대기 모드 명령(devtrack inbox --wait)인지 — 명령의 첫 줄만 본다 (heredoc · 문서 글 속의 예시는 빼려고)."""
    line = (cmd or "").split("\n", 1)[0].split("<<", 1)[0]
    for seg in _SEP_RE.split(line):
        refs = devtrack_refs(seg, same_store)
        if refs and refs[0][0] == "inbox" and _WAIT_RE.search(seg):
            return True
    return False


def _claude_usage(c, u):
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    cw = u.get("cache_creation_input_tokens") or 0
    if w5 is None and w1 is None:
        w5, w1 = cw, 0
    w5, w1 = w5 or 0, w1 or 0
    inp = u.get("input_tokens") or 0
    rd = u.get("cache_read_input_tokens") or 0
    out = max(u.get("output_tokens") or 0, c.get("output") or 0)  # 한 응답이 블록마다 여러 줄 — 마지막 줄이 다 센 값
    a, b5, b1, r, o = CLAUDE_WEIGHTS
    c.update(input=inp, cache_write=w5 + w1, cache_read=rd, output=out, ctx=inp + w5 + w1 + rd,
             weighted=a * inp + b5 * w5 + b1 * w1 + r * rd + o * out)


def claude_call(u):
    """Claude 의 usage 하나 → 호출 하나의 기록 (input · cache_write · cache_read · output · ctx · weighted · calls)."""
    c = {"calls": 1}
    _claude_usage(c, u)
    return c


def openai_call(inp, cached, out, weights=CODEX_WEIGHTS, calls=1):
    """Codex · Muse 의 토큰 수(입력은 캐시를 포함한 값) → 호출 하나의 기록."""
    inp, out = inp or 0, out or 0
    cached = min(cached or 0, inp)
    a, r, o = weights
    return {"calls": calls, "input": inp - cached, "cache_write": 0, "cache_read": cached, "output": out, "ctx": inp,
            "weighted": a * (inp - cached) + r * cached + o * out}


def add_calls(a, b):
    """호출 기록 둘을 더한다 (다시 부른 자문). 한쪽이 None 이면 다른 쪽."""
    if not a or not b:
        return a or b
    return {k: max(a[k], b[k]) if k == "ctx" else a[k] + b[k] for k in a}


def read_claude(path, side=False):
    """Claude Code 대화 기록 (~/.claude/projects/<폴더>/<대화>.jsonl, 서브에이전트는 side=True). 읽지 못하면 None."""
    info = _new_info("Claude", path)
    calls, index, prompt_seen = info["calls"], {}, False
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    with fh:
        for raw in fh:
            is_a = b'"type":"assistant"' in raw or b'"type": "assistant"' in raw
            if not is_a and (prompt_seen or not (b'"type":"user"' in raw or b'"type": "user"' in raw)):
                continue  # 요청 원문 · 파일 기록 같은 큰 줄은 풀지 않는다
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            info["entry"] = info["entry"] or d.get("entrypoint")
            info["cwd"] = info["cwd"] or d.get("cwd")
            kind = d.get("type")
            if kind == "user":
                if not prompt_seen and not d.get("isMeta") and not d.get("isSidechain"):
                    text = _text((d.get("message") or {}).get("content"))
                    if text:
                        prompt_seen = True
                        info["watch"] = WATCH_MARK in text[:400]
                continue
            if kind != "assistant":
                continue
            m = d.get("message") or {}
            u, model = m.get("usage"), m.get("model") or ""
            if not isinstance(u, dict) or model.startswith("<"):  # <synthetic> 은 실제 호출이 아님
                continue
            mid = m.get("id") or d.get("requestId") or d.get("uuid")
            c = index.get(mid)
            if c is None:
                c = index[mid] = {"ts": d.get("timestamp") or "", "model": model, "effort": d.get("effort"),
                                  "side": side or bool(d.get("isSidechain")), "cmds": []}
                calls.append(c)
            _claude_usage(c, u)
            for b in m.get("content") or []:
                if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                    continue
                inp = b.get("input")
                cmd = inp.get("command") if isinstance(inp, dict) else None
                if isinstance(cmd, str) and "devtrack" in cmd:
                    c["cmds"].append(cmd)
    return info


def read_codex(path):
    """Codex 대화 기록 (~/.codex/sessions/<연>/<월>/<일>/rollout-…-<대화>.jsonl). 호출 = 누적 사용량이 바뀐 token_count."""
    info = _new_info("Codex", path)
    calls, prev, cmds, model, effort, prompt_seen = info["calls"], None, [], None, None, False
    keys = (b"token_count", b"session_meta", b"turn_context", b"devtrack", b"user_message")
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    with fh:
        for raw in fh:
            if not any(k in raw for k in keys):
                continue
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            kind, p = d.get("type"), d.get("payload") or {}
            if not isinstance(p, dict):
                continue
            if kind == "session_meta":
                src = p.get("source")
                info["entry"] = src if isinstance(src, str) else (p.get("originator") or "codex")
                info["cwd"] = info["cwd"] or p.get("cwd")
                info["session"] = p.get("id") or p.get("session_id")
            elif kind == "turn_context":
                model = p.get("model") or model
                effort = p.get("effort") or p.get("reasoning_effort") or effort
                info["cwd"] = info["cwd"] or p.get("cwd")
            elif kind == "event_msg" and p.get("type") == "user_message":
                if not prompt_seen:
                    prompt_seen = True
                    info["watch"] = WATCH_MARK in str(p.get("message") or "")[:400]
            elif kind == "event_msg" and p.get("type") == "token_count":
                data = p.get("info") or {}
                total = data.get("total_token_usage")
                if not isinstance(total, dict) or total == prev:
                    continue  # 같은 누적값을 다시 알린 것
                prev = total
                last = data.get("last_token_usage") or {}
                call = openai_call(last.get("input_tokens"), last.get("cached_input_tokens"), last.get("output_tokens"))
                call.pop("calls")
                calls.append(dict(call, ts=d.get("timestamp") or "", model=model, effort=effort, side=False, cmds=cmds))
                cmds = []
            elif kind == "response_item" and p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
                text = p.get("arguments") or p.get("input") or json.dumps(p.get("action") or {}, ensure_ascii=False)
                if isinstance(text, str) and "devtrack" in text:
                    # 명령이 JSON · JS 문자열 안에 있음 — 줄바꿈 · 따옴표를 풀어 셸 명령처럼 나눈다
                    cmds.append(text.replace("\\n", "\n").replace('\\"', '"'))
    return info


# ---------------------------------------------------------------- 대화 → 작업
def _assign(info, work_cmds, same_store, hint):
    """호출마다 c['task'] — 작업 명령이 가리킨 작업이 바뀌는 곳에서 나눈다."""
    calls = info["calls"]
    main = [c for c in calls if not c["side"]]
    info["wait"] = any(is_wait(cmd, same_store) for c in main for cmd in c["cmds"])
    current, pending, last = None, [], None
    for c in main:
        refs = [r for cmd in c["cmds"] for r in devtrack_refs(cmd, same_store)]
        tids = [tid for sub, tid in refs if tid and sub in work_cmds]
        if tids:
            tid = tids[0]
            for p in pending:
                p["task"] = tid
            pending = []
            c["task"] = last = tid
            current = None if any(sub in STOP_SUBS and t == tid for sub, t in refs) else tid
        elif current:
            c["task"] = current
        else:
            c["task"] = None
            pending.append(c)
    if last is None and len(hint) == 1:
        last = next(iter(hint))  # 작업 명령을 못 찾았지만 이 대화가 한 작업만 기록함
    for p in pending:
        p["task"] = last
    stamps = [c["ts"] for c in main]
    for c in calls:
        if c["side"]:
            i = bisect.bisect_right(stamps, c["ts"]) - 1
            c["task"] = main[max(i, 0)]["task"] if main else last
    prev = None
    for n, c in enumerate(main):
        c["start"] = n == 0
        c["compact"] = prev is not None and c["ctx"] < 0.5 * prev
        c["rewrite"] = n > 0 and c["ctx"] >= REWRITE_MIN and c["input"] + c["cache_write"] >= 0.5 * c["ctx"]
        prev = c["ctx"]


def _mode(info, sid, watch_ids):
    if sid in watch_ids or info["watch"]:
        return "watch"
    return "wait" if info["wait"] else "chat"


def empty_sum():
    return dict.fromkeys(SUM_FIELDS, 0)


def add_sum(acc, rec):
    for k in SUM_FIELDS:
        acc[k] = acc.get(k, 0) + (rec.get(k) or 0)
    acc["max_ctx"] = max(acc.get("max_ctx") or 0, rec.get("max_ctx") or 0)
    return acc


def merge(old, new, read_keys):
    """저장해 둔 대화별 기록 + 새로 잰 기록. 이번에 다시 읽은 대화(read_keys)는 새 값으로, 대화 기록이 지워진
    (Claude Code 는 기본 30일 뒤) 대화는 저장해 둔 값을 그대로 둔다."""
    keep = [s for s in old or [] if isinstance(s, dict) and s.get("key") not in read_keys]
    return sorted(keep + list(new or []), key=lambda s: s.get("first") or "")


def total(sessions):
    acc = empty_sum()
    acc["max_ctx"] = 0
    for s in sessions:
        add_sum(acc, s)
    acc["weighted"] = round(acc["weighted"])
    acc["rewrite_weighted"] = round(acc["rewrite_weighted"])
    return acc


def _session_records(info, sid, mode, since):
    """대화 하나 → {작업: 그 작업 몫의 기록}."""
    from .store import session_key
    by_task = collections.OrderedDict()
    shared = {c["task"] for c in info["calls"] if c.get("task")}
    for c in info["calls"]:
        if since and c["ts"][:len(since)] < since:
            continue
        tid = c.get("task") or ""
        rec = by_task.get(tid)
        if rec is None:
            rec = by_task[tid] = dict(empty_sum(), session=sid, key=session_key(sid), agent=info["agent"],
                                      entry=info["entry"] or "", mode=mode, max_ctx=0, first=c["ts"], last=c["ts"],
                                      tasks=len(shared), _models=collections.Counter(), _efforts=collections.Counter())
        rec["calls"] += 1
        rec["weighted"] += c["weighted"]
        for k in ("input", "cache_write", "cache_read", "output"):
            rec[k] += c[k]
        rec["first"], rec["last"] = min(rec["first"], c["ts"]), max(rec["last"], c["ts"])
        if c["model"]:
            rec["_models"][c["model"]] += 1
        if c.get("effort"):
            rec["_efforts"][c["effort"]] += 1
        if c["side"]:
            rec["side_calls"] += 1
            continue
        rec["max_ctx"] = max(rec["max_ctx"], c["ctx"])
        if c["rewrite"]:
            rec["rewrites"] += 1
            rec["rewrite_weighted"] += c["weighted"]
        if c["compact"]:
            rec["compactions"] += 1
    for rec in by_task.values():
        names, efforts = rec.pop("_models"), rec.pop("_efforts")
        rec["model"] = names.most_common(1)[0][0] if names else None
        rec["effort"] = efforts.most_common(1)[0][0] if efforts else None
        rec["weighted"] = round(rec["weighted"])
        rec["rewrite_weighted"] = round(rec["rewrite_weighted"])
    return by_task


# ---------------------------------------------------------------- 찾기
def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def session_hints(root):
    """대화 → 그 대화가 기록한 작업들 (.agent/sessions) 과 watch 가 띄운 대화 → 작업 (.agent/watch-sessions-*)."""
    hints, watch = {}, {}
    for path in glob.glob(os.path.join(root, ".agent", "sessions", "*.json")):
        data = _read_json(path)
        if isinstance(data, dict):
            sid = data.get("session") or os.path.basename(path)[:-5]
            hints.setdefault(sid, set()).update(t for t in data.get("tasks") or [] if isinstance(t, str))
    for path in glob.glob(os.path.join(root, ".agent", "watch-sessions-*.json")):
        data = _read_json(path)
        for tid, s in ((data or {}).get("tasks") or {}).items() if isinstance(data, dict) else ():
            if isinstance(s, dict) and s.get("id") and s.get("kind") != "muse":  # Muse 는 watch 가 실행 때 바로 적음 (Store.add_usage)
                watch[s["id"]] = tid
                hints.setdefault(s["id"], set()).add(tid)
    return hints, watch


def _claude_base():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def _codex_base():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def _codex_sid(path):
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path)
    return m.group(1) if m else os.path.basename(path)


def _all_transcripts():
    out = {}
    for path in glob.glob(os.path.join(_claude_base(), "projects", "*", "*.jsonl")):
        out.setdefault(os.path.basename(path)[:-6], ("claude", path))
    for path in glob.glob(os.path.join(_codex_base(), "sessions", "*", "*", "*", "rollout-*.jsonl")):
        out.setdefault(_codex_sid(path), ("codex", path))
    return out


def _mentions_devtrack(path):
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b"devtrack" in raw and TID_RE.search(raw.decode("utf-8", "replace")):
                    return True
    except OSError:
        pass
    return False


def _read(kind, path):
    if kind == "codex":
        return read_codex(path)
    info = read_claude(path)
    if info is not None:  # 서브에이전트 기록 (<대화>/subagents/*.jsonl)
        for sub in sorted(glob.glob(os.path.join(path[:-6], "subagents", "*.jsonl"))):
            side = read_claude(sub, side=True)
            if side:
                info["calls"].extend(side["calls"])
    return info


def measure(root, work_cmds, tasks=None, since=None, scan=False):
    """이 기록 폴더의 작업별 사용량.
    → {"tasks": {작업: [대화별 기록]}, "unassigned": [기록], "read": [읽은 대화 키], "missing": 기록 없는 대화 수,
       "transcripts": 읽은 대화 기록 수}"""
    hints, watch = session_hints(root)
    want = set(tasks or ())
    files = {}
    missing = 0
    for sid, tids in hints.items():
        if want and not (tids & want):
            continue
        path = models.claude_transcript(sid)
        kind = "claude"
        if not path:
            path, kind = models.codex_transcript(sid), "codex"
        if path:
            files[sid] = (kind, path)
        else:
            missing += 1
    if scan:
        for sid, (kind, path) in _all_transcripts().items():
            if sid not in files and sid not in hints and _mentions_devtrack(path):
                files[sid] = (kind, path)
    result = {"tasks": {}, "unassigned": [], "read": [], "missing": missing, "transcripts": 0}
    from .store import session_key
    for sid, (kind, path) in sorted(files.items()):
        info = _read(kind, path)
        if not info or not info["calls"]:
            continue
        hint = hints.get(sid) or set()
        _assign(info, set(work_cmds), store_matcher(root, info["cwd"]), hint)
        if sid not in hints and not any(c.get("task") for c in info["calls"]):
            continue  # --scan: 이 기록 폴더의 작업을 한 대화가 아님
        result["transcripts"] += 1
        result["read"].append(session_key(sid))
        for tid, rec in _session_records(info, sid, _mode(info, sid, watch), since).items():
            if not tid:
                result["unassigned"].append(rec)
            elif not want or tid in want:
                result["tasks"].setdefault(tid, []).append(rec)
    for recs in result["tasks"].values():
        recs.sort(key=lambda r: r["first"])
    return result


# ---------------------------------------------------------------- 자문 (devtrack ask · council)
def _utc(ts):
    """'2026-12-22T11:28:00-05:00' → 대화 기록과 같은 모양 '2026-12-22T16:28:00Z'."""
    try:
        return _dt.datetime.fromisoformat(ts).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return ts or ""


def since_ok(ts, since):
    return not since or _utc(ts)[:len(since)] >= since


def _recorded(mode, rows, since=None):
    """작업에 적어 둔 사용량 (시각, AI, 모델, 강도, 호출 기록)들을 AI · 모델 · 강도마다 한 줄로."""
    found = collections.OrderedDict()
    for ts, ai, model, effort, u in rows:
        if not u or not since_ok(ts, since):
            continue
        ts = _utc(ts)
        key = "{}:{}:{}:{}".format(mode, ai, model, effort).lower()
        rec = found.get(key)
        if rec is None:
            rec = found[key] = dict(empty_sum(), key=key, agent=ai, entry=mode, mode=mode, max_ctx=0,
                                    first=ts, last=ts, tasks=1, model=model, effort=effort)
        for k in ("calls", "weighted", "input", "cache_write", "cache_read", "output"):
            rec[k] += u.get(k) or 0
        if mode != "card":  # 카드의 ctx 는 대화 하나의 입력을 모두 더한 것 — 한 번에 읽은 크기가 아니다 (0 = 모름)
            rec["max_ctx"] = max(rec["max_ctx"], u.get("ctx") or 0)
        rec["last"] = ts
    for rec in found.values():
        rec["weighted"] = round(rec["weighted"])
    return list(found.values())


def ask_sessions(task, since=None):
    """작업의 자문 기록(asks)에 적어 둔 사용량. 자문은 대화 기록을 남기지 않아 measure 로는 재지 못한다."""
    return _recorded("ask", [(q.get("ts"), a.get("ai"), a.get("model"), a.get("effort"), a.get("usage"))
                             for q in task.get("asks") or [] for a in q.get("answers") or []], since)


def card_sessions(task, since=None):
    """카드 일꾼(cards 의 시도마다)의 사용량. 일꾼도 대화 기록을 남기지 않는다."""
    return _recorded("card", [(a.get("started_at"), a.get("agent"), a.get("model"), a.get("effort"), a.get("usage"))
                              for c in task.get("cards") or [] for a in c.get("attempts") or []], since)


def with_asks(sessions, task, since=None):
    """대화별 기록에서 예전 자문 · 카드 줄을 빼고 지금 기록으로 다시 넣는다."""
    rest = [s for s in sessions or [] if isinstance(s, dict) and s.get("mode") not in ("ask", "card")]  # 빈 줄은 merge 처럼 건너뜀
    return sorted(rest + ask_sessions(task, since) + card_sessions(task, since), key=lambda s: s.get("first") or "")


# ---------------------------------------------------------------- 보여 주기
def fmt_tokens(n):
    n = n or 0
    if n >= 1e6:
        return "{:.2f}M".format(n / 1e6)
    if n >= 1e3:
        return "{:.1f}k".format(n / 1e3)
    return str(int(n))


def entry_label(entry):
    return ENTRY_LABELS.get(entry or "", entry or "?")


def way_label(rec):
    """진행 방식: 'VS Code · 대기 모드' 처럼."""
    return "{} · {}".format(entry_label(rec.get("entry")), MODE_LABELS.get(rec.get("mode"), rec.get("mode") or "?"))


def local_time(ts):
    """'2026-12-02T14:59:39.870Z' → 이 컴퓨터 시각 '12-02 09:59'."""
    try:
        t = _dt.datetime.strptime((ts or "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.timezone.utc)
        return t.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return (ts or "")[:16]


def strip_private(rec):
    """작업에 저장 · 웹에 공개할 기록 — 대화 ID 는 빼고 해시(key)만."""
    return {k: v for k, v in rec.items() if k != "session"}
