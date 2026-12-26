"""DevTrack 저장소 — 작업(task) 단위 JSON 파일.

디렉토리 구조::

    <data>/index.json                    대시보드용 요약 (저장할 때마다 재생성)
    <data>/live.json                     지금 일하는 AI · 켜진 실행기 (실행기 · 대기 모드가 갱신)
    <data>/tasks/T-0001/task.json        작업 전체 기록 (지시, 계획, 로그, 문제, 결과물, 승인)
    <data>/tasks/T-0001/artifacts/...    결과물 파일

웹 화면은 이 파일들을 정적으로 읽기만 하므로 서버 없는 정적 호스팅
(예: 웹 서버의 공개 폴더)에서도 그대로 동작한다.
"""

import contextlib
import copy
import datetime as _dt
import errno
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

from . import DevTrackError, TaskMissing, lang as _lang, access, gitops, live, mailbox, manuscript, models, svgcheck, usage as _usage

# 다른 프로세스가 잠금을 쥐고 있을 때 다시 시도하는 간격 (초, 처음 → 최대)과, 그렇게 기다릴 최대 시간 (초 — 넘으면 블로킹 대기).
# 최대 시간은 길게 둔다: 15초였을 때 OLCF ~/www 에서 기다리던 프로세스들이 모두 블로킹 줄로 넘어가 줄서기가 끝나지 않았다 (T-0086)
_LOCK_RETRY = (0.01, 0.25)
_LOCK_SPIN = 600
_NO_FLOCK = (errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EINVAL)  # 이 파일시스템은 flock 을 지원하지 않는다
REBUT_RENEW = 30   # 초: 토론 반박의 예약을 갱신하는 간격 (Store.rebut_lease)
REBUT_LEASE = 300  # 초: 갱신이 이만큼 끊긴 다른 컴퓨터의 예약은 무시


def _flock(fh):
    """fh 에 배타 잠금을 건다 → 잠갔으면 True, 이 파일시스템이 잠금을 지원하지 않으면 False (잠금 없이 진행).
    기다릴 때 블로킹 flock 대신 비차단 시도를 되풀이한다: NFS v3 에서 flock 은 서버 잠금(NLM)이 되는데, 서버가
    잠금이 풀렸다고 알려 주는 콜백이 이 컴퓨터에 닿지 않으면 블로킹 대기는 클라이언트가 30초마다 다시 물을 때까지
    풀리지 않는다 (OLCF 의 ~/www = wwwusers 에서 확인 — 쥔 쪽이 1.5초 만에 놓아도 33초 대기). 그 사이 서버는 잠금을
    기다리던 쪽에 넘겨 두므로 다른 프로세스도 못 잡아, 함께 켠 watch 들이 돌아가며 30초씩 막혔다.
    _LOCK_SPIN 초가 지나도 못 잡으면 블로킹으로 줄을 선다: 블로킹으로 기다리는 프로세스(예전 버전으로 켜 둔 watch 등)가 있으면
    서버가 풀린 잠금을 늘 그쪽에 넘겨, 비차단 시도만으로는 끝없이 못 잡는다 (예전 watch 둘이 켜진 채로 10분 넘게 못 잡음).
    다만 블로킹 줄은 마지막 수단이다 — 블로킹으로 기다리는 프로세스가 하나라도 있으면 풀린 잠금이 콜백을 못 받는 그쪽에 넘어가
    최대 30초 동안 아무도 쓰지 않는 채 잡혀 있고, 그동안 다른 프로세스도 비차단으로 못 잡는다. 넘어가는 시간이 짧으면
    (2026-12-15, _LOCK_SPIN 15초) 그 다른 프로세스들도 곧 블로킹 줄로 넘어가 줄서기가 스스로 이어진다: 잠금을 0.1초만 쥐는데도
    login08 · login11 양쪽에서 잠금 한 번에 76–79초, 20초 동안 비차단 시도 40번이 모두 실패, 우편함 이슈가 기록되기까지 1.5–4분.
    모든 프로세스가 비차단으로만 기다리면 풀린 잠금은 바로 다음 시도가 잡는다."""
    if not fcntl:
        return False
    delay, most = _LOCK_RETRY
    give_up = time.time() + _LOCK_SPIN
    while time.time() < give_up:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as e:
            if e.errno in _NO_FLOCK:
                return False  # 일부 병렬 파일시스템(Lustre 등)은 flock 미지원 — 잠금 없이 진행
            # EAGAIN · EACCES 는 누가 쥐고 있음. 그 밖(ENOLCK · EIO — NFS 잠금 서버가 잠깐 거절)도 잠기지 않은 것이므로 다시 시도한다
        time.sleep(delay)
        delay = min(delay * 1.5, most)
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        return True
    except OSError as e:
        if e.errno not in _NO_FLOCK:
            sys.stderr.write("[devtrack] ⚠ 기록 잠금을 얻지 못해 잠금 없이 저장합니다 ({}) — 여러 AI 가 함께 기록하는 중이면 확인하세요\n".format(e))
        return False


# 데모 데이터 생성 시 시간을 조작하기 위한 훅 (callable -> datetime)
_clock = None


def now():
    t = _clock() if _clock else _dt.datetime.now()
    return t.astimezone().isoformat(timespec="seconds")


TASK_TYPES = {
    "code": "코드 개발",
    "review": "코드 리뷰",
    "paper": "논문 작성",
    "slides": "발표 자료",
    "poster": "포스터",
    "docreview": "문서 리뷰",
    "visual": "문서 시각화",
    "analysis": "데이터 분석",
    "visualization": "시각화",
    "model": "AI 모델 개발",
    "brainstorm": "브레인스토밍",
    "other": "기타",
}

# 유형마다 쓰는 스킬 (integrations/claude-skills/<스킬>) — inbox 안내 · 웹의 새 작업 지시가 가리킨다 (app.js TYPE_SKILL 과 같게)
TYPE_SKILLS = {"paper": "write-paper", "slides": "make-slides", "poster": "make-poster", "visual": "visualize-doc",
               "docreview": "review-doc", "review": "review-pr"}

STATUSES = {
    "queued": "대기",
    "in_progress": "진행 중",
    "awaiting_approval": "승인 대기",
    "changes_requested": "수정 요청",
    "blocked": "막힘",
    "done": "완료",
    "cancelled": "취소",
}

LOG_KINDS = (
    "info", "step", "success", "warning", "error", "issue",
    "user", "approval", "decision", "commit", "artifact", "status",
    "agent",  # 다른 AI 가 보낸 메시지 (devtrack send · 리뷰 요청 · 리뷰 결과) — 그 작업의 AI 받은 편지함으로 간다
    "run",    # 오래 걸리는 실행의 시작 · 진행 확인 (devtrack run — runs.py)
)

# AI 끼리 리뷰 반복 (개발 작업의 review_loop)
REVIEW_ROUNDS_DEFAULT = 3
REVIEW_ROUNDS_MAX = 10
REVIEW_STATES = {"planned": "리뷰 전", "reviewing": "리뷰 중", "changes": "수정 필요", "approved": "통과",
                 "exhausted": "리뷰 횟수 다 씀", "rejected": "게재 불가"}
# 논문 · 문서 심사의 판정 (DOC_VERDICTS) — 저널 심사의 이름으로
JOURNAL_VERDICT_LABEL = {"ready": "게재 가능 (accept)", "minor_revision": "소폭 수정 (minor revision)",
                         "major_revision": "대폭 수정 (major revision)", "rework": "게재 불가 (reject)"}
REVIEW_DOC_TYPES = ("paper",)  # 이 유형의 작업은 코드 diff 대신 원고를 심사받는다
# 논문 작업의 원고 폴더 tasks/<T>/paper — 결과물(최신 .tex · .bib 와 원고가 부르는 그림)에서 DevTrack 이 다시 만든다
PAPER_TYPES = ("paper",)
PAPER_DIR = "paper"
PAPER_FIGURES = "figures"  # \graphicspath 도 그림 폴더도 없는 원고의 그림을 둘 곳 (권장: \graphicspath{{figures/}})
PAPER_SOURCE_EXT = (".tex", ".bib", ".sty", ".cls", ".bst")
_REVIEW_PASS = ("approve", "approved", "pass", "passed", "ok", "lgtm", "comment", "통과")
_REVIEW_CHANGES = ("changes", "change", "request_changes", "changes_requested", "fix", "reject", "수정", "수정필요")
SEVERITIES = ("low", "medium", "high", "critical")
PRIORITIES = ("low", "normal", "high")
APPROVAL_KINDS = ("general", "commit", "plan", "review", "result", "merge")
DECISIONS = {
    "approve": "approved", "approved": "approved", "ok": "approved",
    "reject": "rejected", "rejected": "rejected",
    "changes": "changes_requested", "changes_requested": "changes_requested", "revise": "changes_requested",
}
DECISION_LABEL = {"approved": "승인", "rejected": "거절", "changes_requested": "수정 요청"}

USER = "user"  # 사용자가 남긴 기록의 author 값

# 인계 메모 — 작업마다 '이 작업에서 알아낸 것' 을 짧게 (tasks/<T>/notes.md). 다른 작업 · 다음 대화가 이 작업을 참고할 때
# 기록 전체 · 리포트 · 파일을 다시 뒤지지 않고 먼저 읽는다 (devtrack show <T> --brief).
NOTE_FILE = "notes.md"
NOTE_PREV = "notes.prev.md"   # 바로 전 판 (AI 가 사용자가 고친 메모를 덮어썼을 때 되살릴 수 있게)
NOTE_SOFT = 6000              # 자 — 넘으면 줄이라고 알린다 (대략 2–3천 토큰)
NOTE_MAX = 40000
NOTE_STALE = 15               # 메모를 쓴 뒤 기록이 이만큼 쌓이면 고쳐 두라고 알린다
# 새 대화로 넘기기 전(watch --fresh)에 꼭 채워 둘 메모 칸 — 대화 속에서만 정한 것 · 버린 시도는 새 대화가 알 수 없다
HANDOFF_SECTIONS = ((("결정", "decision"), "결정 · 사용자 지시"), (("주의", "pitfall", "caution", "gotcha"), "주의할 점"))
# 감독 모드 작업은 이 칸도 — 아직 맡기지 않은 다음 묶음의 계획은 카드 게시판에 없고 메모에만 있다
PLAN_SECTION = (("카드 계획", "card plan"), "카드 계획")
NOTE_SECTIONS = ("목적", "결론 (지금까지)", "핵심 숫자 (단위 · 기간 · 기준 포함)", "파일 · 데이터 위치", "재현 · 실행 명령",
                 "결정 · 사용자 지시", "주의할 점 (함정 · 실패한 시도)", "남은 일 · 열린 질문")

# Store._find 의 '무엇' (오류 문구의 영어판)
FIND_WHAT_EN = {"결과물": "Artifact", "문제": "Issue", "승인 요청": "Approval request"}

# 담당 AI 가 이 값이면 아직 정해지지 않은 작업 — 어느 AI 든 먼저 시작한 쪽이 맡는다
UNASSIGNED_AGENTS = ("", "누구나", "기타", "any", "*")


def agent_key(name):
    return " ".join(str(name or "").split()).lower()


def is_unassigned(name):
    return agent_key(name) in UNASSIGNED_AGENTS


def agent_matches(task_agent, agent):
    """agent 가 None 이면 모든 작업. 담당 AI 가 정해지지 않은 작업은 모든 AI 에게 해당한다."""
    return agent is None or is_unassigned(task_agent) or agent_key(task_agent) == agent_key(agent)


class MailRecorded(Exception):
    """우편함의 그 지시는 이미 기록됐다 — 잠금 안에서 본 것 (args[0]: 작업). 부른 우편함은 다시 기록하지 않고 처리한 것으로 적는다."""


class MailUnsure(Exception):
    """우편함의 이 지시로 만든 작업이 이미 있는지 지금은 알 수 없다 — 읽지 못한 작업(args[0])이 있다. 만들지 않고 다음 확인에서 다시 본다."""


def _has_mail(t, mail):
    return any((e.get("meta") or {}).get("mail") == mail for e in t.get("log", [])) or any(a.get("mail") == mail for a in t.get("approvals", []))


AGENT_NAME_RE = re.compile(r"^[^\s\"'`$\\;|&<>(){}\[\]*?!#](?:[^\"'`$\\;|&<>(){}\[\]*?!#\n\r\t]{0,38}[^\s\"'`$\\;|&<>(){}\[\]*?!#])?$")


def check_agent_name(name):
    """담당 AI 이름: 따옴표 · 셸 기호 · 줄바꿈 없이 40자까지 (환경 변수 DEVTRACK_AGENT=… 로 쓰므로 공백 없는 이름을 권함).
    '누구나' 등은 담당 미정."""
    name = (name or "").strip()
    if is_unassigned(name):
        return "누구나"
    if not AGENT_NAME_RE.match(name):
        raise DevTrackError("담당 AI 이름은 따옴표 · 셸 기호 없이 40자까지 적어 주세요 (예: Claude-long): {}".format(name),
                            en="An AI name is up to 40 characters, with no quotes or shell symbols (e.g. Claude-long): "
                               "{}".format(name))
    return name


def check_supervisor(agent):
    """감독 모드 작업의 담당 AI — 카드를 나누고 DevTrack 에 직접 기록하므로 정해져 있어야 하고, Muse 는 안 된다 (기록을 실행기가 대신 한다)."""
    if is_unassigned(agent) or agent_key(agent) == "muse":
        raise DevTrackError("감독 모드 작업은 감독할 AI 를 정해야 합니다 (예: Claude · Codex) — '누구나' 와 Muse 는 감독이 될 수 없습니다",
                            en="A supervised task needs a supervisor AI (e.g. Claude or Codex) — 'anyone' and Muse cannot supervise")


def _dedicated_brief(t, keep_done=False):
    """inbox 항목 · index 의 전용 대화 요약: {"key", "agent", "at"} (대화가 맡음) · {"wanted": True} · None.
    keep_done: 완료된 작업도 (사용자가 완료로 처리한 알림은 그 전용 대화가 받아야 한다)."""
    d = dedication(dict(t, status="") if keep_done else t)
    if not d:
        return None
    if d.get("key"):
        return {"key": d["key"], "agent": d.get("agent"), "at": d.get("at")}
    return {"wanted": True, "at": d.get("at")}


# 전용 대화: 오래 걸리는 작업을 한 AI 대화에 묶어 다른 작업과 섞이지 않게 한다 (작업의 dedicated).
#   {"wanted": True}             — 사용자가 전용 대화로 하기로 함, 아직 맡은 대화 없음 (다른 대화 · 실행기는 받지 않음)
#   {"key": <대화 키>, "agent"}  — 그 대화가 맡음. 대화 ID 는 웹에 공개되므로 그대로 두지 않고 해시(session_key)로 둔다
# 작업이 완료되면 묶임이 끝난다 (취소한 작업은 재개할 수 있으므로 그대로 둔다).
def session_key(session):
    return hashlib.sha1(str(session).encode("utf-8")).hexdigest()[:16] if session else None


def stop_state(t):
    """사용자가 멈추게 한 작업인지 — 'cancelled' · 'completed'(AI 가 아직 확인하지 않은 완료 처리), 아니면 None."""
    if t.get("status") == "cancelled":
        return "cancelled"
    if t.get("status") == "done" and (t.get("completed") or {}).get("agent_ack") is False:
        return "completed"
    return None


def _last_stop(t):
    """작업을 멈추게 한 마지막 기록 (취소 · 완료 처리). 없으면 None."""
    return next((e for e in reversed(t.get("log", [])) if e.get("kind") == "status" and (
        (e.get("meta") or {}).get("to") == "cancelled" or "by_user" in (e.get("meta") or {}))), None)


def stop_mark(t):
    """실행기가 시작할 때 적어 두는 표시 — 그 뒤에 취소 · 완료 처리가 있었는지 run_stopped 로 본다."""
    return (_last_stop(t) or {}).get("id")


def run_stopped(t, mark):
    """mark 를 적은 실행이 멈춰야 하는지 — 취소했다가 바로 재개해 지금 상태가 '대기' 여도 예전 실행은 끝난 것. → 'cancelled' · 'completed' · None"""
    e = _last_stop(t)
    if stop_state(t) or e is None or e.get("id") == mark:
        return stop_state(t)
    return "cancelled" if e["meta"].get("to") == "cancelled" else "completed"


def before_done(t, it):
    """받은 편지함 항목이 마지막 완료 처리(사용자)보다 먼저 온 것인지 — 완료로 끝낸 입력이므로 그 뒤의 질문과 함께 실행하지 않는다.
    기록의 순서로 본다 (시각은 초 단위라 같을 수 있다)."""
    log = t.get("log", [])
    done = next((i for i in range(len(log) - 1, -1, -1) if log[i].get("kind") == "status"
                 and "by_user" in (log[i].get("meta") or {})), None)
    if done is None:
        return False
    at = next((i for i in range(len(log) - 1, -1, -1) if (
        log[i].get("kind") == "decision" and log[i].get("ref") == it.get("id") if it["type"] == "decision"
        else log[i].get("id") == it.get("id"))), None)
    return at is not None and at < done


class RunStopped(DevTrackError):
    """실행기가 저장하려는 순간 사용자가 멈춘 작업이었음 (reason: cancelled · completed)."""

    def __init__(self, reason):
        DevTrackError.__init__(self, "사용자가 멈춘 작업입니다 ({})".format(reason), en="The user stopped this task ({})".format(reason))
        self.reason = reason


def _check_run(t, run):
    """run: {"mark"} — 실행기가 대신 저장할 때 그 실행이 아직 유효한지 (작업 잠금 안에서)."""
    if run is not None:
        why = run_stopped(t, run.get("mark"))
        if why:
            raise RunStopped(why)


RUNNER_STARTS = ("queued", "changes_requested", "blocked")  # 실행기가 시작하면 '진행 중' 으로 바꾸는 상태
RUNNER_ONLY_AGENTS = ("codex", "gemini", "muse")  # 대기 모드 대화가 없어 전용 실행기로만 맡기는 AI


def dedicated_launch(agent):
    """전용 대화를 열 명령 — Claude 대화 (직접 지은 이름이면 DEVTRACK_AGENT 로 그 이름을 줌). Codex · Gemini · Muse 는 실행기로만 (None).
    웹 app.js dedicatedHow 와 같은 규칙 — 함께 고칠 것."""
    key = agent_key(agent)
    if key in RUNNER_ONLY_AGENTS:
        return None
    if is_unassigned(agent) or key == "claude":
        return "claude"
    return "DEVTRACK_AGENT={} claude".format(shlex.quote(agent))


def dedicated_runner(agent, tid, ai_cmd="<AI 실행 명령>"):
    """전용 작업 하나만 맡는 실행기 명령 (담당 AI 에 맞게). 웹 app.js dedicatedHow 와 같은 규칙 — 함께 고칠 것."""
    key = agent_key(agent)
    if key == "codex":
        return "devtrack watch --codex --task {}".format(tid)
    if key == "muse":
        return "devtrack watch --muse --task {}".format(tid)
    if is_unassigned(agent) or key.startswith("claude"):
        return "devtrack watch --claude --task {}".format(tid)
    return "devtrack watch --agent {} --task {} -- {}".format(shlex.quote(agent), tid, ai_cmd)


def dedication(t):
    """작업의 전용 대화 설정 (완료된 작업 · 설정 없음은 None)."""
    d = t.get("dedicated")
    if not isinstance(d, dict) or t.get("status") == "done":
        return None
    return d if (d.get("key") or d.get("wanted")) else None

# 코드 리뷰 검토 항목(findings) — review-pr 스킬의 R1, R2… 와 같은 체계
FINDING_SEVERITIES = ("blocker", "major", "minor", "nit", "question")
FINDING_SEV_LABEL = {"blocker": "반드시 수정", "major": "수정 권장", "minor": "개선 제안", "nit": "사소함",
                     "question": "질문"}
FINDING_STATUSES = ("open", "fixed", "commented", "dismissed", "na")
VERDICTS = ("approve", "comment", "request_changes")
_SEV_ALIAS = {
    "critical": "blocker", "high": "major", "medium": "minor", "moderate": "minor", "low": "nit",
    "trivial": "nit", "style": "nit", "q": "question", "info": "question",
    "반드시 수정": "blocker", "필수": "blocker", "치명": "blocker", "심각": "blocker",
    "수정 권장": "major", "높음": "major", "중요": "major",
    "개선 제안": "minor", "보통": "minor", "중간": "minor", "사소함": "nit", "낮음": "nit", "질문": "question",
}
_STATUS_ALIAS = {
    "still open": "open", "still_open": "open", "new": "open", "pending": "open",
    "resolved": "fixed", "done": "fixed", "addressed": "fixed",
    "posted": "commented", "comment": "commented",
    "wontfix": "dismissed", "rejected": "dismissed", "skipped": "dismissed", "skip": "dismissed",
    "no longer applicable": "na", "not applicable": "na", "not_applicable": "na", "n/a": "na", "obsolete": "na",
}
_VERDICT_ALIAS = {"approved": "approve", "lgtm": "approve", "comments": "comment",
                  "request changes": "request_changes", "request-changes": "request_changes",
                  "changes": "request_changes", "changes_requested": "request_changes"}
_PR_KEYS = ("url", "repo", "number", "title", "author", "base", "head", "head_sha", "files", "additions",
            "deletions", "ci", "draft", "previous_sha")

# 문서 리뷰 — 리뷰한 문서(doc) · 종합 의견 · 점검 영역(checks). 검토 항목은 코드 리뷰와 같은 R1, R2…
DOC_KINDS = {"paper": "과학 논문", "report": "보고서", "proposal": "제안서", "thesis": "학위 논문", "other": "기타 문서"}
_DOC_KIND_ALIAS = {
    "논문": "paper", "과학 논문": "paper", "article": "paper", "manuscript": "paper", "journal": "paper",
    "conference": "paper", "보고서": "report", "제안서": "proposal", "학위 논문": "thesis", "학위논문": "thesis",
    "dissertation": "thesis", "기타": "other", "기타 문서": "other",
}
DOC_VERDICTS = ("ready", "minor_revision", "major_revision", "rework")
DOC_VERDICT_LABEL = {"ready": "제출 가능", "minor_revision": "소폭 수정", "major_revision": "대폭 보완",
                     "rework": "다시 작성"}
_DOC_VERDICT_ALIAS = {
    "accept": "ready", "accepted": "ready", "ok": "ready", "제출 가능": "ready",
    "minor": "minor_revision", "minor revision": "minor_revision", "minor-revision": "minor_revision", "소폭 수정": "minor_revision",
    "major": "major_revision", "major revision": "major_revision", "major-revision": "major_revision", "대폭 보완": "major_revision",
    "reject": "rework", "rewrite": "rework", "resubmit": "rework", "다시 작성": "rework",
}
CHECK_RATINGS = ("good", "fair", "poor", "na")
_CHECK_ALIAS = {
    "ok": "good", "pass": "good", "양호": "good", "좋음": "good",
    "partial": "fair", "warn": "fair", "warning": "fair", "보완": "fair", "보완 필요": "fair",
    "bad": "poor", "fail": "poor", "미흡": "poor", "n/a": "na", "none": "na", "해당 없음": "na",
}
_DOC_KEYS = ("title", "kind", "purpose", "audience", "authors", "pages", "words", "format", "language", "source",
             "synopsis")


# 교차 리뷰 — 두 AI 가 따로 리뷰한 뒤 상대의 지적을 확인한 것 (항목의 found · checks · split, 리뷰의 reviewers)
CROSS_VERDICTS = ("valid", "partial", "wrong")
_CROSS_ALIAS = {"타당": "valid", "맞음": "valid", "correct": "valid", "일부만": "partial", "partly": "partial", "틀림": "wrong", "invalid": "wrong", "incorrect": "wrong"}


def _who(x):
    """AI 이름 — 'claude' 와 'Claude' 가 다른 AI 로 세어지지 않게."""
    name = str(x["by"]).strip()
    return {"claude": "Claude", "codex": "Codex", "muse": "Muse"}.get(name.lower(), name)


def _dicts(v, what):
    v = [v] if isinstance(v, dict) else v or []
    if not isinstance(v, list) or not all(isinstance(x, dict) and str(x.get("by") or "").strip() for x in v):
        raise DevTrackError("{} 는 {{\"by\": \"Claude\", …}} 의 목록이어야 합니다".format(what))
    return v


def _norm_cross(raw, fid):
    """항목의 교차 리뷰 칸 — 적은 것만. found: 찾은 AI 와 그때의 번호 · 심각도, checks: 상대의 판정과 근거, split: 반박 뒤에도 갈림."""
    out = {}
    if "found" in raw:
        out["found"] = []
        for x in _dicts(raw["found"], "{} 의 found".format(fid)):
            sev = str(x.get("severity") or "").strip().lower()
            out["found"].append({k: v for k, v in (("by", _who(x)), ("id", str(x.get("id") or "").strip()),
                                                   ("severity", sev if sev in FINDING_SEVERITIES else _SEV_ALIAS.get(sev))) if v})
    if "checks" in raw:
        out["checks"] = []
        for x in _dicts(raw["checks"], "{} 의 checks".format(fid)):
            v = str(x.get("verdict") or "").strip().lower()
            v = v if v in CROSS_VERDICTS else _CROSS_ALIAS.get(v)
            note = str(x.get("note") or "").strip()
            if not v or not note:
                raise DevTrackError("{} 의 checks 에는 verdict ({}) 와 근거 note 가 있어야 합니다".format(fid, " · ".join(CROSS_VERDICTS)))
            out["checks"].append({"by": _who(x), "verdict": v, "note": note})
    if "split" in raw:
        if not isinstance(raw["split"], bool):
            raise DevTrackError("{} 의 split 은 true 또는 false 여야 합니다".format(fid))
        out["split"] = raw["split"]
    return out


def _check_cross(f):
    """합친 뒤의 항목 확인 — 혼자 찾은 지적을 스스로 확인한 것은 교차가 아니고, 틀렸다고 판정된 것이 '수정 필요' 로 남으면 PR 코멘트로 나간다."""
    found, checks = {x["by"] for x in f.get("found") or []}, f.get("checks") or []
    if len(found) == 1 and any(c["by"] in found for c in checks):
        raise DevTrackError("{}: {} 만 찾은 지적은 다른 AI 가 확인해야 합니다 (checks 의 by)".format(f["id"], " · ".join(found)))
    if any(c["verdict"] == "wrong" for c in checks) and f.get("status") in ("open", "commented") and not f.get("split"):
        raise DevTrackError("{}: 틀림으로 판정된 지적입니다 — 받아들였으면 status 를 dismissed 로, 반박 뒤에도 갈렸으면 split 을 true 로 적으세요".format(f["id"]))


def _norm_finding_id(value, fallback):
    s = str(value if value is not None else fallback).strip()
    m = re.match(r"^[A-Za-z]{0,3}\s*-?\s*(\d+)$", s)
    return "R{}".format(int(m.group(1))) if m else (s or "R{}".format(fallback))


def _first(d, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def normalize_finding(raw, n, base=None):
    """review-pr 스킬 JSON 등 다양한 표기를 받아들여 검토 항목 하나로 정리한다.
    base(같은 ID 의 기존 항목)가 있으면 주어진 필드만 덮어쓴다 — 상태만 갱신하는 것도 가능."""
    if not isinstance(raw, dict):
        raw = {"title": str(raw)}
    f = {"id": _norm_finding_id(_first(raw, "id", "number", "num"), n)}
    sev = _first(raw, "severity", "level", "priority")
    if sev is not None:
        sev = str(sev).strip().lower()
        f["severity"] = sev if sev in FINDING_SEVERITIES else _SEV_ALIAS.get(sev, "minor")
    if raw.get("status"):
        st = str(raw["status"]).strip().lower()
        f["status"] = st if st in FINDING_STATUSES else _STATUS_ALIAS.get(st, "open")
    conf = str(raw.get("confidence") or "").strip().lower()
    if conf in ("high", "medium", "low"):
        f["confidence"] = conf
    line = raw.get("line")
    if raw.get("start_line") and line and str(raw["start_line"]) != str(line):
        line = "{}-{}".format(raw["start_line"], line)
    title = _first(raw, "title", "summary", "one_line", "message")
    f.update({
        "title": str(title).strip() if title is not None else None,
        "plain": _first(raw, "plain", "plain_summary", "easy", "simple", "explanation"),
        "file": _first(raw, "file", "path"),
        "line": line,
        "category": _first(raw, "category", "type", "kind"),
        "url": _first(raw, "url", "link", "permalink"),
        "comment_url": raw.get("comment_url"),
        # 문서 리뷰: 위치(쪽 · 절) · 원문 인용 · 수정 제안
        "location": _first(raw, "location", "where") or _doc_location(raw.get("page"), raw.get("section")),
        "quote": _first(raw, "quote", "original", "excerpt"),
        "suggestion": _first(raw, "suggestion", "revised", "fix"),
    })
    merged = {"id": f["id"]}
    merged.update(base or {"severity": "minor", "title": "(제목 없음)", "status": "open"})
    merged.update({k: v for k, v in f.items() if v not in (None, "")})
    merged.update(_norm_cross(raw, f["id"]))
    _check_cross(merged)
    return merged

def _doc_location(page, section):
    bits = []
    if page not in (None, ""):
        bits.append("{}쪽".format(page) if re.match(r"^\d+([-–]\d+)?$", str(page).strip()) else str(page).strip())
    if section not in (None, ""):
        bits.append(str(section).strip())
    return " · ".join(bits) or None


def _norm_doc(raw):
    """문서 리뷰의 문서 정보 — 알려진 키만, 종류(kind)는 DOC_KINDS 로 맞춘다."""
    raw = dict(raw)
    if not raw.get("synopsis"):
        raw["synopsis"] = _first(raw, "abstract", "overview", "summary")
    doc = {k: raw[k] for k in _DOC_KEYS if raw.get(k) not in (None, "", [])}
    if "kind" in doc:
        k = str(doc["kind"]).strip().lower()
        doc["kind"] = k if k in DOC_KINDS else _DOC_KIND_ALIAS.get(k, "other")
    if "source" in doc:
        doc["source"] = normalize_item_id(doc["source"], "F")
    if isinstance(doc.get("authors"), (list, tuple)):
        doc["authors"] = ", ".join(str(a) for a in doc["authors"])
    for k in ("title", "purpose", "audience", "synopsis", "format", "language"):
        if k in doc:
            doc[k] = str(doc[k]).strip()
    return doc


def _norm_checks(raw):
    """점검 영역: [{area, rating, note}] 또는 {영역: rating | {rating, note}} → [{area, rating, note}]"""
    if isinstance(raw, dict):
        raw = [dict(v, area=k) if isinstance(v, dict) else {"area": k, "rating": v} for k, v in raw.items()]
    if not isinstance(raw, list):
        raise DevTrackError("checks 는 목록이어야 합니다 (예: [{\"area\": \"논리\", \"rating\": \"fair\", \"note\": \"...\"}])")
    out = []
    for c in raw:
        if not isinstance(c, dict):
            c = {"area": str(c)}
        area = str(_first(c, "area", "name", "title") or "").strip()
        if not area:
            continue
        r = str(_first(c, "rating", "status", "grade") or "na").strip().lower()
        item = {"area": area, "rating": r if r in CHECK_RATINGS else _CHECK_ALIAS.get(r, "fair")}
        note = _first(c, "note", "comment", "detail")
        if note:
            item["note"] = str(note).strip()
        out.append(item)
    return out


_KIND_EXT = {
    "markdown": ("md", "markdown"),
    "pdf": ("pdf",),
    "docx": ("docx",),
    "image": ("png", "jpg", "jpeg", "gif", "svg", "webp", "bmp"),
    "diff": ("diff", "patch"),
    "latex": ("tex", "bib", "sty", "cls", "bst"),
    "notebook": ("ipynb",),
    "csv": ("csv", "tsv"),
    "html": ("html", "htm"),
    "pptx": ("pptx",),
    "text": ("txt", "log", "out", "err"),
}
CODE_LANG = {
    "py": "python", "js": "javascript", "mjs": "javascript", "ts": "typescript", "jsx": "javascript",
    "tsx": "typescript", "java": "java", "kt": "kotlin", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp",
    "cxx": "cpp", "hpp": "cpp", "cu": "cpp", "hip": "cpp", "f": "fortran", "f90": "fortran",
    "f95": "fortran", "f03": "fortran", "r": "r", "jl": "julia", "m": "matlab", "sh": "bash",
    "bash": "bash", "zsh": "bash", "json": "json", "yaml": "yaml", "yml": "yaml", "toml": "ini",
    "ini": "ini", "cfg": "ini", "css": "css", "scss": "scss", "sql": "sql", "go": "go", "rs": "rust",
    "rb": "ruby", "php": "php", "xml": "xml", "cmake": "cmake", "mk": "makefile", "lua": "lua",
    "swift": "swift", "cs": "csharp", "tex": "latex", "bib": "latex", "sty": "latex", "cls": "latex",
}
_SPECIAL_NAMES = {"makefile": "makefile", "dockerfile": "dockerfile", "cmakelists.txt": "cmake"}


def detect_kind(name):
    base = os.path.basename(name).lower()
    if base in _SPECIAL_NAMES:
        return "code"
    ext = os.path.splitext(base)[1].lstrip(".")
    for kind, exts in _KIND_EXT.items():
        if ext in exts:
            return kind
    if ext in CODE_LANG:
        return "code"
    return "file"


def detect_lang(name):
    base = os.path.basename(name).lower()
    if base in _SPECIAL_NAMES:
        return _SPECIAL_NAMES[base]
    return CODE_LANG.get(os.path.splitext(base)[1].lstrip("."))


def pid_alive(pid):
    """이 컴퓨터에서 해당 프로세스가 살아 있는지 (권한 없는 다른 사용자의 프로세스도 살아 있는 것으로 본다)."""
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError):
        return False
    except OSError:
        return True
    return True


def _pid_started(pid):
    """프로세스가 시작한 때 (Linux 의 /proc, 부팅 뒤 틱) — 끝난 프로세스의 번호를 다른 프로세스가 다시 쓰는 경우를 가린다. 모르면 None."""
    try:
        with open("/proc/{}/stat".format(int(pid))) as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, TypeError, IndexError):
        return None


def _safe_name(name):
    base = os.path.basename(str(name).rstrip("/")) or "file"
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "file"
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)
    return (stem[:100] + ext[:12])


# ---------------------------------------------------------------- 결과물 묶음 (리포트 아래의 연관 결과물)
# 결과물의 parent = 같은 작업의 다른 결과물 ID. 연관 결과물(그림 · 표 · 스크립트 …)은 결과물 목록에 따로 나오지 않고
# 묶은 결과물(리포트) 화면 아래에 나온다 (웹 app.js 의 topArts · artKids). 한 단계만 묶는다.
# 자동으로 묶는 것: 리포트(Markdown · HTML · LaTeX)가 가리키는 파일(그림 · 링크 · `코드 이름` · \includegraphics · \input · .bib)과
# 이름이 같은 PDF 판 (report.md ↔ report.pdf, Word · PowerPoint 도). 같은 분류(결과물 · 시각화)끼리만 — 리뷰 리포트 ·
# 검토할 문서 · 보낸 파일 · 빌드 결과물은 묶지 않는다.
GROUP_CATEGORIES = ("result", "visual")
_REF_DOC_EXT = (".md", ".markdown", ".html", ".htm", ".tex")
_TWIN_DOC_EXT = _REF_DOC_EXT + (".docx", ".pptx")
_MD_LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)")
_MD_DEF_RE = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?([^\s>]+)", re.M)
_HTML_REF_RE = re.compile(r"""\b(?:src|href|data)\s*=\s*["']([^"']+)["']""", re.I)
_CODE_REF_RE = re.compile(r"`([^`\s]+\.[A-Za-z0-9]{1,8})`")
_TEX_FILE_RE = re.compile(r"\\(?:lstinputlisting|verbatiminput|VerbatimInput|inputminted\s*\{[^}]*\})\s*"
                          r"(?:\[[^\]]*\]\s*)?\{([^}]+)\}")
_SCHEME_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|#|//)")
_DOC_READ_MAX = 4 * 1024 * 1024


def _lower_ext(name):
    return os.path.splitext(name or "")[1].lower()


def _lower_stem(name):
    return os.path.splitext(os.path.basename(name or ""))[0].lower()


def file_refs(text, ext, includes=None):
    """문서 글이 가리키는 파일 → (파일 이름 집합, 확장자 없이 부른 이름 집합) — 소문자, 폴더 · ?쿼리 · #앵커는 뗀다.
    ext: 문서의 확장자 (.md · .html · .tex). 다른 사이트 주소(http: · mailto: …)와 문서 안 앵커는 세지 않는다.
    includes: 집합을 주면 원고의 일부로 부르는 파일(LaTeX \\input · \\include · \\subfile)의 이름을 담는다."""
    from urllib.parse import unquote
    names, stems = set(), set()

    def add(ref, default_ext=None, graphic=False):
        ref = (ref or "").strip().split("#")[0].split("?")[0]
        if not ref or _SCHEME_RE.match(ref):
            return
        base = os.path.basename(unquote(ref).replace("\\", "/")).strip().lower()
        if not base or base in (".", ".."):
            return
        if graphic:  # \includegraphics{figs/fig1} · {fig1.pdf} — 확장자는 달라도 같은 그림 (manuscript.find_graphic)
            stems.add(manuscript.graphic_stem(base))
        if _lower_ext(base):
            names.add(base)
        elif default_ext:
            names.add(base + default_ext)
        else:
            stems.add(base)

    text = text or ""
    if ext == ".tex":
        body = manuscript.strip_comments(text)
        for ref in manuscript.graphics(body)[1]:
            add(ref, graphic=True)
        for m in manuscript._INPUT_RE.finditer(body):
            add(m.group(1), default_ext=".tex")
            if includes is not None:
                name = os.path.basename(m.group(1).strip().replace("\\", "/")).lower()
                includes.add(name if _lower_ext(name) else name + ".tex")
        for name in manuscript.bibliographies(body):
            add(name)
        for m in _TEX_FILE_RE.finditer(body):
            add(m.group(1))
        return names, stems
    for m in _HTML_REF_RE.finditer(text):
        add(m.group(1))
    if ext in (".md", ".markdown"):
        for rx in (_MD_LINK_RE, _MD_DEF_RE, _CODE_REF_RE):
            for m in rx.finditer(text):
                add(m.group(1))
    return names, stems


def _file_like(name):
    """파일 이름으로 보이는가 — 결과물로 올리는 형식의 확장자 (그림 · 데이터 · 코드 · 문서)."""
    ext = _lower_ext(name).lstrip(".")
    return bool(ext) and (ext in CODE_LANG or any(ext in exts for exts in _KIND_EXT.values())
                          or "." + ext in manuscript.FIGURE_EXT or ext in ("json", "yaml", "yml", "nc", "h5", "zip"))


def _owns(doc, a, refs):
    """문서 doc 이 결과물 a 를 가리키는가 — 가리키는 파일 이름이거나, doc 과 이름이 같은 PDF 판."""
    n = (a.get("filename") or "").lower()
    if not n:
        return False
    names, stems = refs
    if n in names:
        return True
    stem, ext = os.path.splitext(n)
    if stem in stems and (ext in manuscript.FIGURE_EXT or ext == ".tex"):
        return True
    dn = doc.get("filename") or ""
    return ext == ".pdf" and _lower_ext(dn) in _TWIN_DOC_EXT and stem == _lower_stem(dn) and _lower_ext(dn) != ".pdf"


def norm_artifact_id(value):
    """F-3 · f3 · 3 → F-3"""
    s = str(value or "").strip().upper()
    m = re.match(r"^(?:F-?)?(\d+)$", s)
    if not m:
        raise DevTrackError("결과물 ID 형식이 아닙니다: {} (예: F-3)".format(value),
                            en="Not an artifact ID: {} (e.g. F-3)".format(value))
    return "F-{}".format(int(m.group(1)))


def note_section_filled(text, keys):
    """인계 메모에서 제목에 keys 중 하나가 든 칸(## …)에 글이 있는지 (목록 기호 · 빈 줄만이면 비었음)."""
    inside, filled = False, False
    for line in (text or "").splitlines():
        m = re.match(r"^\s*#{1,6}\s*(.*)$", line)
        if m:
            if inside and filled:
                return True
            head = m.group(1).lower()
            inside = any(k in head for k in keys)
            filled = False
            continue
        if inside and re.sub(r"^[\s\-*+>\d.)]*", "", line).strip():
            filled = True
    return inside and filled


def normalize_task_id(value):
    s = str(value).strip().upper()
    m = re.match(r"^(?:T-?)?(\d+)$", s)
    if not m:
        raise DevTrackError("잘못된 작업 ID: {} (예: T-0001 또는 1)".format(value),
                        en="Invalid task ID: {} (e.g. T-0001 or 1)".format(value))
    return "T-{:04d}".format(int(m.group(1)))


def normalize_item_id(value, prefix):
    s = str(value).strip().upper()
    m = re.match(r"^(?:{}-?)?(\d+)$".format(prefix), s)
    if not m:
        raise DevTrackError("잘못된 ID: {} (예: {}-1 또는 1)".format(value, prefix),
                        en="Invalid ID: {} (e.g. {}-1 or 1)".format(value, prefix))
    return "{}-{}".format(prefix, int(m.group(1)))


def mirror_tree(src, dst):
    """src 를 dst 로 복사 (크기/수정시각이 같은 파일은 건너뜀). 웹에서 읽을 수 있게 권한을 연다."""
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        rel = os.path.relpath(root, src)
        droot = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(droot, exist_ok=True)
        _chmod(droot, 0o755)
        for name in files:
            if name.startswith("."):
                continue
            s = os.path.join(root, name)
            d = os.path.join(droot, name)
            try:
                ss, ds = os.stat(s), os.stat(d)
                if ss.st_size == ds.st_size and int(ss.st_mtime) == int(ds.st_mtime):
                    continue
            except FileNotFoundError:
                pass
            _copy_over(s, d)


def _copy_over(src, dst):
    """src 를 dst 자리에 — 다 복사한 뒤 이름을 바꾼다. 저장 공간이 차거나 읽는 중에 바뀌어도 반쯤 쓴 파일이 보이지 않게."""
    tmp = os.path.join(os.path.dirname(dst), ".tmp-" + uuid.uuid4().hex)
    try:
        shutil.copy2(src, tmp)
        _chmod(tmp, 0o644)
        os.replace(tmp, dst)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


_WEB_REF = re.compile(r'((?:src|href)=")((?:js|css|vendor)/[^"?#]+)(")')


def write_versioned_index(web_root, dest):
    """공개한 index.html 의 화면 파일 주소에 내용 해시(?v=…)를 붙이고, js 모듈끼리의 import 는 import map 으로 같은 주소에 맞춘다.
    정적 웹 서버(Apache 등)는 Cache-Control 을 안 보내는 일이 많아 브라우저가 업데이트 후에도 예전 JS · CSS 를 계속 쓴다
    (devtrack serve 는 no-cache 를 보내므로 web/index.html 은 그대로 둔다). 바뀐 파일만 주소가 바뀌어 새로 받는다."""
    with open(os.path.join(web_root, "index.html"), encoding="utf-8") as fh:
        text = fh.read()
    seen = {}

    def versioned(rel):
        if rel not in seen:
            path = os.path.join(web_root, *rel.split("/"))
            if not os.path.isfile(path):
                seen[rel] = rel
            else:
                with open(path, "rb") as fh:
                    seen[rel] = "{}?v={}".format(rel, hashlib.sha1(fh.read()).hexdigest()[:10])
        return seen[rel]

    text = _WEB_REF.sub(lambda m: m.group(1) + versioned(m.group(2)) + m.group(3), text)
    jsdir = os.path.join(web_root, "js")
    names = sorted(n for n in os.listdir(jsdir) if n.endswith(".js")) if os.path.isdir(jsdir) else []
    at = text.find('<script type="module"')
    if names and at >= 0:  # import map 은 첫 module 스크립트보다 앞에 있어야 한다
        imports = dict(("./js/" + n, "./" + versioned("js/" + n)) for n in names)
        text = '{}<script type="importmap">{}</script>\n  {}'.format(
            text[:at], json.dumps({"imports": imports}, sort_keys=True), text[at:])
    out = os.path.join(dest, "index.html")
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=dest)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, out)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    _chmod(out, 0o644)


def _chmod(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _sync_files(root, want):
    """root 폴더를 want {상대 이름: 원본 경로} 와 똑같이 맞춘다 (크기 · 수정시각이 같은 파일은 그대로, 없는 이름은 지움).
    want 가 비면 폴더를 지운다. DevTrack 이 관리하는 폴더(원고 폴더)에만 쓴다."""
    if not want:
        shutil.rmtree(root, ignore_errors=True)
        return
    for rel, src in want.items():
        dest = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            ss, ds = os.stat(src), os.stat(dest)
            if ss.st_size == ds.st_size and int(ss.st_mtime) == int(ds.st_mtime):
                continue
        except FileNotFoundError:
            pass
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(dest))
        os.close(fd)
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        _chmod(dest, 0o644)
    _prune_tree(root, set(want))


def _prune_tree(root, keep):
    """root 아래에서 keep(상대 이름 집합)에 없는 파일과 빈 폴더를 지우고, 남은 폴더는 웹에서 읽을 수 있게 연다."""
    for d, dirs, files in os.walk(root, topdown=False):
        for name in files:
            rel = os.path.relpath(os.path.join(d, name), root).replace(os.sep, "/")
            if rel not in keep:
                os.remove(os.path.join(d, name))
        if d != root and not os.listdir(d):
            os.rmdir(d)
        else:
            _chmod(d, 0o755)


def same_dir(a, b):
    """두 경로가 같은 폴더인지 — 심볼릭 링크나 다른 이름(~/www → /autofs/…)으로 가리켜도 같으면 True."""
    try:
        return os.path.samefile(a, b)
    except OSError:  # 한쪽이 아직 없음
        return os.path.realpath(a) == os.path.realpath(b)


def _mirror_paper(src_task, dst_task):
    """공개 폴더의 원고 폴더에서 원본에 없는 파일을 지운다 (mirror_tree 는 지우지 않으므로 — 빠진 그림이 남지 않게)."""
    src, dst = os.path.join(src_task, PAPER_DIR), os.path.join(dst_task, PAPER_DIR)
    if same_dir(src, dst) or not os.path.isdir(dst):
        return
    if not os.path.isdir(src):
        shutil.rmtree(dst, ignore_errors=True)
        return
    keep = set()
    for d, _, files in os.walk(src):
        keep |= {os.path.relpath(os.path.join(d, f), src).replace(os.sep, "/") for f in files}
    _prune_tree(dst, keep)


def _paper_dir(ref_dir, gpaths):
    """그림을 둘 원고 폴더 안의 폴더: \\includegraphics 의 폴더 > 첫 \\graphicspath > figures/ (원고 폴더 밖이면 figures/)."""
    for cand in (ref_dir, gpaths[0] if gpaths else ""):
        if cand:
            rel = os.path.normpath(cand).replace(os.sep, "/").strip("/")
            if rel and rel != "." and not rel.startswith("..") and not os.path.isabs(cand):
                return rel
            break
    return PAPER_FIGURES


def _cards_left(t):
    from . import cards as _cards
    return _cards.leftovers(t)


class Store:
    def __init__(self, root, publish_dir=None):
        self.root = os.path.abspath(os.path.expanduser(root))
        self.tasks_dir = os.path.join(self.root, "tasks")
        self.index_path = os.path.join(self.root, "index.json")
        self.publish_dir = os.path.abspath(os.path.expanduser(publish_dir)) if publish_dir else None
        self._undo = []            # 저장하지 못하면 되돌릴 파일 일 (_put_file · _new_version → edit)
        self._paper_dirty = set()  # 원고 · 그림 결과물이 바뀐 작업 — 저장할 때 원고 폴더를 다시 만든다
        self.paper_status = {}     # 이번 실행에서 다시 만든 원고 폴더의 상태 (paper_folder 의 반환값)

    # ------------------------------------------------------------------ 기본 I/O
    def ensure(self):
        os.makedirs(self.tasks_dir, exist_ok=True)
        self._private_dir()
        if not os.path.exists(self.index_path):
            self.rebuild_index()

    def _private_dir(self):
        """.agent (대화 ID · 실행 출력 · 자문 전문)는 나만 — 기록 폴더가 곧 공개 폴더(data/)이고 여럿이 쓰는 컴퓨터일 때가 있다."""
        d = os.path.join(self.root, ".agent")
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            if os.stat(d).st_mode & 0o077:
                os.chmod(d, 0o700)
            if os.path.exists(self.deleted_path) and os.stat(self.deleted_path).st_mode & 0o077:
                os.chmod(self.deleted_path, 0o600)
        except OSError:
            pass

    @contextlib.contextmanager
    def locked(self):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, ".lock"), "a+") as fh:
            got = _flock(fh)
            try:
                yield
            finally:
                if got:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    def _write_json(self, path, obj, mode=0o644, compact=False):
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False, indent=None if compact else 2, separators=(",", ":") if compact else None)
                fh.write("\n")
            _chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def task_dir(self, tid):
        return os.path.join(self.tasks_dir, normalize_task_id(tid))

    def task_ids(self):
        try:
            names = os.listdir(self.tasks_dir)
        except FileNotFoundError:
            return []
        ids = [n for n in names if re.match(r"^T-\d{4,}$", n) and self.has_task(n)]
        return sorted(ids, key=lambda x: int(x[2:]))

    def has_task(self, tid):
        """작업 파일이 있는가. '없다' 는 확실할 때만 — 잠깐의 읽기 오류(NFS)는 있는 것으로 본다 (읽을 때 그 오류가 드러난다)."""
        try:
            os.stat(os.path.join(self.tasks_dir, tid, "task.json"))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            pass
        return True

    def load(self, tid):
        tid = normalize_task_id(tid)
        path = os.path.join(self.tasks_dir, tid, "task.json")
        try:  # exists() 로 먼저 보지 않는다 — NFS 가 잠깐 답하지 않아도 False 라서, 도는 일이 '삭제됨' 으로 멈췄다
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            pass
        gone = next((d for d in self.deleted_tasks() if d.get("id") == tid), None)
        if gone:
            raise TaskMissing("{} ({}) 은(는) 삭제된 작업입니다".format(tid, gone.get("title") or ""),
                              en="{} ({}) was deleted".format(tid, gone.get("title") or ""), deleted=True)
        raise TaskMissing("작업을 찾을 수 없습니다: {}".format(tid), en="Task not found: {}".format(tid))

    def all_tasks(self, strict=False):
        """작업 전부. 읽지 못한 작업은 알리고 뺀다 — strict 면 잠깐의 읽기 오류(OSError)는 올린다 (빠진 채로 색인을 쓰지 않게)."""
        out = []
        for tid in self.task_ids():
            try:
                out.append(self.load(tid))
            except TaskMissing:  # 목록을 읽은 뒤 지워짐
                continue
            except (ValueError, OSError) as e:
                if strict and isinstance(e, OSError):
                    raise
                sys.stderr.write("[devtrack] {} 읽기 실패: {}\n".format(tid, e))
        return out

    def _save(self, task):
        task["updated_at"] = now()
        self._write_json(os.path.join(self.tasks_dir, task["id"], "task.json"), task)
        self._undo = []  # 여기부터는 기록된 것 — 아래가 실패해도 되돌리지 않는다
        self._after_save(task)

    def _after_save(self, task=None):
        """기록한 뒤의 일 — 색인(index.json) · 원고 폴더 · 공개 사본. 기록은 이미 저장됐으므로 실패해도 오류로 올리지 않는다:
        부른 쪽(AI · 우편함)이 실패로 알고 같은 것을 다시 기록하면 둘이 된다 (할당량이 찬 2026-12-21 에 겪음)."""
        try:
            self.rebuild_index()
            if task and task["id"] in self._paper_dirty:
                self._paper_dirty.discard(task["id"])
                self._refresh_papers(task)
        except OSError as e:
            sys.stderr.write("[devtrack] ⚠ 기록은 저장했지만 웹 요약(index.json)을 고치지 못했습니다: {} — 다시 기록하지 마세요. "
                             "저장 공간 확인: devtrack doctor\n".format(e.strerror or e))
            try:
                os.utime(self.index_path)  # 공간이 없어도 됨 — 기다리는 프로세스(change_token)는 새 입력을 알아챈다
            except OSError:
                pass
        self._sync_publish(task["id"] if task else None)

    @contextlib.contextmanager
    def edit(self, tid):
        tid = normalize_task_id(tid)
        with self.locked():
            task = self.load(tid)
            was = task.get("status")
            self._undo = []
            try:
                yield task
                self._save(task)
            except BaseException:
                self._roll_back()
                raise
        if task.get("card_of") and task["status"] in ("done", "cancelled"):  # 다른 작업이 카드로 맡긴 작업 — 그쪽에 알린다
            self.settle_card_task(task["card_of"]["task"], task["card_of"]["card"])
        if task["status"] != was and task["status"] in ("done", "cancelled"):
            self._review_pair_ended(task)

    def _roll_back(self):
        """저장하지 못한 변경이 결과물 폴더에 한 일(새 파일 · 버전 이름 바꾸기)을 거꾸로 되돌린다."""
        undo, self._undo = self._undo, []
        for f in reversed(undo):
            try:
                f()
            except OSError:
                pass

    def _put_file(self, dest, src=None, text=None, old=None):
        """src(또는 글)를 dest 에 — 임시 파일에 다 쓴 뒤 이름을 바꾼다. old: 지금 dest 를 옮겨 둘 이름(이전 버전).
        반쯤 쓴 파일이 남지 않고, 기록을 저장하지 못하면 edit 이 전 상태로 되돌린다."""
        d = os.path.dirname(dest)
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, ".tmp-" + uuid.uuid4().hex)
        try:
            if src:
                shutil.copyfile(src, tmp)
            else:
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(text)
            _chmod(tmp, 0o644)
            if old and os.path.exists(dest):
                os.replace(dest, old)
                self._undo.append(lambda: os.replace(old, dest))
            os.replace(tmp, dest)
            if not old:
                self._undo.append(lambda: os.unlink(dest))
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    @staticmethod
    def _next(task, prefix):
        seq = task.setdefault("seq", {})
        seq[prefix] = seq.get(prefix, 0) + 1
        return "{}-{}".format(prefix, seq[prefix])

    def _log(self, task, message, kind="info", author=None, detail=None, ref=None, meta=None):
        # 영어 작업: DevTrack 의 자동 기록 문구를 영어로 (사용자 · AI 가 쓴 글은 그대로 — 사용자 기록은 '새 작업 지시' 만)
        if (kind != "agent" and (kind != "user" or message == "사용자가 새 작업을 지시했습니다")
                and _lang.task_lang(task) == "en"):
            message, detail = _lang.en_log(message), _lang.en_detail(detail)
        entry = {
            "id": self._next(task, "L"),
            "ts": now(),
            "kind": kind if kind in LOG_KINDS else "info",
            "author": author or task.get("agent") or "agent",
            "message": message,
        }
        if detail:
            entry["detail"] = detail
        if ref:
            entry["ref"] = ref
        if meta:
            entry["meta"] = meta
        if entry["author"] == USER and kind == "user":
            entry["ack"] = False
        task.setdefault("log", []).append(entry)
        return entry

    @staticmethod
    def _find(items, item_id, what):  # what: 결과물 · 문제 · 승인 요청 (영어는 FIND_WHAT_EN)
        for it in items:
            if it.get("id") == item_id:
                return it
        raise DevTrackError("{}을(를) 찾을 수 없습니다: {}".format(what, item_id),
                            en="{} not found: {}".format(FIND_WHAT_EN.get(what, what), item_id))

    # ------------------------------------------------------------------ 작업
    def create_task(self, title, instruction="", type="code", agent="Claude", repo=None, branch=None,
                    repo_url=None, tags=None, priority="normal", status="in_progress", created_by=None,
                    plan=None, related=None, model=None, effort=None, review=None, lang=None, dedicated=False, card=None,
                    orchestrate=False, sent=None, mail=None, blind=False):
        """orchestrate: 감독 모드 — 담당 AI 가 감독이 되어 일을 나눌지 정하고 카드로 맡긴다 (규칙: devtrack rules orchestrate).
        card: 다른 작업의 카드로 맡기는 작업 {"task": 맡기는 작업, "spec": start_card 의 spec} (devtrack delegate --as-task). 카드 번호 배정 ·
        카드 추가 · 이 작업 만들기를 한 잠금에서 하고 지시는 카드에서 만든다. 작업의 card_of 가 카드를 가리키고, 끝나면 그 카드도 끝난다.
        review: 끝나면 다른 AI 에게 리뷰받기 {"reviewer", "rounds", "model", "effort"} (review_request 가 쓴다).
        lang: 작업 언어 ko · en — 없으면 제목 · 지시의 언어 (AI 의 기록 · 결과물과 자동 기록 문구가 따른다).
        dedicated: 전용 대화로 진행 (맡을 대화는 그 대화가 devtrack start --dedicated 로 정함).
        sent: 지시와 함께 보낸 파일 {"files", "issue", "text": (작업, 결과물 목록 → 링크를 결과물 번호로 바꾼 지시)} (GitHub 우편함) — 작업과 같은 저장으로
        올린다. 그래서 파일이 빠진 작업이 남거나 AI 가 링크만 있는 지시를 먼저 보는 일이 없다. mail: 우편함이 이 지시에 붙인 이름 (mail_done).
        blind: 읽지 못한 작업이 있어도 만든다 (오래 읽지 못해 망가진 것으로 볼 때 — 아니면 MailUnsure)."""
        agent = check_agent_name(agent or "Claude")
        if type not in TASK_TYPES:
            raise DevTrackError("알 수 없는 작업 유형: {} ({})".format(type, ", ".join(TASK_TYPES)),
                                en="Unknown task type: {} ({})".format(type, ", ".join(TASK_TYPES)))
        if status not in STATUSES:
            raise DevTrackError("알 수 없는 상태: {}".format(status), en="Unknown status: {}".format(status))
        if priority not in PRIORITIES:
            raise DevTrackError("우선순위는 {} 중 하나여야 합니다".format(", ".join(PRIORITIES)),
                                en="Priority must be one of {}".format(", ".join(PRIORITIES)))
        if orchestrate:
            check_supervisor(agent)
        model, effort = models.normalize_model(model), models.normalize_effort(effort)
        models.check_effort(agent, model, effort)
        review_plan = None
        if review and review.get("reviewer"):
            review_plan = _norm_review_plan(review, type)
        repo_info = _repo_info(repo, branch, repo_url)
        self.ensure()
        with self.locked():
            if mail:
                self._check_new_mail(mail, blind)
            used = [int(i[2:]) for i in self.task_ids()]
            used += [int(d["id"][2:]) for d in self.deleted_tasks() if re.match(r"^T-\d+$", d.get("id", ""))]
            tid = "T-{:04d}".format(max(used, default=0) + 1)
            related = self._check_related(related, tid)
            card_of = None
            if card:
                from . import cards as _cards
                parent = self.load(card["task"])
                self._card_room(parent, running_ok=False)
                self._card_budget(parent, card["spec"]["budget"])
                spec = dict(card["spec"], id=self._new_card_id(parent, card["spec"].get("id")), task=tid)
                card_of, instruction = {"task": parent["id"], "card": spec["id"]}, _cards.task_text(parent, spec)
            ts = now()
            task = {
                "id": tid,
                "title": title.strip(),
                "type": type,
                "status": status,
                "priority": priority,
                "agent": agent or "Claude",
                "instruction": instruction or "",
                "lang": _lang.norm(lang) or _lang.detect("{} {}".format(title, instruction or "")),
                "repo": repo_info,
                "progress": 0,
                "current_step": "",
                "plan": [{"text": p, "done": False} for p in (plan or [])],
                "tags": list(tags or []),
                "related": related,
                "model": model,  # 이 작업을 처리할 AI 모델 · 추론 강도 (None = 어떤 모델이든)
                "effort": effort,
                "created_by": created_by or agent or "Claude",
                "created_at": ts,
                "updated_at": ts,
                "log": [],
                "issues": [],
                "artifacts": [],
                "approvals": [],
                "seq": {},
            }
            if review_plan:  # 끝나면 이 AI 에게 리뷰받는다 (devtrack review-request)
                task["review_loop"] = dict(review_plan, state="planned", history=[])
            if dedicated:
                task["dedicated"] = {"wanted": True, "at": ts, "by": created_by or task["agent"]}
            if orchestrate:
                task["orchestrate"] = True
            if card_of:
                task["card_of"] = card_of
            os.makedirs(os.path.join(self.tasks_dir, tid), exist_ok=True)
            if created_by == USER:
                self._log(task, "사용자가 새 작업을 지시했습니다", kind="user", author=USER)
                task["log"][-1]["ack"] = True  # 지시 자체는 queued 상태로 전달됨
            elif status == "queued" and created_by and (card_of or agent_key(created_by) != agent_key(task["agent"])):
                # 다른 AI 가 맡긴 작업 (예: 리뷰 요청) — 맡은 AI 의 받은 편지함에 새 작업으로 간다
                self._log(task, "{} 이(가) {} 에게 맡긴 작업입니다".format(created_by, task["agent"]), kind="info",
                          author=created_by)
            else:
                self._log(task, "작업을 시작했습니다", kind="status", author=task["agent"], meta={"to": status})
            if plan:
                self._log(task, "작업 계획 수립 ({}단계)".format(len(plan)), kind="step", author=task["agent"])
            if related:
                self._log(task, "관련 작업 연결: " + self._related_label(related), kind="info",
                          author=created_by or task["agent"])
            if dedicated:
                self._log(task, "전용 대화로 진행하기로 함", kind="info", author=created_by or task["agent"])
            if orchestrate:
                self._log(task, "감독 모드로 진행하기로 함", kind="info", author=created_by or task["agent"])
            if mail:
                task["mail"] = mail
            if card:
                self._save_card_task(parent, task, spec, created_by)
                return task
            self._undo = []
            try:
                if sent:
                    arts = self._take_sent(task, sent["files"], sent.get("issue"))
                    task["instruction"] = sent["text"](task, arts)
                    if arts:
                        task["sent_files"] = [a["id"] for a in arts]
                self._save(task)
            except BaseException:
                self._roll_back()
                raise
        return task

    def _check_new_mail(self, mail, blind):
        """이 지시로 만든 작업이 이미 있으면 MailRecorded. 읽지 못한 작업이 바로 그 작업일 수 있으므로 건너뛰지 않는다 (건너뛰었더니 이슈 하나가 작업 둘이 됐다)."""
        lost = []
        for tid in self.task_ids():
            try:
                if self.load(tid).get("mail") == mail:
                    raise MailRecorded(tid)
            except TaskMissing as e:
                lost += [] if e.deleted else [tid]
            except (ValueError, OSError):
                lost.append(tid)
        if lost and not blind:
            raise MailUnsure(", ".join(lost[:5]))

    def mail_done(self, tid, mail):
        """작업 tid 에 우편함의 지시 mail(이슈 · 댓글마다 다른 이름)이 이미 기록됐는지. 기록과 같은 저장에 이름을 적으므로 이것만 보면 된다."""
        try:
            return _has_mail(self.load(tid), mail)
        except TaskMissing as e:
            if e.deleted:
                return False
            raise

    def mailed_files(self, tid):
        """우편함의 폴더에서 이 작업에 이미 넣은 파일의 이름들 (fetch_folder 가 붙인 mail)."""
        return {m for a in self.load(tid).get("artifacts", []) for m in a.get("mail") or []}

    def _save_card_task(self, parent, task, spec, author):
        """카드를 먼저, 그 카드로 맡기는 작업을 나중에 저장한다 — 카드 없는 작업이 상대 AI 에게 가지 않게. 실패하면 둘 다 되돌리고,
        되돌리지도 못했으면(끊김 등) 작업 없는 카드만 남아 settle_card_task 가 실패로 닫는다."""
        before = copy.deepcopy(parent)
        self._add_card(parent, spec, author)
        try:
            self._save(parent)
            self._save(task)
        except BaseException:
            try:
                path = os.path.join(self.tasks_dir, task["id"], "task.json")  # 방금 만들던 작업
                if os.path.exists(path):
                    os.unlink(path)
                self._save(before)
            except OSError:
                pass
            raise

    def _check_related(self, ids, self_id=None):
        out = []
        for r in ids or []:
            rid = normalize_task_id(r)
            if rid == self_id:
                raise DevTrackError("작업을 자기 자신과 연결할 수 없습니다: {}".format(rid),
                                    en="A task cannot be linked to itself: {}".format(rid))
            if not self.has_task(rid):
                raise DevTrackError("연결할 작업을 찾을 수 없습니다: {}".format(rid), en="Task to link not found: {}".format(rid))
            if rid not in out:
                out.append(rid)
        return out

    def _related_label(self, ids):
        parts = []
        for rid in ids:
            try:
                parts.append("{} {}".format(rid, self.load(rid)["title"]))
            except (DevTrackError, ValueError, OSError):
                parts.append(rid)
        return ", ".join(parts)

    def link_tasks(self, tid, others, unlink=False, author=None):
        """작업 간 연결 (예: 데이터 분석 → 그 결과를 쓰는 논문 작업). 화면에서는 양방향으로 표시된다."""
        tid = normalize_task_id(tid)
        ids = self._check_related(others, tid)
        with self.edit(tid) as t:
            rel = t.setdefault("related", [])
            changed = []
            for rid in ids:
                if unlink and rid in rel:
                    rel.remove(rid)
                    changed.append(rid)
                elif not unlink and rid not in rel:
                    rel.append(rid)
                    changed.append(rid)
            if changed:
                self._log(t, ("관련 작업 연결 해제: " if unlink else "관련 작업 연결: ") + self._related_label(changed),
                          kind="info", author=author)
                self._paper_dirty.add(tid)  # 연결된 작업의 그림도 원고 폴더에 쓰이므로 다시 만든다
        for rid in changed if unlink else []:  # 연결을 푼 논문 작업은 그쪽 그림이 빠지도록
            try:
                if self.load(rid).get("type") in PAPER_TYPES:
                    self.rebuild_paper(rid)
            except (DevTrackError, OSError, ValueError):
                pass
        return rel

    def _set_status(self, t, status, author, detail=None):
        old = t["status"]
        t["status"] = status
        if status == "done":
            t["progress"] = 100
            t["current_step"] = ""
            t["completed_at"] = now()
        self._log(t, "상태 변경: {} → {}".format(STATUSES.get(old, old), STATUSES[status]),
                  kind="status", author=author, meta={"from": old, "to": status}, detail=detail)

    def update_task(self, tid, status=None, progress=None, step=None, message=None, title=None,
                    author=None, kind="info", claim=None, take=False, claim_queued_only=False):
        """claim: 이 이름의 AI 가 작업을 맡는다 (담당이 다른 AI 면 take=True 일 때만 가져옴).
        claim_queued_only: 아직 '대기' 인 작업일 때만 담당을 확인한다 (step 으로 시작하는 경우)."""
        with self.edit(tid) as t:
            if claim and (t["status"] == "queued" or not claim_queued_only):
                self._claim(t, claim, take)
            if title:
                t["title"] = title
            if status:
                if status not in STATUSES:
                    raise DevTrackError("알 수 없는 상태: {} ({})".format(status, ", ".join(STATUSES)))
                old = t["status"]
                busy = [c["id"] for c in t.get("cards") or [] if c["status"] in ("queued", "running")]
                if status == "done" and busy:
                    raise DevTrackError("아직 끝나지 않은 카드가 있습니다: {} — 끝나기를 기다리거나 devtrack cards {} <카드> --stop 으로 멈춘 뒤 "
                                        "완료하세요".format(", ".join(busy), t["id"]),
                                        en="Some cards have not finished: {} — wait, or stop them with devtrack cards {} <card> --stop "
                                           "first".format(", ".join(busy), t["id"]))
                if old != status and status == "cancelled":
                    self._apply_cancel(t, message or "", author)
                    message = None
                elif old != status:
                    self._set_status(t, status, author, detail=message)
                    message = None
            if progress is not None and not (step and t["status"] == "done"):  # 끝난 작업에 남긴 단계는 기록만 — '완료 · 40%' 가 되지 않게
                t["progress"] = max(0, min(100, int(progress)))
            if step:
                if t["status"] != "done":
                    t["current_step"] = step
                self._log(t, step, kind="step", author=author, meta={"progress": t.get("progress")})
            if message:
                self._log(t, message, kind=kind, author=author)
            return t

    def set_model(self, tid, model=None, effort=None, author=None):
        """작업을 처리할 AI 모델 · 추론 강도를 정한다 (둘 다 None 이면 지정 해제). 바뀐 경우만 기록한다."""
        model, effort = models.normalize_model(model), models.normalize_effort(effort)
        with self.edit(tid) as t:
            old = models.task_spec(t)
            models.check_effort(t.get("agent"), model, effort)
            if old != (model, effort):
                t["model"], t["effort"] = model, effort
                label = models.spec_label(model, effort)
                self._log(t, "모델 지정: " + label if label else "모델 지정 해제 — 어떤 모델이든 처리", kind="info",
                          author=author, meta={"model": model, "effort": effort,
                                               "from": {"model": old[0], "effort": old[1]}})
            return t

    def set_lang(self, tid, lang, author=None):
        """작업 언어(기록 · 화면에 남는 글)를 바꾼다."""
        code = _lang.norm(lang)
        if not code:
            raise DevTrackError("알 수 없는 언어: {} (ko · en)".format(lang), en="Unknown language: {} (ko, en)".format(lang))
        with self.edit(tid) as t:
            if _lang.task_lang(t) != code or not t.get("lang"):
                t["lang"] = code
                self._log(t, "작업 언어: " + _lang.LANGS[code], kind="info", author=author, meta={"lang": code})
            return t

    def set_repo(self, tid, path, author=None):
        """작업의 대상 저장소를 정한다 (웹 · 우편함에서 경로 없이 지시한 작업 — 없으면 리뷰 · 커밋을 요청할 수 없다)."""
        info = _repo_info(path)
        if not os.path.isdir(info["path"]):
            raise DevTrackError("폴더가 없습니다: {}".format(info["path"]), en="No such folder: {}".format(info["path"]))
        with self.edit(tid) as t:
            if t.get("repo") != info:
                t["repo"] = info
                self._log(t, "대상 저장소: " + info["path"], kind="info", author=author)
            return t

    def _claim(self, t, agent, take=False):
        cur = t.get("agent")
        if agent_key(cur) == agent_key(agent):
            return
        if t.get("orchestrate"):
            check_supervisor(agent)
        if is_unassigned(cur):
            t["agent"] = agent
            self._log(t, "{} 이(가) 작업을 맡았습니다".format(agent), kind="info", author=agent,
                      meta={"agent": agent})
            return
        if not take:
            raise DevTrackError("{0} 은(는) {1} 에게 배정된 작업입니다 — {1} 이(가) 처리합니다. "
                                "대신 맡으려면: devtrack start {0} --take".format(t["id"], cur))
        self._hand_over(t, agent, agent)

    # ------------------------------------------------------------------ 담당 AI 바꾸기 · 전용 대화
    def set_agent(self, tid, agent, author=None):
        """담당 AI 를 바꾼다 (사용자 — 웹 · devtrack assign). 다른 대화가 전용으로 맡고 있었으면 그 묶임은 풀고
        '전용 대화 대기' 로 둔다 — 새 담당 AI 의 대화가 다시 맡는다."""
        agent = check_agent_name(agent)
        with self.edit(tid) as t:
            cur = t.get("agent") or "누구나"
            if agent_key(cur) == agent_key(agent):
                return t
            if t.get("orchestrate"):
                check_supervisor(agent)
            if models.fits(agent, t.get("model")):
                models.check_effort(agent, t.get("model"), t.get("effort"))
            self._hand_over(t, agent, author)
            return t

    def _hand_over(self, t, agent, author):
        """담당 AI 를 바꾸고, 앞 담당의 것(그 AI 만 아는 모델 · 전용으로 맡은 대화)을 뗀다."""
        cur = t.get("agent") or "누구나"
        t["agent"] = agent
        self._log(t, "담당 AI 변경: {} → {}".format(cur, agent), kind="info", author=author,
                  meta={"agent": agent, "from": cur})
        if t.get("model") and not models.fits(agent, t["model"]):
            old = models.task_spec(t)
            t["model"] = t["effort"] = None
            self._log(t, "모델 지정 해제 — 어떤 모델이든 처리", kind="info", author=author,
                      meta={"model": None, "effort": None, "from": {"model": old[0], "effort": old[1]}})
        d = t.get("dedicated") or {}
        if d.get("key"):
            t["dedicated"] = {"wanted": True, "at": now(), "by": author}
            self._log(t, "전용 대화 묶임 해제 (담당 AI 변경) — 새 담당 AI 의 대화가 맡습니다", kind="info", author=author)

    def set_dedicated(self, tid, on=True, key=None, agent=None, take=False, author=None):
        """전용 대화 켜기 · 끄기.
        on=False: 해제 — 다시 담당 AI 의 어느 대화 · 실행기든 받는다.
        key 없음: 사용자가 전용 대화로 하기로 함 (이미 맡은 대화가 있으면 그대로).
        key: 그 대화(session_key)가 맡는다. 다른 대화가 맡고 있으면 take=True 일 때만 옮긴다.
        한 대화는 한 작업만 전용으로 맡는다."""
        if on and key:
            other = self.session_dedication(key)
            if other and other["id"] != normalize_task_id(tid):
                raise DevTrackError("이 대화는 이미 {} ({}) 전용입니다 — 한 대화는 한 작업만 맡습니다. 새 대화에서 시작하거나, "
                                    "사용자가 원하면 먼저 devtrack dedicate {} --off".format(other["id"], other["title"],
                                                                                         other["id"]),
                                    en="This conversation is already dedicated to {} ({}) — one conversation takes one task. "
                                       "Start in a new conversation, or first run devtrack dedicate {} --off if the user wants "
                                       "it".format(other["id"], other["title"], other["id"]))
        with self.edit(tid) as t:
            d = t.get("dedicated") or {}
            if not on:
                if t.pop("dedicated", None):
                    self._log(t, "전용 대화 해제", kind="info", author=author)
                return t
            if t.get("status") == "done":
                raise DevTrackError("{} 은(는) 완료된 작업입니다 — 전용 대화로 묶을 수 없습니다".format(t["id"]),
                                    en="{} is done — it cannot be put in a dedicated conversation".format(t["id"]))
            if not key:
                if not (d.get("key") or d.get("wanted")):
                    t["dedicated"] = {"wanted": True, "at": now(), "by": author}
                    self._log(t, "전용 대화로 진행하기로 함", kind="info", author=author)
                return t
            if d.get("key") == key:
                return t
            if d.get("key") and not take:
                raise DevTrackError("{0} 은(는) 다른 대화({1})가 전용으로 맡은 작업입니다 — 사용자가 이 대화로 옮기라고 했을 때만 "
                                    "devtrack dedicate {0} --take".format(t["id"], d.get("agent") or "AI"),
                                    en="{0} is dedicated to another conversation ({1}) — move it here with devtrack dedicate "
                                       "{0} --take only when the user asks".format(t["id"], d.get("agent") or "AI"))
            t["dedicated"] = {"key": key, "agent": agent or author, "at": now(), "by": author}
            self._log(t, "전용 대화를 다른 대화로 옮김 ({})".format(agent or author) if d.get("key") else
                      "전용 대화: {} 의 대화가 맡음".format(agent or author), kind="info", author=author,
                      meta={"dedicated": agent or author})
            return t

    def session_dedication(self, key):
        """이 대화(session_key)가 전용으로 맡은, 아직 완료되지 않은 작업 (없으면 None)."""
        if not key:
            return None
        for t in self.all_tasks():
            d = dedication(t)
            if d and d.get("key") == key:
                return t
        return None

    # ------------------------------------------------------------------ 취소 / 삭제
    @property
    def deleted_path(self):
        # 점(.)으로 시작하므로 publish / 웹 서버에서 제외된다
        return os.path.join(self.root, ".deleted.json")

    def deleted_tasks(self):
        try:
            with open(self.deleted_path, encoding="utf-8") as fh:
                return json.load(fh).get("deleted", [])
        except (OSError, ValueError):
            return []

    def routing_tasks(self):
        """선택표 변경을 묻고 정한 기록을 볼 작업: 지금 작업 + 지운 작업이 삭제 기록에 남긴 요청 (record.left_behind)."""
        tasks = self.all_tasks()
        live = {t["id"] for t in tasks}  # 삭제가 도중에 끊겨 아직 남은 작업은 그 작업의 것이 맞다
        return tasks + [{"id": d["id"], "approvals": d["routing"]} for d in self.deleted_tasks() if d.get("routing") and d["id"] not in live]

    @staticmethod
    def _withdraw_pending(t, author, comment):
        """결정을 기다리던 승인 요청을 철회한다 (작업을 취소하거나 완료로 처리할 때). 철회한 ID 목록을 돌려준다."""
        withdrawn = []
        for ap in t.get("approvals", []):
            if ap["status"] == "pending":
                ap.update({"status": "withdrawn", "decided_at": now(), "decided_by": author,
                           "comment": comment, "agent_ack": True})
                withdrawn.append(ap["id"])
        return withdrawn

    def _apply_cancel(self, t, reason, author):
        old = t["status"]
        withdrawn = self._withdraw_pending(t, author, "작업 취소로 철회")
        t["status"] = "cancelled"
        t["cancelled"] = {"at": now(), "by": author, "reason": reason, "was": old,
                          "agent_ack": author != USER}  # 사용자가 취소하면 에이전트에게 알린다
        msg = "작업 취소" + (": " + reason if reason else "")
        if withdrawn:
            msg += " (승인 요청 {} 철회)".format(", ".join(withdrawn))
        self._log(t, msg, kind="status", author=author,
                  meta={"from": old, "to": "cancelled", "withdrawn": withdrawn})

    def cancel_task(self, tid, reason="", author=None):
        with self.edit(tid) as t:
            if t["status"] == "cancelled":
                raise DevTrackError("이미 취소된 작업입니다: {}".format(t["id"]), en="The task is already cancelled: {}".format(t["id"]))
            self._apply_cancel(t, (reason or "").strip(), author)
            return t

    def resume_task(self, tid, note="", author=None):
        """취소한 작업을 다시 시작한다 → '대기'. 담당 AI 는 inbox 에서 [재개] 로 받아 (watch · inbox --wait 도 깨어남)
        devtrack start 로 시작하고 지난 기록 · 인계 메모에 이어서 한다. 철회된 승인 요청은 그대로 둔다 (필요하면 다시 요청)."""
        with self.edit(tid) as t:
            if t["status"] != "cancelled":
                raise DevTrackError("{} 은(는) 취소된 작업이 아닙니다 (지금: {}) — 재개는 취소한 작업만 합니다".format(
                    t["id"], STATUSES.get(t["status"], t["status"])),
                    en="{} is not cancelled (now: {}) — only a cancelled task can be resumed".format(
                        t["id"], t["status"].replace("_", " ")))
            note = (note or "").strip()
            c = t.pop("cancelled", None) or {}
            t["status"] = "queued"
            t["current_step"] = ""
            t["resumed"] = {"at": now(), "by": author, "note": note, "cancelled": c}
            self._log(t, "작업 재개" + (": " + note if note else ""), kind="status", author=author,
                      meta={"from": "cancelled", "to": "queued"})
            return t

    def complete_task(self, tid, note="", author=None, by_user=False):
        """끝나지 않은 작업이라도 사용자가 완료로 처리한다. 결정을 기다리던 승인 요청은 철회하고, 사용자가 웹에서
        처리하면 담당 AI 에게 멈추라고 알린다 (받은 편지함 · 훅 · watch — 취소와 같은 방식). 아직 '대기' 였어도 알린다:
        AI 가 막 가져가 시작하기 직전일 수 있다.
        by_user: 사용자의 요청을 AI 가 대신 기록하는 경우 (정적 모드의 '[DevTrack 작업 완료]' 메시지) — 이미 아는 AI 가
        기록하므로 따로 알리지 않는다."""
        with self.edit(tid) as t:
            old = t["status"]
            if old == "done":
                raise DevTrackError("이미 완료된 작업입니다: {}".format(t["id"]), en="The task is already done: {}".format(t["id"]))
            note = (note or "").strip()
            withdrawn = self._withdraw_pending(t, author, "작업 완료 처리로 철회")
            t["status"] = "done"
            t["progress"] = 100
            t["current_step"] = ""
            t["completed_at"] = now()
            user = author == USER or by_user
            t["completed"] = {"at": t["completed_at"], "by": author, "by_user": user, "note": note, "was": old,
                              "agent_ack": author != USER}
            msg = ("사용자가 완료로 처리" if user else "완료 처리") + (": " + note if note else "")
            if withdrawn:
                msg += " (승인 요청 {} 철회)".format(", ".join(withdrawn))
            self._log(t, msg, kind="status", author=author,
                      meta={"from": old, "to": "done", "withdrawn": withdrawn, "by_user": user})
            return t

    def delete_task(self, tid, author=None):
        """작업과 결과물 파일을 완전히 지운다 (되돌릴 수 없음). 다른 작업의 연결도 정리한다. 선택표 변경을 묻고 정한 것만 삭제 기록에 남긴다."""
        from . import record
        tid = normalize_task_id(tid)
        touched = []
        with self.locked():
            t = self.load(tid)
            for other in self.all_tasks():
                if other["id"] != tid and tid in (other.get("related") or []):
                    other["related"] = [r for r in other["related"] if r != tid]
                    self._log(other, "관련 작업 {} 이(가) 삭제되어 연결을 해제했습니다".format(tid), kind="info",
                              author=author)
                    other["updated_at"] = now()
                    self._write_json(os.path.join(self.tasks_dir, other["id"], "task.json"), other)
                    touched.append(other["id"])
            items = [d for d in self.deleted_tasks() if d.get("id") != tid]
            items.append({"id": tid, "title": t["title"], "type": t["type"], "agent": t.get("agent"),
                          "status": t["status"], "at": now(), "by": author, "ack": author != USER,
                          "dedicated": _dedicated_brief(t, keep_done=True)})  # 맡고 있던 대화가 알림을 받게
            left = record.left_behind(t)
            if left:
                items[-1]["routing"] = left
            self._write_json(self.deleted_path, {"deleted": items}, mode=0o600)  # 지우기 전에 — 도중에 끊겨도 결정과 쓴 번호가 남게
            # NFS 는 누가 열어 둔 파일을 .nfs… 로 남겨 폴더를 못 지울 때가 있다 — task.json 만 없으면 지운 것이다 (남은 폴더는 다음 삭제 때 치움)
            try:
                os.unlink(os.path.join(self.task_dir(tid), "task.json"))
            except FileNotFoundError:
                pass
            shutil.rmtree(self.task_dir(tid), ignore_errors=True)
            for d in items:  # 전에 다 지우지 못한 폴더
                if not self.has_task(d["id"]):
                    shutil.rmtree(self.task_dir(d["id"]), ignore_errors=True)
            # 실행 출력(devtrack run) — 아직 돌던 실행기는 작업이 없어진 것을 보고 명령을 멈춘 뒤 끝난다
            shutil.rmtree(os.path.join(self.root, ".agent", "runs", tid), ignore_errors=True)
            shutil.rmtree(os.path.join(self.root, ".agent", "asks", tid), ignore_errors=True)
            shutil.rmtree(os.path.join(self.root, ".agent", "cards", tid), ignore_errors=True)
            self._after_save()
        if self.publish_dir and not self.publish_is_root():
            shutil.rmtree(os.path.join(self.publish_dir, "data", "tasks", tid), ignore_errors=True)
            for oid in touched:
                self._sync_publish(oid)
            self._sync_publish()
        if t.get("card_of"):
            self.settle_card_task(t["card_of"]["task"], t["card_of"]["card"])
        self._review_pair_ended(t, deleted=True, author=author)
        return {"id": tid, "title": t["title"], "artifacts": len(t.get("artifacts", [])), "unlinked": touched}

    def add_log(self, tid, message, kind="info", detail=None, author=None, meta=None):
        with self.edit(tid) as t:
            return self._log(t, message, kind=kind, author=author, detail=detail, meta=meta)

    # ------------------------------------------------------------------ 인계 메모
    def note_path(self, tid, prev=False):
        return os.path.join(self.tasks_dir, normalize_task_id(tid), NOTE_PREV if prev else NOTE_FILE)

    def read_note(self, tid):
        try:
            with open(self.note_path(tid), encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def note_template(self, tid):
        t = self.load(tid)
        repo = t.get("repo") or {}
        base = "기준: {} · ".format(now()[:10])
        if repo.get("path"):
            base += "저장소 {}{} @<커밋> · ".format(repo["path"], " ({})".format(repo["branch"]) if repo.get("branch") else "")
        base += "데이터 <경로 · 버전>"
        lines = ["# {} 인계 메모 — {}".format(t["id"], t["title"]), base, ""]
        for sec in NOTE_SECTIONS + ((PLAN_SECTION[1] + " (묶음 · 맡길 일 · 맡길 AI 와 까닭 · 완료 기준 · 선후 관계)",) if t.get("orchestrate") else ()):
            lines += ["## " + sec, "- ", ""]
        return "\n".join(lines)

    def set_note(self, tid, text, author=None, run=None):
        """인계 메모를 쓴다 (빈 글이면 지운다). 바로 전 판은 notes.prev.md 로 남긴다. → (task, 전 판을 쓴 사람)."""
        text = (text or "").replace("\r\n", "\n").strip()
        if len(text) > NOTE_MAX:
            raise DevTrackError("인계 메모가 너무 깁니다 ({:,}자, 최대 {:,}자) — 결론 · 위치 · 명령 위주로 줄이고, 긴 내용은 "
                                "리포트 결과물로 올린 뒤 메모에는 그 ID 를 적으세요".format(len(text), NOTE_MAX),
                                en="The handoff note is too long ({:,} characters, at most {:,}) — keep it to conclusions, "
                                   "locations and commands, and put long content in a report artifact and give its ID in "
                                   "the note".format(len(text), NOTE_MAX))
        with self.edit(tid) as t:
            _check_run(t, run)
            path = self.note_path(tid)
            old = t.get("note") or {}
            if os.path.exists(path):
                shutil.copy2(path, self.note_path(tid, prev=True))
            if text:
                fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text + "\n")
                _chmod(tmp, 0o644)
                os.replace(tmp, path)
                t["note"] = {"updated_at": now(), "by": author or t.get("agent") or "agent", "chars": len(text),
                             "version": int(old.get("version") or 0) + 1}
                self._log(t, "{}인계 메모를 {} ({:,}자)".format("사용자가 " if author == USER else "",
                                                          "고쳤습니다" if old else "남겼습니다", len(text)),
                          author=author, meta={"note_version": t["note"]["version"]})
            else:
                if os.path.exists(path):
                    os.remove(path)
                t["note"] = None
                self._log(t, "인계 메모를 지웠습니다", author=author)
        if not text and self.publish_dir and not self.publish_is_root():  # 동기화는 지운 파일을 따라 지우지 않는다
            try:
                os.remove(os.path.join(self.publish_dir, "data", "tasks", t["id"], NOTE_FILE))
            except OSError:
                pass
        return t, old.get("by")

    def note_handoff_gaps(self, t):
        """새 대화로 넘기기 전(watch --fresh) 인계 메모에 빠진 것 — 빈 목록이면 메모만 읽고 이어 가도 된다.
        메모가 없거나, 메모를 쓴 뒤 AI 의 기록이 쌓였거나(사용자 · 다른 AI 의 메시지 · 실행기 기록 · 카드 게시판에 그대로 보이는
        카드 · 묶음 기록은 빼고), '결정 · 사용자 지시' · '주의할 점' (감독 모드는 '카드 계획' 도) 칸이 비었으면 그 이유들."""
        n = t.get("note") or {}
        text = self.read_note(t["id"]) if n.get("updated_at") else None
        if not text:
            return ["메모 없음"]
        gaps = []
        after = [e for e in self._after_note(t) if e.get("kind") not in ("user", "agent")
                 and not set(e.get("meta") or {}) & {"note_version", "fresh", "runner", "card", "wave"}]
        if after:
            gaps.append("메모 뒤 기록 {}건".format(len(after)))
        for keys, label in HANDOFF_SECTIONS + ((PLAN_SECTION,) if t.get("orchestrate") else ()):
            if not note_section_filled(text, keys):
                gaps.append("'{}' 칸 비어 있음".format(label))
        return gaps

    # ------------------------------------------------------------------ 새 대화 (devtrack watch --fresh)
    def set_fresh(self, tid, on=True, author=None, log=True, only=None):
        """실행기(devtrack watch)가 이 작업의 다음 입력을 이전 대화 대신 새 대화로 시작하게 한다 (인계 메모부터 읽음).
        실행기가 새 대화를 열면 푼다 (log=False, only: 그 대화가 쓴 예약 — 새 대화가 도는 동안 다시 한 예약은 남긴다). 대기 모드 · VS Code 대화에는 상관없다 — 새 채팅을 열면 된다."""
        with self.edit(tid) as t:
            had = t.get("fresh")
            if isinstance(only, dict) and had != only:
                return t
            if on:
                t["fresh"] = {"id": os.urandom(6).hex(), "at": now(), "by": author or t.get("agent") or "agent"}
                if log and not had:
                    self._log(t, "다음 입력부터 새 대화로 시작합니다 — 실행기(devtrack watch)가 이전 대화를 이어 가지 않고 "
                                 "인계 메모부터 읽는 대화를 엽니다", author=author, meta={"fresh": True})
            elif had:
                t.pop("fresh", None)
                if log:
                    self._log(t, "새 대화 예약을 취소했습니다 — 다음 입력도 이전 대화로 이어 갑니다", author=author,
                              meta={"fresh": False})
            return t

    def runner_agents(self, tid):
        """이 작업을 이어 가던 실행기 대화가 있는 AI 들 (.agent/watch-sessions-<AI>.json)."""
        tid = normalize_task_id(tid)
        out = []
        for path in sorted(glob.glob(os.path.join(self.root, ".agent", "watch-sessions-*.json"))):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                info = (data.get("tasks") or {}).get(tid)
                if isinstance(info, dict) and info.get("id"):
                    out.append(data.get("agent") or os.path.basename(path)[len("watch-sessions-"):-5])
            except (OSError, ValueError, AttributeError):
                continue
        return out

    @staticmethod
    def _after_note(t):
        """지금 메모를 쓴 뒤의 기록 — 메모 저장 기록(meta note_version) 다음부터. 시각은 초 단위라 메모와 같은 초에 남긴
        기록도 세려고 순서로 본다 (저장 기록이 없는 예전 메모만 시각으로)."""
        n = t.get("note") or {}
        log = t.get("log", [])
        for i in range(len(log) - 1, -1, -1):
            if (log[i].get("meta") or {}).get("note_version") == n.get("version"):
                return log[i + 1:]
        return [e for e in log if e.get("ts", "") > n.get("updated_at", "")]

    def note_stale(self, t):
        """메모를 쓴 뒤 쌓인 기록 수 (메모가 없으면 None)."""
        n = t.get("note") or {}
        if not n.get("updated_at"):
            return None
        return sum(1 for e in self._after_note(t) if not (e.get("meta") or {}).get("note_version"))

    def add_user_comment(self, tid, message, artifact=None, sent=None, mail=None):
        """사용자 메시지 (사용자 → 담당 AI). artifact: 이 메시지가 가리키는 결과물 (결과물 화면의 수정 요청 · 추가 지시) —
        결과물은 새 버전이 올라와도 ID 가 같으므로 ref 로 남겨 두면 그 결과물의 기록으로 이어진다.
        sent: 함께 보낸 파일 {"files", "issue", "text": (작업, 결과물 목록 → 링크를 결과물 번호로 바꾼 글)} (GitHub 우편함) — 메시지와 같은 저장으로 올리고,
        받은 편지함에 파일 경로가 붙는다. mail: 우편함이 이 메시지에 붙인 이름 (mail_done)."""
        if not sent and not (message or "").strip():
            raise DevTrackError("메시지가 비어 있습니다", en="The message is empty")
        with self.edit(tid) as t:
            if mail and _has_mail(t, mail):
                raise MailRecorded(t["id"])
            art = self._find(t.get("artifacts", []), normalize_item_id(artifact, "F"), "결과물") if artifact else None
            meta = {"mail": mail} if mail else {}
            if sent:
                arts = self._take_sent(t, sent["files"], sent.get("issue"))
                message = sent["text"](t, arts)
                if arts:
                    meta["attachments"] = [a["id"] for a in arts]
            if art:
                meta.update(artifact=art["id"], artifact_title=art.get("title"), version=art.get("version", 1))
            return self._log(t, message.strip(), kind="user", author=USER, ref=art["id"] if art else None, meta=meta or None)

    def _take_sent(self, t, files, issue=None, author=USER):
        """사용자가 보낸 파일(GitHub 우편함)을 '보낸 파일' 결과물(분류 source, sent)로 작업 t 에 넣는다 (저장은 부른 쪽) → 결과물 목록 —
        files([{"path": 내려받은 파일, "filename": 이름}])와 같은 차례 · 같은 수: 부른 쪽이 짝을 지어 글 속 링크를 바꾼다."""
        arts = []
        for f in files:
            used = {a["id"] for a in arts}  # 한 번에 보낸 이름이 같은 두 파일(a/plot.png · b/plot.png)은 서로 다른 결과물로
            old = next((a for a in reversed(t.get("artifacts", []))
                        if a.get("sent") and a.get("filename") == f["filename"] and a.get("path") and a["id"] not in used), None)
            if old:  # 같은 이름을 다시 보내면 그 보낸 파일의 새 버전 (고친 원고를 다시 올린 경우)
                a = self._new_version(t, old, f["path"], author=author, log=False)
                if a.get("unchanged"):
                    arts.append(old)
                    if f.get("mail"):
                        old.setdefault("mail", []).append(f["mail"])
                    continue
                self._log(t, "보낸 파일 새 버전 (v{}): {}".format(a["version"], a["title"]), kind="artifact", author=author,
                          ref=a["id"], meta={"category": "source", "kind": a["kind"], "sent": True, "version": a["version"]})
            else:
                a = self._add_artifact(t, path=f["path"], filename=f["filename"], category="source", author=author,
                                       extra={"sent": {"via": "github", "issue": issue}}, log=False)
                self._log(t, "보낸 파일: {}".format(a["title"]), kind="artifact", author=author, ref=a["id"],
                          meta={"category": "source", "kind": a["kind"], "sent": True})
            arts.append(a)
            if f.get("mail"):  # 폴더에서 온 파일의 이름 (mailed_files)
                a.setdefault("mail", []).append(f["mail"])
        return arts

    def _sent_list(self, t, ids):
        """받은 편지함에 붙일 보낸 파일 (ID · 이름 · 파일 경로 · 종류)."""
        out = []
        for fid in ids or []:
            a = next((x for x in t.get("artifacts", []) if x.get("id") == fid), None)
            if a:
                out.append({"id": fid, "filename": a.get("filename"), "kind": a.get("kind"),
                            "file": self._artifact_file(t["id"], a)})
        return out

    # ------------------------------------------------------------------ AI 끼리 메시지 · 리뷰 반복
    def _agent_message(self, t, message, author, meta=None, kind_label=None):
        """작업 t 의 담당 AI 에게 다른 AI 의 메시지를 남긴다 (받은 편지함의 [AI 메시지])."""
        e = self._log(t, message, kind="agent", author=author, meta=dict(meta or {}, to=t.get("agent")))
        e["ack"] = False
        return e

    def send_agent_message(self, tid, message, author=None):
        """다른 AI 가 맡은 작업에 메시지를 보낸다 — 그 AI 가 처리한다 (사용자 지시가 아님)."""
        if not message or not message.strip():
            raise DevTrackError("메시지가 비어 있습니다", en="The message is empty")
        with self.edit(tid) as t:
            if t["status"] == "cancelled":
                raise DevTrackError("취소된 작업입니다: {}".format(t["id"]))
            if author and agent_key(author) == agent_key(t.get("agent")):
                raise DevTrackError("{} 은(는) {} 이(가) 맡은 작업입니다 — 다른 AI 가 맡은 작업에 보내세요".format(
                    t["id"], t.get("agent")))
            return self._agent_message(t, message.strip(), author)

    def review_request(self, tid, reviewer=None, rounds=None, model=None, effort=None, note="", files=None,
                       author=None, same_session=False, doc=None, venue=None, response=None):
        """개발 작업의 지금 변경(빌드 결과물 제외)을 다른 AI 에게 리뷰받는다. 첫 차례에는 리뷰 작업을 만들어 리뷰어에게 맡기고,
        다음 차례에는 같은 리뷰 작업에 [AI 메시지] 로 다시 요청한다 (리뷰어는 같은 대화로 이어 감).
        차례마다 전체 diff 와, 두 번째부터는 지난 차례 이후 바뀐 부분 diff 를 리뷰 작업의 결과물로 붙인다.
        리뷰어는 같은 AI · 같은 모델이어도 되지만, 리뷰는 개발한 대화와 다른 대화가 한다 (cli 의 _own_review).
        same_session: 개발한 대화가 리뷰해도 됨 (사용자가 그렇게 하라고 한 경우만).
        논문 작업(REVIEW_DOC_TYPES)이나 doc(원고 파일)을 준 작업은 문서 모드 — 저널 심사위원 관점의 심사 (_doc_review_request)."""
        tid = normalize_task_id(tid)
        t = self.load(tid)
        loop = dict(t.get("review_loop") or {})
        plan = {k: loop.get(k) for k in ("reviewer", "rounds", "model", "effort", "doc", "venue")}
        if reviewer and plan["reviewer"] and agent_key(reviewer) != agent_key(plan["reviewer"]):
            plan["model"] = plan["effort"] = None  # 앞 리뷰어에게 고른 모델 — 새 리뷰어의 것이 아니다
        for k, v in (("reviewer", reviewer), ("rounds", rounds), ("model", model), ("effort", effort), ("doc", doc),
                     ("venue", venue)):
            if v not in (None, ""):
                plan[k] = v
        if not plan.get("reviewer"):
            raise DevTrackError("리뷰어 AI 를 정하세요 (예: devtrack review-request {} --reviewer Codex)".format(tid))
        plan = _norm_review_plan(plan, t.get("type"))
        same_session = bool(same_session or loop.get("same_session"))
        history = list(loop.get("history") or [])
        if history and not history[-1].get("verdict"):
            if self._review_open(history[-1].get("task")):
                raise DevTrackError("{}차 리뷰를 기다리는 중입니다 ({}) — 결과는 [AI 메시지] 로 옵니다".format(
                    history[-1]["round"], history[-1].get("task")))
            history.pop()  # 리뷰 작업이 취소 · 삭제되어 결과가 올 수 없다 — 그 차례를 다시 요청한다
        used = len(history) - int(loop.get("cycle_start") or 0)  # 커밋이 반영되면 횟수를 새로 센다
        if used >= plan["rounds"]:
            raise DevTrackError("리뷰를 {}번 모두 받았습니다 — 남은 지적과 함께 사용자에게 결정을 요청하세요 "
                                "(devtrack request {} \"…\"). 사용자가 더 받으라고 하면 --rounds 로 늘립니다".format(
                                    plan["rounds"], tid))
        if plan["kind"] == "doc":
            return self._doc_review_request(t, loop, plan, history, note, author, same_session, response)
        repo = (t.get("repo") or {}).get("path")
        if not repo:
            raise DevTrackError("{} 에 저장소 경로가 없습니다 — 코드 리뷰는 저장소가 있는 작업만 받을 수 있습니다 "
                                "(정하기: devtrack status {} --repo <경로> · 논문 · 문서는 --doc <원고 파일>)".format(tid, tid))
        repo = gitops.require_repo(repo)
        files = list(files or loop.get("files") or [])
        changes = gitops.capture_changes(repo, files)
        if not changes["diff"].strip():
            raise DevTrackError("리뷰할 변경이 없습니다: {}{}".format(repo, " (모두 뺀 파일: {})".format(
                gitops.excluded_text(changes["excluded"])) if changes["excluded"] else ""))
        tree = gitops.snapshot_tree(repo, changes["paths"])
        prev = history[-1] if history else None
        if prev and prev.get("tree") == tree:
            raise DevTrackError("{}차 리뷰 이후 바뀐 코드가 없습니다 — 지적을 고친 뒤 다시 요청하세요".format(prev["round"]))
        since = gitops.diff_trees(repo, prev["tree"], tree) if prev and gitops.has_object(repo, prev.get("tree")) else None
        n = len(history) + 1
        stat = gitops.diffstat(changes["diff"])
        who = author or t.get("agent")
        rtid = loop.get("task")
        created = not self._review_alive(rtid)
        en = _lang.task_lang(t) == "en"
        if created:
            rt = self.create_task(("{} review: {}" if en else "{} 리뷰: {}").format(tid, t["title"]), type="review",
                                  agent=plan["reviewer"],
                                  lang=_lang.task_lang(t),
                                  repo=repo, status="queued", related=[tid], model=plan["model"],
                                  effort=plan["effort"], created_by=who,
                                  instruction=_review_instruction(t, plan, n, note))
            rtid = rt["id"]
        with self.edit(rtid) as r:
            r["review_of"] = {"task": tid, "title": t["title"], "agent": t.get("agent"), "model": t.get("model"),
                              "effort": t.get("effort"), "same_session": same_session}
            self._reopen_review(r, plan, n, who)
            art = self._add_artifact(r, text=changes["diff"], filename="round{}.diff".format(n), kind="diff",
                                     title=("Round {} changes to review ({})" if en else "{}차 리뷰할 변경 ({})").format(n, tid),
                                     category="source", author=who,
                                     description=("Left out of the diff: " if en else "diff 에서 뺀 파일: ")
                                     + gitops.excluded_text(changes["excluded"], en=en) if changes["excluded"] else None)
            since_art = None
            if since and since.strip():
                since_art = self._add_artifact(r, text=since, filename="round{}-since-{}.diff".format(n, n - 1), kind="diff",
                                               title=("Round {}: changes since the last review" if en
                                                      else "{}차: 지난 리뷰 이후 바뀐 부분").format(n),
                                               category="source", author=who)
            if created:  # 지시에 리뷰 작업 ID 를 넣는다 (아직 아무도 시작하지 않은 대기 작업)
                r["instruction"] = _review_instruction(t, plan, n, note, rtid)
            if not created:
                msg = ("Review round {} requested ({} — {}): revised changes {}{} · {} file(s) +{} −{}{}" if en else
                       "{}차 리뷰 요청 ({} — {}): 수정한 변경 {}{} · 파일 {}개 +{} −{}{}").format(
                    n, tid, t.get("agent"), art["id"],
                    ((" (changes since the last review: {})" if en else " (지난 리뷰 이후 바뀐 부분 {})").format(since_art["id"])
                     if since_art else ""),
                    stat["files"], stat["additions"], stat["deletions"],
                    " — " + note.strip() if note and note.strip() else "")
                self._agent_message(r, msg, who, meta={"review_request": {
                    "round": n, "task": tid, "diff": art["id"], "since": since_art["id"] if since_art else None}})
        with self.edit(tid) as t:
            loop = dict(t.get("review_loop") or {})
            loop.update(plan)
            loop.update(task=rtid, state="reviewing", round=n, files=files, same_session=same_session)
            entry = {"round": n, "task": rtid, "requested_at": now(), "requested_by": who, "diff": art["id"],
                     "since": since_art["id"] if since_art else None, "stat": stat, "excluded": changes["excluded"],
                     "tree": tree, "verdict": None}
            loop["history"] = history + [entry]
            t["review_loop"] = loop
            self._log(t, "{}차 리뷰 요청 → {}{} ({}) · 파일 {}개 +{} −{}".format(
                n, plan["reviewer"], " · " + models.spec_label(plan["model"], plan["effort"])
                if plan["model"] or plan["effort"] else "", rtid, stat["files"], stat["additions"], stat["deletions"]),
                kind="info", author=who, ref=rtid,
                detail=("Left out of the diff: " if en else "diff 에서 뺀 파일: ")
                + gitops.excluded_text(changes["excluded"], limit=20, en=en) if changes["excluded"] else None)
        return dict(entry, rounds=plan["rounds"], reviewer=plan["reviewer"], created=created)

    def _review_task(self, t, plan, n, who, rtype, title, instruction, repo=None):
        """이 개발 작업의 리뷰 작업 — 살아 있으면 그대로, 없거나 취소됐으면 새로 만든다 → (ID, 새로 만들었는지)."""
        rtid = (t.get("review_loop") or {}).get("task")
        if self._review_alive(rtid):
            return rtid, False
        rt = self.create_task(title, type=rtype, agent=plan["reviewer"], repo=repo, status="queued", related=[t["id"]],
                              lang=_lang.task_lang(t),
                              model=plan["model"], effort=plan["effort"], created_by=who, instruction=instruction)
        return rt["id"], True

    def _review_alive(self, rtid):
        """다음 차례를 같은 리뷰 작업에 이어 요청할 수 있는지 (지웠거나 취소했으면 새로 만든다)."""
        try:
            return bool(rtid) and self.load(rtid).get("status") != "cancelled"
        except TaskMissing:
            return False

    def _review_open(self, rtid):
        """이 리뷰 작업에서 아직 결과가 올 수 있는지."""
        try:
            return bool(rtid) and self.load(rtid).get("status") not in ("cancelled", "done")
        except TaskMissing:
            return False

    def _reopen_review(self, r, plan, n, who):
        """리뷰 작업 r 을 이번 차례에 맞춘다: 리뷰어가 바뀌었으면 담당도, 모델 · 차례 번호, 끝나 있었으면 다시 진행 중으로."""
        if agent_key(r.get("agent")) != agent_key(plan["reviewer"]):
            self._hand_over(r, plan["reviewer"], who)
        r["model"], r["effort"] = plan["model"], plan["effort"]
        r["review_round"] = n
        if r["status"] in ("done", "blocked", "changes_requested"):
            old = r["status"]
            r["status"] = "in_progress"
            self._log(r, "상태 변경: {} → {}".format(STATUSES.get(old, old), STATUSES["in_progress"]),
                      kind="status", author=who, meta={"from": old, "to": "in_progress"})

    def _review_pair_ended(self, t, deleted=False, author=None):
        """작업 t 가 끝나거나 지워진 뒤 — 리뷰로 이어진 짝도 정리한다. 하나만 남으면 AI 가 오지 않을 것을 기다린다.
        개발 작업이 끝남: 리뷰 작업도 마친다 (리뷰하던 중이면 취소 — 리뷰어 AI 가 멈춘다).
        리뷰 작업이 판정 없이 끝남: 그 차례를 거두고 개발 AI 에게 알린다."""
        author = author or (t.get("cancelled") or t.get("completed") or {}).get("by") or t.get("agent")
        loop, dev = t.get("review_loop") or {}, (t.get("review_of") or {}).get("task")
        waiting = lambda h: bool(h) and not h[-1].get("verdict")
        try:
            if loop.get("task") and self._review_open(loop["task"]):
                why = ("{} was {}" if _lang.task_lang(t) == "en" else "개발 작업 {} 이(가) {}").format(
                    t["id"], {"en": ("deleted", "cancelled", "completed"), "ko": ("삭제됨", "취소됨", "완료됨")}[
                        "en" if _lang.task_lang(t) == "en" else "ko"][0 if deleted else 1 if t["status"] == "cancelled" else 2])
                with self.edit(loop["task"]) as r:
                    if waiting(loop.get("history")):
                        self._apply_cancel(r, why, author)
                        r["cancelled"]["agent_ack"] = False  # 리뷰하던 AI 가 멈추게
                    else:
                        old = r["status"]
                        r.update(status="done", progress=100, current_step="", completed_at=now())
                        self._log(r, "상태 변경: {} → {}".format(STATUSES.get(old, old), STATUSES["done"]), kind="status",
                                  author=author, detail=why, meta={"from": old, "to": "done"})
            if dev:
                d = self.load(dev)
                last = ((d.get("review_loop") or {}).get("history") or [{}])[-1]
                sent = any(x.get("round") == last.get("round") for x in t.get("review_rounds") or [])  # review-done 이 마치는 중
                if d["status"] in ("done", "cancelled") or last.get("task") != t["id"] or last.get("verdict") or sent:
                    return
                with self.edit(dev) as d:
                    loop = d["review_loop"]
                    if not waiting(loop.get("history")):
                        return
                    n = loop["history"].pop()["round"]
                    loop["state"] = "changes" if loop["history"] else "planned"
                    en = _lang.task_lang(d) == "en"
                    how = (("deleted", "cancelled", "closed") if en else ("삭제됨", "취소됨", "판정 없이 끝남"))[
                        0 if deleted else 1 if t["status"] == "cancelled" else 2]
                    self._agent_message(d, (
                        "Review round {0} will not arrive: review task {1} was {2}. If the review is still needed, run devtrack "
                        "review-request {3} again; if the user stopped it on purpose, ask the user how to go on (devtrack request)."
                        if en else
                        "{0}차 리뷰 결과는 오지 않습니다: 리뷰 작업 {1} 이(가) {2}. 리뷰가 아직 필요하면 devtrack review-request {3} 로 "
                        "다시 요청하고, 사용자가 일부러 멈춘 것이면 어떻게 할지 사용자에게 물으세요 (devtrack request).").format(
                            n, t["id"], how, d["id"]), author)
        except TaskMissing:  # 짝도 이미 지워짐
            pass

    def _snapshot_path(self, rtid, n):
        # 점(.)으로 시작하는 폴더는 publish · 웹에서 빠진다 — 차례 사이 diff 를 만드는 데만 쓴다
        return os.path.join(self.tasks_dir, rtid, ".snapshots", "round{}.json".format(n))

    def _doc_review_request(self, t, loop, plan, history, note, author, same_session, response):
        """논문 · 문서 원고를 저널 심사위원 관점으로 심사받는다. 차례마다 원고(PDF · 원문)를, 두 번째부터는 지난 심사 이후
        바뀐 부분과 저자의 답변서(response to reviewers)를 리뷰 작업에 붙인다."""
        tid = t["id"]
        if not plan.get("doc"):
            raise DevTrackError("심사할 원고 파일을 정하세요 (예: devtrack review-request {} --doc paper/main.tex)".format(tid))
        path = _doc_path(t, plan["doc"])
        plan = dict(plan, doc=path)  # 상대 경로는 확인한 절대 경로로 남긴다 (다른 폴더에서 실행해도 같은 원고)
        snap = manuscript.snapshot(path)
        if not snap["files"] and not snap["pdf"]:
            raise DevTrackError("원고에 글이 없습니다: {}".format(path))
        dig = manuscript.digest(snap)
        prev = history[-1] if history else None
        if prev and prev.get("digest") == dig:
            raise DevTrackError("{}차 심사 이후 원고가 바뀌지 않았습니다 — 지적을 반영한 뒤 다시 요청하세요".format(prev["round"]))
        if prev and not response:
            raise DevTrackError("2차 심사부터는 답변서(response to reviewers)가 필요합니다 — 지적(R1, R2…)마다 어떻게 고쳤는지, "
                                "고치지 않았다면 그 이유를 적은 파일을 --response 로 주세요")
        if response and not os.path.isfile(os.path.expanduser(response)):
            raise DevTrackError("답변서 파일을 찾을 수 없습니다: {}".format(response))
        answered = None
        if prev and response:  # 지난 차례의 열린 항목(질문 · 요청)마다 답이 있어야 심사 · 답변 기록이 빠짐없이 남는다
            answered = sorted((k for k, v in response_sections(_read_response(response))[1].items() if v),
                              key=lambda x: int(x[1:]))
            missing = [i for i in prev.get("open") or [] if i not in answered]
            if missing:
                raise DevTrackError(
                    "답변서에 {}차 심사의 항목 {} 에 대한 답이 없습니다 — 항목마다 '## R1 — 제목' 처럼 항목 ID 로 제목을 달고, "
                    "질문에는 답을, 요청에는 어떻게 고쳤는지(고치지 않았다면 그 이유)를 적어 주세요".format(
                        prev["round"], " · ".join(missing)))
        n = len(history) + 1
        who = author or t.get("agent")
        figs = snap.get("figures") or {}
        fig_sha = dict((k, v["sha"]) for k, v in figs.items())
        en = _lang.task_lang(t) == "en"
        rtid, created = self._review_task(t, plan, n, who, "docreview",
                                          ("{} journal review: {}" if en else "{} 심사: {}").format(tid, t["title"]),
                                          _doc_review_instruction(t, plan, n, note, path, figures=len(figs)))
        prev_files, prev_figs = None, {}
        if prev:
            try:
                with open(self._snapshot_path(prev.get("task") or rtid, prev["round"]), encoding="utf-8") as fh:
                    prev_snap = json.load(fh)
                prev_files, prev_figs = prev_snap.get("files"), prev_snap.get("figures") or {}
            except (OSError, ValueError):
                prev_files = None
        figchg = manuscript.figure_changes(prev_figs, fig_sha) if prev else None
        since = manuscript.diff(prev_files, snap["files"]) if prev_files is not None else None
        stat = gitops.diffstat(since) if since else None
        ext = {"latex": ".tex", "word": ".md", "pdf": ".txt"}.get(snap["kind"], os.path.splitext(snap["main"])[1] or ".txt")
        with self.edit(rtid) as r:
            r["review_of"] = {"task": tid, "title": t["title"], "agent": t.get("agent"), "model": t.get("model"),
                              "effort": t.get("effort"), "same_session": same_session, "kind": "doc",
                              "venue": plan.get("venue"), "doc": path}
            self._reopen_review(r, plan, n, who)
            ids = {}
            if snap["kind"] in ("word", "pdf") or snap["pdf"]:
                src = snap["pdf"] if snap["kind"] != "word" else snap["source"]
                ids["file"] = self._add_artifact(r, path=src, title=("Round {} manuscript ({})" if en else "{}차 원고 ({})").format(
                    n, "Word" if snap["kind"] == "word" else "PDF"), category="source", author=who)["id"]
            if snap["files"]:
                latex = snap["kind"] == "latex"
                ids["text"] = self._add_artifact(
                    r, text=manuscript.combined_text(snap), filename="round{}-manuscript{}".format(n, ext),
                    title=("Round {} manuscript source{}" if en else "{}차 원고 원문{}").format(n, (
                        (" ({} LaTeX files)" if en else " (LaTeX 파일 {}개)").format(len(snap["files"])) if latex else "")),
                    category="source", author=who)["id"]
            if since and since.strip():
                ids["since"] = self._add_artifact(r, text=since, filename="round{}-since-{}.diff".format(n, n - 1), kind="diff",
                                                  title=("Round {}: changes since the last review" if en
                                                         else "{}차: 지난 심사 이후 바뀐 부분").format(n),
                                                  category="source", author=who)["id"]
            if response:
                ids["response"] = self._add_artifact(r, path=os.path.expanduser(response),
                                                     title=("Round {} response to reviewers" if en
                                                            else "{}차 답변서 (response to reviewers)").format(n),
                                                     category="source", author=who)["id"]
            if figs:
                ids["figures"] = self._attach_figures(r, figs, n, who, en=en)
            rv = dict(r.get("review") or {})
            rv["doc"] = dict(rv.get("doc") or {}, **_norm_doc({
                "title": t["title"], "kind": "paper" if t.get("type") == "paper" else "other",
                "purpose": (("Submission to {} — review from a journal referee's perspective" if en
                             else "{} 투고 — 저널 심사위원 관점의 심사").format(plan["venue"]) if plan.get("venue")
                            else "Journal submission — referee's review" if en else "저널 투고 — 심사위원 관점의 심사"),
                "audience": "Journal referees and editors" if en else "저널 심사위원 · 편집자",
                "source": ids.get("file") or ids.get("text")}))
            r["review"] = rv
            if created:
                r["instruction"] = _doc_review_instruction(t, plan, n, note, path, rtid, figures=len(figs),
                                                           art_dir=os.path.join(self.tasks_dir, rtid, "artifacts"))
            else:
                parts = [("revised manuscript " if en else "고친 원고 ") + (ids.get("file") or ids.get("text"))]
                if ids.get("since"):
                    parts.append(("changes since the last review {} (+{} −{})" if en else "지난 심사 이후 바뀐 부분 {} (+{} −{})")
                                 .format(ids["since"], stat["additions"], stat["deletions"]))
                if ids.get("response"):
                    parts.append(("response " if en else "답변서 ") + ids["response"])
                if figs:
                    parts.append(_figure_change_label(len(figs), figchg, en=en))
                msg = ("Journal review round {} requested ({} — {}): {}{}" if en else "{}차 심사 요청 ({} — {}): {}{}").format(
                    n, tid, t.get("agent"), " · ".join(parts), " — " + note.strip() if note and note.strip() else "")
                self._agent_message(r, msg, who, meta={"review_request": dict(ids, round=n, task=tid)})
        self._write_json(self._snapshot_path(rtid, n), {"round": n, "source": path, "kind": snap["kind"],
                                                        "files": snap["files"], "figures": fig_sha})
        with self.edit(tid) as t:
            loop = dict(t.get("review_loop") or {})
            loop.update(plan)
            loop.update(task=rtid, state="reviewing", round=n, same_session=same_session)
            entry = {"round": n, "task": rtid, "requested_at": now(), "requested_by": who, "diff": ids.get("file") or ids.get("text"),
                     "manuscript": ids.get("text"), "file": ids.get("file"), "since": ids.get("since"),
                     "response": ids.get("response"), "stat": stat, "digest": dig, "verdict": None}
            if figs or snap.get("missing_figures"):
                entry["figures"] = dict(figchg or {}, count=len(figs), missing=snap.get("missing_figures") or [])
            if answered is not None:
                entry["answered"] = answered
            loop["history"] = history + [entry]
            t["review_loop"] = loop
            self._log(t, "{}차 심사 요청 → {}{} ({}) · 원고 {}".format(
                n, plan["reviewer"], " · " + models.spec_label(plan["model"], plan["effort"])
                if plan["model"] or plan["effort"] else "", rtid, os.path.basename(path)),
                kind="info", author=who, ref=rtid)
            rec = self._save_review_record(t, who)
            if rec:
                entry["record"] = rec["id"]
        return dict(entry, rounds=plan["rounds"], reviewer=plan["reviewer"], created=created, kind="doc",
                    excluded=[], stat=stat or {"files": len(snap["files"]), "additions": 0, "deletions": 0})

    def _attach_figures(self, r, figs, n, who, en=False):
        """심사 작업에 원고 그림을 붙인다 — 그림마다 결과물 하나(figure = 원고 폴더 기준 이름), 바뀐 그림은 새 버전."""
        have = dict((a["figure"], a) for a in r.get("artifacts", []) if a.get("figure"))
        out, added, changed = [], 0, 0
        for rel in sorted(figs):
            a = have.get(rel)
            if a:
                if not self._new_version(r, a, figs[rel]["path"], author=who, log=False).get("unchanged"):
                    changed += 1
            else:
                a = self._add_artifact(r, path=figs[rel]["path"], filename=os.path.basename(rel),
                                       title=("Figure: {}" if en else "그림: {}").format(rel), category="source", author=who,
                                       extra={"figure": rel}, log=False)
                added += 1
            out.append(a["id"])
        if added or changed:
            self._log(r, "{}차 원고 그림 {}개 (새로 붙임 {} · 바뀜 {})".format(n, len(out), added, changed),
                      kind="artifact", author=who, meta={"figures": out})
        return out

    def allow_same_session_review(self, rtid, author=None):
        """이 리뷰 작업은 개발한 대화가 리뷰해도 된다고 적어 둔다 (사용자가 그렇게 하라고 한 경우만)."""
        with self.edit(rtid) as r:
            of = r.get("review_of")
            if not of:
                raise DevTrackError("{} 은(는) review-request 로 만든 리뷰 작업이 아닙니다".format(r["id"]))
            if not of.get("same_session"):
                of["same_session"] = True
                self._log(r, "개발한 대화가 리뷰해도 됨 (사용자 허락)", kind="info", author=author)
            return r

    @staticmethod
    def _merge_usage(t, rec):
        rec = _usage.strip_private(rec)
        sessions = list((t.get("usage") or {}).get("sessions") or [])
        old = next((x for x in sessions if x.get("key") == rec["key"]), None)
        if old:
            merged = _usage.add_sum(dict(old), rec)
            merged["last"] = rec["last"]
            sessions[sessions.index(old)] = merged
        else:
            sessions.append(rec)
        t["usage"] = {"measured_at": now(), "sessions": sessions, "total": _usage.total(sessions)}

    def add_usage(self, tid, rec):
        """실행 하나의 사용량(usage 의 대화별 기록 모양)을 작업에 더한다 — 대화 기록에서 다시 잴 수 없는 AI (watch --muse).
        같은 key(대화 + 모델 + 강도)의 기록이 있으면 합친다. save_usage 처럼 updated_at · 기록(log)은 건드리지 않는다."""
        tid = normalize_task_id(tid)
        with self.locked():
            t = self.load(tid)
            self._merge_usage(t, rec)
            self._write_json(os.path.join(self.tasks_dir, tid, "task.json"), t)
            self._after_save(t)

    def save_usage(self, by_task, read_keys, only=None):
        """devtrack usage --save: 작업마다 대화별 토큰 사용량(usage.py)을 t["usage"] 에 남긴다 — 웹 작업 화면에 보인다.
        이번에 다시 읽은 대화는 새 값으로, 대화 기록이 지워진 대화는 예전 값을 그대로 (usage.merge). 대화 ID 는 웹에 공개되므로
        해시(key)만 둔다. 측정은 작업을 바꾼 게 아니므로 updated_at · 기록(log)은 건드리지 않는다. → 고친 작업 ID 목록"""
        read, saved = set(read_keys), []
        with self.locked():
            for tid in self.task_ids():
                if only is not None and tid not in only:
                    continue
                try:
                    t = self.load(tid)
                except (DevTrackError, OSError, ValueError):
                    continue
                old = _usage.with_asks((t.get("usage") or {}).get("sessions"), t)
                new = [_usage.strip_private(r) for r in by_task.get(tid) or []]
                if not old and not new:
                    continue
                sessions = _usage.merge(old, new, read)
                if sessions:
                    t["usage"] = {"measured_at": now(), "sessions": sessions, "total": _usage.total(sessions)}
                else:
                    t.pop("usage", None)
                self._write_json(os.path.join(self.tasks_dir, tid, "task.json"), t)
                saved.append(tid)
            if saved:
                self._after_save()
                for tid in saved:
                    self._sync_publish(tid)
        return saved

    def task_sessions(self, tid):
        """이 작업에 기록한 AI 세션들 (.agent/sessions)."""
        tid = normalize_task_id(tid)
        d = os.path.join(self.root, ".agent", "sessions")
        found = []
        try:
            names = os.listdir(d)
        except OSError:
            return found
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as fh:
                    data = json.load(fh)
                if tid in (data.get("tasks") or []):
                    found.append(data.get("session") or name[:-5])
            except (OSError, ValueError, AttributeError):
                continue
        return found

    def review_done(self, rtid, verdict=None, summary="", author=None):
        """리뷰 작업의 이번 차례 결과(통과 / 수정 필요)를 개발 작업의 AI 에게 [AI 메시지] 로 보낸다."""
        rtid = normalize_task_id(rtid)
        r = self.load(rtid)
        tid = (r.get("review_of") or {}).get("task")
        if not tid:
            raise DevTrackError("{} 은(는) devtrack review-request 로 만든 리뷰 작업이 아닙니다 — "
                                "PR 리뷰 등은 devtrack review 로 기록합니다".format(rtid))
        t = self.load(tid)
        loop = t.get("review_loop") or {}
        history = loop.get("history") or []
        cur = history[-1] if history else None
        if not cur or cur.get("task") != rtid or cur.get("verdict"):
            raise DevTrackError("{} 에 결과를 기다리는 리뷰 차례가 없습니다".format(rtid))
        rv = r.get("review") or {}
        doc = loop.get("kind") == "doc"
        v = _doc_verdict(verdict or rv.get("verdict")) if doc else _review_verdict(verdict or rv.get("verdict"))
        if not v:
            raise DevTrackError("판정을 정하세요: --verdict accept · minor · major · reject" if doc else
                                "판정을 정하세요: --verdict approve (통과) 또는 changes (수정 필요)")
        passed = v in ("approve", "ready")
        open_ = [f for f in rv.get("findings") or [] if f.get("status") == "open"]
        if not passed and not open_:
            raise DevTrackError("수정이 필요한 판정인데 열린 검토 항목이 없습니다 — 먼저 devtrack review {} --findings 로 "
                                "R1, R2… 를 남기세요".format(rtid))
        n, total = cur["round"], loop.get("rounds") or REVIEW_ROUNDS_DEFAULT
        used = n - int(loop.get("cycle_start") or 0)
        state = ("approved" if passed else "rejected" if v == "rework" else "exhausted" if used >= total
                 else "changes")
        who = author or r.get("agent")
        en = _lang.task_lang(t) == "en"
        msg = _review_result_message(en, doc, state, v, n, who, rtid, tid, open_, summary, total, used)
        result = {"round": n, "verdict": v, "state": state, "open": [f["id"] for f in open_], "task": rtid,
                  "summary": (summary or "").strip() or None}
        with self.edit(rtid) as r:
            rv = dict(r.get("review") or {})
            rv["verdict"] = v
            if summary and summary.strip():
                rv["summary"] = summary.strip()
            rv["updated_at"] = now()
            r["review"] = rv
            rnd = dict(result, at=now(), by=who)
            if doc:  # 이 차례의 질문 · 요청을 그대로 남긴다 (항목은 같은 ID 끼리 합쳐지므로 — 심사 · 답변 기록용)
                rnd["findings"] = [dict(f) for f in rv.get("findings") or []]
            r.setdefault("review_rounds", []).append(rnd)
            self._log(r, "{}차 {} 결과: {} (열린 항목 {}개) → {}".format(
                n, "심사" if doc else "리뷰", JOURNAL_VERDICT_LABEL.get(v) if doc else "통과" if passed else "수정 필요",
                len(open_), tid), kind="success" if passed else "warning", author=who)
            if state in ("approved", "exhausted", "rejected"):
                old = r["status"]
                if old != "done":
                    r.update(status="done", progress=100, current_step="", completed_at=now())
                    self._log(r, "상태 변경: {} → {}".format(STATUSES.get(old, old), STATUSES["done"]), kind="status",
                              author=who, meta={"from": old, "to": "done"})
            else:
                if r["status"] == "queued":
                    r["status"] = "in_progress"
                r["current_step"] = ("Round {} {} done — waiting for {}'s fixes" if en else "{}차 {} 끝 — {} 의 수정을 기다리는 중").format(
                    n, ("journal review" if doc else "review") if en else ("심사" if doc else "리뷰"), t.get("agent"))
        with self.edit(tid) as t:
            loop = t["review_loop"]
            loop["history"][-1].update(verdict=v, open=result["open"], done_at=now(), summary=result["summary"],
                                       by=who)
            loop["state"] = state
            rec = self._save_review_record(t, who) if doc else None
            if rec and state == "changes":
                msg += (("\nIn the response, give each open item a heading with its ID, like '## R1 — title': answer questions, "
                         "and for requests say how you fixed it (or why not). A request with an item missing is refused. "
                         "Questions, requests and answers gather by round in the review & response record {}.") if en else
                        ("\n답변서는 열린 항목마다 '## R1 — 제목' 처럼 항목 ID 로 제목을 달아, 질문에는 답을, 요청에는 어떻게 고쳤는지"
                         "(고치지 않았다면 그 이유)를 씁니다 — 빠진 항목이 있으면 다시 요청이 거절됩니다. 질문 · 요청과 답변은 "
                         "심사 · 답변 기록 {} 에 차례별로 모입니다.")).format(rec["id"])
            elif rec:
                msg += (("\nWhen you report, attach the review & response record {0} (the referee's questions and requests and the "
                         "author's answers, by round): devtrack request {1} \"…\" -k result -a {0}") if en else
                        ("\n알릴 때 심사 · 답변 기록 {0} (심사위원의 질문 · 요청과 저자 답변, 차례별)을 함께 첨부하세요: "
                         "devtrack request {1} \"…\" -k result -a {0}")).format(rec["id"], tid)
                result["record"] = rec["id"]
            self._agent_message(t, msg, who, meta={"review_result": result})
        return result

    def _save_review_record(self, t, who):
        """논문 · 문서 심사의 '심사 · 답변 기록'(review_response_record.md)을 논문 작업의 결과물로 만들거나 새 버전으로 고친다.
        심사 판정과 답변서가 올 때마다 부른다 (잠금 안에서, t 는 편집 중인 작업). → 결과물"""
        loop = t.get("review_loop") or {}
        if loop.get("kind") != "doc" or not loop.get("history"):
            return None
        en = _lang.task_lang(t) == "en"
        text = self._review_record_text(t)
        title = ("Review & response record (through round {})" if en else "심사 · 답변 기록 ({}차까지)").format(
            loop["history"][-1]["round"])
        art = next((a for a in t.get("artifacts", []) if a.get("review_record") and a.get("path")), None)
        if art:
            fd, tmp = tempfile.mkstemp(prefix=".tmp-record-", suffix=".md", dir=self.task_dir(t["id"]))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                art = self._new_version(t, art, tmp, title=title, author=who)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        else:
            art = self._add_artifact(t, text=text, filename="review_response_record.md", title=title, author=who,
                                     description=("The referee's questions and requests (R1, R2…) and the author's answers "
                                                  "in the response to reviewers, by round. DevTrack updates it whenever a "
                                                  "verdict or a response arrives." if en else
                                                  "심사위원의 질문 · 요청(R1, R2…)과 저자가 답변서로 답한 내용을 차례별로 모은 기록. "
                                                  "DevTrack 이 심사 판정과 답변서가 올 때마다 고친다."),
                                     extra={"review_record": True})
        loop["record"] = art["id"]
        return art

    def _review_record_text(self, t):
        """심사 · 답변 기록 (Markdown): 차례마다 판정 · 심사위원의 질문과 요청(그 차례의 열린 항목) · 다음 답변서의 답 · 해결 여부.
        작업 언어가 영어면 영어로 (RECORD_EN)."""
        W = RECORD_EN if _lang.task_lang(t) == "en" else RECORD_KO
        verdict = (lambda v: JOURNAL_VERDICT_EN.get(v, v)) if W is RECORD_EN else (lambda v: JOURNAL_VERDICT_LABEL.get(v, v))
        sevlab = FINDING_SEV_EN if W is RECORD_EN else FINDING_SEV_LABEL
        states = DOC_LOOP_STATES_EN if W is RECORD_EN else DOC_LOOP_STATES
        loop = t.get("review_loop") or {}
        hist = loop.get("history") or []
        cache = {}

        def rtask(rid):
            if rid not in cache:
                try:
                    cache[rid] = self.load(rid)
                except (DevTrackError, OSError, ValueError):
                    cache[rid] = {"id": rid}
            return cache[rid]

        def answers(h):
            """그 차례 요청에 붙은 답변서 → (답변서 결과물 ID, 총평, {항목 ID: 답})"""
            if not h or not h.get("response"):
                return None, "", {}
            r = rtask(h["task"])
            a = next((x for x in r.get("artifacts", []) if x.get("id") == h["response"]), None)
            path = a and self._artifact_file(r["id"], a)
            try:
                general, secs = response_sections(_read_response(path)) if path else ("", {})
            except (DevTrackError, OSError):
                general, secs = "", {}
            return h["response"], general, secs

        def items(h):
            """그 차례에 열려 있던 질문 · 요청 (판정 때 떠 둔 항목, 없으면 지금 항목)"""
            r = rtask(h["task"])
            snap = next((x for x in reversed(r.get("review_rounds") or [])
                         if x.get("round") == h["round"] and x.get("findings") is not None), None)
            pool = snap["findings"] if snap else (r.get("review") or {}).get("findings") or []
            byid = dict((f["id"], f) for f in pool)
            return [byid.get(i) or {"id": i, "title": W["no_content"]} for i in h.get("open") or []]

        def quote(text):
            return "\n".join("  > " + line if line.strip() else "  >" for line in str(text).strip().splitlines())

        def spec(model, effort):
            s = models.spec_label(model, effort)
            return " ({})".format(s) if s else ""

        state = loop.get("state")
        final = state in ("approved", "exhausted", "rejected")
        reports = []
        for rid in sorted({h["task"] for h in hist if h.get("task")}):
            reports += [W["report_ref"].format(rid, a["id"], " (v{})".format(a["version"]) if a.get("version", 1) > 1 else "")
                        for a in rtask(rid).get("artifacts", []) if a.get("category") == "review"]
        out = [W["title"].format(t["title"]), "", W["intro1"], W["intro2"], "",
               W["table_head"], "|---|---|",
               W["row_task"].format(t["id"]),
               W["row_author"].format(t.get("agent") or "AI", spec(t.get("model"), t.get("effort"))),
               W["row_referee"].format(loop.get("reviewer") or "—", spec(loop.get("model"), loop.get("effort"))),
               W["row_venue"].format(loop.get("venue") or "—"),
               W["row_doc"].format(loop.get("doc") or "—"),
               W["row_state"].format(states.get(state, state or "—"), len(hist), loop.get("rounds") or REVIEW_ROUNDS_DEFAULT),
               W["row_reports"].format(" · ".join(reports) or "—"), "",
               W["glance"], "", W["glance_head"], "|---|---|---|---|---|"]
        rounds = []
        for i, h in enumerate(hist):
            nxt = hist[i + 1] if i + 1 < len(hist) else None
            its = items(h) if h.get("verdict") else []
            rid, general, secs = answers(nxt)
            judged = bool(nxt and nxt.get("verdict"))
            fixed = [f for f in its if judged and f["id"] not in (nxt.get("open") or [])]
            q = sum(1 for f in its if f.get("severity") == "question")
            out.append(W["glance_row"].format(
                h["round"], verdict(h.get("verdict")) if h.get("verdict") else W["in_review"],
                W["count"].format(len(its), W["questions"].format(q) if q else "") if h.get("verdict") else "—",
                "{}/{}".format(sum(1 for f in its if secs.get(f["id"])), len(its)) if nxt and its else "—",
                "{}/{}".format(len(fixed), len(its)) if judged and its else "—"))
            rounds.append((h, nxt, its, rid, general, secs, judged))
        for h, nxt, its, rid, general, secs, judged in rounds:
            n = h["round"]
            out += ["", W["round_head"].format(n, verdict(h.get("verdict")) if h.get("verdict") else W["in_review"]), ""]
            meta = [W["requested"].format((h.get("requested_at") or "")[:10], h.get("requested_by") or "—")]
            if h.get("done_at"):
                meta.append(W["judged"].format(h["done_at"][:10], h.get("by") or loop.get("reviewer") or "—"))
            out.append(" · ".join(meta))
            if h.get("summary"):
                out += ["", W["summary"].format(h["summary"])]
            if not h.get("verdict"):
                out += ["", W["reviewing"]]
                continue
            if not its:
                out += ["", W["none_open"]]
            if general:
                out += ["", W["general"].format(nxt["round"], rid), "", quote(general).replace("  >", ">")]
            for f in its:
                sev = f.get("severity")
                out += ["", "### {} · {} — {}".format(f["id"], sevlab.get(sev, sev or "—"), f.get("title") or W["untitled"]), ""]
                if f.get("location"):
                    out.append(W["location"].format(f["location"]))
                if f.get("quote"):
                    out += [W["quote"], quote(f["quote"])]
                if f.get("plain"):
                    out.append("- **{}:** {}".format(W["question"] if sev == "question" else W["explain"], f["plain"]))
                if f.get("suggestion"):
                    out.append("- **{}:** {}".format(W["suggest_q"] if sev == "question" else W["request"], f["suggestion"]))
                ans = secs.get(f["id"])
                if nxt and ans:
                    out += [W["answer"].format(nxt["round"], rid), quote(ans)]
                elif nxt:
                    out.append(W["no_answer"])
                else:
                    out.append(W["answer_none"].format(W["last_round"] if final else W["not_yet"]))
                if judged:
                    out.append(W["result"].format(nxt["round"], W["still_open"] if f["id"] in (nxt.get("open") or [])
                                                  else W["resolved"]))
        return "\n".join(out) + "\n"

    # ------------------------------------------------------------------ 계획
    def set_plan(self, tid, items, append=False, author=None):
        with self.edit(tid) as t:
            new = [{"text": s, "done": False} for s in items]
            t["plan"] = (t.get("plan") or []) + new if append else new
            self._log(t, ("계획 단계 추가" if append else "작업 계획 수립") + " ({}단계)".format(len(t["plan"])),
                      kind="step", author=author, detail="\n".join("- " + s for s in items))
            return t["plan"]

    def check_plan(self, tid, numbers, done=True, author=None):
        with self.edit(tid) as t:
            plan = t.get("plan") or []
            texts = []
            for n in numbers:
                n = int(n)
                if not 1 <= n <= len(plan):
                    raise DevTrackError("계획 단계 번호 범위를 벗어났습니다: {} (1~{})".format(n, len(plan)))
                plan[n - 1]["done"] = done
                if done:
                    plan[n - 1]["done_at"] = now()
                texts.append(plan[n - 1]["text"])
            if plan:
                t["progress"] = round(100 * sum(1 for p in plan if p["done"]) / len(plan))
            self._log(t, ("단계 완료: " if done else "단계 완료 취소: ") + ", ".join(texts),
                      kind="success" if done else "info", author=author, meta={"progress": t["progress"]})
            return plan

    # ------------------------------------------------------------------ 문제점
    def add_issue(self, tid, title, detail=None, severity="medium", author=None):
        if severity not in SEVERITIES:
            raise DevTrackError("심각도는 {} 중 하나여야 합니다".format(", ".join(SEVERITIES)))
        with self.edit(tid) as t:
            return self._open_issue(t, title, detail, severity, author)[0]

    def _open_issue(self, t, title, detail=None, severity="medium", author=None, meta=None):
        iid = self._next(t, "I")
        issue = {"id": iid, "title": title, "detail": detail or "", "severity": severity,
                 "status": "open", "created_at": now(), "author": author or t.get("agent")}
        t.setdefault("issues", []).append(issue)
        e = self._log(t, "문제 발견: " + title, kind="issue", author=author, ref=iid, detail=detail,
                      meta=dict(meta or {}, severity=severity))
        return issue, e

    def resolve_issue(self, tid, iid, note=None, author=None):
        iid = normalize_item_id(iid, "I")
        with self.edit(tid) as t:
            return self._close_issue(t, self._find(t.get("issues", []), iid, "문제"), note, author)

    def _close_issue(self, t, issue, note=None, author=None):
        issue["status"] = "resolved"
        issue["resolved_at"] = now()
        if note:
            issue["resolution"] = note
        self._log(t, "문제 해결: " + issue["title"], kind="success", author=author, ref=issue["id"], detail=note)
        return issue

    # ------------------------------------------------------------------ 오래 걸리는 실행 (devtrack run — runs.py 가 감시)
    def add_run(self, tid, info, author=None):
        """실행 기록을 만든다 (상태 starting — 실행기가 running 으로 바꾼다). info 는 runs.prepare 의 값."""
        with self.edit(tid) as t:
            if t["status"] in ("cancelled", "done"):
                raise DevTrackError("{} 은(는) {} 작업입니다 — 실행을 기록할 수 없습니다".format(
                    t["id"], STATUSES[t["status"]]))
            rid = self._next(t, "R")
            run = dict(info, id=rid, status="starting", started_at=now(), author=author or t.get("agent"),
                       stalls=0, checks=0)
            t.setdefault("runs", []).append(run)
            return dict(run), _lang.task_lang(t)

    def run_update(self, tid, rid, fields=None, log=None, issue=None, resolve_issue=None, bump=None):
        """실행 기록을 고치고 진행 기록을 남긴다 (실행기 · runs 가 부름). 고친 실행 기록을 돌려준다.
        log: {"message", "kind" (기본 run), "detail", "event"} — event(done · failed · stopped · stalled · lost)가 있으면
             담당 AI 의 받은 편지함에 [실행 알림] 으로 간다
        issue: {"title", "detail", "severity", "event"} — 멈춤 의심 문제를 열고 이 실행에 단다
        resolve_issue: 이 실행이 연 열린 문제를 이 메모로 닫는다 (다시 움직임 · 끝남)
        bump: 하나 늘릴 셈 (stalls · checks)"""
        from .runs import RUNNER, find_run
        with self.edit(tid) as t:
            run = find_run(t, rid)
            if run.get("card"):  # 카드의 일꾼: 시작 · 끝은 카드의 기록으로 남고 감독에게는 묶음마다 알린다 (cards.py)
                log = issue = None
            run.update(fields or {})
            if bump:
                run[bump] = int(run.get(bump) or 0) + 1
            if resolve_issue is not None and run.get("stall_issue"):
                iss = next((i for i in t.get("issues", []) if i.get("id") == run["stall_issue"]), None)
                if iss is not None and iss.get("status") == "open":
                    self._close_issue(t, iss, resolve_issue, author=RUNNER)
                run["stall_issue"] = None
            if issue:
                meta = {"run": run["id"]}
                if issue.get("event"):
                    meta["run_event"] = issue["event"]
                iss, e = self._open_issue(t, issue["title"], issue.get("detail"), issue.get("severity", "medium"),
                                          author=RUNNER, meta=meta)
                if issue.get("event"):
                    e["ack"] = False
                run["stall_issue"] = iss["id"]
            if log:
                meta = {"run": run["id"]}
                if log.get("event"):
                    meta["run_event"] = log["event"]
                e = self._log(t, log["message"], kind=log.get("kind") or "run", author=log.get("author") or RUNNER,
                              detail=log.get("detail"), ref=run["id"], meta=meta)
                if log.get("event"):
                    e["ack"] = False
            return dict(run)

    def request_run_stop(self, tid, rid, author=None):
        """실행을 멈춰 달라고 적어 둔다 — 실행기가 다음 확인 때(몇 초 안) 멈춘다."""
        from .runs import ACTIVE, find_run
        with self.edit(tid) as t:
            run = find_run(t, rid)
            # 카드의 실행은 카드의 지금 시도가 도는 중인지로 본다: 실행기만 죽어 '감시 끊김' 이어도 일꾼은 돌며 이 요청을 보고 (cards.work),
            # 결과를 등록했으면 실행 기록이 아직 '실행 중' 이어도 끝난 것이다
            on_card = any(c["id"] == run.get("card") and c["status"] == "running" and c["attempts"] and c["attempts"][-1]["run"] == run["id"]
                          for c in t.get("cards") or [])
            if not (on_card if run.get("card") else run.get("status") in ACTIVE):
                raise DevTrackError("{} 은(는) 이미 끝난 실행입니다".format(run["id"]), en="Run {} has already ended".format(run["id"]))
            self._ask_run_stop(t, run, author)
            return dict(run)

    def _ask_run_stop(self, t, run, author):
        from .runs import label
        run["stop_requested"] = {"by": author or t.get("agent"), "at": now()}
        self._log(t, ("Stop requested: {}" if _lang.task_lang(t) == "en" else "실행 중지 요청: {}").format(label(run)), kind="warning",
                  author=author, ref=run["id"], meta={"run": run["id"]})

    # ------------------------------------------------------------------ AI 간 자문 · 토론 (devtrack ask · council — ask.py)
    def add_ask(self, tid, info, question, answers, body=None, author=None, token=None):
        """자문 · 토론 한 번을 남긴다 → 기록(Q-n). 전문은 tasks/<T>/asks/Q-n.md · .json, 진행 기록에는 앞부분, 사용량은 작업의
        usage 에 바로 (자문은 대화 기록을 남기지 않아 devtrack usage 가 잴 수 없다). info: kind (ask · council) · tier · files,
        토론은 round · of · points. answers: aicli.call 의 결과들. body: 2회전에서 다시 실을 질문 + 파일 발췌.
        파일을 실은 자문은 답 · 오류 문구가 파일 내용을 옮길 수 있으므로 답과 body 를 웹에 공개되지 않는 .agent/asks 에 나만 읽게 두고,
        공개 기록(json · md · 진행 기록 · task.json)에는 상태 · 사용량만 적는다. token: 2회전의 예약(rebut_lease) — 그 예약이
        지금도 내 것이고 아직 성공한 반박이 없을 때만 남긴다."""
        from . import ask as _ask
        with self.edit(tid) as t:
            if token:
                _ask.first_round(t, info["of"])
                if (self._read_rebut(t["id"], info["of"]) or {}).get("token") != token:
                    raise DevTrackError("{} 의 반박 예약을 다른 실행이 넘겨받았습니다".format(info["of"]),
                                        en="Another run took over the rebuttal of {}".format(info["of"]))
            qid = self._next(t, "Q")
            for name in (qid + ".json", qid + ".answers.md"):  # 저장이 중간에 실패해 번호만 되돌아간 예전 기록의 파일
                if os.path.exists(self._ask_private(t["id"], name)):
                    os.unlink(self._ask_private(t["id"], name))
            private = bool(info.get("files"))
            shown = _ask.public_answers(answers) if private else answers
            # uid: 이 기록과 파일이 짝인지 확인하는 값 (ask_record) — 번호는 저장에 실패하면 다시 쓰일 수 있다
            rec = dict(info, id=qid, uid=os.urandom(8).hex(), ts=now(), author=author or t.get("agent"), question=_ask.flat(question, 200),
                       file="asks/{}.md".format(qid), answers=[{k: v for k, v in a.items() if k != "text"} for a in shown])
            lang = _lang.task_lang(t)
            if private:
                rec["private"] = ".agent/asks/{}/{}.answers.md".format(t["id"], qid)
                self._write_private(t["id"], qid + ".json",
                                    json.dumps(dict(rec, question=question, answers=answers, body=body), ensure_ascii=False, indent=2))
                self._write_private(t["id"], qid + ".answers.md", _ask.markdown(rec, question, answers, lang, public=False))
            base = os.path.join(self.task_dir(t["id"]), "asks")
            self._write_json(os.path.join(base, qid + ".json"), dict(rec, question=question, answers=shown))
            _chmod(base, 0o755)
            path = os.path.join(base, qid + ".md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(_ask.markdown(rec, question, shown, lang))
            _chmod(path, 0o644)
            t.setdefault("asks", []).append(rec)
            sessions = _usage.with_asks((t.get("usage") or {}).get("sessions"), t)
            if sessions:
                t["usage"] = {"measured_at": now(), "sessions": sessions, "total": _usage.total(sessions)}
            message, kind = _ask.log_message(rec, shown, lang)
            self._log(t, message, kind=kind, author=author, ref=qid, detail=_ask.log_detail(rec, question, shown, lang))
            return rec

    def _ask_private(self, tid, name):
        return os.path.join(self.root, ".agent", "asks", normalize_task_id(tid), name)

    def _write_private(self, tid, name, text):
        """웹에 공개되지 않고 나만 읽는 자문 파일 (폴더 0700 · 파일 0600). 읽는 쪽이 쓰다 만 것을 보지 않게 한 번에 바꾼다."""
        path = self._ask_private(tid, name)
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        _chmod(d, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)  # mkstemp 는 0600 으로 만든다
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    @contextlib.contextmanager
    def rebut_lease(self, tid, qid):
        """1회전 토론 qid 의 반박을 예약한 동안 → 예약의 표 (add_ask 의 token). 기다리는 동안 예약을 계속 갱신하고 끝나면 푼다."""
        token, stop = self.reserve_rebut(tid, qid), threading.Event()

        def renew():
            while not stop.wait(REBUT_RENEW):
                try:
                    if not self.renew_rebut(tid, qid, token):
                        return
                except OSError:  # 잠깐 못 쓰면 다음 차례에
                    pass
        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield token
        finally:
            stop.set()
            thread.join(10)  # 갱신하던 중이면 마친 뒤에 푼다 (푼 예약을 다시 쓰지 않게)
            self.release_rebut(tid, qid, token)

    def reserve_rebut(self, tid, qid):
        """반박을 잠금 아래에서 예약한다 → 표. 이미 반박했거나 다른 실행이 반박하는 중이면 오류 — 동시에 요청해도 AI 를 한 번만 부르게.
        같은 컴퓨터의 예약은 그 프로세스가 살아 있는 동안 (시간이 지나도) 유효하고, 다른 컴퓨터의 예약은 REBUT_LEASE 초 동안 갱신이
        없으면 끊긴 것으로 본다."""
        from . import ask as _ask
        with self.locked():
            _ask.first_round(self.load(tid), qid)
            old, here = self._read_rebut(tid, qid), socket.gethostname()
            if old:
                if old.get("host") == here:
                    alive = pid_alive(old.get("pid")) and old.get("started") == _pid_started(old.get("pid"))
                else:
                    seen = self._read_rebut(tid, qid, old.get("token")) or {}
                    alive = max(old.get("until") or 0, seen.get("until") or 0) > time.time()
                if alive:
                    raise DevTrackError(
                        "{} 의 반박이 이미 진행 중입니다 — 끝나면 devtrack show {} 로 결과를 보세요".format(qid, tid),
                        en="A rebuttal of {} is already running — see devtrack show {} when it finishes".format(qid, tid))
            data = {"token": os.urandom(8).hex(), "host": here, "pid": os.getpid(), "started": _pid_started(os.getpid()),
                    "until": time.time() + REBUT_LEASE}
            self._write_private(tid, qid + ".rebut", json.dumps(data))
            if old:
                self._drop_renewal(tid, qid, old.get("token"))
            return data["token"]

    def renew_rebut(self, tid, qid, token):
        """예약의 기한을 늘린다 → 아직 내 예약인지. 기록 잠금은 잡지 않는다 (주기적으로 잠그면 다른 명령이 느려짐) — 그래서 예약
        파일(Q-n.rebut, 잠금 아래에서만 바뀜)은 건드리지 않고 내 표의 파일에만 적는다. 그 틈에 다른 실행이 넘겨받아도 새 예약은 그대로다."""
        if (self._read_rebut(tid, qid) or {}).get("token") != token:
            return False
        self._write_private(tid, "{}.rebut.{}".format(qid, token), json.dumps({"until": time.time() + REBUT_LEASE}))
        return True

    def release_rebut(self, tid, qid, token):
        with self.locked():
            if (self._read_rebut(tid, qid) or {}).get("token") == token:
                os.unlink(self._ask_private(tid, qid + ".rebut"))
            self._drop_renewal(tid, qid, token)

    def _drop_renewal(self, tid, qid, token):
        try:
            os.unlink(self._ask_private(tid, "{}.rebut.{}".format(qid, token)))
        except OSError:
            pass

    def _read_rebut(self, tid, qid, token=None):
        """지금 예약 (token 을 주면 그 표의 갱신 시각). 없거나 읽지 못하면 None."""
        name = qid + ".rebut" + ("." + token if token else "")
        try:
            with open(self._ask_private(tid, name), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def ask_record(self, tid, rec):
        """작업에 확정된 기록(rec, 작업의 asks 하나)의 전문 — 질문 · 답의 글, 파일을 실은 것은 body 까지. 파일이 비공개 폴더에 있는지는
        rec 이 정하고, 그 기록의 파일이 아니면 (저장이 중간에 실패한 다른 기록) 읽지 않는다."""
        name = rec["id"] + ".json"
        path = self._ask_private(tid, name) if rec.get("private") else os.path.join(self.task_dir(tid), "asks", name)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or any(data.get(k) != rec.get(k) for k in ("id", "uid", "ts")):
            raise DevTrackError("{} 의 기록 파일을 읽을 수 없습니다: {}".format(rec["id"], path),
                                en="Cannot read the record of {}: {}".format(rec["id"], path))
        return data

    def ack_run_events(self, tid, rid=None):
        """실행 알림(멈춤 의심 · 끝남 …)을 처리됨으로 — devtrack run · runs --wait 가 AI 에게 직접 알렸을 때."""
        with self.edit(tid) as t:
            for e in t.get("log", []):
                m = e.get("meta") or {}
                if m.get("run_event") and e.get("ack") is False and (rid is None or m.get("run") == rid):
                    e["ack"] = True

    # ------------------------------------------------------------------ 카드 위임 (devtrack delegate · cards — cards.py)
    def _card_room(self, t, cards_ok=True, running_ok=True):
        """이 작업에서 카드를 더 시작할 수 있는지 — 안 되면 오류."""
        from . import cards as _cards
        if t["status"] in ("cancelled", "done"):
            raise DevTrackError("{} 은(는) {} 작업입니다 — 카드를 맡길 수 없습니다".format(t["id"], STATUSES[t["status"]]),
                                en="{} is {} — cards cannot be delegated".format(t["id"], t["status"]))
        if t.get("card_of"):
            raise DevTrackError("{} 은(는) {} 에서 나눈 카드 {} 입니다 — 카드에서 다시 카드를 나눌 수 없습니다".format(
                t["id"], t["card_of"]["task"], t["card_of"]["card"]),
                en="{} is card {} of {} — a card cannot delegate cards".format(t["id"], t["card_of"]["card"], t["card_of"]["task"]))
        have = t.get("cards") or []
        if cards_ok and len(have) >= _cards.MAX_CARDS:
            raise DevTrackError("작업당 카드는 {}개까지입니다 — 끝난 카드를 --retry 로 다시 쓰거나, 나머지를 별도 작업으로 나누는 안을 사용자에게 물으세요 (devtrack request {} \"…\")".format(
                _cards.MAX_CARDS, t["id"]), en="A task can have at most {} cards — reuse a finished card with --retry, or ask the user about splitting the rest into another task (devtrack request {} "
                                               "\"…\")".format(_cards.MAX_CARDS, t["id"]))
        active = [c["id"] for c in have if c["status"] in _cards.ACTIVE and not c.get("task")]
        if running_ok and len(active) >= _cards.MAX_RUNNING:
            raise DevTrackError("동시에 도는 카드는 {}개까지입니다 ({}) — 끝나면 [실행 알림] 이 옵니다. 그 뒤에 맡기세요".format(
                _cards.MAX_RUNNING, ", ".join(active)), en="At most {} cards run at the same time ({}) — delegate more after the run "
                                                           "notice".format(_cards.MAX_RUNNING, ", ".join(active)))

    @staticmethod
    def _new_card_id(t, card_id=None):
        from . import cards as _cards
        ids = {c["id"] for c in t.get("cards") or []}
        if not card_id:
            return "C{}".format(max([int(i[1:]) for i in ids] or [0]) + 1)
        cid = _cards.normalize_card_id(card_id)
        if cid in ids:
            raise DevTrackError("{} 은(는) 이미 있는 카드입니다 — 다시 돌리려면 devtrack delegate {} --retry {}".format(cid, t["id"], cid),
                                en="Card {} already exists — to run it again: devtrack delegate {} --retry {}".format(cid, t["id"], cid))
        return cid

    def _enforce_default(self):
        from . import routing
        try:
            return routing.load(self.root)["enforce"]
        except (DevTrackError, OSError):  # 잘못 고친 표 때문에 다른 기록까지 막히지 않게
            return False

    def set_budget(self, tid, limit=None, enforce=None, off=False, author=None):
        """작업 예산(카드 · 자문의 환산 토큰)을 정한다. enforce: 넘으면 막기 (None 은 그대로 — 처음이면 선택표의 값을 따름)."""
        with self.edit(tid) as t:
            if off:
                if t.pop("budget", None):
                    self._log(t, "작업 예산을 없앴습니다", author=author, meta={"budget": None})
                return t
            b = dict(t.get("budget") or {})
            if limit:
                b["limit"] = limit
            if not b.get("limit"):
                raise DevTrackError("작업 예산을 먼저 정하세요: devtrack budget {} 10M".format(t["id"]), en="Set a budget first: devtrack budget {} 10M".format(t["id"]))
            if enforce is not None:
                b["enforce"] = enforce
            if b != t.get("budget"):
                t["budget"] = b
                self._log(t, "작업 예산: {}{}".format(_usage.fmt_tokens(b["limit"]), {True: " (넘으면 막음)", False: " (기록만)"}.get(b.get("enforce"), "")),
                          author=author, meta={"budget": b["limit"]})
            return t

    @contextlib.contextmanager
    def hold_budget(self, tid, answers, seconds):
        """막기로 한 작업에서 자문 · 토론을 부르는 동안 답마다 ask_tokens 만큼 잡아 둔다 (모자라면 거절). 부르던 쪽이 죽어도 seconds 뒤에는 풀린다."""
        from . import routing
        table = routing.load(self.root)
        key = None
        if routing.balance(self.load(tid)) and routing.enforced(table, self.load(tid)):
            with self.locked():
                t = self.load(tid)
                n = table["ask_tokens"] * answers
                self._card_budget(t, n, ask=True)
                if t.get("budget"):
                    key, holds = uuid.uuid4().hex[:8], t["budget"].setdefault("holds", {})
                    for k in [k for k, h in holds.items() if h["until"] <= time.time()]:
                        del holds[k]
                    holds[key] = {"n": n, "until": time.time() + seconds}
                    self._save(t)
        try:
            yield
        finally:
            if key:
                with self.locked():
                    try:
                        t = self.load(tid)
                    except DevTrackError:  # 부르는 사이에 지워진 작업
                        t = {}
                    if ((t.get("budget") or {}).get("holds") or {}).pop(key, None):
                        self._save(t)

    def _card_budget(self, t, budget, ask=False):
        """막기로 한 작업이면 남은 예산 안의 카드 · 자문만 받는다 (도는 것의 몫을 미리 뺀 나머지 — 같은 잠금이라 동시에 맡겨도 넘지 않는다)."""
        from . import routing
        b = routing.balance(t)
        if b and budget > b["left"] and routing.enforced(routing.load(self.root), t):
            raise DevTrackError(("{} 의 남은 예산보다 자문의 예상 몫({})이 큽니다 — {}. 사용자에게 예산을 물으세요" if ask else
                                "{} 의 남은 예산보다 카드 예산({})이 큽니다 — {}. 카드 예산을 줄이거나 사용자에게 예산을 물으세요").format(
                t["id"], _usage.fmt_tokens(budget), routing.balance_text(b, True)), en=("The estimate for this consultation" if ask else "The card budget") + " ({}) is over what is left of the task "
                "budget ({}) — lower it or ask the user".format(_usage.fmt_tokens(budget), _usage.fmt_tokens(max(0, b["left"]))))

    def start_card(self, tid, spec, author=None, defer=False):
        """defer: 실행권 없이 '대기' 로만 둔다 — 여기서 띄울 수 없을 때 (runs.sandboxed), 기다리는 실행기의 cards.sweep 이 띄운다.
        카드를 만들고 실행권을 준다 → 카드 (띄우는 것은 cards.launch). spec: id (없으면 다음 번호를 여기서, 잠금 안에서 정한다) · wave · agent ·
        tier · model · effort · goal · inputs · done_when · budget · minutes · write. 별도 작업으로 맡기는 카드는 create_task(card=)."""
        with self.edit(tid) as t:
            self._card_room(t)
            self._card_budget(t, spec["budget"])
            return copy.deepcopy(self._add_card(t, spec, author, defer))

    def _add_card(self, t, spec, author=None, defer=False):
        """잠금 안에서 카드를 더한다 → 카드. spec 에 task 가 있으면 실행권 없이 그 작업이 끝나기를 기다린다."""
        from . import cards as _cards
        have = t.setdefault("cards", [])
        last = max([c["wave"] for c in have] or [1])
        if spec.get("verify") and not all(c.get("verify") and c["status"] in _cards.ACTIVE for c in have if c["wave"] == last):
            last += 1  # 검증은 새 묶음으로 (도는 검증끼리는 한 묶음) — 이미 끝난 묶음을 다시 열지 않게
        card = dict(spec, id=self._new_card_id(t, spec.get("id")), wave=spec.get("wave") or last,
                    status="queued", attempts=[], lost=0, lease=None, created_at=now(), author=author or t.get("agent"))
        if card.get("verify"):
            self._aim_verify(t, card)
        have.append(card)
        self._open_wave(t, card)
        if card.get("task"):
            card["status"] = "running"
            self._log(t, _cards.texts(t)["task_started"].format(id=card["id"], wave=card["wave"], task=card["task"],
                                                               who=_cards.who(card), goal=_cards.flat(card["goal"])),
                      kind="run", author=author, ref=card["task"], meta={"card": card["id"]})
        else:
            self._write_card_file(t, card, "card.md", _cards.card_text(t, card))
            if not defer:
                self._give_lease(t, card, author)
        return card

    def card_leftover(self, tid, cid, n, text, gitdir=None):
        """검증 카드의 시도 n 이 만든 임시 체크아웃 — 아직 치우지 않은 까닭 (치웠으면 None 으로 뗀다). gitdir: 그것을 등록한 저장소."""
        from . import cards as _cards
        with self._card_edit(tid) as (t, save):
            for a in _cards.find_card(t, cid)["attempts"]:
                if a["n"] == n:
                    a["leftover"] = text
                    if gitdir:
                        a["gitdir"] = gitdir
                    save()

    def _aim_verify(self, t, card):
        """검증 카드를 대상 카드의 지금 결과에 맞춘다 (맡길 때 · 다시 돌릴 때, 잠금 안): 볼 시도(of) · 완료 기준 · 입력 · 뺄 AI(만든 AI)."""
        from . import cards as _cards
        target, extra = _cards.find_card(t, card["verify"]), card.get("extra") or {}
        cid = target["id"]
        if target.get("verify") or target.get("task"):
            raise DevTrackError("{} 은(는) {} — 검증 카드를 붙일 수 없습니다".format(cid, "검증 카드입니다" if target.get("verify") else "별도 작업({})으로 맡긴 카드입니다".format(target["task"])),
                                en="{} is {} — it cannot be verified with a card".format(cid, "a verification card" if target.get("verify") else "a card handed over as task " + str(target["task"])))
        if target["status"] not in ("done", "over_budget"):
            raise DevTrackError("{} 은(는) '{}' 상태입니다 — 끝난 카드만 검증할 수 있습니다".format(cid, _cards.STATES[target["status"]]),
                                en="{} is {} — only a finished card can be verified".format(cid, target["status"]))
        if not target.get("files") and not extra.get("done_when"):
            raise DevTrackError("{} 에는 결과 파일이 없습니다 — 확인할 주장을 --done-when \"…\" 으로 적으세요 (결과 보고는 검증자에게 주지 않습니다)".format(cid),
                                en="{} has no result files — write the claims to check with --done-when \"…\" (the report is not shown to the verifier)".format(cid))
        done = list(target["done_when"]) + [d for d in extra.get("done_when") or [] if d not in target["done_when"]]
        if not done:
            raise DevTrackError("{} 에는 완료 기준이 없습니다 — 검증할 기준을 --done-when \"…\" 으로 적으세요".format(cid),
                                en="{} has no criteria — give them with --done-when \"…\"".format(cid))
        note = " — " + card["note"] if card.get("note") else ""
        inputs = list(target["inputs"]) + [p for p in extra.get("inputs") or [] if p not in target["inputs"]]
        _cards.check_blind(self, t, target, inputs)
        seen = card.pop("seen", None)  # 검증할 AI 를 고를 때 본 대상 — 그사이 다시 돌았으면 만든 AI 가 바뀌었을 수 있다
        if seen and seen != [len(target["attempts"]), target["agent"]]:
            raise DevTrackError("그사이 {} 이(가) 다시 돌았습니다 — 한 번 더 실행하세요".format(cid), en="{} was run again in the meantime — repeat the command".format(cid))
        if card["agent"] == target["agent"] and not card.pop("same", None):  # 직접 --to 로 정했을 때만
            raise DevTrackError("{} 을(를) 만든 AI({})가 검증을 맡게 됩니다 — 모델만 정하지 말고 다른 회사를 --to 로 적으세요 (꼭 같은 회사여야 하면 --to {})".format(cid, target["agent"], target["agent"]),
                                en="{} was made by {}, which would also verify it — name another company with --to (or --to {} if you really want the same one)".format(cid, target["agent"], target["agent"]))
        card.pop("same", None)
        card.update(of=len(target["attempts"]), done_when=done, inputs=inputs,
                    goal=_cards.texts(t)["verify_goal"].format(id=cid) + note, avoid=sorted(set(extra.get("avoid") or []) | {target["agent"]}))

    def retry_card(self, tid, cid, changes, author=None, defer=False):
        """defer: start_card 와 같음. 끝난 카드를 다시 돌린다 (모델 · 예산 등을 바꿔서). 앞선 시도의 결과는 카드에서 뗀다 — 새 시도가 중지되거나
        끊겨도 다른 목표의 결과가 지금 카드의 것으로 보이지 않게. 파일은 새 시도의 기록을 저장한 뒤에만 지운다 (저장에 실패하면 앞선 결과가
        그대로 남게). 그 사이에 끊겼으면 일꾼이 붙을 때(attach_card) 정리한다."""
        from . import cards as _cards
        with self.locked():
            t = self.load(tid)
            card = _cards.find_card(t, cid)
            if card.get("task"):
                raise DevTrackError("{} 은(는) 작업 {} 로 맡긴 카드입니다 — 그 작업에서 이어 가세요".format(card["id"], card["task"]),
                                    en="Card {} was handed over as task {} — continue there".format(card["id"], card["task"]))
            if card["status"] in _cards.ACTIVE:
                raise DevTrackError("{} 은(는) 아직 도는 중입니다".format(card["id"]), en="Card {} is still running".format(card["id"]))
            busy = [c["id"] for c in t["cards"] if c.get("verify") == card["id"] and c["status"] in _cards.ACTIVE]
            if busy:
                raise DevTrackError("{} 을(를) 검증하는 카드({})가 도는 중입니다 — 끝난 뒤에 다시 돌리세요 (멈추기: devtrack cards {} {} --stop)".format(
                    card["id"], ", ".join(busy), t["id"], busy[0]), en="Card {} is being verified by {} — run it again afterwards".format(card["id"], ", ".join(busy)))
            self._card_room(t, cards_ok=False)
            if len(card["attempts"]) >= _cards.MAX_ATTEMPTS:
                raise DevTrackError("{} 은(는) 이미 {}번 돌렸습니다 — 카드를 고쳐 새로 나누거나 사용자에게 물으세요".format(
                    card["id"], len(card["attempts"])), en="Card {} already ran {} times — rewrite it as a new card or ask the user".format(
                        card["id"], len(card["attempts"])))
            self._card_budget(t, changes.get("budget", card["budget"]))
            self._keep_verdict(card)
            card.update(changes, lost=0, status="queued", error=None, message=None, ended_at=None)
            if card.get("verify"):
                self._aim_verify(t, card)
            self._open_wave(t, card)
            self._drop_result(card)
            if not defer:
                self._give_lease(t, card, author)
            self._save(t)
            try:
                self._fresh_card_dir(t, card)
                self._sync_publish(t["id"])
            except OSError as e:
                sys.stderr.write("[devtrack] {} {} 의 앞선 결과를 정리하지 못함 (일꾼이 시작할 때 다시): {}\n".format(t["id"], card["id"], e))
            return copy.deepcopy(card)

    @staticmethod
    def _keep_verdict(card):
        """시도마다 판정을 적기 전에 끝난 검증 카드: 다시 돌리면 카드의 of · verdict 가 바뀌므로 그 전에 마지막 시도로 옮긴다 (실적표 record.py 가 읽음).
        시도에 이미 적힌 값은 '판정 없음'(None)이라도 그대로 둔다."""
        from . import routing
        if card.get("verify") and card["attempts"]:
            a = card["attempts"][-1]
            a.setdefault("of", card.get("of"))
            if routing.settled(a):
                a.setdefault("verdict", card.get("verdict"))

    def claim_card(self, tid, cid):
        """대기로 돌아간 카드의 실행권을 받는다 → 카드, 자리가 없거나 다른 쪽이 먼저 받았으면 None."""
        from . import cards as _cards
        with self._card_edit(tid) as (t, save):
            card = _cards.find_card(t, cid)
            running = sum(1 for c in t["cards"] if c["status"] == "running" and not c.get("task"))
            if card["status"] != "queued" or running >= _cards.MAX_RUNNING or t["status"] in ("cancelled", "done"):
                return None
            self._give_lease(t, card)
            save()
            return copy.deepcopy(card)

    @contextlib.contextmanager
    def _card_edit(self, tid):
        """잠그고 읽되, save() 를 부른 때만 저장한다 — 실행권을 잃은 시도 · 할 일이 없는 확인은 기록을 건드리지 않게."""
        want = []
        with self.locked():
            t = self.load(tid)
            yield t, lambda: want.append(True)
            if want:
                self._save(t)

    def _give_lease(self, t, card, author=None):
        """카드의 다음 시도 — 새 실행권과 실행 기록(R-n). 앞선 시도의 실행권은 이 순간부터 쓸모없다."""
        from . import cards as _cards, runs as _runs
        lid, rid, n = os.urandom(8).hex(), self._next(t, "R"), len(card["attempts"]) + 1
        host = socket.gethostname()
        t.setdefault("runs", []).append({
            "id": rid, "card": card["id"], "mode": "process", "status": "starting", "started_at": now(), "stalls": 0, "checks": 0,
            "argv": [sys.executable, _runs.BIN, "delegate", t["id"], "--worker", card["id"], "--lease", lid],
            "command": "devtrack delegate {} --worker {}".format(t["id"], card["id"]), "name": "{} {}".format(card["id"], card["agent"]),
            "every": 86400.0, "stall": card["minutes"] * 60.0 + 900, "progress": None, "cwd": self.root, "host": host, "watch": [],
            "author": author or t.get("agent")})
        card["attempts"].append({"n": n, "run": rid, "status": "running", "started_at": now(), "agent": card["agent"],
                                 "model": card["model"], "effort": card["effort"], "tier": card.get("tier")})
        if card.get("verify"):  # 어느 시도를 보는지 — 끊겨도 남게 시작할 때 적는다. 판정은 finish_card 가 (실적표 record.py)
            card["attempts"][-1]["of"] = card["of"]
        card.update(status="running", lease={"id": lid, "host": host, "pid": None, "started": None,
                                             "until": time.time() + _cards.lease_seconds()})
        self._log(t, _cards.texts(t)["started"].format(id=card["id"], wave=card["wave"], n=n, who=_cards.who(card),
                                                       goal=_cards.flat(card["goal"])),
                  kind="run", author=author or _runs.RUNNER, ref=rid, meta={"run": rid, "card": card["id"]})

    @staticmethod
    def _held(t, cid, lid):
        """lid 가 지금 실행권이면 그 카드, 아니면 None (기한은 보지 않는다 — _valid)."""
        from . import cards as _cards
        card = _cards.find_card(t, cid)
        return card if card["status"] == "running" and lid and (card.get("lease") or {}).get("id") == lid else None

    def _valid(self, t, cid, lid):
        """lid 가 지금 실행권이고 기한도 남았으면 그 카드. 기한이 지났으면 아직 거두지 않았어도 None — 거두는 쪽(expire_card)과 같은 기준."""
        from . import cards as _cards
        card = self._held(t, cid, lid)
        with _cards.RENEWING:
            return card if card and _cards.lease_alive(self, t["id"], card) else None

    def attach_card(self, tid, cid, lid):
        """일꾼 프로세스가 실행권에 자기 자리를 적는다 → 카드, 실행권을 잃었으면 None."""
        from . import cards as _cards, runs as _runs
        with self._card_edit(tid) as (t, save):
            card = self._valid(t, cid, lid)
            if not card or card["lease"].get("pid"):
                return None
            card["lease"].update(host=socket.gethostname(), pid=os.getpid(), started=_pid_started(os.getpid()),
                                 until=time.time() + _cards.lease_seconds(), **_runs.space_info())
            self._fresh_card_dir(t, card)
            save()
            return copy.deepcopy(card)

    def card_worktree(self, tid, cid, lid, info):
        with self._card_edit(tid) as (t, save):
            card = self._held(t, cid, lid)
            if card:
                card["attempts"][-1]["worktree"] = info
                save()

    def finish_card(self, tid, cid, lid, out, stage=None):
        """시도의 결과를 등록한다 → 카드. 지금 실행권을 가진 시도가 아니거나 기한이 지났으면 아무것도 바꾸지 않고 None (만료 뒤 늦게 온 결과 등).
        중지 요청이 있었거나 작업이 끝났으면 결과가 다 됐어도 '중지됨' 으로 닫는다.
        out: status (done · failed · interrupted) · error · message · text · checked · usage · seconds · files · skipped.
        stage: 결과 파일을 모아 둔 폴더 (cards._collect: files/ · public/) — 등록될 때만 옮긴다."""
        from . import cards as _cards
        try:
            with self._card_edit(tid) as (t, save):
                card = self._valid(t, cid, lid)
                if not card:
                    return None
                a = card["attempts"][-1]
                a.update(ended_at=now(), seconds=out.get("seconds"), usage=out.get("usage"))
                if out.get("inputs"):
                    a["inputs"] = out["inputs"]  # 만들 때 읽은 입력의 표시 (cards.stamp_inputs)
                if out.get("tree"):
                    a["tree"] = out["tree"]  # 검증 카드가 이 코드를 그대로 다시 펼친다
                if out["status"] == "interrupted" or _cards.stop_wanted(t, card):
                    self._card_lost(t, card)
                else:
                    status = out["status"]
                    if out.get("error") == "budget_cap":  # 예산 상한(routing.caps)이 도중에 멈춤
                        status = "over_budget"
                    if status == "done" and (out.get("usage") or {}).get("weighted", 0) > card["budget"]:
                        status = "over_budget"
                    self._publish_card(t, card, out, stage)
                    if card.get("verify"):  # 다시 돌리면 카드의 판정은 지워지므로 시도에도 남긴다 (실적표 record.py)
                        a.update(of=card["of"], verdict=card.get("verdict"))  # of 는 예전 코드로 도는 실행기가 시작한 시도에는 없다
                    self._close_card(t, card, status, out.get("error"), out.get("message"))
                sessions = _usage.with_asks((t.get("usage") or {}).get("sessions"), t)
                if sessions:
                    t["usage"] = {"measured_at": now(), "sessions": sessions, "total": _usage.total(sessions)}
                save()
                return copy.deepcopy(card)
        except DevTrackError:  # 그사이 작업이 지워짐
            if os.path.exists(os.path.join(self.task_dir(tid), "task.json")):
                raise
            return None

    def expire_card(self, tid, cid, lid):
        """만료된 실행권을 거둔다 → 거뒀으면 True. 잠근 뒤 다시 보아 그사이 갱신됐거나 다른 쪽이 거뒀으면 그대로 둔다."""
        from . import cards as _cards
        with self._card_edit(tid) as (t, save):
            card = self._held(t, cid, lid)
            if not card or _cards.lease_alive(self, t["id"], card):
                return False
            card["attempts"][-1]["ended_at"] = now()
            self._card_lost(t, card)
            save()
            return True

    def _card_lost(self, t, card):
        """끝내지 못한 시도: 사용자가 멈췄거나 작업이 끝났으면 중지, 아니면 대기로 (LOST_RETRIES 번), 그래도 끊기면 실패."""
        from . import cards as _cards, runs as _runs
        a, le = card["attempts"][-1], card.get("lease") or {}
        run = _runs.find_run(t, a["run"])
        a["status"] = "lost"
        if run["status"] in _runs.ACTIVE:
            run.update(status="lost", ended_at=now())
        if _cards.stop_wanted(t, card):
            return self._close_card(t, card, "stopped", "stopped")
        card["lost"] = card.get("lost", 0) + 1
        if card["lost"] > _cards.LOST_RETRIES or len(card["attempts"]) >= _cards.MAX_ATTEMPTS:
            return self._close_card(t, card, "failed", "lease")
        card.update(status="queued", lease=None)
        self._log(t, _cards.texts(t)["lost"].format(id=card["id"], who=_cards.who(card), host=le.get("host") or "?"),
                  kind="warning", author=_runs.RUNNER, ref=a["run"], meta={"run": a["run"], "card": card["id"]})

    def close_queued_card(self, tid, cid):
        """끝난 작업에 남은 대기 카드를 닫는다."""
        from . import cards as _cards
        with self._card_edit(tid) as (t, save):
            card = _cards.find_card(t, cid)
            if card["status"] != "queued" or t["status"] not in ("cancelled", "done"):
                return False
            self._close_card(t, card, "stopped", "stopped")
            save()
            return True

    def stop_card(self, tid, cid, author=None):
        """카드 하나를 멈춘다 → 그 뒤의 상태. 시작 전(재시도 대기 포함)이면 바로 닫고('stopped'), 도는 중이면 그 시도에 중지를 적는다('running').
        상태 확인과 기록이 한 잠금 안이라 띄우기(claim_card) · 거두기(expire_card)와 겹쳐도 요청이 사라지지 않는다 — 거두는 쪽은 적힌 요청을 보고 닫는다."""
        from . import cards as _cards, runs as _runs
        with self._card_edit(tid) as (t, save):
            card = _cards.find_card(t, cid)
            if card.get("task"):
                raise DevTrackError("작업으로 맡긴 카드입니다 — 그 작업을 취소하세요: devtrack cancel {}".format(card["task"]),
                                    en="This card is a separate task — cancel that task: devtrack cancel {}".format(card["task"]))
            if card["status"] == "queued":
                self._log(t, ("Stop requested: {}" if _lang.task_lang(t) == "en" else "카드 중지 요청: {}").format(card["id"]),
                          kind="warning", author=author, meta={"card": card["id"]})
                self._close_card(t, card, "stopped", "stopped")
                save()
                return "stopped"
            if card["status"] != "running":
                raise DevTrackError("{} 은(는) 도는 중이 아닙니다 ({})".format(card["id"], _cards.STATES[card["status"]]),
                                    en="Card {} is not running ({})".format(card["id"], card["status"]))
            self._ask_run_stop(t, _runs.find_run(t, card["attempts"][-1]["run"]), author)
            save()
            return "running"

    def set_card_kind(self, tid, cid, kind, author=None):
        """카드의 일의 종류(routing.KINDS)를 고쳐 적는다 — 실적표의 짐작이 틀렸을 때. 검증 카드(--verify)는 늘 '검증' 이다."""
        from . import cards as _cards
        with self._card_edit(tid) as (t, save):
            card = _cards.find_card(t, cid)
            if card.get("verify"):
                raise DevTrackError("{} 은(는) 검증 카드라 종류가 늘 '검증' 입니다".format(card["id"]), en="{} is a verification card, so its kind is always verify".format(card["id"]))
            card["kind"] = kind
            save()

    def _card_task(self, t, card):
        """작업으로 맡긴 카드의 (작업, 상태). 없거나, 만들다 실패해 같은 번호를 다른 작업이 쓰고 있으면 (None, "deleted")."""
        try:
            sub = self.load(card["task"])
        except DevTrackError:
            return None, "deleted"
        return (sub, sub["status"]) if sub.get("card_of") == {"task": t["id"], "card": card["id"]} else (None, "deleted")

    def settle_card_task(self, tid, cid):
        """작업으로 맡긴 카드(--as-task): 그 작업이 끝났으면 카드도 닫는다 → 닫았으면 True."""
        from . import cards as _cards
        try:
            t = self.load(tid)
            card = _cards.find_card(t, cid)
        except DevTrackError:
            return False
        if card["status"] not in _cards.ACTIVE or not card.get("task"):
            return False
        if self._card_task(t, card)[1] not in ("done", "cancelled", "deleted") and t["status"] not in ("done", "cancelled"):
            return False  # 할 일이 없으면 잠그지 않는다 (아래에서 잠그고 다시 본다)
        with self._card_edit(tid) as (t, save):
            card = _cards.find_card(t, cid)
            if card["status"] not in _cards.ACTIVE:
                return False
            sub, state = self._card_task(t, card)
            if state == "done":
                last = next((e for e in reversed(sub["log"]) if e.get("kind") == "status" and (e.get("meta") or {}).get("to") == "done"), {})
                text = last.get("detail") or (sub.get("completed") or {}).get("note") or last.get("message") or ""
                self._publish_card(t, card, {"text": text}, None)
                self._close_card(t, card, "done")
            elif state in ("cancelled", "deleted"):
                word = {"cancelled": ("취소됨", "cancelled"), "deleted": ("삭제됨", "deleted")}[state]
                self._close_card(t, card, "failed", "task", word[_lang.task_lang(t) == "en"])
            elif t["status"] in ("cancelled", "done"):
                self._close_card(t, card, "stopped", "stopped")
            else:
                return False
            save()
            return True

    def _close_card(self, t, card, status, error=None, message=None):
        """카드를 닫고 기록한다. 묶음이 모두 끝났거나 도중에 처음 문제가 생겼으면 감독에게 [실행 알림] (끝난 작업이면 알리지 않음)."""
        from . import cards as _cards
        from .runs import RUNNER
        T = _cards.texts(t)
        ran = card["status"] == "running"  # 대기에서 닫히면 마지막 시도는 이미 끝난 앞선 시도다 — 그 결과를 덮지 않는다
        card.update(status=status, error=error, message=(message or "")[:500] or None, ended_at=now(), lease=None)
        if ran and card["attempts"] and card["attempts"][-1]["status"] != "lost":
            card["attempts"][-1].update(status=status, error=error)
        bad = status != "done" or card.get("verdict") == "mismatch"
        self._log(t, T["closed"].format(id=card["id"], state=T["states"][status], who=_cards.who(card), bits=_cards.bits(card, T)),
                  kind="warning" if bad else "success", author=RUNNER, ref=card.get("task") or (card["attempts"][-1]["run"] if card["attempts"] else None),
                  meta={"card": card["id"]})
        if t["status"] in ("cancelled", "done"):
            return
        mates = [c for c in t["cards"] if c["wave"] == card["wave"]]
        left = [c for c in mates if c["status"] in _cards.ACTIVE]
        wave = t.setdefault("card_waves", {}).setdefault(str(card["wave"]), {})
        if not left:
            event = "wave"
            text = T["wave"].format(wave=card["wave"], total=len(mates), counts=_cards.counts_text(mates, T)) + _cards.mismatches(mates, T)
        elif bad and not wave.get("alerted"):
            event = "card"
            why = _cards.why_text(card, T) or _cards.mismatches([card], T).lstrip(" ·")
            text = T["card"].format(wave=card["wave"], id=card["id"], state=T["states"][status], why=" ({})".format(why) if why else "",
                                    left=len(left))
        else:
            return
        wave["alerted"] = True
        self._ack_wave(t, card["wave"])
        worst = any(c["status"] != "done" or c.get("verdict") == "mismatch" for c in mates)
        e = self._log(t, text, kind="warning" if worst else "success", author=RUNNER,
                      meta={"run_event": event, "wave": card["wave"], "card": card["id"] if event == "card" else None})
        e["ack"] = False

    @staticmethod
    def _ack_wave(t, wave):
        """아직 안 읽은 같은 묶음의 알림은 거둔다 — 끝난 묶음이 다시 열렸거나 새 알림이 대신한다."""
        for e in t.get("log", []):
            m = e.get("meta") or {}
            if m.get("run_event") and m.get("wave") == wave and e.get("ack") is False:
                e["ack"] = True

    def _open_wave(self, t, card):
        """카드가 묶음에 더해짐(새 카드 · 다시 돌림). 다른 카드가 아직 도는 묶음이면 첫 문제를 알렸는지와 안 읽은 알림을 그대로 두고,
        이미 끝난 묶음이면 처음부터 다시 센다 (예전 '묶음 끝남' 알림은 거둠)."""
        from . import cards as _cards
        if any(c["wave"] == card["wave"] and c["status"] in _cards.ACTIVE for c in t["cards"] if c is not card):
            return
        self._ack_wave(t, card["wave"])
        t.setdefault("card_waves", {})[str(card["wave"])] = {}

    def _card_dir(self, t, card):
        return os.path.join(self.task_dir(t["id"]), "cards", card["id"])

    def _write_card_file(self, t, card, name, text):
        d = self._card_dir(t, card)
        os.makedirs(d, exist_ok=True)
        for p in (os.path.dirname(d), d):
            _chmod(p, 0o755)
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        _chmod(path, 0o644)

    @staticmethod
    def _drop_result(card):
        card.update(result=None, answer=None, files=[], skipped=0, checked=None)
        if card.get("verify"):
            card.update(verdict=None, unsure=[])

    def _fresh_card_dir(self, t, card):
        """카드 폴더를 지금 시도에 맞춘다: 앞선 결과 파일을 지우고 지시서를 기록대로 쓴다. 새 시도의 기록이 저장된 뒤에만 부른다."""
        from . import cards as _cards
        self._clear_files(t, card)
        self._write_card_file(t, card, "card.md", _cards.card_text(t, card))

    def _clear_files(self, t, card):
        """카드의 결과 보고 · 결과 파일을 지운다 (공개 폴더의 것도 — mirror_tree 는 없어진 파일을 지우지 않는다. 지시서는 그대로 두어 웹에서 잠깐도 사라지지 않게)."""
        from . import cards as _cards
        dirs = [self._card_dir(t, card)]
        if self.publish_dir and not self.publish_is_root():
            dirs.append(os.path.join(self.publish_dir, "data", "tasks", t["id"], "cards", card["id"]))
        shutil.rmtree(_cards.files_dir(self, t["id"], card["id"]), ignore_errors=True)
        for d in dirs:
            shutil.rmtree(os.path.join(d, "files"), ignore_errors=True)
            for name in ("result.md", "answer.md", "verdict.md"):
                if os.path.exists(os.path.join(d, name)):
                    os.unlink(os.path.join(d, name))

    def _publish_card(self, t, card, out, stage):
        """결과 보고 · 결과 파일을 카드 폴더에 놓는다."""
        from . import cards as _cards
        self._clear_files(t, card)
        self._drop_result(card)
        d, T = self._card_dir(t, card), _cards.texts(t)
        dest, mine = os.path.join(d, "files"), _cards.files_dir(self, t["id"], card["id"])
        files = out.get("files") or []
        card.update(files=files, skipped=len(out.get("skipped") or []), checked=out.get("checked"))
        if card.get("verify"):
            card.update(verdict=out.get("verdict"), unsure=out.get("unsure") or [])
        name = "verdict.md" if card.get("verify") else "result.md"
        if (out.get("text") or "").strip():
            # .md 의 형식을 모르는 웹 서버에서 브라우저가 첫 글자를 보고 HTML 로 열지 않게
            head = "# {}\n\n".format(card["id"]) if out["text"].lstrip().startswith("<") else ""
            text, cut = _cards.report(out["text"], T, head)
            self._write_card_file(t, card, name, text)
            card["result"] = "cards/{}/{}".format(card["id"], name)
            if cut:
                self._write_card_file(t, card, "answer.md", head + out["text"].rstrip() + "\n")
                card["answer"] = "cards/{}/answer.md".format(card["id"])
        if files:
            os.makedirs(d, exist_ok=True)
            os.makedirs(os.path.dirname(mine), mode=0o700, exist_ok=True)
            os.rename(os.path.join(stage, "files"), mine)
            os.rename(os.path.join(stage, "public"), dest)  # <번호>.bin — card["files"] 의 순서
            _chmod(dest, 0o755)
            for name in os.listdir(dest):
                _chmod(os.path.join(dest, name), 0o644)

    # ------------------------------------------------------------------ 결과물
    def _add_artifact(self, t, path=None, url=None, text=None, filename=None, title=None, kind=None,
                      description=None, category="result", copy=True, author=None, lang=None,
                      extra=None, log=True):
        fid = self._next(t, "F")
        art = {"id": fid, "category": category, "created_at": now(), "author": author or t.get("agent")}
        name = filename or (os.path.basename(path.rstrip("/")) if path else None)
        if path:
            src = os.path.abspath(os.path.expanduser(path))
            if not os.path.exists(src):
                raise DevTrackError("파일을 찾을 수 없습니다: {}".format(path), en="File not found: {}".format(path))
            if os.path.isdir(src):
                raise DevTrackError("디렉토리는 결과물로 추가할 수 없습니다 (zip 으로 묶거나 파일별로 추가): {}".format(path),
                                    en="A folder cannot be an artifact (zip it or add the files one by one): {}".format(path))
            if copy:
                rel = "artifacts/{}_{}".format(fid, _safe_name(name))
                dest = os.path.join(self.tasks_dir, t["id"], rel)
                self._put_file(dest, src=src)
                art["path"] = rel
                art["size"] = os.path.getsize(dest)
            else:
                art["external_path"] = src
                art["size"] = os.path.getsize(src)
        elif text is not None:
            rel = "artifacts/{}_{}".format(fid, _safe_name(name or "output.txt"))
            dest = os.path.join(self.tasks_dir, t["id"], rel)
            self._put_file(dest, text=text)
            art["path"] = rel
            art["size"] = os.path.getsize(dest)
        elif url:
            art["url"] = url
        else:
            raise DevTrackError("파일 경로, 텍스트, URL 중 하나가 필요합니다", en="A file path, text or URL is needed")
        if name:
            art["filename"] = name
        art["kind"] = kind or (detect_kind(name) if name else "link")
        lang = lang or (detect_lang(name) if name else None)
        if lang:
            art["lang"] = lang
        art["title"] = title or name or url
        if description:
            art["description"] = description
        if extra:
            art.update(extra)
        t.setdefault("artifacts", []).append(art)
        if art.get("kind") == "docx" and art.get("path"):
            self._docx_preview(t, art)
        if art.get("kind") == "pptx" and art.get("path"):
            self._pptx_meta(t, art)
        self._mark_paper(t, art)
        if log:
            label = {"review": "리뷰 리포트 등록", "source": "검토할 문서 등록",
                     "visual": "시각화 결과물 추가"}.get(category, "결과물 추가")
            self._log(t, "{}: {}".format(label, art["title"]), kind="artifact", author=author, ref=fid,
                      meta={"category": category, "kind": art["kind"]})
        return art

    def _mark_paper(self, t, art):
        """원고(.tex · .bib …)나 그림 결과물이면 저장할 때 원고 폴더를 다시 만들게 표시 (연결된 논문 작업 것도)."""
        ext = os.path.splitext(art.get("filename") or "")[1].lower()
        if art.get("category", "result") == "result" and not art.get("build") and \
                (ext in PAPER_SOURCE_EXT or ext in manuscript.FIGURE_EXT):
            self._paper_dirty.add(t["id"])

    def task_documents(self, tid):
        """작업이 다루는 문서 파일 (시각화 · 요약할 때 AI 가 읽을 것), 먼저 쓸 것부터:
        심사 원고(review_loop.doc) > 논문 원고 폴더의 본문 .tex > 검토할 문서(원본) > 문서 결과물.
        같은 종류 안에서는 LaTeX 본문(\\documentclass) > PDF > Word > Markdown · 글 순, 새것 먼저.
        → [{"path", "label", "id"?, "version"?}]"""
        t = self.load(normalize_task_id(tid))
        tid = t["id"]
        out, seen = [], set()

        def add(path, label, a=None):
            if not path or not os.path.isfile(path) or os.path.realpath(path) in seen:
                return
            seen.add(os.path.realpath(path))
            item = {"path": os.path.abspath(path), "label": label}
            if a:
                item.update(id=a["id"], version=a.get("version", 1), title=a.get("title"))
            out.append(item)

        def main_tex(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    return "\\documentclass" in fh.read(200000)
            except OSError:
                return False

        def rank(path):
            ext = os.path.splitext(path)[1].lower()
            if ext == ".tex":
                return 0 if main_tex(path) else 4
            return {".pdf": 1, ".docx": 2, ".md": 3, ".markdown": 3, ".txt": 5, ".rst": 5}.get(ext, 9)

        loop = t.get("review_loop") or {}
        if loop.get("kind") == "doc" and loop.get("doc"):
            add(loop["doc"], "심사 원고")
        paper = os.path.join(self.tasks_dir, tid, PAPER_DIR)
        if t.get("type") == "paper" and os.path.isdir(paper):
            for name in sorted(os.listdir(paper)):
                p = os.path.join(paper, name)
                if name.lower().endswith(".tex") and main_tex(p):
                    add(p, "원고 폴더 (devtrack paper {})".format(tid))
        for cat, label in (("source", "검토할 문서"), ("result", "문서 결과물"), ("review", "리뷰 리포트")):
            arts = [a for a in t.get("artifacts", []) if a.get("category", "result") == cat and not a.get("figure")
                    and not a.get("build") and self._artifact_file(tid, a)]
            arts = [a for a in arts if rank(self._artifact_file(tid, a)) < 9]
            arts.sort(key=lambda a: a.get("updated_at") or a.get("created_at") or "", reverse=True)  # 새것 먼저
            arts.sort(key=lambda a: rank(self._artifact_file(tid, a)))
            for a in arts:
                add(self._artifact_file(tid, a), label, a)
        return out

    def task_figures(self, tid):
        """슬라이드 · 포스터에 쓸 그림 파일: 이 작업의 그림 결과물(분류 무관, 새 버전) > 연결된 작업의 그림 결과물.
        → [{"path", "task", "id", "title", "version"}] (같은 파일은 한 번만)"""
        t = self.load(normalize_task_id(tid))
        out, seen = [], set()
        for task in [t] + [x for x in (self._try_load(r) for r in t.get("related") or []) if x]:
            for a in reversed(task.get("artifacts", [])):
                f = self._artifact_file(task["id"], a)
                if a.get("kind") != "image" or not f or not os.path.isfile(f) or os.path.realpath(f) in seen:
                    continue
                seen.add(os.path.realpath(f))
                out.append({"path": os.path.abspath(f), "task": task["id"], "id": a["id"], "title": a.get("title"),
                            "version": a.get("version", 1)})
        return out

    def _try_load(self, tid):
        try:
            return self.load(normalize_task_id(tid))
        except (DevTrackError, OSError, ValueError):
            return None

    # ------------------------------------------------------------------ 논문 원고 폴더
    def _artifact_file(self, tid, a):
        if a.get("path"):
            return os.path.join(self.tasks_dir, tid, a["path"])
        return a.get("external_path")

    def _paper_arts(self, t):
        """원고 폴더에 쓸 수 있는 결과물 (분류 result, 빌드 결과물 제외, 파일이 있는 것)."""
        return [a for a in t.get("artifacts", []) if a.get("category", "result") == "result" and not a.get("build")
                and a.get("filename") and self._artifact_file(t["id"], a)
                and os.path.isfile(self._artifact_file(t["id"], a))]

    @staticmethod
    def _latest_by_name(arts):
        """같은 파일 이름이면 가장 최근에 올리거나 고친 것 → {파일 이름: 결과물}."""
        best = {}
        for i, a in enumerate(arts):
            key = (_ts_key(a.get("updated_at") or a.get("created_at")), i)
            if a["filename"] not in best or key >= best[a["filename"]][0]:
                best[a["filename"]] = (key, a)
        return {name: a for name, (_, a) in best.items()}

    def _linked_ids(self, t, tasks):
        """연결된 작업 (양쪽 방향 — 웹의 관련 작업 표시와 같음)."""
        ids = set(t.get("related") or [])
        ids |= {o["id"] for o in tasks.values() if t["id"] in (o.get("related") or [])}
        ids.discard(t["id"])
        return ids

    def paper_folder(self, t, tasks=None):
        """논문 작업의 원고 폴더(tasks/<T>/paper)를 결과물에서 다시 만든다 (잠금은 부르는 쪽에서).
        - 최신 .tex · .bib · .sty · .cls · .bst 결과물을 원래 파일 이름으로
        - 원고가 \\includegraphics 로 부르는 그림을 같은 이름(확장자 무관)의 그림 결과물에서 — 이 작업 > 연결된 작업 순 —
          LaTeX 가 찾는 폴더(\\includegraphics 의 폴더 > 첫 \\graphicspath > figures/)에
        → {"task", "dir", "files", "figures", "refs", "missing": [{"ref", "reason", "found"}]}. 폴더는 DevTrack 이 관리한다
        (직접 넣은 파일은 다음에 다시 만들 때 지워진다)."""
        tid = t["id"]
        if tasks is None:
            tasks = {x["id"]: x for x in self.all_tasks()}
        tasks = dict(tasks, **{tid: t})
        root = os.path.join(self.tasks_dir, tid, PAPER_DIR)
        mine = self._paper_arts(t)
        want, files = {}, []
        for name, a in sorted(self._latest_by_name(
                [a for a in mine if os.path.splitext(a["filename"])[1].lower() in PAPER_SOURCE_EXT]).items()):
            rel = _safe_name(name)
            if rel not in want:
                want[rel] = self._artifact_file(tid, a)
                files.append(rel)
        gpaths, refs, bibs = [], [], []
        for rel in files:
            if rel.lower().endswith(".tex"):
                with open(want[rel], encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                p, r = manuscript.graphics(text)
                gpaths += [x for x in p if x not in gpaths]
                refs += [x for x in r if x not in refs]
                bibs += [b for b in manuscript.bibliographies(text) if b not in bibs]
        # 그림 결과물: 이름(확장자 · F-n 번호 뺌) → [(순위, 작업, 결과물)] — 이 작업 0, 연결된 작업 1
        by_stem = {}
        groups = [(0, t)] + [(1, tasks[x]) for x in sorted(self._linked_ids(t, tasks)) if x in tasks]
        for rank, owner in groups:
            arts = mine if owner is t else self._paper_arts(owner)
            figs = [a for a in arts if os.path.splitext(a["filename"])[1].lower() in manuscript.FIGURE_EXT]
            for name, a in self._latest_by_name(figs).items():
                by_stem.setdefault(manuscript.graphic_stem(name).lower(), []).append((rank, owner["id"], a))
        figures, missing = [], []
        for ref in refs:
            cands = by_stem.get(manuscript.graphic_stem(ref).lower())
            if not cands:
                missing.append({"ref": ref, "reason": "none", "found": []})
                continue
            best = min(c[0] for c in cands)
            ref_dir = os.path.dirname(ref.replace("\\", "/"))
            folder = _paper_dir(ref_dir, gpaths)
            for _, owner_id, a in [c for c in cands if c[0] == best]:
                rel = "{}/{}".format(folder, _safe_name(a["filename"]))
                if rel not in want:
                    want[rel] = self._artifact_file(owner_id, a)
                    figures.append(rel)
        _sync_files(root, want)
        for ref in refs:  # LaTeX 가 실제로 찾을 수 있는지 (확장자를 적었는데 다른 형식만 있으면 못 찾음)
            if any(m["ref"] == ref for m in missing) or manuscript.find_graphic(root, ref, gpaths):
                continue
            found = [f for f in figures if manuscript.graphic_stem(f).lower() == manuscript.graphic_stem(ref).lower()]
            if found and not any(os.path.splitext(f)[1].lower() in manuscript.GRAPHIC_EXT for f in found):
                reason = "format"  # SVG · GIF 등 — \includegraphics 로 바로 못 씀
            elif os.path.splitext(ref)[1].lower() in manuscript.GRAPHIC_EXT:
                reason = "ext"
            else:
                reason = "path"
            missing.append({"ref": ref, "reason": reason, "found": found})
        status = {"task": tid, "dir": root, "files": files, "figures": figures, "refs": refs, "missing": missing,
                  "graphicspath": gpaths, "missing_bib": [b for b in bibs if b not in want]}
        self.paper_status[tid] = status
        return status

    def _refresh_papers(self, t):
        """이 작업(논문이면)과 연결된 논문 작업의 원고 폴더를 다시 만든다. 실패해도 저장은 계속 (경고만)."""
        tasks = {x["id"]: x for x in self.all_tasks()}
        tasks[t["id"]] = t
        targets = [t] if t.get("type") in PAPER_TYPES else []
        targets += [tasks[x] for x in sorted(self._linked_ids(t, tasks)) if tasks[x].get("type") in PAPER_TYPES]
        for p in targets:
            try:
                self.paper_folder(p, tasks)
            except (OSError, ValueError) as e:
                sys.stderr.write("[devtrack] {} 원고 폴더를 만들지 못했습니다: {}\n".format(p["id"], e))
                continue
            if p["id"] != t["id"]:
                self._sync_publish(p["id"])

    def rebuild_paper(self, tid):
        """논문 작업의 원고 폴더를 지금 결과물로 다시 만든다 (devtrack paper)."""
        tid = normalize_task_id(tid)
        with self.locked():
            t = self.load(tid)
            if t.get("type") not in PAPER_TYPES:
                raise DevTrackError("{} 은(는) 논문 작업이 아닙니다 — 원고 폴더는 논문 작업(-t paper)에만 만듭니다".format(tid))
            status = self.paper_folder(t)
            self._sync_publish(tid)
            return status

    def _pptx_meta(self, t, art):
        """PowerPoint 결과물의 슬라이드 수 · 크기 — 웹의 발표 자료 · 포스터 화면이 나눠 보여 준다."""
        from .pptx import pptx_info
        f = self._artifact_file(t["id"], art)
        info = pptx_info(f) if f and os.path.isfile(f) else None
        if info:
            art["pptx"] = info
        else:
            art.pop("pptx", None)

    def _docx_preview(self, t, art):
        """Word 문서의 글자 · 표를 Markdown 으로 뽑아 웹 미리보기(art['preview'])로 둔다. 실패해도 결과물 등록은 계속."""
        from .docx import docx_to_markdown
        src = os.path.join(self.tasks_dir, t["id"], art["path"])
        rel = art["path"] + ".md"
        try:
            text = docx_to_markdown(src)
        except Exception as e:  # noqa: BLE001 — 손상된 파일 등 어떤 이유든 미리보기만 건너뛴다
            art.pop("preview", None)
            sys.stderr.write("[devtrack] Word 미리보기를 만들지 못했습니다 ({}): {}\n".format(art.get("filename"), e))
            return
        dest = os.path.join(self.tasks_dir, t["id"], rel)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(text)
        _chmod(dest, 0o644)
        art["preview"] = rel

    # ------------------------------------------------------------------ LaTeX 빌드
    def record_build(self, tid, source, result, author=None):
        """LaTeX 빌드 결과 기록. 성공하면 PDF, 실패하면 로그를 결과물로 첨부한다."""
        from .latex import warning_count
        ok = result.get("status") == "ok"
        stem = os.path.splitext(os.path.basename(source))[0] or "main"
        with self.edit(tid) as t:
            bid = self._next(t, "B")
            n = bid.split("-")[1]
            build = {
                "id": bid, "source": source, "engine": result.get("engine"),
                "status": "ok" if ok else "failed", "pages": result.get("pages"),
                "duration": result.get("duration"), "errors": result.get("errors") or [],
                "warnings": result.get("warnings") or {}, "created_at": now(),
                "author": author or t.get("agent"),
            }
            if ok and result.get("pdf"):
                art = self._add_artifact(t, path=result["pdf"], filename=stem + ".pdf", kind="pdf", author=author,
                                         title=("{}.pdf (build #{})" if _lang.task_lang(t) == "en" else "{}.pdf (빌드 #{})")
                                         .format(stem, n), extra={"build": bid}, log=False)
                build["pdf"] = art["id"]
            if not ok and result.get("log_text"):
                art = self._add_artifact(t, text=result["log_text"], filename=stem + ".log", kind="text",
                                         title=("{}.log (build #{} failed)" if _lang.task_lang(t) == "en"
                                                else "{}.log (빌드 #{} 실패)").format(stem, n), extra={"build": bid},
                                         author=author, log=False)
                build["log"] = art["id"]
            t.setdefault("builds", []).append(build)
            w = build["warnings"]
            if ok:
                wc = warning_count(w)
                msg = "LaTeX 컴파일 성공: {}.pdf ({}쪽{})".format(
                    stem, build["pages"] or "?", ", 경고 {}".format(wc) if wc else "")
                lines = []
                if w.get("undefined_citations"):
                    lines.append("- 정의되지 않은 인용: " + ", ".join("`{}`".format(c) for c in w["undefined_citations"]))
                if w.get("undefined_references"):
                    lines.append("- 정의되지 않은 참조: " + ", ".join("`{}`".format(r) for r in w["undefined_references"]))
                if w.get("overfull"):
                    lines.append("- Overfull box {}개".format(w["overfull"]))
                self._log(t, msg, kind="success", author=author, ref=bid, detail="\n".join(lines) or None,
                          meta={"build": bid, "pdf": build.get("pdf")})
            else:
                e = (build["errors"] or [{"message": "알 수 없는 오류"}])[0]
                where = " ({}:{})".format(e.get("file") or source, e["line"]) if e.get("line") else ""
                detail = "\n".join("- `{}{}` {}".format(x.get("file") or "", ":{}".format(x["line"]) if x.get("line") else "",
                                                        x["message"]) for x in build["errors"])
                self._log(t, "LaTeX 컴파일 실패: {}{}".format(e["message"], where), kind="error", author=author,
                          ref=bid, detail=detail or None, meta={"build": bid})
            return build

    def add_artifact(self, tid, replace_same_name=False, parent=None, group=True, run=None, source=None, **kw):
        """replace_same_name: 같은 작업 · 같은 분류에 같은 파일 이름의 결과물이 있으면 새 결과물을 만들지 않고
        그 결과물의 새 버전으로 교체한다 (이전 파일은 versions 에 남김). 내용이 같으면 그대로 둔다.
        SVG 는 실행 코드 · 외부 주소가 없어야 올린다 — 웹에서 새 탭으로 직접 열릴 수 있다 (svgcheck.unsafe_file).
        parent: 이 결과물을 그 결과물(리포트)의 연관 결과물로. 없으면 group=True 일 때 자동으로 묶는다 (_place).
        source: 원래 경로 — 이름이 아니라 같은 source 의 결과물이 있을 때만 새 버전으로 교체한다 (watch --muse).
        run: 실행기가 대신 올릴 때 — 그사이 사용자가 멈춘 실행이면 RunStopped (_check_run).
        돌려주는 결과물에 adopted (이 문서 아래로 데려온 결과물 ID) 가 붙을 수 있다."""
        path = kw.get("path")
        name = kw.get("filename") or (os.path.basename(path.rstrip("/")) if path else "")
        if path and name.lower().endswith(".svg") and os.path.isfile(os.path.expanduser(path)):
            bad = svgcheck.unsafe_file(os.path.expanduser(path))
            if bad:
                raise DevTrackError("SVG 를 올리지 않습니다 — {} (devtrack svgcheck 로 확인)".format(" · ".join(bad[:3])))
        if source:
            kw["extra"] = dict(kw.get("extra") or {}, source_path=source)
        with self.edit(tid) as t:
            _check_run(t, run)
            if parent:
                parent = self._parent_ok(t, parent)["id"]  # 파일을 복사하기 전에 확인
            path = kw.get("path")
            art = None
            if (replace_same_name or source) and path and kw.get("copy", True):
                name = kw.get("filename") or os.path.basename(path.rstrip("/"))
                old = next((a for a in reversed(t.get("artifacts", []))
                            if a.get("path") and (a.get("source_path") == source if source else a.get("filename") == name)
                            and a.get("category") == kw.get("category", "result")), None)
                if old and parent and old.get("parent") != parent and (parent == old["id"] or self._kids(t, old["id"])):
                    self._set_parent(t, dict(old), parent)  # 묶을 수 없으면 새 버전을 쓰기 전에 오류
                if old:
                    art = self._new_version(t, old, path, title=kw.get("title"),
                                            description=kw.get("description"), author=kw.get("author"))
                    if art.get("unchanged"):
                        if parent and old.get("parent") != parent:
                            self._set_parent(t, old, parent)
                            self._log(t, "연관 결과물로 묶음: {} ← {}".format(parent, old["id"]),
                                      author=kw.get("author"), ref=parent, meta={"group": [old["id"]], "manual": True})
                        return dict(art, parent=old.get("parent"))
            if art is None:
                art = self._add_artifact(t, **kw)
            log = t.get("log") or [None]
            added = log[-1] if log[-1] and log[-1].get("ref") == art["id"] and log[-1].get("kind") == "artifact" else None
            if not group and not parent:
                art["ungrouped"] = True  # --no-group: 나중에 올리는 리포트도 데려가지 않음
            adopted = self._place(t, art, parent=parent, auto=group, author=kw.get("author"))
            if added is not None and art.get("parent"):  # 추가 · 새 버전 기록에 묶음을 적어 둠 (웹 · inbox 가 볼 수 있게)
                added.setdefault("meta", {})["parent"] = art["parent"]
            return dict(art, adopted=adopted) if adopted else dict(art)

    # ---------------------------------------------------------------- 결과물 묶음
    def _art(self, t, fid):
        fid = norm_artifact_id(fid)
        a = next((x for x in t.get("artifacts", []) if x["id"] == fid), None)
        if a is None:
            raise DevTrackError("{} 에 결과물 {} 이(가) 없습니다".format(t["id"], fid),
                                en="{} has no artifact {}".format(t["id"], fid))
        return a

    @staticmethod
    def _kids(t, fid):
        return [a for a in t.get("artifacts", []) if a.get("parent") == fid]

    def _parent_ok(self, t, pid):
        """묶을 결과물(리포트)이 될 수 있는가 — 그 자신이 연관 결과물이면 안 됨 (한 단계만 묶음)."""
        p = self._art(t, pid)
        if p.get("parent"):
            raise DevTrackError("{0} 은(는) {1} 의 연관 결과물입니다 — 묶을 결과물로 {1} 을(를) 쓰세요 (한 단계만 묶습니다)".format(
                p["id"], p["parent"]), en="{0} is grouped under {1} — group under {1} instead (one level only)".format(
                p["id"], p["parent"]))
        return p

    def _set_parent(self, t, art, pid):
        """art 를 pid 의 연관 결과물로 (한 단계만 — 묶은 결과물 아래에 또 묶지 않음). 직접 묶은 것(manual)은
        group --auto --redo 가 풀지 않는다."""
        p = self._parent_ok(t, pid)
        if p["id"] == art["id"]:
            raise DevTrackError("{} 을(를) 자기 아래에 묶을 수 없습니다".format(art["id"]),
                                en="Cannot group {} under itself".format(art["id"]))
        if self._kids(t, art["id"]):
            raise DevTrackError("{0} 아래에 연관 결과물이 있어 다른 결과물 아래로 옮길 수 없습니다 — 먼저 "
                                "devtrack group {1} --release {2}".format(
                                    art["id"], t["id"], " ".join(a["id"] for a in self._kids(t, art["id"]))),
                                en="{} has grouped artifacts of its own, so it cannot go under another one".format(art["id"]))
        art["parent"] = p["id"]
        art["grouped"] = "manual"
        art.pop("ungrouped", None)

    def _doc_refs(self, t, d):
        """결과물 d (리포트)가 가리키는 파일 — file_refs. 글을 읽을 수 없거나 문서가 아니면 빈 것.
        같은 판의 글은 한 번만 읽는다 (판이 바뀌면 version · 크기가 바뀜)."""
        ext = _lower_ext(d.get("filename"))
        f = self._artifact_file(t["id"], d) if ext in _REF_DOC_EXT else None
        if not f or not os.path.isfile(f):
            return set(), set()
        cache = self.__dict__.setdefault("_refs_cache", {})
        key = (t["id"], d["id"], d.get("version", 1), d.get("size"), f)
        if key not in cache:
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    text = fh.read(_DOC_READ_MAX)
            except OSError:
                return set(), set()
            inc = set()
            cache[key] = file_refs(text, ".md" if ext == ".markdown" else ".html" if ext == ".htm" else ext, inc) + (inc,)
        names, stems = cache[key][:2]
        return set(names), set(stems)

    def _doc_includes(self, t, d):
        """원고 d 가 자기 일부로 부르는 파일 이름 (\\input · \\include) — 소문자."""
        self._doc_refs(t, d)
        ext = _lower_ext(d.get("filename"))
        f = self._artifact_file(t["id"], d) if ext in _REF_DOC_EXT else None
        hit = self.__dict__.get("_refs_cache", {}).get((t["id"], d["id"], d.get("version", 1), d.get("size"), f))
        return hit[2] if hit else set()

    def _group_refs(self, t, d):
        """묶은 결과물 d 와 그 아래 문서들(\\input 한 장 · 딸린 리포트)이 가리키는 파일."""
        names, stems = self._doc_refs(t, d)
        for k in self._kids(t, d["id"]):
            if _lower_ext(k.get("filename")) in _REF_DOC_EXT:
                n, s = self._doc_refs(t, k)
                names |= n
                stems |= s
        return names, stems

    @staticmethod
    def _groupable(a):
        return (a.get("category", "result") in GROUP_CATEGORIES and not a.get("build") and not a.get("figure")
                and not a.get("sent"))

    def _hub(self, t, d):
        """자기 파일을 부르는 문서 (원고 · 리포트 — 그림 · 장 · 스크립트 · 표를 부르거나 링크함, 아직 안 올린 파일도).
        이런 문서는 다른 문서가 이름을 적어도 그 아래로 들어가지 않고 자기 묶음의 머리로 남는다
        (예: '수정본 사용 안내' 가 main.tex 를 적어도 원고는 따로, 장 · 그림은 원고 아래). 올린 순서와 상관없이 같게
        정하려고 올라온 결과물이 아니라 글이 부르는 이름으로 본다 — `numpy.mean` 같은 코드는 파일 확장자가 아니라 세지 않는다."""
        if _lower_ext(d.get("filename")) not in _REF_DOC_EXT:
            return False
        names, stems = self._doc_refs(t, d)
        own = (d.get("filename") or "").lower()
        return bool(stems) or any(_file_like(n) for n in names if n != own)

    def _free(self, t, a, by=None):
        """자동으로 다른 결과물 아래에 넣어도 되는가 — 아직 묶이지 않았고, 사용자가 뺀 적 없고, 자기 연관 결과물이 없고,
        자기가 가리키는 결과물이 있는 문서(_hub)가 아님. 다만 데려가려는 원고 by 가 \\input 으로 부르는 장(.tex)은
        자기 그림이 있어도 원고의 일부이므로 그 아래로 (장의 그림도 따라감)."""
        if not (self._groupable(a) and not a.get("parent") and not a.get("ungrouped")):
            return False
        part = by is not None and (a.get("filename") or "").lower() in self._doc_includes(t, by)
        kids = self._kids(t, a["id"])
        if kids:  # 먼저 올라온 장이 자기 그림을 데려갔어도, 원고의 일부면 그림까지 원고 아래로 (_adopt)
            return part and all(k.get("grouped") == "auto" for k in kids)
        return part or not self._hub(t, a)

    def _adopt(self, t, a, owner):
        """a 를 owner 아래로 (자동). a 아래에 자동으로 묶여 있던 것도 owner 아래로 올린다 (한 단계만). → 옮긴 ID"""
        moved = [a["id"]]
        a["parent"] = owner
        a["grouped"] = "auto"
        for k in self._kids(t, a["id"]):
            k["parent"] = owner
            moved.append(k["id"])
        return moved

    def _is_doc(self, a):
        return bool(a.get("path")) and _lower_ext(a.get("filename")) in _TWIN_DOC_EXT and self._groupable(a)

    def _place(self, t, art, parent=None, auto=True, author=None, log=True):
        """올린 결과물의 자리를 정한다. parent 가 있으면 그 아래. 아니면 (auto) 이 결과물을 가리키는 리포트가 있으면 그 아래.
        이 결과물이 리포트면 그 리포트가 가리키는 결과물 · 이름이 같은 PDF 를 아래로 데려온다 (리포트가 연관 결과물이면
        그 묶음으로). 자동으로 묶은 것은 grouped = auto. → 데려온 결과물 ID 목록"""
        arts = t.get("artifacts", [])
        if parent:
            if art.get("parent") != parent:
                self._set_parent(t, art, parent)
        elif auto and not art.get("parent"):
            for d in reversed(arts):
                if d is not art and not d.get("parent") and self._is_doc(d) \
                        and d.get("category", "result") == art.get("category", "result") \
                        and _owns(d, art, self._group_refs(t, d)) and self._free(t, art, by=d):
                    self._adopt(t, art, d["id"])
                    break
        if not (auto or parent) or not self._is_doc(art):
            return []
        owner = art.get("parent") or art["id"]
        refs = self._doc_refs(t, art)
        take = [a for a in arts
                if a is not art and a["id"] != owner and a.get("category", "result") == art.get("category", "result")
                and _owns(art, a, refs) and self._free(t, a, by=art)]
        adopted = []
        for a in take:
            adopted += self._adopt(t, a, owner)
        if adopted and log:
            self._log(t, "연관 결과물로 묶음: {} ← {}".format(owner, ", ".join(adopted)), author=author, ref=owner,
                      meta={"group": adopted, "auto": True})
        return adopted

    def group_artifacts(self, tid, parent, children, author=None):
        """children 을 parent 의 연관 결과물로 (사용자 · AI 가 직접 묶음). → 묶은 ID 목록"""
        with self.edit(tid) as t:
            p = self._art(t, parent)
            moved = []
            for c in children:
                a = self._art(t, c)
                if a.get("parent") == p["id"]:
                    a["grouped"] = "manual"  # 자동으로 묶였던 것을 직접 확인 — --redo 가 풀지 않음
                    continue
                self._set_parent(t, a, p["id"])
                moved.append(a["id"])
            if moved:
                self._log(t, "연관 결과물로 묶음: {} ← {}".format(p["id"], ", ".join(moved)), author=author, ref=p["id"],
                          meta={"group": moved, "manual": True})
            return moved

    def ungroup_artifacts(self, tid, ids, author=None):
        """묶음에서 빼서 결과물 목록에 따로 보이게 — 다시 자동으로 묶지 않는다 (ungrouped). → 뺀 ID 목록"""
        with self.edit(tid) as t:
            out = []
            for fid in ids:
                a = self._art(t, fid)
                if a.pop("parent", None):
                    out.append(a["id"])
                a.pop("grouped", None)
                a["ungrouped"] = True
            if out:
                self._log(t, "연관 결과물 묶음 해제: {}".format(", ".join(out)), author=author,
                          meta={"ungroup": out, "manual": True})
            return out

    @staticmethod
    def _auto_kids(t):
        """자동으로 묶인 연관 결과물 (grouped = auto). 이 표시가 없던 때 묶인 것은 '연관 결과물로 묶음' 기록(직접 묶은 기록 제외)으로
        알아낸다 — 리포트와 함께 올린 것(--with · --parent)은 그 기록이 없으므로 직접 묶은 것으로 본다."""
        logged = set()
        for e in t.get("log", []):
            m = e.get("meta") or {}
            if m.get("group") and not m.get("manual"):
                logged.update(m["group"])
        return [a for a in t.get("artifacts", []) if a.get("parent")
                and (a.get("grouped") == "auto" or (not a.get("grouped") and a["id"] in logged))]

    def auto_group(self, tid, author=None, redo=False):
        """예전에 올린 결과물도 리포트 아래로 묶는다 — 리포트(오래된 것부터)마다 _place 와 같은 규칙.
        redo: 자동으로 묶었던 것을 풀고 지금 규칙으로 다시 묶는다 (직접 묶은 것 · 뺀 것은 그대로).
        → {"grouped": {묶은 결과물 ID: [새로 묶은 ID …]}, "released": [묶음에서 풀린 ID …]}"""
        with self.edit(tid) as t:
            arts = t.get("artifacts", [])
            before = {a["id"]: a.get("parent") for a in arts}
            if redo:
                for a in self._auto_kids(t):
                    a.pop("parent", None)
                    a.pop("grouped", None)
            for d in list(arts):
                if self._is_doc(d):
                    self._place(t, d, auto=True, author=author, log=False)
            grouped, released = {}, []
            for a in arts:
                old, cur = before[a["id"]], a.get("parent")
                if old == cur:
                    if old and redo and not a.get("grouped"):
                        a["grouped"] = "auto"  # 예전 자동 묶음 — 다시 계산해도 같은 자리
                    continue
                if old:
                    released.append(a["id"])
                if cur:
                    grouped.setdefault(cur, []).append(a["id"])
            if released:
                self._log(t, "연관 결과물 묶음 해제: {}".format(", ".join(released)), author=author,
                          meta={"ungroup": released, "auto": True})
            for owner, ids in grouped.items():
                self._log(t, "연관 결과물로 묶음: {} ← {}".format(owner, ", ".join(ids)), author=author, ref=owner,
                          meta={"group": ids, "auto": True})
            return {"grouped": grouped, "released": released}

    def _new_version(self, t, art, path, title=None, description=None, author=None, log=True):
        src = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(src):
            raise DevTrackError("파일을 찾을 수 없습니다: {}".format(path), en="File not found: {}".format(path))
        cur = os.path.join(self.tasks_dir, t["id"], art["path"])
        try:
            with open(src, "rb") as a, open(cur, "rb") as b:
                if a.read() == b.read():
                    return dict(art, unchanged=True)
        except OSError:
            pass
        n = art.get("version", 1)
        stem = os.path.basename(art["path"])
        old_rel = "artifacts/{}_v{}_{}".format(art["id"], n, stem[len(art["id"]) + 1:] if stem.startswith(art["id"] + "_") else stem)
        had = os.path.exists(cur)
        self._put_file(cur, src=src, old=os.path.join(self.tasks_dir, t["id"], old_rel) if had else None)
        if had:
            art.setdefault("versions", []).append({
                "version": n, "path": old_rel, "size": art.get("size"),
                "created_at": art.get("updated_at") or art.get("created_at"),
                "author": art.get("updated_by") or art.get("author")})
        art.update({"version": n + 1, "size": os.path.getsize(cur), "updated_at": now(),
                    "updated_by": author or t.get("agent")})
        if title:
            art["title"] = title
        if description:
            art["description"] = description
        if art.get("kind") == "docx":
            self._docx_preview(t, art)
        if art.get("kind") == "pptx":
            self._pptx_meta(t, art)
        self._mark_paper(t, art)
        if log:
            label = {"review": "리뷰 리포트 갱신", "source": "검토할 문서 갱신",
                     "visual": "시각화 결과물 갱신"}.get(art.get("category"), "결과물 갱신")
            self._log(t, "{} (v{}): {}".format(label, n + 1, art["title"]), kind="artifact", author=author,
                      ref=art["id"], meta={"category": art.get("category"), "kind": art.get("kind"), "version": n + 1})
        return art

    # ------------------------------------------------------------------ 코드 리뷰 검토 항목
    def set_review(self, tid, data, author=None):
        """리뷰 대상 PR 정보 · 종합 의견 · 검토 항목(R1, R2…)을 기록한다. 주어진 키만 갱신."""
        if isinstance(data, list):
            data = {"findings": data}
        if not isinstance(data, dict):
            raise DevTrackError("검토 결과는 JSON 객체 또는 항목 목록이어야 합니다")
        with self.edit(tid) as t:
            rv = dict(t.get("review") or {})
            prev = {f["id"]: f for f in rv.get("findings", [])}
            if isinstance(data.get("pr"), dict):
                pr = {k: data["pr"][k] for k in _PR_KEYS if data["pr"].get(k) not in (None, "")}
                rv["pr"] = dict(rv.get("pr") or {}, **pr)
            if isinstance(data.get("doc"), dict):
                rv["doc"] = dict(rv.get("doc") or {}, **_norm_doc(data["doc"]))
            if data.get("verdict"):
                v = str(data["verdict"]).strip().lower()
                if t.get("type") == "docreview" or rv.get("doc"):  # 문서 리뷰: 제출 가능 / 소폭 수정 / 대폭 보완 / 다시 작성
                    v = v if v in DOC_VERDICTS else _DOC_VERDICT_ALIAS.get(v)
                    allowed = DOC_VERDICTS
                else:
                    v = v if v in VERDICTS else _VERDICT_ALIAS.get(v)
                    allowed = VERDICTS
                if not v:
                    raise DevTrackError("verdict 는 {} 중 하나여야 합니다".format(", ".join(allowed)))
                rv["verdict"] = v
            for key in ("summary", "verdict_reason"):
                if data.get(key):
                    rv[key] = str(data[key]).strip()
            if "reviewers" in data:  # 교차 리뷰를 한 AI 들 (통째로 교체)
                rv["reviewers"] = [dict({k: x[k] for k in ("model", "count", "card") if x.get(k) not in (None, "")}, by=_who(x)) for x in _dicts(data["reviewers"], "reviewers")]
            if "checks" in data:  # 점검 영역은 통째로 교체
                rv["checks"] = _norm_checks(data["checks"] or [])
            if "strengths" in data:
                items = data["strengths"] or []
                rv["strengths"] = [str(x).strip() for x in (items if isinstance(items, list) else [items]) if str(x).strip()]
            if "findings" in data:
                items = data["findings"] or []
                if not isinstance(items, list):
                    raise DevTrackError("findings 는 목록이어야 합니다")
                merged = dict(prev)  # 같은 ID 는 갱신, 새 ID 는 뒤에 추가, 언급 안 된 항목은 유지
                seen = set()
                for i, raw in enumerate(items):
                    rid = _norm_finding_id(_first(raw, "id", "number", "num") if isinstance(raw, dict) else None,
                                           len(prev) + i + 1)
                    if rid in seen:
                        raise DevTrackError("검토 항목 ID 가 중복됩니다: {}".format(rid))
                    seen.add(rid)
                    merged[rid] = normalize_finding(raw, len(prev) + i + 1, base=prev.get(rid))
                rv["findings"] = list(merged.values())
            rv["updated_at"] = now()
            t["review"] = rv
            findings = rv.get("findings", [])
            open_ = [f for f in findings if f["status"] == "open"]
            by_sev = ["{} {}".format(FINDING_SEV_LABEL[s], n) for s in FINDING_SEVERITIES
                      for n in [sum(1 for f in open_ if f["severity"] == s)] if n]
            changed = ["{} {}".format(f["id"], f["status"]) for f in findings
                       if f["id"] in prev and prev[f["id"]].get("status") != f["status"]]
            msg = "검토 결과 기록: 항목 {}개".format(len(findings))
            if by_sev:
                msg += " — " + " · ".join(by_sev)
            if changed:
                msg += " (상태 변경: {})".format(", ".join(changed))
            self._log(t, msg, kind="info", author=author, meta={"review": True})
            return rv

    # ------------------------------------------------------------------ 승인
    @staticmethod
    def _build_choices(t, choices):
        """choices: [] = 검토 항목 중 열린 것 전체, [ID · "ID=설명" · {id,label}, ...] = 지정 항목.
        "ID=설명" 은 검토 항목이 아닌 선택지(예: 브레인스토밍 아이디어)에 이름을 붙인다."""
        findings = {f["id"]: f for f in (t.get("review") or {}).get("findings", [])}
        if not choices:
            src = [f for f in findings.values() if f.get("status") == "open"]
            if not src:
                raise DevTrackError("선택할 검토 항목이 없습니다. 먼저 devtrack review <TID> --findings FILE 로 기록하세요")
        else:
            src = []
            for c in choices:
                if isinstance(c, dict):
                    src.append(dict(c, id=str(c.get("id") or "").strip()))
                    continue
                cid = str(c).strip()
                label = None
                if "=" in cid:
                    cid, label = (x.strip() for x in cid.split("=", 1))
                hit = findings.get(cid)
                if not hit and not (label and not re.match(r"^[Rr]?-?\d+$", cid)):  # 'E3=실험 3' 은 검토 항목 R3 이 아니라 새 선택지다
                    hit = findings.get(_norm_finding_id(cid, cid))
                if label:
                    src.append(dict(hit or {}, id=hit["id"] if hit else cid, label=label))
                else:
                    src.append(hit or {"id": cid, "title": cid})
        out, seen = [], set()
        for c in src:
            if not c.get("id") or c["id"] in seen:
                raise DevTrackError("선택 항목 ID 가 비었거나 중복됩니다: {}".format(c.get("id")))
            seen.add(c["id"])
            item = {"id": c["id"], "label": c.get("label") or c.get("title") or c["id"]}
            for k in ("severity", "plain", "file", "line"):
                if c.get(k) not in (None, ""):
                    item[k] = c[k]
            if c.get("split"):
                item["split"] = True
            item["default"] = bool(c.get("default", c.get("severity") in ("blocker", "major") and not c.get("split")))  # 의견이 갈린 것은 사용자가 정함
            out.append(item)
        return out

    @staticmethod
    def _match_choices(ap, selected):
        ids = [c["id"] for c in ap.get("choices") or []]
        lookup = {i.lower(): i for i in ids}
        out = []
        for s in selected:
            s = str(s).strip()
            hit = lookup.get(s.lower()) or lookup.get(_norm_finding_id(s, s).lower())
            if not hit:
                raise DevTrackError("선택 목록에 없는 항목입니다: {} (가능: {})".format(s, ", ".join(ids)),
                                    en="Not in the list of choices: {} (choose from: {})".format(s, ", ".join(ids)))
            if hit not in out:
                out.append(hit)
        return [i for i in ids if i in out]  # 원래 순서 유지

    def request_approval(self, tid, title, description="", kind=None, artifact_ids=None, commit=None,
                         author=None, choices=None, choices_label=None, skip_review=False):
        """skip_review: 리뷰받기로 한 작업이라도 리뷰 없이 커밋 승인을 요청 (사용자가 그렇게 하라고 한 경우만)."""
        tid = normalize_task_id(tid)
        action = None
        diff_text = None
        review_note = None
        if commit is not None:
            task = self.load(tid)
            repo = commit.get("repo") or (task.get("repo") or {}).get("path")
            if not repo:
                raise DevTrackError("커밋 승인 요청에는 저장소 경로(--repo)가 필요합니다")
            repo = gitops.require_repo(os.path.expanduser(repo))
            message = (commit.get("message") or "").strip()
            if not message:
                raise DevTrackError("커밋 승인 요청에는 커밋 메시지(-m)가 필요합니다")
            files = list(commit.get("files") or [])
            push, remote = bool(commit.get("push", True)), commit.get("remote") or "origin"
            branch = _check_commit_target(repo, files, commit.get("branch"), push, remote)  # 승인받은 뒤에야 틀린 것이 드러나지 않게
            changes = gitops.capture_changes(repo, files)
            diff_text = changes["diff"]
            if not diff_text.strip():
                raise DevTrackError("커밋할 변경 사항이 없습니다: {}{}".format(
                    repo, " (모두 뺀 파일: {})".format(gitops.excluded_text(changes["excluded"]))
                    if changes["excluded"] else ""))
            action = {
                "type": "git_commit_push",
                "repo": repo,
                "branch": branch,
                "remote": remote,
                "remote_url": gitops.remote_url(repo, remote),
                "message": message,
                "files": files,
                "push": push,
                "fingerprint": gitops.fingerprint(diff_text),
                "fp": 2,  # 지문 계산법 (없으면 gitops.old_fingerprint)
                "stat": gitops.diffstat(diff_text),
                "paths": changes["paths"],
                "excluded": changes["excluded"],  # diff · 커밋에서 뺀 빌드 결과물 · 비밀일 수 있는 파일
            }
            action["merge"] = gitops.merge_heads(repo)  # 병합하던 중이면 함께 들어가는 부모
            gitops.check_merge(repo, gitops.next_parents(repo), gitops.snapshot_tree(repo, changes["paths"]))
            if push:  # 아직 올리지 않은 앞선 커밋 — push 하면 함께 올라가므로 사용자가 보고 정한다. 이름은 앞의 몇 개만, 견주는 것은 모두(ahead_from)
                ahead = gitops.unpushed(repo, remote)
                action.update(ahead=[{"commit": c, "subject": s} for c, s in gitops.subjects(repo, ahead["ids"][:gitops.AHEAD_SHOWN])],
                              ahead_count=len(ahead["ids"]), ahead_from={"tips": ahead["tips"], "base": ahead["base"]})
                if not ahead["known"]:  # 원격을 가져온 적이 없어 무엇이 이미 올라갔는지 모른다
                    action["ahead_unknown"] = True
            review_note = self._commit_review_check(task, repo, changes, skip_review)
            kind = kind or "commit"
        kind = kind or "general"
        if kind not in APPROVAL_KINDS:
            raise DevTrackError("승인 유형은 {} 중 하나여야 합니다".format(", ".join(APPROVAL_KINDS)))
        with self.edit(tid) as t:
            if t["status"] == "cancelled":
                raise DevTrackError("취소된 작업입니다: {} — 다시 하려면 사용자가 재개해야 합니다 (devtrack resume)".format(tid),
                                    en="{} is cancelled — the user has to resume it first (devtrack resume)".format(tid))
            ids = []
            for a in artifact_ids or []:
                fid = normalize_item_id(a, "F")
                self._find(t.get("artifacts", []), fid, "결과물")
                ids.append(fid)
            aid = self._next(t, "A")
            if diff_text is not None:
                art = self._add_artifact(t, text=diff_text, filename="{}_changes.diff".format(aid),
                                         title=("Commit changes ({})" if _lang.task_lang(t) == "en" else "커밋 변경사항 ({})")
                                         .format(aid), kind="diff", author=author)
                ids.insert(0, art["id"])
            approval = {
                "id": aid,
                "title": title,
                "description": description or "",
                "kind": kind,
                "status": "pending",
                "created_at": now(),
                "author": author or t.get("agent"),
                "artifacts": ids,
            }
            if action:
                approval["action"] = action
            if review_note:
                approval["review"] = review_note
            if choices is not None:
                approval["choices"] = self._build_choices(t, choices)
                approval["choices_label"] = (choices_label or "").strip() or "진행할 항목 선택"
            return self._append_approval(t, approval, author)

    def _append_approval(self, t, approval, author):
        t.setdefault("approvals", []).append(approval)
        if t["status"] != "awaiting_approval":
            t["status_before_approval"] = t["status"]
        t["status"] = "awaiting_approval"
        self._log(t, "승인 요청: " + approval["title"], kind="approval", author=author, ref=approval["id"],
                  meta={"kind": approval["kind"]})
        return approval

    def decide(self, tid, aid, decision, comment="", by=USER, selected=None, mail=None):
        status = DECISIONS.get(str(decision).lower())
        if not status:
            raise DevTrackError("결정은 approve / changes / reject 중 하나여야 합니다",
                                en="The decision must be approve, changes or reject")
        aid = normalize_item_id(aid, "A")
        if isinstance(selected, str):
            selected = [s for s in re.split(r"[\s,]+", selected) if s]
        with self.edit(tid) as t:
            if mail and _has_mail(t, mail):
                raise MailRecorded(t["id"])
            ap = self._find(t.get("approvals", []), aid, "승인 요청")
            if ap["status"] != "pending":
                raise DevTrackError("이미 처리된 승인 요청입니다 ({}: {})".format(aid, ap["status"]),
                                    en="This approval request was already handled ({}: {})".format(aid, ap["status"]))
            picked = None
            if ap.get("choices"):
                picked = self._match_choices(ap, selected or [])
                if status == "approved" and not picked:
                    raise DevTrackError("승인하려면 항목을 하나 이상 선택하세요 ({})".format(
                        ", ".join(c["id"] for c in ap["choices"])),
                        en="Select at least one item to approve ({})".format(", ".join(c["id"] for c in ap["choices"])))
            elif selected:
                raise DevTrackError("이 승인 요청에는 선택할 항목이 없습니다", en="This approval request has no items to choose")
            ap.update({"status": status, "decided_at": now(), "decided_by": by,
                       "comment": (comment or "").strip(), "agent_ack": False})
            if mail:  # 우편함으로 온 결정 (mail_done)
                ap["mail"] = mail
            msg = "{}: {}".format(DECISION_LABEL[status], ap["title"])
            if picked is not None:
                ap["selected"] = picked
                if picked:
                    msg += " (선택: {})".format(", ".join(picked))
            self._log(t, msg, kind="decision", author=by,
                      ref=aid, detail=ap["comment"] or None, meta={"decision": status})
            if not any(a["status"] == "pending" for a in t["approvals"]):
                t["status"] = "in_progress" if status == "approved" else "changes_requested"
            return ap

    def withdraw_approval(self, tid, aid, reason="", author=None):
        """결정 전인 승인 요청을 요청한 쪽이 거둔다 (예: 변경을 더해 커밋 요청을 다시 올릴 때). 상태 withdrawn."""
        with self.edit(tid) as t:
            ap = self._find(t.get("approvals", []), normalize_item_id(aid, "A"), "승인 요청")
            if ap["status"] != "pending":
                raise DevTrackError("{} 은(는) 이미 결정되었습니다 ({})".format(ap["id"], ap["status"]))
            ap.update({"status": "withdrawn", "decided_at": now(), "decided_by": author or t.get("agent"),
                       "comment": (reason or "").strip()})
            if t.get("status") == "awaiting_approval" and not any(a["status"] == "pending" for a in t["approvals"]):
                before = t.pop("status_before_approval", None)
                t["status"] = before if before in ("done", "blocked", "changes_requested") else "in_progress"
            self._log(t, "승인 요청 철회: " + ap["title"], kind="approval", author=author, ref=ap["id"],
                      detail=(reason or "").strip() or None, meta={"withdrawn": True})
            return ap

    @staticmethod
    def _commit_review_check(task, repo, changes, skip_review):
        """리뷰받기로 한 작업은 리뷰를 통과한 코드 그대로일 때만 커밋 승인을 요청할 수 있다. 승인 요청에 붙일 리뷰 요약을 돌려준다."""
        loop = task.get("review_loop") or {}
        if not loop.get("reviewer"):
            return None
        if loop.get("kind") == "doc":  # 논문 · 문서 심사는 커밋을 막지 않는다 (초안도 자주 커밋함) — 요약만 붙인다
            last = (loop.get("history") or [{}])[-1]
            return {"reviewer": loop["reviewer"], "kind": "doc", "task": loop.get("task"), "round": last.get("round", 0),
                    "rounds": loop.get("rounds"), "state": loop.get("state") or "planned",
                    "verdict": last.get("verdict"), "open": last.get("open") or [], "skipped": False}
        history = loop.get("history") or []
        last = history[-1] if history else {}
        state = loop.get("state") or "planned"
        note = {"reviewer": loop["reviewer"], "model": loop.get("model"), "effort": loop.get("effort"),
                "task": loop.get("task"), "round": last.get("round", 0), "rounds": loop.get("rounds"),
                "state": state, "open": last.get("open") or [], "skipped": bool(skip_review)}
        if skip_review:
            return note
        hint = " (사용자가 리뷰 없이 커밋하라고 했으면 --skip-review)"
        if state == "approved":
            if gitops.snapshot_tree(repo, changes["paths"]) != last.get("tree"):
                raise DevTrackError("{}차 리뷰를 통과한 뒤 코드가 바뀌었습니다 — devtrack review-request {} 로 바뀐 부분을 "
                                    "다시 리뷰받으세요{}".format(last.get("round"), task["id"], hint))
            return note
        if state == "exhausted":
            return note
        raise DevTrackError("아직 리뷰를 통과하지 않았습니다 ({}) — devtrack review-request {} 로 {} 의 리뷰를 "
                            "받으세요{}".format(REVIEW_STATES.get(state, state), task["id"], loop["reviewer"], hint))

    def apply_approval(self, tid, aid, force=False, dry_run=False, author=None, message=None):
        """승인된 요청을 반영한다. message: 사용자가 승인하며 고쳐 쓴 커밋 메시지 (결정 코멘트에 있는 글이어야 한다)."""
        tid = normalize_task_id(tid)
        aid = normalize_item_id(aid, "A")
        t = self.load(tid)
        if t["status"] == "cancelled":
            raise DevTrackError("취소된 작업입니다: {} — 다시 하려면 사용자가 재개해야 합니다 (devtrack resume)".format(tid),
                                en="{} is cancelled — the user has to resume it first (devtrack resume)".format(tid))
        ap = self._find(t.get("approvals", []), aid, "승인 요청")
        if ap["status"] != "approved":
            raise DevTrackError("승인되지 않은 요청입니다 ({}: {})".format(aid, ap["status"]))
        if ap.get("routing"):
            return self._apply_routing(tid, aid, force, dry_run, author)
        action = ap.get("action") or {}
        if action.get("type") != "git_commit_push":
            raise DevTrackError("실행할 작업(commit/push)이 연결되지 않은 승인 요청입니다")
        repo = gitops.require_repo(action["repo"])
        push, remote, branch = action.get("push", True), action.get("remote") or "origin", action.get("branch")
        if ap.get("applied"):  # 커밋은 됐는데 올리지 못한 것 → 올리기만 다시
            return self._push_again(tid, aid, repo, action, ap["applied"], dry_run, author)
        message = _approved_message(ap, message)
        # 앞서 적용하다 끊김: 그때 만든 커밋이 브랜치에 놓였으면 다시 커밋하지 않고 마무리한다
        half = ap.get("applying") or {}
        sha = half["commit"] if gitops.landed(repo, half.get("commit"), branch) else None
        if sha:
            parents, forced = half["parents"], bool(half.get("forced"))
        else:
            parents = gitops.next_parents(repo)
            changes = gitops.capture_changes(repo, action.get("files"))
            same = action.get("fingerprint") == (gitops.fingerprint(changes["diff"]) if action.get("fp") else
                                                 gitops.old_fingerprint(repo, action.get("files")))
            forced = not same or action.get("merge", parents[1:]) != parents[1:]
        if forced and not sha and not force:
            stray = gitops.subjects(repo, parents[:1]) if half.get("parents") and half["parents"][:1] != parents[:1] else []
            raise DevTrackError(
                "승인 요청 이후 변경 사항이 달라졌습니다. 새 승인 요청을 만들거나, "
                "달라진 내용을 확인했다면 --force 로 실행하세요." + "".join(
                    " (앞서 적용하다 끊긴 뒤 생긴 커밋 {} {} 은(는) 승인한 것과 다릅니다)".format(c[:8], x) for c, x in stray),
                en="The changes are not the ones that were approved. Make a new approval request, or use --force once the user has checked the difference." + "".join(
                    " (Commit {} {}, made after an earlier apply was cut off, is not what was approved)".format(c[:8], x) for c, x in stray))
        if push and not branch:
            raise DevTrackError("브랜치 없이(detached HEAD) 요청한 커밋이라 올릴 곳이 없습니다 — 브랜치를 만든 뒤 새로 요청하세요",
                                en="This commit was requested without a branch (detached HEAD), so there is nowhere to push it — create a branch and request again")
        if push and not force:  # push 하면 앞선 커밋도 함께 올라간다 — 사용자가 본 것만
            self._check_ahead(repo, remote, action, parents)
        if dry_run:
            return {"dry_run": True, "repo": repo, "branch": branch, "message": message,
                    "files": action.get("files") or [], "push": push}
        if not sha:
            if not changes["paths"]:
                raise DevTrackError("커밋할 변경 사항이 없습니다.", en="There is nothing to commit.")
            tree = gitops.snapshot_tree(repo, changes["paths"])
            if not gitops.holds(repo, parents[0] if parents else None, tree, changes):
                raise DevTrackError("적용하는 사이 파일이 바뀌었습니다 — 커밋하지 않았습니다. 파일을 고치는 일이 끝난 뒤 다시 실행하세요",
                                    en="The files changed while this was being applied — nothing was committed. Run it again once nothing is editing them")
            sha = gitops.make_commit(repo, message, tree, parents, branch)  # diff 에 넣은 파일만. 아직 브랜치는 그대로
            with self.edit(tid) as t:  # 브랜치에 놓기 전에 커밋 ID 를 — 그 뒤 언제 끊겨도 바로 이 커밋을 찾아 마무리한다
                self._find(t["approvals"], aid, "승인 요청")["applying"] = {"at": now(), "by": author, "branch": branch, "parents": parents, "commit": sha, "forced": forced}
            try:
                gitops.land(repo, sha, branch)
            except (DevTrackError, OSError):
                if not gitops.landed(repo, sha, branch):  # 놓인 뒤에 난 오류면 커밋은 된 것 — 이어서 마무리한다
                    with self.edit(tid) as t:
                        self._find(t["approvals"], aid, "승인 요청").pop("applying", None)
                    raise
        try:
            gitops.settle(repo, sha, branch)  # 놓은 뒤 스테이징을 바꾸지 못하고 끊겼으면 마저 (push · 성공 기록보다 먼저)
        except OSError as e:
            raise DevTrackError("커밋 {} 은(는) 됐지만 스테이징을 마무리하지 못했습니다 ({}) — 까닭을 고친 뒤 같은 명령을 다시 실행하세요".format(sha[:8], e),
                                en="Commit {} was made, but the staging area could not be updated ({}) — fix the cause and run the same command again".format(sha[:8], e))
        message = gitops.head_commit(repo, sha)["message"]  # 기록에는 실제로 커밋된 메시지를 (훅이 꼬리말을 더했을 수 있음)
        error = gitops.push(repo, branch, sha, remote) if push else None
        result = {"commit": sha, "branch": branch or gitops.current_branch(repo), "pushed": push and not error, "push_error": error}
        with self.edit(tid) as t:
            loop = t.get("review_loop")
            if loop and loop.get("reviewer") and loop.get("history") and loop.get("kind") != "doc":
                # 리뷰받은 코드가 커밋됨 — 이 작업의 다음 변경은 다시 리뷰받고, 횟수도 새로 센다 (논문 심사는 원고가 기준이라 그대로 이어진다)
                loop.update(state="planned", cycle_start=len(loop["history"]))
            ap = self._find(t["approvals"], aid, "승인 요청")
            ap.pop("applying", None)
            ap["applied"] = {"at": now(), "commit": sha, "branch": result["branch"],
                             "pushed": result["pushed"], "push_error": error, "by": author}
            ap["agent_ack"] = True
            short, subject = sha[:8], message.splitlines()[0]
            if not gitops.same_message(message, action["message"]):
                ap["applied"]["message"] = message
            if forced:  # --force: 승인한 diff 와 다른 것이 커밋됐다 — 무엇이 커밋됐는지 남긴다 (끊겼다 이어 해도 같게 그 커밋에서)
                art = self._add_artifact(t, text=gitops.tree_diff(repo, parents[0] if parents else None, sha), filename="{}_applied.diff".format(aid), kind="diff", author=author,
                                         title=("What was committed ({})" if _lang.task_lang(t) == "en" else "실제로 커밋한 변경 ({})").format(aid))
                ap["applied"].update(forced=True, diff=art["id"])
                self._log(t, "승인한 변경과 다른 내용을 커밋함 (--force) — 실제 변경 {}".format(art["id"]), kind="warning", author=author, ref=aid)
            if error:
                self._log(t, "커밋 완료, 푸시 실패: {} ({})".format(subject, short), kind="error",
                          author=author, ref=aid, detail=error)
            else:
                self._log(t, "커밋{} 완료: {} ({})".format(" 및 푸시" if result["pushed"] else "", subject, short),
                          kind="commit", author=author, ref=aid,
                          meta={"commit": sha, "branch": result["branch"], "remote_url": action.get("remote_url")})
        return result

    @staticmethod
    def _check_ahead(repo, remote, action, tips):
        """tips 를 push 하면 함께 올라가는데 승인 요청에 없던 커밋이 있으면 거절한다."""
        src = action.get("ahead_from")
        seen = gitops.reachable(repo, src["tips"], src["base"]) if src else {c["commit"] for c in action.get("ahead") or []}
        more = [c for c in gitops.unpushed(repo, remote, tips)["ids"] if c not in seen]
        if more:
            names = " · ".join("{} {}".format(c[:8], x) for c, x in gitops.subjects(repo, more[:5])) + (" …" if len(more) > 5 else "")
            raise DevTrackError("승인 요청에 없던 커밋 {}개가 함께 올라갑니다: {} — 먼저 따로 올리거나 새로 승인받으세요 (사용자가 확인했으면 --force)".format(len(more), names),
                                en="Pushing would also publish {} commit(s) the approval did not list: {} — push them separately or ask for a new approval (--force once the user has confirmed)".format(len(more), names))

    def _push_again(self, tid, aid, repo, action, applied, dry_run, author):
        """커밋한 뒤 올리지 못한 승인 요청을 다시 올린다 — 승인받은 그 커밋까지만."""
        sha, branch = applied.get("commit") or "", applied.get("branch")
        if applied.get("pushed") or not applied.get("push_error") or not branch:
            raise DevTrackError("이미 적용된 요청입니다 (commit {})".format(sha[:10]), en="Already applied (commit {})".format(sha[:10]))
        if dry_run:
            return {"dry_run": True, "repo": repo, "branch": branch, "message": action["message"], "files": [], "push": True}
        error = gitops.push(repo, branch, sha, action.get("remote") or "origin")
        with self.edit(tid) as t:
            done = self._find(t["approvals"], aid, "승인 요청")["applied"]
            done.update(pushed=not error, push_error=error)
            subject = (done.get("message") or action["message"]).splitlines()[0]
            if error:
                self._log(t, "커밋 완료, 푸시 실패: {} ({})".format(subject, sha[:8]), kind="error", author=author, ref=aid, detail=error)
            else:
                self._log(t, "커밋 및 푸시 완료: {} ({})".format(subject, sha[:8]), kind="commit", author=author, ref=aid,
                          meta={"commit": sha, "branch": branch, "remote_url": action.get("remote_url")})
        return {"commit": sha, "branch": branch, "pushed": not error, "push_error": error}

    def request_routing(self, tid, table, changes, patch, again=False, author=None):
        """실적표의 선택표 변경 제안 한 묶음(record.by_slot)을 승인 요청으로 올린다 → 승인 요청. 표는 아직 그대로다. table: 제안을 계산할 때 읽은 표 —
        요청에 적는 근거와 적용할 때 견주는 값(base)이 같은 표에서 나오게, 그사이 바뀌었으면 거절한다.
        같은 변경이 결정 · 적용을 기다리거나 전에 거절됐으면 거절한다 (거절된 것은 again 이면 다시 묻는다. 승인됐지만 표가 바뀌어 적용할 수 없게 된 것은 새로 묻는다)."""
        from . import record, routing
        kind, tier = changes[0]["kind"], changes[0]["tier"]
        base = routing.slot(table, kind, tier, record.priced(changes))
        with self.edit(tid) as t:
            table = routing.load(self.root)
            if routing.slot(table, kind, tier, base["usd"]) != base:
                raise DevTrackError("제안을 계산하는 사이 선택표의 이 칸({} · {})이 바뀌었습니다 — 다시 실행하세요".format(routing.KINDS[kind], tier),
                                    en="This part of the routing table ({}, {}) changed while the proposal was being worked out — run it again".format(kind, tier))
            if t["status"] in ("done", "cancelled"):
                raise DevTrackError("{} 은(는) {} 작업입니다 — 진행 중인 작업에서 제안하세요".format(t["id"], STATUSES[t["status"]]),
                                    en="{} is {} — propose from an open task".format(t["id"], t["status"]))
            tasks = self.routing_tasks()
            old = record.asked(tasks, patch)
            state = old[1]["status"] if old else None
            gone = bool(old) and record.stale(table, old[1])
            if gone and state == "pending":
                raise DevTrackError("같은 변경을 물은 요청이 결정을 기다리는데, 그 뒤 선택표가 바뀌어 승인돼도 적용할 수 없습니다: {0} {1} — devtrack withdraw {0} {1} 로 거둔 뒤 다시 제안하세요".format(old[0], old[1]["id"]),
                                    en="A request for the same change is still waiting, but the routing table changed since, so it could not be applied: {0} {1} — take it back with devtrack withdraw {0} {1}, then propose again".format(old[0], old[1]["id"]))
            gone = gone and state == "approved"
            if state in ("pending", "approved") and not gone:
                raise DevTrackError("같은 변경이 이미 {}: {} {}".format("결정을 기다립니다" if state == "pending" else "승인됐습니다 (devtrack apply 로 적용)", old[0], old[1]["id"]),
                                    en="The same change is already {}: {} {}".format("waiting for a decision" if state == "pending" else "approved (use devtrack apply)", old[0], old[1]["id"]))
            if old and not again and not gone:
                raise DevTrackError("사용자가 전에 받아들이지 않은 변경입니다: {} — 다시 묻기로 했으면 --again".format(record.ref(old)), en="The user did not accept this change before: {} — add --again to ask once more".format(record.ref(old, True)))
            lang = _lang.task_lang(t)
            title, text = record.request_text(table, changes, patch, lang)
            if old:
                T = record.TEXT["en" if lang == "en" else "ko"]
                text += "\n\n" + T["before"].format(state=state.replace("_", " ") if lang == "en" else DECISION_LABEL[state], ref=record.ref(old, lang == "en")) + (T["gone"] if gone else "")
            return self._append_approval(t, {
                "id": self._next(t, "A"), "title": title, "description": text, "kind": "general", "status": "pending", "created_at": now(), "author": author or t.get("agent"),
                "artifacts": [], "routing": {"kind": kind, "tier": tier, "patch": patch, "base": base, "seq": record.next_seq(tasks)}}, author)

    def _apply_routing(self, tid, aid, force, dry_run, author):
        """승인된 선택표 변경을 기록 폴더의 routing.json 에 더한다. 요청한 뒤 제안이 기댄 값(그 종류 · 등급의 칸 · 견준 단가)이 바뀌었으면 거절 (--force 면 지금 표에 더함).
        같은 변경을 뒤에 다시 물었으면 그쪽 결정을 따른다 (force 라도, 그 작업을 지웠어도). 되돌리는 방법은 적용 직전의 파일에서 만들어 진행 기록에 남긴다.
        선택표를 쓰기 전에 이전 값(routing.applying)을 먼저 저장한다 — 쓴 뒤 작업 기록을 저장하지 못하고 끊겨도, 다시 실행하면 그 값으로 마무리한다."""
        from . import record, routing
        with self.edit(tid) as t:
            ap = self._find(t["approvals"], aid, "승인 요청")
            info = ap["routing"]
            if ap["status"] != "approved" or info.get("applied"):
                raise DevTrackError("이미 적용했거나 승인되지 않은 요청입니다 ({})".format(aid), en="Already applied, or not approved ({})".format(aid))
            last = record.asked(self.routing_tasks(), info["patch"], applied=True)
            if last and (last[0], last[1]["id"]) != (t["id"], ap["id"]):
                raise DevTrackError("같은 변경을 뒤에 다시 물었습니다: {} — 그 요청의 결정을 따르세요".format(record.ref(last)),
                                    en="The same change was asked again later: {} — follow the decision on that request".format(record.ref(last, True)))
            before, data = routing.patched(self.root, info["patch"])
            half = info.get("applying")
            wrote = bool(half) and before == data  # 선택표는 썼는데 적용 표시를 남기지 못하고 끊김 → 마무리만
            if not wrote and record.stale(routing.load(self.root), ap) and not force:
                raise DevTrackError("승인을 요청한 뒤 선택표({})의 이 칸이나 견준 단가가 바뀌었습니다 — devtrack route 로 다시 보고 새로 제안하거나(route --propose), 사용자가 확인했으면 --force 로 더하세요".format(routing.override_path(self.root)),
                                    en="This part of the routing table, or a price used in the comparison, changed after the request — check devtrack route and propose again (route --propose), or add it with --force once the user has confirmed")
            was = record.prior(before, info["patch"], half and half["was"])
            undo = record.undo_text(was, info["patch"], _lang.task_lang(t))
            out = {"routing": True, "path": routing.override_path(self.root), "table": data, "undo": undo, "dry_run": dry_run}
            if not dry_run:
                if not wrote:
                    info["applying"] = {"at": now(), "by": author, "was": was}
                    self._save(t)
                    self._write_json(out["path"], data)
                info.pop("applying")
                info["applied"] = {"at": now(), "by": author}
                ap["agent_ack"] = True
                self._log(t, "선택표 변경 적용: " + ap["title"], kind="success", author=author, ref=aid, detail="`{}`\n\n{}".format(json.dumps(info["patch"], ensure_ascii=False), undo))
        if not dry_run:
            self.refresh_models()
        return out

    def ack_decision(self, tid, aid):
        aid = normalize_item_id(aid, "A")
        with self.edit(tid) as t:
            ap = self._find(t.get("approvals", []), aid, "승인 요청")
            ap["agent_ack"] = True
            return ap

    # ------------------------------------------------------------------ 받은 편지함 (에이전트용)
    def _comment_artifact(self, t, e):
        """결과물에 대해 보낸 사용자 메시지면 그 결과물 정보 (받은 편지함 항목에 붙임). 그사이 결과물이 지워졌으면 보낼 때의 제목만."""
        fid = (e.get("meta") or {}).get("artifact")
        if not fid:
            return {}
        a = next((x for x in t.get("artifacts", []) if x.get("id") == fid), None)
        out = {"artifact": fid, "artifact_title": (a or {}).get("title") or e["meta"].get("artifact_title") or "",
               "artifact_version": e["meta"].get("version")}
        if a:
            out.update(artifact_latest=a.get("version", 1), artifact_category=a.get("category") or "result",
                       artifact_filename=a.get("filename"), artifact_file=self._artifact_file(t["id"], a),
                       artifact_url=a.get("url"))
        else:
            out["artifact_missing"] = True
        return out

    def _one(self, tid):
        """작업 하나만 (목록으로, 없으면 빈 목록) — 전용 실행기마다 입력을 볼 때 작업 전부를 읽지 않게."""
        try:
            return [self.load(tid)]
        except TaskMissing:
            return []
        except ValueError as e:
            sys.stderr.write("[devtrack] {} 읽기 실패: {}\n".format(tid, e))
            return []

    def inbox(self, ack=False, agent=None, task=None):
        """에이전트가 처리해야 할 사용자 입력: 새 작업 지시, 사용자 메시지, 승인/수정 결정, 취소/삭제/완료 처리 알림.

        agent: 이 AI 에게 배정된 작업(또는 담당이 정해지지 않은 작업)의 입력만 (None 이면 전부)
        task: 이 작업의 입력만
        ack: 돌려준 항목을 처리됨으로 표시 (다른 AI · 다른 작업의 항목은 건드리지 않음)"""
        task = normalize_task_id(task) if task else None
        items = []
        for t in self._one(task) if task else self.all_tasks():
            if not agent_matches(t.get("agent"), agent):
                continue
            of = t.get("review_of") or {}
            base = {"task_id": t["id"], "title": t["title"], "agent": t.get("agent"), "task_type": t["type"],
                    "lang": _lang.task_lang(t),
                    "model": t.get("model"), "effort": t.get("effort"),
                    "review_of": of.get("task"), "review_same_session": bool(of.get("same_session")),
                    "dedicated": _dedicated_brief(t, keep_done=True), "orchestrate": bool(t.get("orchestrate"))}
            c = t.get("cancelled") or {}
            if t["status"] == "cancelled" and c.get("agent_ack") is False:
                items.append(dict(base, type="cancelled", reason=c.get("reason", ""), ts=c.get("at")))
            d = t.get("completed") or {}
            if t["status"] == "done" and d.get("agent_ack") is False:
                items.append(dict(base, type="completed", reason=d.get("note", ""), ts=d.get("at")))
            if t["status"] == "queued":
                rs = t.get("resumed") or {}
                items.append(dict(base, type="new_task", instruction=t.get("instruction", ""), task_type=t["type"],
                                  repo=t.get("repo") or {}, ts=rs.get("at") or t["created_at"],
                                  related=t.get("related") or [], review=_loop_summary(t.get("review_loop")),
                                  attachments=self._sent_list(t, t.get("sent_files")),
                                  resumed={"at": rs.get("at"), "by": rs.get("by"), "note": rs.get("note") or ""}
                                  if rs else None))
            for e in t.get("log", []):
                if e.get("author") == USER and e.get("kind") == "user" and e.get("ack") is False:
                    items.append(dict(base, type="comment", id=e["id"], message=e["message"], ts=e["ts"],
                                      attachments=self._sent_list(t, (e.get("meta") or {}).get("attachments")),
                                      **self._comment_artifact(t, e)))
                elif e.get("kind") == "agent" and e.get("ack") is False:
                    items.append(dict(base, type="agent_message", id=e["id"], message=e["message"],
                                      sender=e.get("author"), ts=e["ts"]))
                elif (e.get("meta") or {}).get("run_event") and e.get("ack") is False:
                    m = e["meta"]
                    items.append(dict(base, type="run", id=e["id"], message=e["message"], run=m.get("run"),
                                      event=m["run_event"], wave=m.get("wave"), card=m.get("card"), ts=e["ts"]))
            for ap in t.get("approvals", []):
                if ap["status"] != "pending" and ap.get("agent_ack") is False:
                    items.append(dict(base, type="decision", id=ap["id"], approval_title=ap["title"],
                                      decision=ap["status"], comment=ap.get("comment", ""),
                                      has_action=bool(ap.get("action") or ap.get("routing")), selected=ap.get("selected"),
                                      selected_labels=_choice_labels(ap), ts=ap.get("decided_at")))
        for d in self.deleted_tasks():
            if d.get("ack") is False and (not task or d.get("id") == task) and agent_matches(d.get("agent"), agent):
                items.append({"type": "deleted", "task_id": d["id"], "title": d.get("title", ""),
                              "agent": d.get("agent"), "ts": d.get("at"), "dedicated": d.get("dedicated")})
        if ack:
            self.ack_inbox(items)
        items.sort(key=lambda x: x.get("ts") or "")
        return items

    @staticmethod
    def _ack_items(t, its):
        for it in its:
            if it["type"] in ("comment", "agent_message", "run"):
                e = next((x for x in t.get("log", []) if x.get("id") == it["id"]), None)
                if e is not None:
                    e["ack"] = True
            elif it["type"] == "cancelled":
                if t.get("cancelled"):
                    t["cancelled"]["agent_ack"] = True
            elif it["type"] == "completed":
                if t.get("completed"):
                    t["completed"]["agent_ack"] = True
            elif it["type"] == "decision":
                ap = next((x for x in t.get("approvals", []) if x.get("id") == it["id"]), None)
                if ap is not None:
                    ap["agent_ack"] = True

    def ack_inbox(self, items):
        """주어진 받은 편지함 항목만 처리됨으로 표시한다 (새 작업은 시작하면 저절로 빠지므로 표시할 것 없음)."""
        by_task, deleted = {}, set()
        for it in items:
            if it["type"] == "deleted":
                deleted.add(it["task_id"])
            elif it["type"] != "new_task":
                by_task.setdefault(it["task_id"], []).append(it)
        for tid, its in by_task.items():
            if not self.has_task(tid):
                continue  # 그사이 삭제됨
            with self.edit(tid) as t:
                self._ack_items(t, its)
        if deleted:
            with self.locked():
                rest = self.deleted_tasks()
                for d in rest:
                    if d.get("id") in deleted:
                        d["ack"] = True
                self._write_json(self.deleted_path, {"deleted": rest}, mode=0o600)

    # ------------------------------------------------------------------ 받은 편지함 대기 (inbox --wait)
    @staticmethod
    def inbox_key(it):
        if it["type"] == "new_task":  # 재개한 작업은 새 입력 (예전에 본 새 작업과 다른 키 — 기다리던 AI 가 깨어나게)
            rs = it.get("resumed") or {}
            return "task:" + it["task_id"] + (":resumed:" + str(rs.get("at")) if rs else "")
        if it["type"] == "comment":
            return "comment:{}:{}".format(it["task_id"], it["id"])
        if it["type"] == "agent_message":
            return "agent:{}:{}".format(it["task_id"], it["id"])
        if it["type"] == "run":
            return "run:{}:{}".format(it["task_id"], it["id"])
        if it["type"] in ("cancelled", "deleted", "completed"):
            return "{}:{}:{}".format(it["type"], it["task_id"], it.get("ts") or "")
        return "decision:{}:{}:{}".format(it["task_id"], it["id"], it.get("ts") or "")

    def _seen_path(self, agent):
        # 점(.)으로 시작하는 디렉토리는 publish / 웹 서버에서 제외된다. 'AI@대화' 는 대화별 기록 (새 입력 알림 줄)
        name, _, sess = (agent or "agent").partition("@")
        return os.path.join(self.root, ".agent", "inbox-seen-{}{}.json".format(
            _safe_name(name), "@" + _safe_name(sess) if sess else ""))

    def inbox_seen(self, agent):
        try:
            with open(self._seen_path(agent), encoding="utf-8") as fh:
                return set(json.load(fh).get("seen", []))
        except (OSError, ValueError):
            return set()

    def prune_seen(self, days=14):
        """오래된 대화별 '본 것' 기록(inbox-seen-<AI>_<대화>.json — 새 입력 알림 줄용)을 지운다. 실패해도 조용히."""
        limit = time.time() - days * 86400
        for p in glob.glob(os.path.join(self.root, ".agent", "inbox-seen-*@*.json")):
            try:
                if "@watch" not in os.path.basename(p) and os.path.getmtime(p) < limit:  # 실행기 것은 지우면 예전 입력을 다시 처리한다
                    os.remove(p)
            except OSError:
                pass

    def mark_inbox_seen(self, agent, items, merge=False):
        """에이전트가 본 항목을 기록한다. 현재 받은 편지함에 남아 있는 항목만 유지.
        merge: 일부(예: 한 작업)만 본 경우 — 기존 기록에 더한다."""
        keys = {self.inbox_key(it) for it in items}
        if merge:
            keys |= self.inbox_seen(agent)
        keys = sorted(keys)
        self._write_json(self._seen_path(agent), {"agent": agent, "updated_at": now(), "seen": keys})

    # ------------------------------------------------------------------ AI 세션 ↔ 작업 (devtrack hook)
    # 대화형 AI(Claude Code · Codex)는 단계 사이에만 inbox 를 보므로, 작업 도중의 취소 · 삭제를 모른다.
    # 기록 명령을 실행한 세션을 작업별로 적어 두고, 도구 실행 전 훅이 그 세션의 작업만 확인한다.
    def _session_path(self, session):
        return os.path.join(self.root, ".agent", "sessions", _safe_name(session) + ".json")

    def session_tasks(self, session):
        try:
            with open(self._session_path(session), encoding="utf-8") as fh:
                return [t for t in json.load(fh).get("tasks", []) if isinstance(t, str)]
        except (OSError, ValueError, AttributeError):
            return []

    SESSION_RENEW = 3600  # 초: 같은 작업을 이어 가도 이만큼 지나면 다시 적는다 (live.CHAT_RECENT 보다 짧게)

    def note_session_task(self, session, tid, keep_days=30, watch=False):
        """AI 세션이 이 작업을 하고 있다고 적어 둔다 (current: 마지막으로 기록한 작업, watch: 실행기가 띄운 대화).
        오래된 세션 기록은 이때 정리한다. → 이 세션의 작업이 바뀌었으면 True."""
        tid = normalize_task_id(tid)
        tasks = self.session_tasks(session)
        path = self._session_path(session)
        try:
            with open(path, encoding="utf-8") as fh:
                was = json.load(fh).get("current")
            if was == tid and tid in tasks and time.time() - os.path.getmtime(path) < self.SESSION_RENEW:
                return False
        except (OSError, ValueError, AttributeError):
            was = None
        self._write_json(path, {"session": session, "updated_at": now(), "current": tid, "watch": bool(watch),
                                "tasks": tasks if tid in tasks else tasks + [tid]})
        cutoff = time.time() - keep_days * 86400
        d = os.path.dirname(path)
        for name in os.listdir(d):
            p = os.path.join(d, name)
            try:
                if name.endswith(".json") and os.path.getmtime(p) < cutoff:
                    os.unlink(p)
            except OSError:
                pass
        return was != tid

    def stop_notice(self, tid):
        """사용자가 취소 · 삭제 · 완료 처리했는데 AI 가 아직 확인(inbox --ack)하지 않은 작업이면 그 내용, 아니면 None.
        이미 끝난(완료) 작업을 지운 경우는 멈출 일이 없으므로 제외한다."""
        tid = normalize_task_id(tid)
        path = os.path.join(self.tasks_dir, tid, "task.json")
        if os.path.exists(path):
            t = self.load(tid)
            c = t.get("cancelled") or {}
            if t.get("status") == "cancelled" and c.get("agent_ack") is False and c.get("was") != "done":
                return {"type": "cancelled", "task_id": tid, "title": t.get("title", ""),
                        "reason": c.get("reason") or "", "at": c.get("at")}
            d = t.get("completed") or {}
            if t.get("status") == "done" and d.get("agent_ack") is False:
                return {"type": "completed", "task_id": tid, "title": t.get("title", ""),
                        "reason": d.get("note") or "", "at": d.get("at")}
            return None
        for d in self.deleted_tasks():
            if d.get("id") == tid and d.get("ack") is False and d.get("status") != "done":
                return {"type": "deleted", "task_id": tid, "title": d.get("title", ""), "reason": "",
                        "at": d.get("at")}
        return None

    # ------------------------------------------------------------------ devtrack watch 가 작업별로 이어 가는 AI 세션
    # 같은 작업의 다음 입력(메시지 · 결정)을 같은 대화로 이어 가도록 실행기가 세션 ID 를 적어 둔다 (점 디렉토리 — 배포 안 됨)
    def _runner_path(self, agent):
        return os.path.join(self.root, ".agent", "watch-sessions-{}.json".format(_safe_name(agent or "agent")))

    def _runner_sessions(self, agent):
        try:
            with open(self._runner_path(agent), encoding="utf-8") as fh:
                data = json.load(fh).get("tasks", {})
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def runner_session(self, agent, tid):
        info = self._runner_sessions(agent).get(normalize_task_id(tid))
        return info if isinstance(info, dict) and info.get("id") else None

    def set_runner_session(self, agent, tid, info):
        """info 가 None 이면 지운다. 지운 작업(.deleted)의 기록은 이때 함께 정리한다."""
        tid = normalize_task_id(tid)
        with self.locked():
            data = self._runner_sessions(agent)
            if info:
                data[tid] = dict(info, updated_at=now())
            else:
                data.pop(tid, None)
            data = {k: v for k, v in data.items() if self.has_task(k)}
            self._write_json(self._runner_path(agent), {"agent": agent, "tasks": data})

    # ------------------------------------------------------------------ 실행기가 기록을 대신 하는 AI (watch --muse)
    # 실행 하나의 시작 · 마무리는 작업 잠금 안에서 상태를 다시 보고 한 번에 저장한다 — 그사이 사용자가 취소 · 완료 처리했으면 그쪽이 우선.
    def _pending_path(self, tid):
        return os.path.join(self.root, ".agent", "muse", normalize_task_id(tid) + ".json")

    def runner_pending(self, tid):
        """아직 마무리하지 못한 실행의 기록 (실행 전 파일 상태 · 남긴 파일 · 받은 답). 없으면 {}."""
        try:
            with open(self._pending_path(tid), encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def runner_paths(self, tid):
        """실행기가 이 작업의 실행에 쓰는 자리들 — 어느 것이 링크여도 실제 위치가 Muse 의 작업 폴더 밖이어야 한다."""
        path = self._pending_path(tid)
        run = path[:-5] + ".run"
        return [os.path.dirname(path), path, run, os.path.join(run, "copy")]

    def runner_dir(self, tid):
        """실행기가 이 작업의 실행 하나에 쓰는 폴더 (프롬프트 · Muse 의 출력 · 올릴 파일의 복사본). 다른 사용자가 읽지 못하게."""
        path = self._pending_path(tid)[:-5] + ".run"
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0o700)
        return path

    def set_runner_pending(self, tid, data):
        """data 가 비면 실행 폴더까지 지운다."""
        if data:
            self._write_json(self._pending_path(tid), data, mode=0o600)
        else:
            try:
                os.unlink(self._pending_path(tid))
            except OSError:
                pass
            shutil.rmtree(self._pending_path(tid)[:-5] + ".run", ignore_errors=True)

    def runner_pendings(self):
        """마무리하지 못한 실행이 있는 작업 ID 들."""
        try:
            names = os.listdir(os.path.join(self.root, ".agent", "muse"))
        except OSError:
            return []
        return sorted(n[:-5] for n in names if re.match(r"^T-\d{4,}\.json$", n))

    def runner_begin(self, tid, agent, step, mark):
        """실행 시작 — 대기 · 수정 요청 · 막힘이면 '진행 중' 으로. → 사용자가 멈춘 작업이면 그 이유 (시작하지 않음), 아니면 None."""
        with self.locked():
            t = self.load(tid)
            stopped = run_stopped(t, mark)
            if not stopped and t["status"] in RUNNER_STARTS:
                self._claim(t, agent)
                self._set_status(t, "in_progress", agent)
                t["current_step"] = step
                self._log(t, step, kind="step", author=agent, meta={"progress": t.get("progress")})
                self._save(t)
            return stopped

    def runner_restore(self, tid, was, agent, mark):
        """마치지 못한 실행 — 아직 '진행 중' 이면 시작 전 상태로 되돌려 입력이 받은 편지함에 다시 보이게 (그사이 멈춘 실행이면 그대로 둠)."""
        with self.locked():
            t = self.load(tid)
            if was in RUNNER_STARTS and t["status"] == "in_progress" and not run_stopped(t, mark):
                self._set_status(t, was, agent)
                self._save(t)

    def runner_finish(self, tid, agent, items, batch, mark, title, detail, approval=None, message=None, usage=None):
        """실행 마무리를 한 번에 저장: 사용량 · 요약 기록 · 입력 확인 + 확인 요청(approval: title · description · artifacts) 또는 완료.
        → 그사이 사용자가 멈춘 작업이면 그 이유 (아무것도 저장하지 않음), 아니면 None. batch 는 요약 기록의 meta 에 남아, 저장한 뒤
        끊긴 실행을 다시 마무리하지 않게 한다."""
        with self.locked():
            t = self.load(tid)
            stopped = run_stopped(t, mark)
            if stopped:
                return stopped
            if usage:
                self._merge_usage(t, usage)
            self._log(t, title, author=agent, detail=detail, meta={"runner": True, "batch": batch})
            self._ack_items(t, items)
            if approval:
                ids = [f for f in approval.get("artifacts") or [] if any(a["id"] == f for a in t.get("artifacts", []))]
                self._append_approval(t, {
                    "id": self._next(t, "A"), "title": approval["title"], "description": approval["description"],
                    "kind": "result", "status": "pending", "created_at": now(), "author": agent, "artifacts": ids}, agent)
            elif t["status"] != "done" and not any(a["status"] == "pending" for a in t.get("approvals", [])):
                self._set_status(t, "done", agent, detail=message)  # 다른 확인 요청이 남아 있으면 그 결정을 기다린다
            self._save(t)
            return None

    # ------------------------------------------------------------------ 웹 입력을 기다리는 AI (inbox --wait · watch)
    # 기다리는 프로세스가 .agent/listeners/ 에 기록을 남기고 주기적으로 갱신한다. 웹(로컬 서버)은 이것으로
    # "지금 이 AI 가 웹 지시를 기다리는지"를 보여 준다. 점(.) 디렉토리라 배포 · 웹 서버에는 나가지 않는다.
    LISTENER_STALE = 120  # 초: 다른 컴퓨터의 기록은 이 시간 안에 갱신되지 않으면 끝난 것으로 본다

    def _listener_path(self, kind, agent, pid):
        return os.path.join(self.root, ".agent", "listeners",
                            "{}-{}-{}.json".format(kind, _safe_name(agent or "all"), pid))

    def touch_listener(self, kind, agent, task=None, started_at=None, state="waiting", running=None, seen=None,
                       model=None, effort=None, state_at=None, paused_until=None):
        """이 프로세스가 웹 입력을 기다린다고 적어 둔다 (kind: wait | watch, agent: 빈 값이면 모든 AI).
        state 는 waiting, 또는 watch 가 AI 를 실행하는 동안 running (running = 그 작업 ID).
        seen 은 이 프로세스가 '이미 본 입력' 기록 이름 — 본 입력으로는 다시 깨어나지 않으므로 웹이 구분한다.
        model · effort: 대기 중인 대화의 모델 · 강도 (모르면 None). 실행기가 작업마다 지정 모델로 띄우면 model 이 '*'.
        state_at: 지금 state 가 된 때. paused_until: running 이지만 토큰 한도로 쉬는 중이면 다시 시작할 때."""
        data = {"kind": kind, "agent": agent or "", "pid": os.getpid(), "host": socket.gethostname(), "mailbox": mailbox.PROTOCOL,
                "task": task or None, "state": state, "running": running, "seen": seen,
                "model": model or None, "effort": effort or None, "state_at": state_at, "paused_until": paused_until,
                "started_at": started_at or now(), "updated_at": now()}
        self._write_json(self._listener_path(kind, agent, os.getpid()), data)
        return data

    def drop_listener(self, kind, agent):
        try:
            os.unlink(self._listener_path(kind, agent, os.getpid()))
        except OSError:
            pass

    def listeners(self, seen=True, with_host=False):
        """지금 웹 입력을 기다리는 AI 목록 (seen=False 면 '이미 본 입력' 은 읽지 않는다. with_host: 컴퓨터 이름도 — 웹에는 내보내지 않는다). 이 컴퓨터의 기록은 프로세스가 살아 있는지로, 다른 컴퓨터의 기록은
        마지막 갱신 시각으로 판단하고, 끝난 기록은 지운다."""
        d = os.path.join(self.root, ".agent", "listeners")
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return []
        host, out = socket.gethostname(), []
        for name in names:
            if not name.endswith(".json") or name.startswith("."):
                continue
            path = os.path.join(d, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                age = time.time() - os.path.getmtime(path)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("host") == host and data.get("pid"):
                alive = pid_alive(data["pid"]) and age < 86400
            else:
                alive = age <= self.LISTENER_STALE
            if not alive:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                continue
            item = {k: data.get(k) for k in ("kind", "agent", "task", "state", "running", "model", "effort",
                                              "state_at", "paused_until", "started_at", "updated_at", "mailbox")}
            if with_host:
                item["host"] = data.get("host")
            if not seen:
                out.append(item)
                continue
            # 이미 본 새 작업 지시: 이 프로세스는 이 지시로는 다시 깨어나지 않는다 (예: 실행했지만 시작하지 못한 작업).
            # 재개한 작업은 'T-0001:resumed:<시각>' — 웹 seenKey 와 같은 모양
            keys = self.inbox_seen(data["seen"]) if data.get("seen") else set()
            item["seen_tasks"] = sorted(k.split(":", 1)[1] for k in keys if k.startswith("task:"))
            out.append(item)
        return out

    # ------------------------------------------------------------------ 지금 일하는 AI (live.json)
    LIVE_FILE = "live.json"
    LIVE_EVERY = 45  # 초: 바뀐 것이 없어도 다시 적는 간격. 웹 app.js LIVE_STALE(3분)보다 충분히 짧게

    def live_state(self, listeners=None):
        """지금 일하는 AI · 켜진 실행기 (live.state)."""
        ls = self.listeners(seen=False) if listeners is None else listeners
        return dict({"generated_at": now()}, **live.state(ls, os.path.join(self.root, ".agent", "sessions")))

    def write_live(self, force=True):
        """live.json 을 다시 적는다 — 서버 없는 정적 웹은 .agent/ 를 볼 수 없으므로 이 파일로 안다.
        force=False (실행기 · 대기 모드가 주기적으로): 다른 프로세스가 방금 적었으면 파일 시각만 보고 건너뛴다 (NFS 부담)."""
        path = os.path.join(self.root, self.LIVE_FILE)
        if not force:
            try:
                if 0 <= time.time() - os.path.getmtime(path) < self.LIVE_EVERY:
                    return False
            except OSError:
                pass
        self._write_json(path, self.live_state())
        if self.publish_dir and not self.publish_is_root():
            ddata = os.path.join(self.publish_dir, "data")
            if os.path.isdir(ddata):  # 아직 publish 하지 않았으면 만들지 않는다
                tmp = os.path.join(ddata, ".tmp-live-{}".format(os.getpid()))
                shutil.copy2(path, tmp)
                _chmod(tmp, 0o644)
                os.replace(tmp, os.path.join(ddata, self.LIVE_FILE))
        return True

    def change_token(self):
        """index.json 은 모든 저장 때 원자적으로 교체되므로 (inode, mtime, size) 로 변경을 감지한다."""
        try:
            st = os.stat(self.index_path)
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    # ------------------------------------------------------------------ 인덱스 / 배포
    def rebuild_index(self):
        tasks = self.all_tasks(strict=True)
        summaries, notifications, activity, reviews, artifacts, approvals = [], [], [], [], [], []
        for t in tasks:
            for a in t.get("approvals", []):
                approvals.append({
                    "task_id": t["id"], "task_title": t["title"], "id": a["id"], "title": a["title"],
                    "kind": a.get("kind", "general"), "status": a["status"], "created_at": a["created_at"],
                    "decided_at": a.get("decided_at"), "comment": a.get("comment", ""),
                    "commit": (a.get("applied") or {}).get("commit"), "selected": a.get("selected"),
                })
            open_issues = [i for i in t.get("issues", []) if i.get("status") == "open"]
            pending = [a for a in t.get("approvals", []) if a.get("status") == "pending"]
            plan = t.get("plan") or []
            log = t.get("log") or []
            summaries.append({
                "id": t["id"], "title": t["title"], "type": t["type"], "status": t["status"],
                "priority": t.get("priority", "normal"), "agent": t.get("agent"),
                "progress": t.get("progress", 0), "current_step": t.get("current_step", ""),
                "repo": t.get("repo") or {}, "tags": t.get("tags") or [], "related": t.get("related") or [],
                "model": t.get("model"), "effort": t.get("effort"),
                "dedicated": _dedicated_brief(t), "orchestrate": bool(t.get("orchestrate")), "fresh": t.get("fresh"),
                "review_loop": _loop_summary(t.get("review_loop")), "review_of": (t.get("review_of") or {}).get("task"),
                "created_at": t["created_at"], "updated_at": t["updated_at"],
                "completed_at": t.get("completed_at"),
                "resumed_at": (t.get("resumed") or {}).get("at") if t["status"] == "queued" else None,
                "plan_total": len(plan), "plan_done": sum(1 for p in plan if p.get("done")),
                "open_issues": len(open_issues),
                "max_severity": max((SEVERITIES.index(i["severity"]) for i in open_issues), default=-1),
                "pending_approvals": len(pending), "artifact_count": len(t.get("artifacts", [])),
                "runs_active": sum(1 for r in t.get("runs") or [] if r.get("status") in ("starting", "running", "stalled")),
                "cards": len(t.get("cards") or []),
                "cards_left": len(_cards_left(t)),  # 치울 임시 체크아웃 — 도는 카드가 없어도 cards.sweep 이 본다
                "cards_running": sum(1 for c in t.get("cards") or [] if c.get("status") == "running"),
                "cards_active": sum(1 for c in t.get("cards") or [] if c.get("status") in ("queued", "running")),
                "runs_stalled": sum(1 for r in t.get("runs") or [] if r.get("status") == "stalled"),
                "last_log": log[-1] if log else None,
                "last_activity": _last_activity(log),
            })
            if t.get("review"):
                summaries[-1]["review"] = _review_summary(t["review"])
            for a in pending:
                notifications.append({
                    "task_id": t["id"], "task_title": t["title"], "approval_id": a["id"],
                    "title": a["title"], "kind": a.get("kind", "general"), "created_at": a["created_at"],
                    "author": a.get("author"),
                })
            for e in log:
                activity.append(dict(e, task_id=t["id"], task_title=t["title"]))
            for a in t.get("artifacts", []):
                item = {"task_id": t["id"], "task_title": t["title"], "task_type": t["type"]}
                item.update({k: a.get(k) for k in ("id", "title", "kind", "category", "path", "url",
                                                   "created_at", "author", "size", "description", "lang", "build",
                                                   "version", "updated_at", "preview", "filename", "sent", "pptx",
                                                   "parent")})
                if item.get("kind") == "pptx" and not item.get("pptx") and item.get("path"):  # 예전에 올린 pptx
                    from .pptx import pptx_info
                    item["pptx"] = pptx_info(self._artifact_file(t["id"], a))
                artifacts.append(item)
                if a.get("category") == "review":
                    reviews.append(item)
        activity.sort(key=lambda e: _ts_key(e["ts"]), reverse=True)
        events = [e for e in activity if _is_event(e)][:60]
        notifications.sort(key=lambda n: _ts_key(n["created_at"]), reverse=True)
        reviews.sort(key=lambda r: _ts_key(r["created_at"]), reverse=True)
        artifacts.sort(key=lambda r: _ts_key(r["created_at"]), reverse=True)
        summaries.sort(key=lambda s: _ts_key(s["updated_at"]), reverse=True)
        approvals.sort(key=lambda a: _ts_key(a.get("decided_at") or a["created_at"]), reverse=True)
        counts = {k: 0 for k in STATUSES}
        for s in summaries:
            counts[s["status"]] = counts.get(s["status"], 0) + 1
        index = {
            "generated_at": now(),
            "version": 1,
            "counts": counts,
            "tasks": summaries,
            "notifications": notifications,
            "approvals": approvals,
            "events": events,
            "activity": activity[:300],
            "reviews": reviews,
            "artifacts": artifacts,
            "budget_enforce": self._enforce_default(),  # 작업에 따로 정하지 않았을 때 예산을 막는지 (routing.json)
            "models": models.catalog(),  # 웹의 모델 선택 목록 (Codex 는 이 컴퓨터의 Codex 가 받아 둔 목록)
            "mailbox": self.mailbox_info(),  # 정적 웹의 'GitHub 이슈로 보내기' (devtrack mailbox)
        }
        os.makedirs(self.root, exist_ok=True)
        self._write_json(self.index_path, index, compact=True)  # 저장할 때마다 쓰고 웹이 통째로 받는 파일 — 들여쓰기만 25% 였다
        return index

    def refresh_models(self):
        """index.json 의 모델 목록(웹의 모델 선택) · 예산을 막는지(routing.json)가 지금과 다르면 index.json 을 다시 만든다 → 바꿨으면 True.
        목록은 index.json 을 만들 때(기록을 저장할 때)만 읽으므로, Codex 가 모델 목록을 새로 받아도 다음 저장까지 웹에 나오지 않았다.
        기다리는 프로세스(watch · inbox --wait)가 Codex 의 목록 파일이 바뀌면 부르고, devtrack model --list 도 부른다."""
        cat = models.catalog()
        try:
            with open(self.index_path, encoding="utf-8") as fh:
                idx = json.load(fh)
                if idx.get("models") == cat and idx.get("budget_enforce") == self._enforce_default():
                    return False
        except (OSError, ValueError, AttributeError):
            pass
        with self.locked():
            self.rebuild_index()
            self._sync_publish()
        return True

    def publish_is_root(self, dest=None):
        """공개 폴더의 data/ 가 기록 폴더 자체인지 — 그러면 웹이 기록을 바로 읽으므로 복사하지 않는다."""
        dest = dest or self.publish_dir
        return bool(dest) and same_dir(os.path.join(dest, "data"), self.root)

    def _sync_publish(self, tid=None):
        if not self.publish_dir or self.publish_is_root():
            return
        try:
            ddata = os.path.join(self.publish_dir, "data")
            if tid:
                mirror_tree(os.path.join(self.tasks_dir, tid), os.path.join(ddata, "tasks", tid))
                _mirror_paper(os.path.join(self.tasks_dir, tid), os.path.join(ddata, "tasks", tid))
            os.makedirs(ddata, exist_ok=True)
            _copy_over(self.index_path, os.path.join(ddata, "index.json"))
        except OSError as e:
            sys.stderr.write("[devtrack] 배포 디렉토리 동기화 실패 ({}): {}\n".format(self.publish_dir, e))

    def publish(self, web_root, dest):
        dest = os.path.abspath(os.path.expanduser(dest))
        self.ensure()
        # 망가진 비밀번호 설정이면 공개하기 전에 멈춘다. 기록 폴더에 설정이 없어도 공개 폴더에 걸린 보호는 풀지 않는다
        # (다른 기록 폴더 · 새로 만든 기록 폴더에서 publish 해도) — 푸는 것은 devtrack password --off 뿐
        auth = self.auth() or self.adopt_site_password(dest)
        os.makedirs(dest, exist_ok=True)
        if auth:  # 기록을 복사하기 전에 막는다
            access.write_site(dest, auth)
        self.refresh_models()  # 선택표(routing.json)의 '막기' · 모델 목록을 고친 뒤 publish 만 해도 지금 값이 나가게
        mirror_tree(web_root, dest)
        write_versioned_index(web_root, dest)
        if not self.publish_is_root(dest):  # 기록 폴더가 곧 dest/data 이면 이미 그 자리에 있다
            mirror_tree(self.root, os.path.join(dest, "data"))
            for tid in self.task_ids():
                _mirror_paper(self.task_dir(tid), os.path.join(dest, "data", "tasks", tid))
        self.sync_access(dest)
        return dest

    # ------------------------------------------------------------------ 웹 접근 비밀번호 (access.py)
    def mailbox_info(self):
        """웹이 알아야 할 우편함 설정 — 저장소 이름만 (토큰은 기록 폴더에 두지 않는다)."""
        cfg = mailbox.load_config(self.root)
        if not cfg:
            return None
        return {"github": cfg["github"], "files": cfg.get("files"),
                "branch": cfg.get("branch") or mailbox.load_state(self.root).get("branch") or "main"}

    def auth(self):
        """비밀번호 설정 (없으면 None, 망가졌으면 DevTrackError)."""
        return access.load(self.root)

    def adopt_site_password(self, dest):
        """공개 폴더 dest 에 걸린 비밀번호 보호를 이 기록 폴더의 설정으로 옮겨 적는다 (기록 폴더에 설정이 없을 때만).
        옮겨 적었으면 그 설정, 공개 폴더에 보호가 없으면 None, 반쪽만 남았으면 DevTrackError (access.site_auth)."""
        path = os.path.join(self.root, access.AUTH_FILE)
        if os.path.exists(path):
            return self.auth()
        a = access.site_auth(dest)
        if not a:
            return None
        a.update(set_at=now(), adopted_from=dest)
        with self.locked():
            if not os.path.exists(path):
                self._write_json(path, a, mode=0o600)
        return self.auth()

    def set_password(self, password):
        a = access.new_auth(password)
        a["set_at"] = now()
        with self.locked():  # 웹 서버가 읽을 일이 없으므로 나만 읽게
            self._write_json(os.path.join(self.root, access.AUTH_FILE), a, mode=0o600)
        return a

    def clear_password(self):
        path = os.path.join(self.root, access.AUTH_FILE)
        with self.locked():
            if not os.path.exists(path):
                return False
            os.remove(path)
        return True

    def sync_access(self, dest=None):
        """비밀번호 설정을 웹 쪽 파일에 맞춘다 — 기록 폴더의 .htaccess (기록 폴더가 웹에서 바로 열리는 곳이어도 막히게)와
        공개 폴더(dest 또는 publish_dir)의 auth.json · data/.htaccess. 손댄 파일 목록."""
        auth = self.auth()
        changed = [access.write_htaccess(self.root, auth)]
        target = dest or self.publish_dir
        if target:
            changed += access.write_site(target, auth)
        return sorted(set(p for p in changed if p))


def _repo_info(path=None, branch=None, url=None):
    """작업의 repo 칸: 경로와, git 저장소이면 지금 브랜치 · 원격 주소."""
    info = {}
    if path:
        info["path"] = os.path.abspath(os.path.expanduser(path))
        if gitops.is_repo(info["path"]):
            branch, url = branch or gitops.current_branch(info["path"]), url or gitops.remote_url(info["path"])
    info.update({k: v for k, v in (("branch", branch), ("url", url)) if v})
    return info


def _check_commit_target(repo, files, branch, push, remote):
    """커밋 승인 요청의 브랜치 · 원격 · 파일이 지금 저장소와 맞는지 → 브랜치 이름."""
    cur = gitops.current_branch(repo)
    if branch and branch != cur:
        raise DevTrackError("지금 브랜치는 {} 입니다 — {} 로 바꾼 뒤 요청하세요 (diff 는 지금 브랜치와 비교한 것입니다)".format(cur or "없음 (detached HEAD)", branch),
                            en="The current branch is {} — switch to {} before asking (the diff is against the current branch)".format(cur or "none (detached HEAD)", branch))
    if push and not cur:
        raise DevTrackError("브랜치가 없는 상태(detached HEAD)라 커밋을 올릴 곳이 없습니다 — git switch -c <이름> 으로 브랜치를 만들거나 --no-push",
                            en="There is no branch (detached HEAD) to push — create one with git switch -c <name>, or use --no-push")
    if push and not gitops.remote_url(repo, remote) and not re.search(r"[:/]", remote):
        raise DevTrackError("원격 저장소 {} 이(가) 없습니다: {} — --remote 를 확인하거나, 커밋만 하려면 --no-push".format(remote, repo),
                            en="There is no remote {} in {} — check --remote, or use --no-push to commit only".format(remote, repo))
    top, rel = gitops.toplevel(repo, files)
    for f in rel or []:
        if not re.search(r"[*?\[]", f) and not os.path.lexists(os.path.join(top, f)) and not gitops.changed_paths(top, [f]):
            raise DevTrackError("--files 에 적은 파일이 없습니다: {}".format(f), en="No such file in --files: {}".format(f))
    return cur


_MSG_NAME = r"(?:커밋\s*)?(?:메시지|제목)|(?:commit\s+)?(?:message|title|subject)"
_MSG_QUOTED = re.compile(r"(?:" + _MSG_NAME + r")\s*(?:은|는|을|를|to|is|as)?\s*[:：]?\s*(?:```[^\n`]*\n(.+?)\n?```|`([^`\n]+)`|\"([^\"\n]+)\"|“([^”\n]+)”|'([^'\n]+)'|‘([^’\n]+)’)", re.S | re.I)
_MSG_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:" + _MSG_NAME + r")\s*[:：]\s*(\S.*)$", re.M | re.I)


def _named_messages(comment):
    """결정 코멘트에서 사용자가 커밋 메시지라고 밝혀 적은 글들: `커밋 메시지: …` (그 줄, 또는 거기서 끝까지) · 메시지는 `…` 처럼 따옴표 · ``` 로 묶은 것."""
    out = [next(g for g in m.groups() if g) for m in _MSG_QUOTED.finditer(comment)]
    for m in _MSG_LINE.finditer(comment):
        out += [m.group(1), comment[m.start(1):]]
    return [_same_lines(x) for x in out]


def _same_lines(text):
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _approved_message(ap, message):
    """반영할 커밋 메시지. 승인받은 것과 다르면 사용자가 결정 코멘트에 메시지라고 밝혀 적은 글 전체와 같아야 한다 — AI 가 승인 뒤 마음대로 바꾸거나
    코멘트의 한 토막을 제목으로 쓰지 못하게. 승인받은 메시지의 제목만 바꾸거나, 끝의 꼬리말(Co-Authored-By: …)을 그대로 붙이는 것은 된다."""
    asked = _same_lines(ap["action"]["message"])
    message = _same_lines(message or "")
    if not message or message == asked:
        return ap["action"]["message"]
    rest = asked.partition("\n")[2].strip("\n")
    tail = "\n".join(gitops.split_trailers(asked)[1])
    for text in _named_messages(ap.get("comment") or ""):
        if message == text or tail and message == text + "\n\n" + tail or rest and "\n" not in text and message == text + "\n\n" + rest:
            return message
    raise DevTrackError("승인받은 커밋 메시지와 다릅니다 — 사용자가 승인하며 코멘트에 '커밋 메시지: …' 로 적은 것만, 적힌 그대로 쓸 수 있습니다. 코멘트: {}".format(ap.get("comment") or "(없음)"),
                        en="This is not the approved commit message — only a message the user wrote in the approval comment as 'Commit message: …' can be used, exactly as written. Comment: {}".format(ap.get("comment") or "(none)"))


def _norm_review_plan(plan, task_type=None):
    """리뷰 계획 정리. kind: 'doc' (논문 작업이거나 원고 파일을 준 경우 — 저널 심사) · 'code' (코드 diff 리뷰)."""
    reviewer = " ".join(str(plan.get("reviewer") or "").split())
    if not reviewer or is_unassigned(reviewer):
        raise DevTrackError("리뷰어 AI 이름을 정하세요 (예: Codex) — '누구나' 는 리뷰어가 될 수 없습니다",
                            en="Name the reviewer AI (e.g. Codex) — 'anyone' cannot be a reviewer")
    if agent_key(reviewer) == "muse":  # 판정(review-done)을 기록할 수 없음 — watch --muse 는 요약 · 결과물만 대신 적는다
        raise DevTrackError("Muse 는 아직 리뷰어가 될 수 없습니다 (리뷰 판정을 DevTrack 에 기록하지 못함) — Claude · Codex 를 고르세요",
                            en="Muse cannot be a reviewer yet (it cannot record a verdict in DevTrack) — choose Claude or Codex")
    try:
        rounds = int(plan.get("rounds") or REVIEW_ROUNDS_DEFAULT)
    except (TypeError, ValueError):
        raise DevTrackError("리뷰 횟수는 숫자여야 합니다: {}".format(plan.get("rounds")),
                            en="Review rounds must be a number: {}".format(plan.get("rounds")))
    if not 1 <= rounds <= REVIEW_ROUNDS_MAX:
        raise DevTrackError("리뷰 횟수는 1 – {}번이어야 합니다".format(REVIEW_ROUNDS_MAX),
                            en="Review rounds must be 1–{}".format(REVIEW_ROUNDS_MAX))
    model, effort = models.normalize_model(plan.get("model")), models.normalize_effort(plan.get("effort"))
    models.check_effort(reviewer, model, effort)
    doc = str(plan.get("doc") or "").strip() or None
    venue = " ".join(str(plan.get("venue") or "").split()) or None
    kind = "doc" if doc or task_type in REVIEW_DOC_TYPES or plan.get("kind") == "doc" else "code"
    return {"reviewer": reviewer, "rounds": rounds, "model": model, "effort": effort, "kind": kind, "doc": doc,
            "venue": venue}


def _doc_path(t, doc):
    """원고 경로: 절대 경로 · ~ 는 그대로, 상대 경로는 작업의 저장소(없으면 지금 폴더) 기준."""
    p = os.path.expanduser(doc)
    if not os.path.isabs(p):
        p = os.path.join((t.get("repo") or {}).get("path") or os.getcwd(), p)
    return os.path.abspath(p)


DOC_LOOP_STATES = {"planned": "심사 전", "reviewing": "심사 중", "changes": "저자가 고치는 중", "approved": "게재 가능 — 심사 통과",
                   "exhausted": "심사 횟수를 다 씀", "rejected": "게재 불가"}
# 영어 작업(작업 언어 en)의 리뷰 반복 문구에 쓰는 이름표
DOC_LOOP_STATES_EN = {"planned": "Not reviewed yet", "reviewing": "In review", "changes": "Author revising",
                      "approved": "Accepted — review passed", "exhausted": "Review rounds used up", "rejected": "Rejected"}
JOURNAL_VERDICT_EN = {"ready": "accept", "minor_revision": "minor revision", "major_revision": "major revision",
                      "rework": "reject"}
FINDING_SEV_EN = {"blocker": "blocker", "major": "major", "minor": "minor", "nit": "nit", "question": "question"}
# 답변서의 항목 시작: '## R1 — 제목' 같은 제목 줄, 또는 '**R1 (…).** 답…' · '- **R1** …' 처럼 굵은 글씨로 시작하는 줄
_RESPONSE_HEAD = re.compile(r"^\s{0,3}(?:(#{1,6})\s*(?:\*\*|__)?|(?:[-*+]\s+)?(\*\*|__))\s*\[?R\s*-?\s*0*(\d+)(?!\d)")


def response_sections(text):
    """답변서(response to reviewers) → (총평, {"R1": 답, …}). 항목은 항목 ID 로 시작하는 제목 · 굵은 글씨 줄부터
    다음 항목 · 같은 단계 이상의 다른 제목까지. 제목 줄 자체는 빼고, 굵은 글씨 줄은 닫는 ** 뒤의 글부터 답으로 친다."""
    general, secs, cur, level = [], {}, None, 7
    for line in (text or "").splitlines():
        m = _RESPONSE_HEAD.match(line)
        if m:
            cur = "R{}".format(int(m.group(3)))
            level = len(m.group(1)) if m.group(1) else 7
            body = secs.setdefault(cur, [])
            if m.group(2):
                rest = line[m.end():]
                close = rest.find(m.group(2))
                rest = (rest[close + 2:] if close >= 0 else rest).lstrip(" .:)]—–-")
                if rest.strip():
                    body.append(rest)
            continue
        h = re.match(r"^\s{0,3}(#{1,6})\s", line)
        if cur and h and len(h.group(1)) <= level:  # 같은 단계 이상의 다른 제목 → 그 항목 끝
            cur = None
        (secs[cur] if cur else general).append(line)
    while general and (not general[0].strip() or re.match(r"^\s{0,3}#\s", general[0])):  # 맨 앞의 문서 제목은 총평에서 뺀다
        general.pop(0)
    return "\n".join(general).strip(), dict((k, "\n".join(v).strip()) for k, v in secs.items())


def _read_response(path):
    """답변서 글: Markdown · 텍스트는 그대로, Word 는 Markdown 으로, PDF 는 pdftotext 로."""
    p = os.path.expanduser(path)
    ext = os.path.splitext(p)[1].lower()
    if ext == ".docx":
        from .docx import docx_to_markdown
        return docx_to_markdown(p)
    if ext == ".pdf":
        text = manuscript.pdf_text(p)
        if text is None:
            raise DevTrackError("PDF 답변서의 글자를 읽지 못했습니다 (pdftotext 없음) — Markdown · 텍스트 · Word 로 주세요: {}".format(path))
        return text
    with open(p, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _doc_verdict(value):
    """심사 판정 → DOC_VERDICTS (accept · minor · major · reject, approve = 게재 가능, changes = 대폭 수정)."""
    s = str(value or "").strip().lower()
    if s in DOC_VERDICTS:
        return s
    s2 = s.replace("_", " ")
    return _DOC_VERDICT_ALIAS.get(s) or _DOC_VERDICT_ALIAS.get(s2) or {
        "approve": "ready", "approved": "ready", "pass": "ready", "게재 가능": "ready", "changes": "major_revision",
        "request_changes": "major_revision", "minor_revision": "minor_revision", "major_revision": "major_revision",
        "게재 불가": "rework", "rejected": "rework"}.get(s)


def _review_verdict(value):
    s = re.sub(r"[\s-]+", "_", str(value or "").strip().lower())
    if s in _REVIEW_PASS:
        return "approve"
    if s.replace("_", "") in [x.replace("_", "") for x in _REVIEW_CHANGES]:
        return "request_changes"
    return None


def _review_instruction(t, plan, n, note="", rtid=None):
    dev = t.get("agent") or "AI"
    spec = models.spec_label(t.get("model"), t.get("effort"))
    if _lang.task_lang(t) == "en":
        rt = rtid or "<this task>"
        lines = [
            "Review the code changes of {} \"{}\". Developer: {}{} · up to {} reviews (this is round {}).".format(
                t["id"], t["title"], dev, " (" + spec + ")" if spec else "", plan["rounds"], n),
            "",
            "- Changes to review: this task's artifact \"Round {} changes to review\" (a diff — build outputs are left out). "
            "You may also read the code in the repository folder.".format(n),
            "- The development task's instruction and records: devtrack show {}".format(t["id"]),
            "- Only review: do not edit files, and do not commit or push.",
            "- Record findings R1, R2… with devtrack review {} --findings <JSON> (severity: blocker · major · minor · nit · "
            "question, file, line, title, plain = an explanation a non-developer can follow, suggestion = how to fix).".format(rt),
            "  In later rounds, update the status of the same IDs to fixed or open, and add new problems with new IDs.",
            "- When done, send the result with devtrack review-done {} --verdict approve (pass) or changes (changes needed) "
            "-m \"one or two lines\". The result goes to {}, and the next round's request after the fixes comes to this task."
            .format(rt, dev),
            "- Write the findings and the report in English (the task language).",
        ]
        if note and note.strip():
            lines += ["", "Note from the developing AI: " + note.strip()]
        return "\n".join(lines)
    lines = [
        "{} 「{}」 의 코드 변경을 리뷰해 주세요. 개발: {}{} · 리뷰는 최대 {}번 (이번이 {}차).".format(
            t["id"], t["title"], dev, " (" + spec + ")" if spec else "", plan["rounds"], n),
        "",
        "- 리뷰할 변경: 이 작업의 결과물 \"{}차 리뷰할 변경\" (diff — 빌드 결과물은 빠져 있음). 저장소 폴더에서 코드를 직접 봐도 됩니다.".format(n),
        "- 개발 작업의 지시와 기록: devtrack show {}".format(t["id"]),
        "- 파일은 고치지 말고 리뷰만 합니다. 커밋 · 푸시도 하지 않습니다.",
        "- 검토 항목은 devtrack review {} --findings <JSON> 으로 R1, R2… 를 남깁니다 ".format(rtid or "<이 작업>") +
        "(severity: blocker · major · minor · nit · question, file, line, title, plain = 비개발자도 알 수 있는 설명, suggestion = 고칠 방법).",
        "  다음 차례에는 같은 ID 의 status 를 fixed · open 으로 갱신하고, 새로 찾은 문제는 새 ID 로 더합니다.",
        "- 끝나면 devtrack review-done {} --verdict approve (통과) 또는 changes (수정 필요) -m \"한두 줄 요약\" 으로 "
        "결과를 보냅니다. 결과는 {} 에게 가고, 고친 뒤의 다음 차례 요청은 이 작업으로 옵니다.".format(rtid or "<이 작업>", dev),
    ]
    if note and note.strip():
        lines += ["", "개발 AI 의 메모: " + note.strip()]
    return "\n".join(lines)


# 심사 · 답변 기록 (review_response_record.md) 의 문구 — 작업 언어별
RECORD_KO = {
    "title": "# 심사 · 답변 기록 — {}",
    "intro1": "심사위원이 남긴 **질문 · 요청**(R1, R2…)과 저자가 답변서(response to reviewers)로 **답한 내용**을 차례별로 모은 기록입니다.",
    "intro2": "DevTrack 이 심사 판정과 답변서가 올 때마다 새 버전으로 고칩니다.",
    "table_head": "| 항목 | 내용 |", "row_task": "| 논문 작업 | {} |", "row_author": "| 저자 | {}{} |",
    "row_referee": "| 심사위원 | {}{} |", "row_venue": "| 투고처 | {} |", "row_doc": "| 원고 | `{}` |",
    "row_state": "| 상태 | {} ({}차까지, 최대 {}번) |", "row_reports": "| 심사평 (referee report) | {} |",
    "report_ref": "{} 의 {}{}", "glance": "## 한눈에 보기",
    "glance_head": "| 차례 | 판정 | 질문 · 요청 | 저자 답변 | 다음 심사에서 해결 |", "glance_row": "| {}차 | {} | {} | {} | {} |",
    "in_review": "심사 중", "count": "{}개{}", "questions": " (질문 {})", "round_head": "## {}차 심사 — {}",
    "requested": "요청 {} ({})", "judged": "판정 {} ({})", "summary": "**심사위원 요약:** {}",
    "reviewing": "심사위원이 심사하는 중입니다.", "none_open": "열린 질문 · 요청이 없습니다.",
    "general": "**저자 총평 ({}차 답변서 {}):**", "untitled": "(제목 없음)", "no_content": "(내용 없음)",
    "location": "- **위치:** {}", "quote": "- **원고 원문:**", "question": "질문", "explain": "심사위원 설명",
    "suggest_q": "심사위원 제안", "request": "요청 (고칠 방법)", "answer": "- **저자 답변 ({}차 답변서 {}):**",
    "no_answer": "- **저자 답변:** 답변서에 이 항목이 없습니다", "answer_none": "- **저자 답변:** {}",
    "last_round": "없음 (마지막 차례)", "not_yet": "아직 없음 — 다음 답변서에서 답합니다",
    "result": "- **{}차 심사 결과:** {}", "still_open": "아직 열림", "resolved": "해결됨",
}
RECORD_EN = {
    "title": "# Review & response record — {}",
    "intro1": "This record gathers, by round, the referee's **questions and requests** (R1, R2…) and the author's **answers** in the "
              "response to reviewers.",
    "intro2": "DevTrack updates it with a new version whenever a verdict or a response arrives.",
    "table_head": "| Item | Details |", "row_task": "| Paper task | {} |", "row_author": "| Author | {}{} |",
    "row_referee": "| Referee | {}{} |", "row_venue": "| Venue | {} |", "row_doc": "| Manuscript | `{}` |",
    "row_state": "| State | {} (through round {}, up to {}) |", "row_reports": "| Referee reports | {} |",
    "report_ref": "{1}{2} in {0}", "glance": "## At a glance",
    "glance_head": "| Round | Verdict | Questions · requests | Author answers | Resolved in the next review |",
    "glance_row": "| {} | {} | {} | {} | {} |",
    "in_review": "in review", "count": "{}{}", "questions": " (questions: {})", "round_head": "## Round {} review — {}",
    "requested": "Requested {} ({})", "judged": "Verdict {} ({})", "summary": "**Referee's summary:** {}",
    "reviewing": "The referee is reviewing.", "none_open": "No open questions or requests.",
    "general": "**Author's general response (round {} response {}):**", "untitled": "(untitled)", "no_content": "(no content)",
    "location": "- **Location:** {}", "quote": "- **Manuscript text:**", "question": "Question", "explain": "Referee's explanation",
    "suggest_q": "Referee's suggestion", "request": "Request (how to fix)", "answer": "- **Author's answer (round {} response {}):**",
    "no_answer": "- **Author's answer:** this item is not in the response", "answer_none": "- **Author's answer:** {}",
    "last_round": "none (last round)", "not_yet": "not yet — answered in the next response",
    "result": "- **Round {} result:** {}", "still_open": "still open", "resolved": "resolved",
}


def _review_result_message(en, doc, state, v, n, who, rtid, tid, open_, summary, total, used):
    """리뷰 · 심사 판정을 개발 · 논문 작업의 AI 에게 보내는 [AI 메시지] — 작업 언어(en)로."""
    sev = FINDING_SEV_EN if en else FINDING_SEV_LABEL
    more = (" and {} more" if en else " 외 {}개").format(len(open_) - 12) if len(open_) > 12 else ""
    items = " · ".join("{} {}".format(f["id"], sev.get(f.get("severity"), f.get("severity"))) for f in open_[:12]) + more
    tail = ": " + summary.strip() if summary and summary.strip() else ""
    left = total - used
    if en:
        if doc:
            head = "Journal review round {}: {} — {} ({}){}".format(n, JOURNAL_VERDICT_EN.get(v, v), who, rtid, tail)
        else:
            head = "Review round {} {} — {} ({}){}".format(n, "passed" if v == "approve" else "result: changes needed",
                                                          who, rtid, tail)
        if doc and state == "approved":
            return head + ("\nRemaining comments: " + items if open_ else "") + \
                "\nThe manuscript passed the review — tell the user (devtrack request {} \"Review passed: …\" -k result).".format(tid)
        if doc and state == "changes":
            return head + ("\nOpen items: {}\nThe referee report and the items are in devtrack show {}. Revise the manuscript, write a "
                           "response to reviewers that says for each item how you fixed it (or why not), and request the next review "
                           "with devtrack review-request {} --response <response.md> ({} round{} left).").format(items, rtid, tid, left,
                                                                                       "" if left == 1 else "s")
        if doc and state == "rejected":
            return head + ("\nOpen items: {}\nThe verdict is reject — ask the user to decide (devtrack request {} \"Review result: "
                           "reject\" -k result: revise substantially and resubmit · another venue · stop).").format(items, tid)
        if doc:
            return head + ("\nRemaining items: {}\nAll {} reviews are used up — ask the user to decide, with the remaining items "
                           "(devtrack request {} \"Remaining review items\": finish as is · revise more · more reviews).").format(
                               items, total, tid)
        if state == "approved":
            return head + ("\nRemaining comments: " + items if open_ else "") + \
                "\nNow request commit approval (devtrack request {} \"…\" --commit -m \"…\").".format(tid)
        if state == "changes":
            return head + ("\nOpen items: {}\nSee devtrack show {} for the details; after fixing, request the next review with "
                           "devtrack review-request {} ({} round{} left).").format(items, rtid, tid, left, "" if left == 1 else "s")
        return head + ("\nRemaining items: {}\nAll {} reviews are used up — ask the user to decide, with the remaining items "
                       "(devtrack request {} \"Remaining review items\": commit as is · fix more · more reviews).").format(
                           items, total, tid)
    head = "{}차 리뷰 {} — {} ({}){}".format(n, "통과" if v == "approve" else "결과: 수정 필요", who, rtid, tail)
    if doc:
        head = "{}차 심사: {} — {} ({}){}".format(n, JOURNAL_VERDICT_LABEL.get(v, v), who, rtid, tail)
    if doc and state == "approved":
        return head + ("\n남은 의견: " + items if open_ else "") + \
            "\n심사를 통과했습니다 — 사용자에게 결과를 알리세요 (devtrack request {} \"심사 통과: …\" -k result).".format(tid)
    if doc and state == "changes":
        return head + "\n열린 항목: {}\n심사평과 항목은 devtrack show {} 에서 봅니다. 원고를 고친 뒤 지적마다 어떻게 고쳤는지(고치지 " \
                      "않았다면 그 이유)를 적은 답변서(response to reviewers)를 만들어 devtrack review-request {} --response " \
                      "<답변서.md> 로 다시 심사를 요청하세요 (남은 횟수 {}번).".format(items, rtid, tid, left)
    if doc and state == "rejected":
        return head + "\n열린 항목: {}\n게재 불가 판정입니다 — 사용자에게 결정을 요청하세요 (devtrack request {} \"심사 결과: " \
                      "게재 불가\" -k result: 크게 고쳐 다시 심사 · 다른 투고처 · 중단).".format(items, tid)
    if doc:
        return head + "\n남은 항목: {}\n심사를 {}번 모두 받았습니다 — 남은 지적과 함께 사용자에게 결정을 요청하세요 " \
                      "(devtrack request {} \"남은 심사 지적 처리\": 이대로 마무리 · 더 고치기 · 심사 더 받기).".format(items, total, tid)
    if state == "approved":
        return head + ("\n남은 의견: " + items if open_ else "") + \
            "\n이제 커밋 승인을 요청하세요 (devtrack request {} \"…\" --commit -m \"…\").".format(tid)
    if state == "changes":
        return head + "\n열린 항목: {}\n내용은 devtrack show {} 에서 보고, 고친 뒤 devtrack review-request {} 로 " \
                      "다시 리뷰를 요청하세요 (남은 횟수 {}번).".format(items, rtid, tid, left)
    return head + "\n남은 항목: {}\n리뷰를 {}번 모두 받았습니다 — 남은 지적과 함께 사용자에게 결정을 요청하세요 " \
                  "(devtrack request {} \"남은 리뷰 지적 처리\": 이대로 커밋 · 더 고치기 · 리뷰 더 받기).".format(items, total, tid)


def _loop_summary(loop):
    if not loop or not loop.get("reviewer"):
        return None
    last = (loop.get("history") or [{}])[-1]
    return {"reviewer": loop["reviewer"], "model": loop.get("model"), "effort": loop.get("effort"),
            "rounds": loop.get("rounds"), "state": loop.get("state"), "round": last.get("round", 0),
            "task": loop.get("task"), "open": len(last.get("open") or []), "kind": loop.get("kind") or "code",
            "venue": loop.get("venue"), "doc": loop.get("doc"), "verdict": last.get("verdict")}


def _figure_change_label(count, chg, en=False):
    """'그림 23개 (바뀜 2: a.png, b.png · 새 1 · 빠짐 1)' — 심사 요청 메시지용 (en: 영어 작업)."""
    if not chg or not any(chg.values()):
        if en:
            return "{} figure{}{}".format(count, "" if count == 1 else "s", " (none changed)" if chg is not None else "")
        return "그림 {}개{}".format(count, " (바뀐 그림 없음)" if chg is not None else "")
    parts = []
    labels = (("changed", "changed"), ("new", "new"), ("removed", "removed")) if en else \
        (("changed", "바뀜"), ("new", "새 그림"), ("removed", "빠짐"))
    for key, label in labels:
        names = chg.get(key) or []
        if names:
            rest = len(names) - 5
            shown = ", ".join(os.path.basename(x) for x in names[:5]) + (
                (" and {} more" if en else " 외 {}개").format(rest) if rest > 0 else "")
            parts.append("{} {}: {}".format(label, len(names), shown))
    if en:
        return "{} figure{} ({})".format(count, "" if count == 1 else "s", " · ".join(parts))
    return "그림 {}개 ({})".format(count, " · ".join(parts))


def _doc_review_instruction(t, plan, n, note, path, rtid=None, figures=0, art_dir=None):
    dev = t.get("agent") or "AI"
    spec = models.spec_label(t.get("model"), t.get("effort"))
    if _lang.task_lang(t) == "en":
        return _doc_review_instruction_en(t, plan, n, note, path, rtid, figures, art_dir, dev, spec)
    rt = rtid or "<이 작업>"
    venue = plan.get("venue") or "투고할 저널"
    lines = [
        "{} 「{}」 의 원고를 {} 의 심사위원(reviewer)으로서 심사해 주세요. 저자: {}{} · 심사는 최대 {}번 (이번이 {}차).".format(
            t["id"], t["title"], venue, dev, " (" + spec + ")" if spec else "", plan["rounds"], n),
        "",
        "- 원고: 이 작업의 결과물 \"{}차 원고\" (PDF · Word 가 있으면 그것을, 원문은 \"{}차 원고 원문\"). 원본 파일: {}".format(n, n, path),
    ]
    if figures:
        lines.append("- 그림: 원고가 \\includegraphics 로 부르는 그림 {}개를 이 작업의 결과물 \"그림: …\" 으로 붙였습니다{}. "
                     "그림 파일을 직접 열어 보고 내용 · 축 · 단위 · 범례가 맞는지, 캡션 · 본문의 설명과 맞는지도 봅니다 "
                     "(바뀐 그림은 같은 결과물의 새 버전).".format(figures, " (파일: {}/F-번호_이름)".format(art_dir)
                                                                if art_dir else ""))
    lines += [
        "- 저자의 작업 지시와 기록: devtrack show {}".format(t["id"]),
        "- 실제 저널 심사처럼 봅니다: 연구의 새로움과 선행 연구 대비 기여, 방법의 타당성 · 재현성, 결과가 결론을 뒷받침하는지, "
        "그림 · 표, 구성 · 문장, 투고처 규정. 근거 없는 칭찬이나 막연한 지적 대신 위치와 고칠 방법을 적습니다.",
        "- 판단하기 전에 연구 질문 · 대상 · 방법 · 비교 대상 · 주요 주장을 정리하고, 핵심 주장마다 뒷받침하는 결과 · 그림 · 표 · 인용이 "
        "방향 · 크기 · 조건 · 불확도까지 맞는지 봅니다. 원고에 없는 것은 짐작하지 말고 '원고에 없음' 으로 적습니다.",
        "- 방법 · 통계는 질문과 구하려는 양 → 설계 · 비교 대상 → 표본 · 실행 수와 정밀도 → 분석이 설계에 맞는지 → 불확도 → 해석 · 일반화 "
        "순으로 봅니다. 계산 연구는 수치 검증(격자 · 시간 간격 수렴, 관측 차수)과 검증(실험 · 기준 해)을 나눠 봅니다. "
        "'차이 없음 · 동등' 주장은 불확도 구간이 의미 있는 차이를 배제하는지 봅니다.",
        "- 재현성: 소프트웨어 · 버전 · 매개변수 · 입력 · 데이터와 코드 공개 여부. 직접 돌려 보지 않았으면 재현했다고 쓰지 않습니다.",
        "- 지적마다 위치 · 관찰 · 근거나 기준 · 왜 중요한지(plain) · 요청(suggestion)을 적습니다. 새 실험 · 계산 요구는 핵심 주장에 꼭 "
        "필요할 때만 하고, 주장 범위를 좁히거나 한계를 밝히는 것으로 충분하면 그것을 제안합니다. 정중하게 쓰고 저자를 비난하지 않습니다.",
        "- 원고는 고치지 않고 심사만 합니다.",
        "- 심사 항목은 devtrack review {} --findings <JSON> 으로 R1, R2… 를 남깁니다 (severity: blocker = 반드시 고칠 주요 지적 · major · "
        "minor · nit · question, location = 절 · 쪽 · 그림 · 표, quote = 원고 원문 그대로, title, plain = 비전문가도 알 수 있는 설명, "
        "suggestion = 고칠 방법 — 원고의 언어로).".format(rt),
        "- 심사평(referee report)을 원고의 언어로 써서 함께 올립니다: 편집자에게 보내는 요약 · 주요 지적 · 세부 지적 "
        "(devtrack review {} report.md --pdf --findings f.json — PDF 를 만들지 못하면 --pdf 없이). 저자에게 보내는 부분과 "
        "편집자에게만 보내는 부분(이해 충돌 · 전문 분야 밖이라 판단하지 못한 점 · 연구 윤리 의심)은 나눠 씁니다.".format(rt),
        "- 다음 차례에는 저자의 답변서(response to reviewers)와 \"지난 심사 이후 바뀐 부분\" 을 보고, 같은 ID 의 status 를 "
        "fixed · open 으로 갱신하고 새로 찾은 문제는 새 ID 로 더합니다.",
        "- 끝나면 devtrack review-done {} --verdict accept (게재 가능) · minor (소폭 수정) · major (대폭 수정) · reject (게재 불가) "
        "-m \"한두 줄 요약\" 으로 판정을 보냅니다. 판정은 {} 에게 가고, 고친 원고와 답변서로 다음 심사 요청이 이 작업으로 옵니다.".format(rt, dev),
    ]
    if note and note.strip():
        lines += ["", "저자의 메모: " + note.strip()]
    return "\n".join(lines)


def _doc_review_instruction_en(t, plan, n, note, path, rtid, figures, art_dir, dev, spec):
    rt = rtid or "<this task>"
    venue = plan.get("venue") or "the target journal"
    lines = [
        "Review the manuscript of {} \"{}\" as a referee for {}. Author: {}{} · up to {} reviews (this is round {}).".format(
            t["id"], t["title"], venue, dev, " (" + spec + ")" if spec else "", plan["rounds"], n),
        "",
        "- Manuscript: this task's artifact \"Round {} manuscript\" (the PDF or Word file if there is one; the source is "
        "\"Round {} manuscript source\"). Original file: {}".format(n, n, path),
    ]
    if figures:
        lines.append("- Figures: the {} figure(s) the manuscript loads with \\includegraphics are attached as this task's artifacts "
                     "\"Figure: …\"{}. Open the figure files and check content, axes, units and legends, and that they match the "
                     "captions and the text (a changed figure is a new version of the same artifact).".format(
                         figures, " (files: {}/F-number_name)".format(art_dir) if art_dir else ""))
    lines += [
        "- The author's task instruction and records: devtrack show {}".format(t["id"]),
        "- Review it like a real journal review: novelty and contribution over prior work, soundness and reproducibility of the "
        "methods, whether the results support the conclusions, figures and tables, structure and writing, and the venue's rules. "
        "Give locations and ways to fix instead of unfounded praise or vague criticism.",
        "- Before judging, map the research question, the system, the methods, the comparators and the main claims; for each "
        "central claim, check that the results, figures, tables or citations behind it match in direction, size, conditions and "
        "uncertainty. Do not guess what the manuscript does not say — write 'not in the manuscript'.",
        "- Go through methods and statistics in this order: the question and the quantity sought → design and comparators → "
        "sample size, number of runs and precision → whether the analysis fits the design → uncertainty → interpretation and "
        "generalization. For computational work, look separately at numerical verification (grid and time-step convergence, "
        "observed order) and validation (experiment, reference solutions). A claim of 'no difference' or 'equivalence' needs an "
        "uncertainty interval that rules out a meaningful difference.",
        "- Reproducibility: software, versions, parameters, inputs, and whether data and code are available. Do not write that you "
        "reproduced anything you did not actually run.",
        "- For each finding give location, observation, evidence or criterion, why it matters (plain) and the request "
        "(suggestion). Ask for new experiments or runs only when a central claim needs them; when narrowing the claim or stating a "
        "limitation is enough, suggest that. Be courteous and do not blame the authors.",
        "- Only review; do not edit the manuscript.",
        "- Record findings R1, R2… with devtrack review {} --findings <JSON> (severity: blocker = a major point that must be fixed · "
        "major · minor · nit · question, location = section · page · figure · table, quote = the manuscript text verbatim, title, "
        "plain = an explanation a non-specialist can follow, suggestion = how to fix — in the manuscript's language).".format(rt),
        "- Also upload a referee report in the manuscript's language: a summary for the editor, major points, minor points "
        "(devtrack review {} report.md --pdf --findings f.json — without --pdf if no PDF can be made). Keep the part for the "
        "authors apart from the part only for the editor (conflicts of interest, points outside your expertise, research-integrity "
        "concerns).".format(rt),
        "- In later rounds, read the author's response to reviewers and \"Round n: changes since the last review\", update the "
        "status of the same IDs to fixed or open, and add new problems with new IDs.",
        "- When done, send the verdict with devtrack review-done {} --verdict accept · minor (minor revision) · major (major "
        "revision) · reject -m \"one or two lines\". The verdict goes to {}, and the next review request with the revised "
        "manuscript and the response comes to this task.".format(rt, dev),
        "- Write your steps, logs and messages in English (the task language); the findings and the referee report follow "
        "the manuscript's language.",
    ]
    if note and note.strip():
        lines += ["", "Note from the author: " + note.strip()]
    return "\n".join(lines)


def _choice_labels(ap):
    """고른 항목의 이름 (ID 와 다른 것만) — inbox 에 'I1 — 격자 민감도 실험' 처럼 보여 준다."""
    names = {c["id"]: c.get("label") for c in ap.get("choices") or []}
    return [[i, names[i]] for i in ap.get("selected") or [] if names.get(i) and names[i] != i]


def _review_summary(rv):
    findings = rv.get("findings", [])
    open_ = [f for f in findings if f.get("status") == "open"]
    pr = rv.get("pr") or {}
    doc = rv.get("doc") or {}
    out = {
        "total": len(findings), "open": len(open_),
        "by_severity": {s: sum(1 for f in open_ if f.get("severity") == s) for s in FINDING_SEVERITIES},
        "verdict": rv.get("verdict"), "pr": {k: pr.get(k) for k in ("url", "number", "repo") if pr.get(k)},
    }
    if doc:
        out["doc"] = {k: doc.get(k) for k in ("title", "kind") if doc.get(k)}
    return out


def _ts_key(ts):
    try:
        return _dt.datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return 0.0


_RUN_SUMMARY_RE = re.compile(r"(실행 요약|run summary)$", re.I)


def _routine_log(e):
    """대시보드 '최근 활동' 에 앞세우지 않는 자동 정리 기록 — watch 실행기의 info 기록(실행 요약 · 새 대화로 넘기기 · 한도 뒤 재개 —
    예전 실행 요약은 meta runner 가 없어 문구로 봄. 실패 · 멈춤은 warning · error 라 남는다) · 인계 메모 저장 · 연관 결과물 묶음.
    이것만 보이면 무슨 작업인지 알기 어렵다."""
    m = e.get("meta") or {}
    if m.get("note_version") or m.get("group"):
        return True
    return e.get("kind") == "info" and bool(m.get("runner") or _RUN_SUMMARY_RE.search(e.get("message") or ""))


def _last_activity(log):
    """작업의 마지막 활동 (index.json 의 last_activity — 대시보드 '최근 활동' 은 작업마다 이것 하나):
    자동 정리 기록(_routine_log)을 건너뛴 마지막 기록, 그것뿐이면 마지막 기록. detail 은 빼고 줄에 쓰는 값만."""
    if not log:
        return None
    e = next((e for e in reversed(log) if not _routine_log(e)), log[-1])
    return {k: e[k] for k in ("ts", "kind", "message", "author", "ref") if e.get(k) is not None}


def _is_event(e):
    """알림 패널에 보여줄 '사용자가 알아야 할' 이벤트 (사용자 자신의 행동은 제외)."""
    if e.get("author") == USER:
        return False
    k = e.get("kind")
    if k in ("approval", "issue", "error", "commit"):
        return True
    if k == "status" and (e.get("meta") or {}).get("to") in ("done", "blocked"):
        return True
    if k == "artifact" and (e.get("meta") or {}).get("category") == "review":
        return True
    return False
