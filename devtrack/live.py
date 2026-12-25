"""지금 정말 일하고 있는 AI — 웹 대시보드 맨 위의 '지금 일하는 중' · '켜진 전용 대화'.

작업의 상태('진행 중')는 일이 끝나지 않았다는 뜻일 뿐이라, AI 가 지금 움직이고 있는지는 따로 본다.
  · devtrack watch 가 띄운 AI — 실행기의 기다리는 기록(.agent/listeners)이 state=running
  · 직접 대화(채팅)          — devtrack 명령을 쓴 대화(.agent/sessions)의 대화 기록 파일 끝이 '차례가 끝나지 않음'
  · 카드를 맡은 AI           — index.json 의 cards_running (웹이 직접 본다)
결과는 Store.write_live 가 <기록 폴더>/live.json 에 적어 서버 없는 정적 웹도 읽게 한다.
"""

import json
import os
import time

from . import models

CHAT_RECENT = 12 * 3600  # 초: devtrack 명령을 이 안에 쓴 대화만 본다
CHAT_QUIET = 15 * 60     # 초: 차례가 끝나지 않았어도 대화 기록이 이만큼 그대로면 멈춘 것 (한 명령은 길어야 10분)
_ASKING = ("AskUserQuestion", "ExitPlanMode")  # 사용자의 답을 기다리는 도구 — 일하는 중이 아님
_TURN_OVER = ("end_turn", "stop_sequence", "max_tokens", "refusal")


def _claude_busy(entry):
    """Claude Code 기록 한 줄 → True(일하는 중) · False(차례가 끝남) · None(이 줄로는 모름)."""
    kind = entry.get("type")
    if kind not in ("assistant", "user") or entry.get("isSidechain") or entry.get("isMeta"):
        return None
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if kind == "assistant":
        if msg.get("stop_reason") in _TURN_OVER:
            return False
        return not any(b.get("type") == "tool_use" and b.get("name") in _ASKING for b in blocks)
    text = content if isinstance(content, str) else "".join(str(b.get("text") or "") for b in blocks)
    text = text.lstrip()
    if text.startswith("[Request interrupted"):
        return False
    if text.startswith(("<command-", "<local-command-", "<bash-")):  # /model 같은 화면 명령 — AI 가 일하는 것이 아님
        return None
    return True


def _codex_busy(entry):
    """Codex 기록 한 줄 → True · False · None."""
    p = entry.get("payload")
    kind = p.get("type") if entry.get("type") == "event_msg" and isinstance(p, dict) else None
    if kind in ("task_complete", "turn_aborted"):
        return False
    return True if kind == "task_started" else None


def chat_busy(session, now=None):
    """이 대화의 AI 가 지금 차례를 진행 중인지 (대화 기록을 못 찾으면 False)."""
    now = time.time() if now is None else now
    for find, judge in ((models.claude_transcript, _claude_busy), (models.codex_transcript, _codex_busy)):
        path = find(session)
        if not path:
            continue
        try:
            if now - os.path.getmtime(path) > CHAT_QUIET:
                return False
            for raw in models._tail_lines(path):
                try:
                    entry = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue  # 끝부분만 읽어 잘린 줄 · 쓰는 중인 줄
                busy = judge(entry) if isinstance(entry, dict) else None
                if busy is not None:
                    return busy
        except OSError:
            return False
        return True  # 방금 쓰였는데 끝부분에 판단할 줄이 없음 (긴 도구 결과 등)
    return False


def chats(sessions_dir, now=None):
    """지금 일하고 있는 직접 대화의 작업 ID 들. watch 가 띄운 대화는 실행기 기록으로 보므로 뺀다."""
    now = time.time() if now is None else now
    out = []
    try:
        names = sorted(os.listdir(sessions_dir))
    except OSError:
        return out
    for name in names:
        path = os.path.join(sessions_dir, name)
        try:
            if not name.endswith(".json") or name.startswith(".") or now - os.path.getmtime(path) > CHAT_RECENT:
                continue
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            tid = data.get("current") or (data.get("tasks") or [None])[-1]
        except (OSError, ValueError, AttributeError):
            continue
        if tid and not data.get("watch") and tid not in out and chat_busy(data.get("session") or name[:-5], now):
            out.append(tid)
    return out


def state(listeners, sessions_dir, now=None):
    """→ {"working": [지금 일하는 AI], "runners": [켜진 실행기 · 대기 모드 대화]} (웹에 공개되므로 컴퓨터 이름 · PID 는 넣지 않는다)."""
    working, runners = [], []
    for x in listeners:
        run = x.get("running") if x.get("state") == "running" else None
        runners.append({"kind": x.get("kind"), "agent": x.get("agent") or "", "task": x.get("task"), "running": run,
                        "paused_until": x.get("paused_until") if run else None, "since": x.get("started_at")})
        if run and not x.get("paused_until"):
            working.append({"task": run, "agent": x.get("agent") or "", "via": "watch", "since": x.get("state_at")})
    have = {w["task"] for w in working}
    working += [{"task": t, "agent": "", "via": "chat", "since": None} for t in chats(sessions_dir, now) if t not in have]
    return {"working": working, "runners": runners}
