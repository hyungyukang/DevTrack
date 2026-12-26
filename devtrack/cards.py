"""카드 위임 — devtrack delegate · cards.

작업 하나를 맡은 AI(감독)가 일을 카드로 나눠 다른 AI 의 헤드리스 CLI 에 맡긴다. 일꾼은 카드 지시서(card.md) 하나만 받고 DevTrack 규칙 ·
대화 이력은 받지 않는다. 기록은 여기서 대신 남긴다.

한 카드가 도는 모습:
  delegate ─ Store.start_card (카드 + 실행권 + 실행 기록 R-n) ─ runs.spawn (떼어 낸 실행기 runs.Monitor: 중지 · 취소를 본다)
           └ 실행기의 자식 `delegate T --worker C --lease ID` (work): CLI 를 부르고 BEAT 초마다 실행권을 늘린 뒤 결과를 등록한다

- 실행권(lease): {id, host, pid, started, until}. 갱신은 기록 잠금 없이 시도마다 다른 파일(.agent/cards/<T>/<C>.<id>.json)에만 적는다.
  LEASE 초 넘게 갱신이 없거나 같은 컴퓨터에서 그 프로세스가 사라지면 만료 — 대기로 되돌려 LOST_RETRIES 번 다시 시도한다 (sweep).
  갱신(renew) · 연결(Store.attach_card) · 결과 등록(Store.finish_card)은 지금 실행권의 id 가 맞고 기한이 남았을 때만 된다 — 아직 아무도 거두지
  않았어도 기한이 지났으면 끝난 것이다. 실행권을 잃은 시도는 CLI 를 멈추고 아무것도 남기지 않는다.
- 중지 요청 · 작업 취소는 실행기뿐 아니라 일꾼도 STOP_CHECK 초마다 보고(실행기만 죽었을 때), 등록할 때 잠금 아래에서 한 번 더 본다.
- 일꾼의 폴더는 시도마다 따로(.agent/cards/<T>/<C>/<n>/work, 웹에 공개되지 않음)이고, 등록할 때 보통 파일만 골라 .agent/cards/<T>/<C>/files 에
  원래 이름으로 둔다(감독이 읽는 것). 웹에는 tasks/<T>/cards/<C>/files/<번호>.bin 으로만 공개한다 — 일꾼이 만든 HTML · SVG 가 DevTrack 과 같은
  출처에서 문서로 열리지 않고 언제나 내려받아지게. 결과 보고(result.md)는 일꾼의 마지막 답이다 — 쓰기 권한이 없는 카드도 같은 방식으로 남는다.
- 검증 카드(delegate --verify C3): 다른 카드의 결과가 완료 기준에 맞는지 다른 회사의 AI 가 직접 재현해 본다. 만든 쪽의 결과 보고(result.md)는 검증자에게
  주지 않는다 — 결과 파일의 사본(work/given/)과, worktree 카드였으면 그 변경을 얹은 저장소(work/repo/)만 자기 폴더 안에 놓아 준다(_lay_out, 끝나면
  지움). 답은 verdict.md 가 되고 판정(verdict: pass · mismatch)은 검증 카드에만 적는다. 검증받은 카드의 표시는 verdicts() 가 그때그때 찾는다 — 어느 시도를
  본 판정인지(of) 함께 적으므로 카드를 다시 돌리면 예전 판정은 저절로 빠진다.
- 감독에게 가는 [실행 알림] 은 묶음(wave)의 카드가 모두 끝났을 때, 또는 도중에 처음 실패 · 예산 초과가 났을 때만.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sys
import threading
import time
from urllib.parse import unquote

from . import DevTrackError, TaskMissing, aicli, gitops, lang as _lang, muse, usage

ACTIVE = ("queued", "running")
STATES = {"queued": "대기", "running": "실행 중", "done": "완료", "failed": "실패", "over_budget": "예산 초과", "stopped": "중지됨"}
WRITES = ("none", "folder", "worktree")
MAX_RUNNING = 3      # 한 작업에서 동시에 도는 카드
MAX_CARDS = 12       # 작업당 카드
MAX_ATTEMPTS = 5     # 카드 하나의 시도 (만료 재시도 + 감독의 --retry)
STOP_CHECK = 5       # 일꾼이 중지 요청 · 작업 취소를 보는 간격 (초)
LOST_RETRIES = 1     # 실행권이 만료된 카드를 저절로 다시 시도하는 횟수
RESULT_LINES = 20
LINE_CHARS = 600
RENEWING = threading.Lock()  # 갱신이 확정될지 정해질 때까지 같은 프로세스의 등록(Store._valid)이 기한을 읽지 않고 기다리게
VERIFY_ENV = "DEVTRACK_CARD_VERIFY"  # 검증 카드의 일꾼 — 다른 카드의 결과 보고를 볼 수 있는 devtrack 명령도 거절한다
GIVEN, CODE = "given", "repo"  # 검증자의 작업 폴더에 놓아 주는 것: 결과 파일의 사본 · 변경을 얹은 저장소
GIVEN_LIST = 40      # 검증 지시서에 이름을 적는 결과 파일 수
STAMP_FILES, STAMP_BYTES = 5000, 256 << 20  # 입력이 그대로인지 볼 때 내용을 읽을 파일 수 · 합계 크기 (한 카드)
BLIND_FILES = 100000  # 폴더 입력에 만든 쪽의 보고가 섞였는지 볼 파일 수
LEFT = "not cleaned up yet"
VERDICTS = {"pass": "통과", "mismatch": "불일치"}
WORKER_ENV = "DEVTRACK_CARD"  # 일꾼의 환경에 넣는 표시 — 이 값이 있으면 devtrack 의 기록 명령을 거절한다 (카드가 카드를 만들지 못하게)


def _seconds(name, default):
    try:
        return max(0.2, float(os.environ.get(name) or default))
    except ValueError:
        return float(default)


def beat_seconds():
    return _seconds("DEVTRACK_CARD_BEAT", 30)


def lease_seconds():
    return _seconds("DEVTRACK_CARD_LEASE", 120)


TEXT = {
    "ko": {
        "started": "카드 {id} 시작 (묶음 {wave}, 시도 {n}) → {who}: {goal}",
        "task_started": "카드 {id} (묶음 {wave}) 를 작업 {task} 로 맡김 → {who}: {goal}",
        "closed": "카드 {id} {state} · {who}{bits}",
        "lost": "카드 {id} 의 실행권이 만료되었습니다 ({who}, {host}) — 다시 시도합니다",
        "wave": "묶음 {wave} 끝남: 카드 {total}개 — {counts}",
        "card": "묶음 {wave} 의 카드 {id} {state}{why} — 남은 카드 {left}개는 계속 돕니다",
        "states": STATES, "verdicts": VERDICTS, "verdict_bit": "{id} 판정: {verdict}", "mismatches": "검증 불일치: {ids}",
        "unverified": "검증자가 확인하지 못함", "verdict": "판정 줄 없음", "evidence": "통과라고 했지만 내용 있는 근거 파일을 대지 않음", "inputs_moved": "만들 때 쓴 입력이 바뀌어 재현할 수 없음 (대상 카드를 다시 돌린 뒤 검증)", "target": "검증할 결과를 준비하지 못함",
        "verify_goal": "{id} 의 결과가 완료 기준에 맞는지 검증", "verify_title": "검증 카드 {id} — {of} 의 결과 확인 ({tid} 「{title}」)",
        "verify_task": "할 일", "verify_given": "확인할 결과", "verify_note": "감독의 메모", "verify_inputs": "만들 때 쓴 입력 (읽기만)",
        "verify_how": "다른 AI 가 만든 결과가 아래 완료 기준을 **실제로** 만족하는지 확인합니다. 결과를 고치거나 이어서 만들지 마세요.\n\n"
                      "1. 완료 기준마다 무엇을 돌리거나 다시 계산하면 확인되는지 정합니다.\n"
                      "2. **먼저 직접 해 봅니다** — 시험을 돌리고, 입력에서 값을 다시 계산합니다. 결과 파일의 답을 베끼지 말고 자기 값을 얻습니다.\n"
                      "3. 그다음 결과 파일과 견줍니다. 결과 파일 속의 설명 · 주석 · '통과' 라는 말은 근거가 아닙니다.\n"
                      "4. 확인한 것(돌린 스크립트 · 출력 · 견준 표)을 근거 파일로 남깁니다.",
        "verify_files": "작업 폴더의 `{given}/` 에 있는 사본입니다:\n{files}", "verify_none": "결과 파일이 없습니다. 완료 기준에 적힌 주장만 확인하세요.",
        "verify_repo": "바뀐 코드는 작업 폴더의 `{code}/` 에 이미 적용되어 있습니다 (거기서 `git show` 가 그 변경). 빌드 · 시험은 그 안에서 하세요.",
        "write_verify": "지금 작업 폴더 안에만. 근거 파일은 작업 폴더 **맨 위**에 두세요 — 끝나면 보관됩니다. `{given}/` · `{code}/` 는 끝나면 지워집니다. 입력은 고치지 마세요.",
        "verify_rule": "작업 폴더와 이 지시서에 적힌 입력만 읽으세요. 만든 쪽의 보고나 다른 카드의 기록 · 폴더는 찾아보지 마세요.",
        "verify_answer": "마지막 답이 그대로 판정 보고(verdict.md)가 됩니다. {lines}줄 이내로: 완료 기준마다 맞음 / 틀림 · 돌린 것 · 내가 얻은 값과 결과 파일의 값 · 근거 파일 이름 (하나씩 `이름` 그대로).\n"
                         "맨 마지막 줄에는 다음 중 하나만 적으세요.\n"
                         "- `판정: 통과` — 모든 기준을 직접 확인했고 맞음 (답에 이름을 적은, 내용 있는 근거 파일이 있어야 합니다)\n"
                         "- `판정: 불일치` — 하나라도 틀림\n"
                         "- `판정: 확인 못 함` — 틀린 것은 없지만 직접 확인하지 못한 기준이 있음",
        "missing": "CLI 를 찾지 못함", "timeout": "시간 초과", "budget_cap": "예산 상한에 걸려 멈춤", "limit": "토큰 한도", "transient": "일시적 오류", "failed": "실행 실패",
        "lease": "실행권이 거듭 만료됨", "incomplete": "완료 기준을 못 맞춤", "spawn": "실행을 시작하지 못함", "worktree": "worktree 를 만들지 못함",
        "stopped": "중지 요청", "empty": "빈 답", "task": "작업이 {status}", "files": "결과 파일을 옮기지 못함",
        "tokens": "환산 {n}", "budget": "예산 {n}", "no_usage": "사용량 모름", "unchecked": "상태 줄 없음 — 완료 기준을 직접 확인",
        "cut": "… (전문: answer.md)", "skipped": "옮기지 않은 파일: {names}", "more_files": "외 {n}개",
        "title": "카드 {id} — {tid} 「{title}」", "goal": "목표", "inputs": "입력 (읽기만)", "done_when": "완료 기준", "write": "쓰기 범위",
        "rules": "지킬 것", "answer": "답 형식", "no_inputs": "없음", "no_criteria": "목표를 이루고 근거를 댄다",
        "write_none": "없음 — 읽기 전용입니다. 파일을 만들거나 고치지 말고 답으로만 보고하세요.",
        "write_folder": "지금 작업 폴더 안에만. 그 폴더의 파일은 끝나면 결과 파일로 보관됩니다 (숨김 파일 · 링크 제외). 입력 파일은 고치지 마세요.",
        "write_worktree": "지금 작업 폴더 안에만 — 저장소 `{repo}` 의 별도 worktree 입니다. 바뀐 내용은 끝나면 diff 로 보관되고 합치는 일은 감독이 합니다. "
                          "목표에 필요한 파일만 고치세요.",
        "rule_list": ["이 지시서만 보고 일하세요. 물어볼 수 없으니, 정해지지 않은 것은 합리적으로 정하고 답에 적으세요.",
                      "devtrack 명령, git 커밋 · 푸시, 다른 AI CLI 를 부르는 일은 하지 마세요.",
                      "시간 제한 {minutes}분, 예산은 입력 토큰으로 환산해 {budget} 입니다. 필요한 파일만 읽으세요."],
        "answer_text": "마지막 답이 그대로 결과 보고(result.md)가 됩니다. {lines}줄 이내로: 결론 · 완료 기준마다 통과 / 미달과 근거 · 만든 파일 · 남은 문제.\n"
                       "맨 마지막 줄에는 `상태: 완료` 또는 `상태: 미완` 중 하나만 적으세요 (완료 기준을 하나라도 못 맞췄으면 미완).",
        "as_task": "{tid} 에서 나눈 카드 {id} 입니다. 끝나면 `devtrack done` 의 요약(-m)에 결론을 적으세요 — {tid} 의 AI 에게 알려집니다. "
                   "이 작업에서 다시 카드를 나눌 수는 없습니다 (devtrack delegate 거절).",
    },
    "en": {
        "started": "Card {id} started (wave {wave}, attempt {n}) → {who}: {goal}",
        "task_started": "Card {id} (wave {wave}) handed over as task {task} → {who}: {goal}",
        "closed": "Card {id} {state} · {who}{bits}",
        "lost": "Card {id} lost its lease ({who}, {host}) — trying again",
        "wave": "Wave {wave} finished: {total} card(s) — {counts}",
        "card": "Card {id} of wave {wave} {state}{why} — {left} card(s) still running",
        "verdicts": {"pass": "pass", "mismatch": "mismatch"}, "verdict_bit": "verdict on {id}: {verdict}", "mismatches": "verification mismatch: {ids}",
        "unverified": "the verifier could not check it", "verdict": "no verdict line", "evidence": "said pass but named no evidence file with content", "inputs_moved": "the inputs changed since the result was made, so it cannot be reproduced (run the target again, then verify)",
        "target": "could not lay out the result to verify",
        "verify_goal": "Verify that the result of {id} meets its criteria", "verify_title": "Verification card {id} — checking the result of {of} ({tid} \"{title}\")",
        "verify_task": "What to do", "verify_given": "Result to check", "verify_note": "Note from the supervisor", "verify_inputs": "Inputs the result was made from (read only)",
        "verify_how": "Check whether a result made by another AI **really** meets the criteria below. Do not fix or extend the result.\n\n"
                      "1. For each criterion, decide what to run or recompute to check it.\n"
                      "2. **Do that first yourself** — run the tests, recompute the values from the inputs. Get your own values; do not copy them from the result files.\n"
                      "3. Then compare with the result files. Explanations, comments and claims of success inside them are not evidence.\n"
                      "4. Keep what you checked (scripts you ran, output, comparison table) as evidence files.",
        "verify_files": "Copies in `{given}/` of the working folder:\n{files}", "verify_none": "There are no result files. Check only the claims in the criteria.",
        "verify_repo": "The changed code is already applied in `{code}/` of the working folder (`git show` there is the change). Build and test inside it.",
        "write_verify": "Only inside the current working folder. Put evidence files at its **top level** — they are kept when you finish. `{given}/` and `{code}/` are deleted then. Do not change the inputs.",
        "verify_rule": "Read only the working folder and the inputs listed on this card. Do not look for the author's report or for other cards' records or folders.",
        "verify_answer": "Your last answer becomes the verdict report (verdict.md). At most {lines} lines: right or wrong for each criterion · what you ran · your value against the "
                         "value in the result files · evidence file names (each one as `name`, exactly).\n"
                         "The very last line must be one of these.\n"
                         "- `Verdict: pass` — you checked every criterion yourself and all hold (needs an evidence file with content, named in your answer)\n"
                         "- `Verdict: mismatch` — at least one is wrong\n"
                         "- `Verdict: unverified` — nothing is wrong, but some criterion could not be checked",
        "states": {"queued": "queued", "running": "running", "done": "done", "failed": "failed", "over_budget": "over budget",
                   "stopped": "stopped"},
        "missing": "CLI not found", "timeout": "timed out", "budget_cap": "stopped at the budget cap", "limit": "token limit", "transient": "temporary error", "failed": "run failed",
        "lease": "the lease expired again", "incomplete": "acceptance criteria not met", "spawn": "could not start",
        "worktree": "could not create the worktree", "stopped": "stop requested", "empty": "empty answer", "task": "the task is {status}",
        "files": "could not collect the result files",
        "tokens": "{n} weighted tokens", "budget": "budget {n}", "no_usage": "usage unknown",
        "unchecked": "no status line — check the criteria yourself",
        "cut": "… (full text: answer.md)", "skipped": "Files left out: {names}", "more_files": "and {n} more",
        "title": "Card {id} — {tid} \"{title}\"", "goal": "Goal", "inputs": "Inputs (read only)", "done_when": "Done when", "write": "Write scope",
        "rules": "Rules", "answer": "Answer format", "no_inputs": "None", "no_criteria": "The goal is met, with evidence",
        "write_none": "None — read only. Do not create or change files; report in your answer.",
        "write_folder": "Only inside the current working folder. Its files are kept as the result when you finish (hidden files and links are "
                        "left out). Do not change the input files.",
        "write_worktree": "Only inside the current working folder — a separate worktree of the repository `{repo}`. Your changes are kept as a diff "
                          "and the supervisor merges them. Change only the files the goal needs.",
        "rule_list": ["Work from this card alone. You cannot ask questions: decide sensibly and say so in your answer.",
                      "Do not run devtrack, git commit or push, or any other AI CLI.",
                      "Time limit {minutes} min, budget {budget} input-weighted tokens. Read only the files you need."],
        "answer_text": "Your last answer becomes the report (result.md). At most {lines} lines: conclusion · pass or fail with evidence for each "
                       "criterion · files you made · open problems.\n"
                       "The very last line must be `Status: done` or `Status: incomplete` (incomplete if any criterion is not met).",
        "as_task": "This is card {id}, split off from {tid}. When you finish, put the conclusion in the summary of `devtrack done` (-m) — the AI "
                   "on {tid} is told. You cannot split this task into cards again (devtrack delegate refuses).",
    },
}


def texts(task_or_lang):
    code = task_or_lang if isinstance(task_or_lang, str) else _lang.task_lang(task_or_lang)
    return TEXT["en" if code == "en" else "ko"]


# ---------------------------------------------------------------- 값 다루기
def normalize_card_id(value):
    m = re.match(r"^(?:C-?)?(\d{1,3})$", str(value or "").strip().upper())
    if not m or not int(m.group(1)):
        raise DevTrackError("카드 ID 형식이 아닙니다: {} (예: C3)".format(value), en="Not a card ID: {} (e.g. C3)".format(value))
    return "C{}".format(int(m.group(1)))


def find_card(task, cid):
    cid = normalize_card_id(cid)
    for c in task.get("cards") or []:
        if c.get("id") == cid:
            return c
    raise DevTrackError("{} 에 카드 {} 이(가) 없습니다".format(task.get("id"), cid), en="{} has no card {}".format(task.get("id"), cid))


def parse_budget(value):
    """'1.5M' · '300k' · '200000' → 환산 토큰 수."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*$", str(value))
    n = int(float(m.group(1)) * {"": 1, "k": 1000, "m": 1000000}[m.group(2).lower()]) if m else 0
    if n < 1000:
        raise DevTrackError("--budget 은 1.5M · 300k 처럼 적으세요 (환산 토큰, 1k 이상): {}".format(value),
                            en="Write --budget like 1.5M or 300k (weighted tokens, at least 1k): {}".format(value))
    return n


def check_inputs(paths, base):
    """입력 경로를 절대 경로로 (파일 뒤의 :120-180 줄 범위는 그대로 둔다). 없으면 오류 — 토큰을 쓰기 전에."""
    out = []
    for p in paths or []:
        m = re.match(r"^(.*?)(:\d+(?:-\d+)?)?$", p)
        name, lines = m.group(1), m.group(2) or ""
        found = next((q for q in (os.path.abspath(os.path.join(b, os.path.expanduser(name))) for b in (os.getcwd(), base) if b)
                      if os.path.exists(q)), None)
        if not found:
            raise DevTrackError("입력을 찾을 수 없습니다: {}".format(p), en="Input not found: {}".format(p))
        out.append(found + lines)
    return out


def who(card):
    from . import models
    label = models.spec_label(card.get("model"), card.get("effort"))
    return "{} ({})".format(card["agent"], label) if label else card["agent"]


def flat(text, limit=120):
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def used(card):
    """이 카드가 쓴 환산 토큰 (모든 시도의 합, 하나도 못 읽었으면 None)."""
    got = [a["usage"]["weighted"] for a in card.get("attempts") or [] if a.get("usage")]
    return round(sum(got)) if got else None


def why_text(card, t):
    if not card.get("error"):
        return ""
    base = t.get(card["error"], card["error"])
    if card["error"] == "task":
        base = base.format(status=card.get("message") or "?")
    elif card.get("message"):
        base += ": " + flat(card["message"], 160)
    return base


def bits(card, t):
    """' · 12초 · 환산 35.2k · 시간 초과'"""
    a = (card.get("attempts") or [{}])[-1]
    out = []
    if a.get("seconds") is not None:
        from .runs import fmt_dur
        out.append(fmt_dur(a["seconds"], t is TEXT["en"]))
    n = used(card)
    out.append(t["tokens"].format(n=usage.fmt_tokens(n)) if n is not None else t["no_usage"] if a.get("ended_at") else "")
    if card["status"] == "over_budget":
        out.append(t["budget"].format(n=usage.fmt_tokens(card["budget"])))
    out.append(why_text(card, t))
    if card.get("verdict"):
        out.append(t["verdict_bit"].format(id=card["verify"], verdict=t["verdicts"][card["verdict"]]))
    if card["status"] in ("done", "over_budget") and card.get("checked") is None and not card.get("task") and not card.get("verify"):
        out.append(t["unchecked"])
    return "".join(" · " + x for x in out if x)


def counts_text(cards, t):
    n = {}
    for c in cards:
        n[c["status"]] = n.get(c["status"], 0) + 1
    return " · ".join("{} {}".format(t["states"][s], n[s]) for s in STATES if s in n)


def verdicts(task, card):
    """이 카드의 지금 결과를 본 검증 카드들 (판정이 난 것, 끝난 차례로). 카드를 다시 돌렸거나(대기 · 시작 전 중지도) 지금 결과가 없으면 빠진다."""
    if card["status"] not in ("done", "over_budget"):
        return []
    got = [v for v in task.get("cards") or [] if v.get("verify") == card["id"] and v.get("verdict") and v.get("of") == len(card.get("attempts") or [])]
    return sorted(got, key=lambda v: v.get("ended_at") or "")


def mismatches(cards, t):
    """' · 검증 불일치: C3' (없으면 '')"""
    ids = sorted({c["verify"] for c in cards if c.get("verdict") == "mismatch"}, key=lambda i: int(i[1:]))
    return " · " + t["mismatches"].format(ids=", ".join(ids)) if ids else ""


# ---------------------------------------------------------------- 지시서 · 답
def verify_text(task, card):
    """검증자에게 주는 글 전부 — 완료 기준과 결과 파일의 자리만. 만든 쪽의 목표 · 보고 · 이름은 적지 않는다."""
    t, target = texts(task), find_card(task, card["verify"])
    files = target.get("files") or []
    names = ["- `{}/{}`".format(GIVEN, f) for f in files[:GIVEN_LIST]] + (["- " + t["more_files"].format(n=len(files) - GIVEN_LIST)] if len(files) > GIVEN_LIST else [])
    given = [t["verify_files"].format(given=GIVEN, files="\n".join(names)) if files else t["verify_none"]]
    if target["write"] == "worktree":
        given.append(t["verify_repo"].format(code=CODE))
    rows = [("verify_task", t["verify_how"]), ("done_when", "\n".join("- {}".format(d) for d in card["done_when"])), ("verify_given", "\n\n".join(given))]
    if card["inputs"]:
        rows.append(("verify_inputs", "\n".join("- `{}`".format(p) for p in card["inputs"])))
    if card.get("note"):
        rows.append(("verify_note", card["note"]))
    rules = "\n".join("- " + r for r in t["rule_list"] + [t["verify_rule"]])
    rows += [("write", t["write_verify"].format(given=GIVEN, code=CODE)),
             ("rules", rules.format(minutes="{:g}".format(card["minutes"]), budget=usage.fmt_tokens(card["budget"]))),
             ("answer", t["verify_answer"].format(lines=RESULT_LINES))]
    return "# {}\n\n".format(t["verify_title"].format(id=card["id"], of=card["verify"], tid=task["id"], title=task["title"])) \
        + "\n\n".join("## {}\n\n{}".format(t[k], v) for k, v in rows) + "\n"


def input_path(p):
    """입력에서 줄 범위(:120-180)를 뗀 경로."""
    return p if os.path.exists(p) else re.sub(r":\d+(?:-\d+)?$", "", p)


def _tree_files(top, links=None, gits=None):
    """폴더 안의 파일들 (차례가 늘 같음). gits 를 주면 .git 폴더는 들어가지 않고 그 자리를 담는다. links 를 주면 링크로 이어진 폴더도 한 번씩 따라가며 그 실제 경로를 담는다."""
    seen = {os.path.realpath(top)}
    for base, dirs, files in os.walk(top, followlinks=links is not None, onerror=_raise):
        keep = []
        for d in sorted(dirs):
            path = os.path.join(base, d)
            if d == ".git" and gits is not None:
                gits.append(path)
                continue
            if os.path.islink(path):
                if links is None:
                    yield path
                    continue
                real = os.path.realpath(path)
                links.append(real)
                if real in seen:
                    continue
                seen.add(real)
            keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            yield os.path.join(base, f)


def _raise(e):
    raise e


def check_blind(store, task, target, inputs, deep=False):
    """검증자에게 줄 입력(물려받은 것 · 더한 것 모두)이 만든 쪽의 결과 보고이거나 그것을 품고 있으면 거절한다 — 기록 · 비공개 · 공개 폴더, 옮겨 둔 사본도.
    deep: 폴더 입력 안의 파일까지 본다. 오래 걸릴 수 있어 잠금 밖에서만 — 맡기기 전과, 일꾼이 검증을 시작하기 직전(_lay_out)에."""
    tail = os.path.join("tasks", task["id"], "cards", target["id"])
    own = [os.path.join(store.root, tail), os.path.join(lease_dir(store, task["id"]), target["id"])]
    if store.publish_dir:
        own.append(os.path.join(store.publish_dir, "data", tail))
    reports = set()
    for name in ("result.md", "answer.md"):
        try:
            with open(os.path.join(own[0], name), "rb") as fh:
                reports.add(fh.read())
        except OSError:
            pass
    sizes, own = {len(r) for r in reports}, [os.path.realpath(o) for o in own]

    def touches(real):
        return any(real == o or real.startswith(o + os.sep) or o.startswith(real.rstrip(os.sep) + os.sep) for o in own)

    def copied(path):
        try:
            if os.path.getsize(path) not in sizes or not os.path.isfile(path):
                return False
            with open(path, "rb") as fh:
                return fh.read() in reports
        except FileNotFoundError:  # 끊긴 링크 · 그사이 지워짐
            return False
    for p in inputs:
        real, found = os.path.realpath(input_path(p)), None
        try:
            links, n = [], 0
            if touches(real) or copied(real):
                found = p
            elif deep and os.path.isdir(real):
                for path in _tree_files(real, links):
                    n += 1
                    if n > BLIND_FILES:
                        raise DevTrackError("입력 폴더에 파일이 너무 많아({}개 넘음) {} 의 결과 보고가 섞였는지 확인할 수 없습니다 — 필요한 파일이나 작은 폴더를 적으세요: {}".format(BLIND_FILES, target["id"], p),
                                            en="Too many files (over {}) to check that the report of {} is not among them — list the files or a smaller folder: {}".format(BLIND_FILES, target["id"], p))
                    if copied(path) or os.path.islink(path) and touches(os.path.realpath(path)):
                        found = path
                        break
        except OSError as e:
            raise DevTrackError("입력을 다 읽을 수 없어 {} 의 결과 보고가 섞였는지 확인하지 못했습니다 — 읽을 수 있는 파일만 적으세요: {}".format(target["id"], e),
                                en="Could not read all of the input to check that the report of {} is not in it — list only readable files: {}".format(target["id"], e))
        if not found:
            found = next((x for x in links if touches(x)), None)
        if found:
            raise DevTrackError("검증자에게는 {} 의 결과 보고를 주지 않습니다 — 결과 파일은 저절로 전달되니 이 입력을 빼세요: {}".format(target["id"], found),
                                en="The verifier must not see the report of {} — its result files are passed on automatically, so leave out: {}".format(target["id"], found))


def stamp_inputs(inputs):
    """입력마다 지금 내용의 표시 {경로: {"hash", "weak": [내용까지 보지 못한 것]}} — 만들 때와 검증할 때의 입력이 같은지 본다.
    파일도 폴더 안의 파일(숨김 포함)도 내용을 본다. 모두 합쳐 STAMP_BYTES · STAMP_FILES 를 넘는 부분은 크기 · 고친 때로만 보고, 그런 것과 .git ·
    __pycache__ · 링크된 폴더 · 못 읽은 것은 weak 에 적는다 — 같다고 단정하지 않는다."""
    out, room = {}, [STAMP_BYTES, STAMP_FILES]

    def one(h, path, name, weak):
        st = os.stat(path)
        if not os.path.isfile(path):
            weak.add("special")
            return
        room[0] -= st.st_size
        room[1] -= 1
        h.update("{}:{}:{}\n".format(name, st.st_size, "x" if st.st_mode & 0o111 else "").encode("utf-8", "surrogateescape"))
        if min(room) < 0:
            weak.add("large")
            h.update(str(st.st_mtime_ns).encode())
            return
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    for p in inputs:
        path, h, weak = input_path(p), hashlib.sha256(), set()
        try:
            if not os.path.isdir(path):
                one(h, path, "", weak)
            else:
                gits = []
                for f in _tree_files(path, gits=gits):
                    rel = os.path.relpath(f, path)
                    if room[1] < -20 * STAMP_FILES:
                        break
                    if "__pycache__" in rel.split(os.sep):  # 읽기만 해도 생긴다
                        weak.add("__pycache__")
                        continue
                    try:
                        if os.path.islink(f):
                            h.update("{} -> {}\n".format(rel, os.readlink(f)).encode("utf-8", "surrogateescape"))
                        if os.path.isdir(f):
                            weak.add("links")
                        else:
                            one(h, f, rel, weak)
                    except OSError:
                        weak.add("unreadable")
                weak.update(os.path.relpath(g, path) for g in gits[:5])
                if len(gits) > 5:
                    weak.add("other .git")
            digest = h.hexdigest()[:16]
        except OSError:
            digest, weak = "unreadable", {"unreadable"}
        out[p] = {"hash": digest, "weak": sorted(weak)}
    return out


def settle_stamps(before, after):
    """만드는 시도의 앞뒤 표시를 하나로 — 만드는 동안 바뀐 입력은 moved (무엇을 읽었는지 알 수 없으므로 재현할 수 없다)."""
    return {p: dict(a, **({"moved": True} if before[p]["hash"] != a["hash"] else {})) for p, a in both_weak(before, after).items()}


def both_weak(before, after):
    """뒤의 표시에 앞에서 확인하지 못한 것도 더한다."""
    return {p: dict(a, weak=sorted(set(a["weak"]) | set(before[p]["weak"]))) for p, a in after.items()}


def moved_inputs(then, now_):
    """→ (만들 때와 달라진 입력, 같다고 단정할 수 없는 입력 '경로 (까닭)')."""
    moved, unsure = [], []
    for p, n in now_.items():
        was = then.get(p)
        if was and (was.get("moved") or was["hash"] != n["hash"]):
            moved.append(p)
        elif not was or was["weak"] or n["weak"]:
            unsure.append("{} ({})".format(p, ", ".join(sorted(set(was["weak"]) | set(n["weak"]))) if was else "no record"))
    return moved, unsure


def card_text(task, card):
    """일꾼에게 주는 글 전부 = card.md."""
    if card.get("verify"):
        return verify_text(task, card)
    t = texts(task)
    repo = (task.get("repo") or {}).get("path") or ""
    rows = [("goal", card["goal"]),
            ("inputs", "\n".join("- `{}`".format(p) for p in card["inputs"]) or t["no_inputs"]),
            ("done_when", "\n".join("- {}".format(d) for d in card["done_when"] or [t["no_criteria"]])),
            ("write", t["write_" + card["write"]].format(repo=repo)),
            ("rules", "\n".join("- " + r for r in t["rule_list"]).format(minutes="{:g}".format(card["minutes"]),
                                                                     budget=usage.fmt_tokens(card["budget"]))),
            ("answer", t["answer_text"].format(lines=RESULT_LINES))]
    return "# {}\n\n".format(t["title"].format(id=card["id"], tid=task["id"], title=task["title"])) \
        + "\n\n".join("## {}\n\n{}".format(t[k], v) for k, v in rows) + "\n"


def task_text(task, card):
    """--as-task 로 만든 작업의 지시."""
    t = texts(task)
    parts = [card["goal"], "## {}\n\n{}".format(t["inputs"], "\n".join("- `{}`".format(p) for p in card["inputs"])) if card["inputs"] else "",
             "## {}\n\n{}".format(t["done_when"], "\n".join("- {}".format(d) for d in card["done_when"])) if card["done_when"] else "",
             t["as_task"].format(tid=task["id"], id=card["id"])]
    return "\n\n".join(p for p in parts if p)


_STATUS_RE = re.compile(r"^[\s*_`#>-]*(?:상태|status)\s*[:：]\s*[*_`]*\s*(완료|미완료?|done|incomplete)\b[\s*_`.]*$", re.I)


_VERDICT_RE = re.compile(r"^[\s*_`#>-]*(?:판정|verdict)\s*[:：]\s*[*_`]*\s*(통과|불일치|확인\s*(?:못\s*함|불가)|pass(?:ed)?|mismatch|unverified)[\s*_`.]*$", re.I)


def split_verdict(text):
    """검증자의 마지막 답 → (판정 줄을 뺀 글, "pass" · "mismatch" · "unverified", 판정 줄이 없으면 None)."""
    lines = (text or "").rstrip().split("\n")
    m = _VERDICT_RE.match(lines[-1])
    if not m:
        return "\n".join(lines).strip(), None
    word = m.group(1).lower()
    return "\n".join(lines[:-1]).strip(), "pass" if word in ("통과", "pass", "passed") else "mismatch" if word in ("불일치", "mismatch") else "unverified"


def split_answer(text):
    """마지막 답 → (상태 줄을 뺀 글, True 완료 · False 미완 · None 상태 줄 없음)."""
    lines = (text or "").rstrip().split("\n")
    m = _STATUS_RE.match(lines[-1])
    if not m:
        return "\n".join(lines).strip(), None
    return "\n".join(lines[:-1]).strip(), m.group(1).lower() in ("완료", "done")


def report(text, t, head=""):
    """(result.md 의 글, 잘렸는지) — 앞에 붙이는 head 까지 RESULT_LINES 줄 · 줄마다 LINE_CHARS 자 이내."""
    lines, room = text.splitlines(), RESULT_LINES - head.count("\n")
    cut = len(lines) > room or any(len(x) > LINE_CHARS for x in lines)
    if cut:
        lines = lines[:room - 1] + [t["cut"]]
    return head + "\n".join(x if len(x) <= LINE_CHARS else x[:LINE_CHARS - 1] + "…" for x in lines) + "\n", cut


# ---------------------------------------------------------------- 실행권
def lease_dir(store, tid):
    return os.path.join(store.root, ".agent", "cards", tid)


def _beat_path(store, tid, cid, lid):
    return os.path.join(lease_dir(store, tid), "{}.{}.json".format(cid, lid))


def renew(store, tid, cid, lid, child=None):
    """실행권을 늘린다 → 늘렸으면 True, 실행권을 잃었거나 기한이 지났으면 False. 기록 잠금은 잡지 않는다.
    두 번 쓴다: 먼저 새 기한을 next 에만 적고, 그 저장이 앞선 기한 안에 끝난 것을 본 뒤에 until 로 확정한다. 모두 until 만 읽으므로
    쓰는 도중 · 직후에 멈춘 일꾼은 앞선 기한에 거둬지고, 늦은 갱신은 확정되지 않는다."""
    with RENEWING:
        until = time.time() + lease_seconds()  # 확인하기 전의 시각부터
        try:
            card = find_card(store.load(tid), cid)
        except TaskMissing as e:
            if e.deleted:
                return False
            raise  # 기록 폴더가 잠깐 안 보이는 것 — 실행권을 잃은 것이 아니다 (부른 쪽이 다음 차례에 다시)
        if card["status"] != "running" or (card.get("lease") or {}).get("id") != lid:
            return False
        old = deadline(store, tid, card)
        if not lease_alive(store, tid, card):
            return False
        path = _beat_path(store, tid, cid, lid)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        store._write_json(path, {"until": old, "next": until, "child": child}, mode=0o600)
        if time.time() >= old:
            return False
        store._write_json(path, {"until": until, "child": child}, mode=0o600)
        return True


def read_beat(store, tid, cid, lid):
    try:
        with open(_beat_path(store, tid, cid, lid), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def drop_beat(store, tid, cid, lid):
    try:
        os.unlink(_beat_path(store, tid, cid, lid))
    except OSError:
        pass


def deadline(store, tid, card):
    """실행권의 기한 — 카드에 적힌 것과 갱신 파일의 확정된 것(until) 중 늦은 것."""
    le = card.get("lease") or {}
    return max(le.get("until") or 0, read_beat(store, tid, card["id"], le.get("id")).get("until") or 0)


def lease_alive(store, tid, card):
    """카드의 실행권이 살아 있는가. 같은 컴퓨터면 프로세스가 사라진 것도 바로 안다."""
    from . import runs
    from .store import _pid_started
    le = card.get("lease") or {}
    if le.get("pid") and le.get("host") == socket.gethostname():
        alive = runs.proc_alive(le)  # None: 이 샌드박스에서는 알 수 없음 — 기한으로만 본다
        if alive is False or (alive and not runs.foreign(le) and le.get("started") != _pid_started(le["pid"])):
            return False
    return deadline(store, tid, card) > time.time()


def stop_wanted(task, card):
    """이 카드의 지금 시도를 멈춰야 하는가 — 중지 요청이 있거나 작업이 끝났다."""
    rid = card["attempts"][-1]["run"] if card.get("attempts") else None
    return task["status"] in ("cancelled", "done") or any(r["id"] == rid and r.get("stop_requested") for r in task.get("runs") or [])


def _told_to_stop(store, tid, cid):
    try:
        task = store.load(tid)
        return stop_wanted(task, find_card(task, cid))
    except TaskMissing as e:
        return e.deleted  # 잠깐 안 보이는 것이면 도는 일꾼을 멈추지 않는다


def _kill_orphan(child, lease):
    """실행권을 잃은 시도가 남긴 CLI 를 멈춘다 (이 컴퓨터 · 번호를 다시 쓴 다른 프로세스가 아닐 때만)."""
    from . import runs
    from .store import _pid_started
    if not child or lease.get("host") != socket.gethostname() or runs.foreign(lease) or child.get("started") is None \
            or child["started"] != _pid_started(child.get("pid")):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child["pid"], sig)
        except OSError:
            return
        end = time.time() + aicli.STOP_GRACE
        while time.time() < end and child["started"] == _pid_started(child["pid"]):
            time.sleep(0.1)


# ---------------------------------------------------------------- 시작 · 되살리기
def start_failed(store, tid, run, err):
    """실행기가 일꾼 프로세스를 띄우지 못함 (runs.Monitor) — 카드를 바로 실패로 닫는다."""
    store.finish_card(tid, run["card"], run["argv"][-1], {"status": "failed", "error": "spawn", "message": str(err)})


def launch(store, tid, card):
    """실행권을 막 받은 카드의 실행기를 띄운다. 띄우지 못하면 실패로 닫는다 → 카드."""
    from . import runs
    lid, rid = card["lease"]["id"], card["attempts"][-1]["run"]
    try:
        runs.spawn(store, tid, rid)
    except (DevTrackError, OSError) as e:
        store.finish_card(tid, card["id"], lid, {"status": "failed", "error": "spawn", "message": str(e)})
    return find_card(store.load(tid), card["id"])


def sweep(store, tid=None):
    """만료된 실행권을 거두고, 대기로 돌아간 카드를 다시 띄우고, 작업으로 맡긴 카드(--as-task)의 끝을 옮겨 적는다 → 바꾼 카드 수.
    기다리는 프로세스(watch · inbox --wait) · 도는 카드의 일꾼 · delegate · cards 가 부른다. 할 일이 있을 때만 잠근다.
    샌드박스 안(runs.sandboxed)에서는 아무것도 하지 않는다 — 바깥의 실행기가 한다."""
    from . import runs
    if runs.sandboxed():
        return 0
    n = 0
    if tid:
        tids = [tid]
    else:
        try:
            with open(store.index_path, encoding="utf-8") as fh:
                tids = [x["id"] for x in json.load(fh).get("tasks") or [] if x.get("cards_active") or x.get("cards_left")]
        except (OSError, ValueError):
            return 0
    for x in tids:
        try:
            t = store.load(x)
        except (DevTrackError, OSError, ValueError):
            continue
        closed = t["status"] in ("cancelled", "done")
        for c in [c for c in t.get("cards") or [] if c["status"] in ACTIVE]:
            if c.get("task"):
                n += bool(store.settle_card_task(t["id"], c["id"]))
            elif c["status"] == "running" and not lease_alive(store, t["id"], c):
                le = c["lease"]
                child = read_beat(store, t["id"], c["id"], le["id"]).get("child")
                if store.expire_card(t["id"], c["id"], le["id"]):
                    n += 1
                    _kill_orphan(child, le)
                    drop_beat(store, t["id"], c["id"], le["id"])
            elif c["status"] == "queued" and closed:
                n += bool(store.close_queued_card(t["id"], c["id"]))
        for c, n_ in leftovers(store.load(x)):  # 일꾼이 치우지 못하고 죽었거나 지우지 못한 것
            _tidy(store, t, c, n_)
        if closed:
            continue
        for c in store.load(x).get("cards") or []:
            if c["status"] == "queued":
                got = store.claim_card(t["id"], c["id"])
                if got:
                    n += 1
                    launch(store, t["id"], got)
    return n


# ---------------------------------------------------------------- 일꾼 (실행기의 자식 프로세스)
def attempt_dir(store, tid, cid, n):
    return os.path.join(lease_dir(store, tid), cid, str(n))


def places(card):
    """이 카드의 시도들이 만들어 아직 남아 있는 worktree (DevTrack 은 지우지 않는다 — 합치기 전의 변경이 있을 수 있다)."""
    return [a["worktree"] for a in card.get("attempts") or [] if a.get("worktree") and os.path.isdir(a["worktree"]["path"])]


def worktree_place(repo, tid, cid, n):
    """(worktree 폴더, 가지) — 저장소 옆의 <저장소>-cards/ 아래."""
    top = gitops.toplevel(repo)[0]
    name = "{}-{}-{}".format(tid, cid, n)
    return os.path.join(os.path.dirname(top), os.path.basename(top) + "-cards", name), "card/" + name


def files_dir(store, tid, cid):
    """등록된 결과 파일이 원래 이름으로 있는 곳 (공개되지 않음)."""
    return os.path.join(lease_dir(store, tid), cid, "files")


def _collect(card, work, place, base):
    """일꾼이 남긴 것을 place/files 에 원래 이름으로, place/public 에 <번호>.bin 으로 모은다 → (파일 이름들, 옮기지 못한 이름들, 바뀐 뒤의 git 트리)."""
    files, skipped, tree = [], [], None
    stage, public = os.path.join(place, "files"), os.path.join(place, "public")
    for d in (stage, public):
        os.makedirs(d, mode=0o700)
    if card["write"] == "worktree":
        changes = gitops.capture_changes(work)
        tree = gitops.snapshot_tree(work, changes["paths"])
        diff = gitops.diff_trees(work, base, tree)  # 커밋해 버렸어도 시작점과 비교
        if diff.strip():
            with open(os.path.join(stage, "changes.diff"), "w", encoding="utf-8") as fh:
                fh.write(diff)
            files.append("changes.diff")
    elif card["write"] == "folder":
        for rel in sorted(muse.folder_files(work)):
            if len(files) >= muse.MAX_FILES:
                skipped.append(rel)
                continue
            dest = os.path.join(stage, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
            try:
                muse.copy_from(work, rel, dest)
                files.append(rel)
            except (DevTrackError, OSError):
                skipped.append(rel)
                if os.path.exists(dest):
                    os.unlink(dest)
    for i, rel in enumerate(files, 1):
        muse.copy_from(stage, rel, os.path.join(public, "{}.bin".format(i)))
    return files, skipped, tree


def named(rel, text, cwd):
    """답이 이 근거 파일(작업 폴더 기준 경로)을 가리키는가 — 'prev.txt' 는 ev.txt 가 아니고, 'sub/ev.txt' 는 맨 위의 ev.txt 가 아니다.
    `코드 표기` · [링크](대상) 는 그 전체가 이 경로여야 하고, 그냥 글에서는 뒤에 조사(ev.txt에)가 붙어도 된다. 어느 쪽이든 작업 폴더의 절대 경로 ·
    './' · 줄 번호(ev.txt:12)는 된다."""
    tops = [p.rstrip("/") + "/" for p in sorted({cwd, os.path.realpath(cwd)})] + ["./"]
    exact = []

    def take(m):
        exact.append(m.group(1).strip())
        return " \0 "  # 앞뒤 글이 이어 붙어 다른 이름이 되지 않게
    text = re.sub(r"\[[^\]\n]*\]\(<?([^)>\n]+)>?\)", take, text)
    text = re.sub(r"(?<!`)`([^`\n]+)`(?!`)", take, text)
    for x in exact:
        for y in (x, unquote(x)):
            y = re.sub(r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)$", "", y)
            if rel in [y] + [y[len(p):] for p in tops if y.startswith(p)]:
                return True
    return re.search(r"(?<![\w./~-])(?:{})?{}(?![A-Za-z0-9_/-]|\.\w)".format("|".join(map(re.escape, tops)), re.escape(rel)), text) is not None


def _evidence(folder, files, text, cwd):
    """통과의 근거로 볼 파일: 보관했고, 빈 파일이 아니고, 답이 가리킨 것."""
    out = []
    for rel in files:
        if named(rel, text, cwd):
            with open(os.path.join(folder, rel), "rb") as fh:
                if any(chunk.strip() for chunk in iter(lambda: fh.read(1 << 20), b"")):
                    out.append(rel)
    return out


def _lay_out(store, task, card, cwd):
    """검증자의 작업 폴더에 검증할 것을 놓는다: 결과 파일의 사본(given/) · worktree 카드였으면 그 변경을 얹은 저장소(repo/).
    만든 쪽의 폴더를 알려 주지 않고 사본을 주므로 검증자가 결과 보고를 우연히 읽거나 결과를 고치지 못한다. 검증 카드가 도는 동안 대상 카드는
    다시 돌릴 수 없어(Store.retry_card) 복사하는 사이에 바뀌지 않는다."""
    target = find_card(task, card["verify"])
    check_blind(store, task, target, card["inputs"], deep=True)  # 맡긴 뒤에 입력이 바뀌었을 수 있다
    src, dest = files_dir(store, task["id"], target["id"]), os.path.join(cwd, GIVEN)
    os.makedirs(dest, exist_ok=True)
    for rel in target.get("files") or []:
        os.makedirs(os.path.dirname(os.path.join(dest, rel)), exist_ok=True)
        shutil.copyfile(os.path.join(src, rel), os.path.join(dest, rel))
    if target["write"] == "worktree":
        a = target["attempts"][-1]
        if not a.get("tree"):
            raise DevTrackError("{} 은(는) 바뀐 코드의 기록이 없는 예전 카드입니다 — --retry 로 다시 돌린 뒤 검증하세요".format(target["id"]),
                                en="{} is an older card without a record of its code — run it again with --retry first".format(target["id"]))
        where = card["attempts"][-1]["gitdir"] = gitops.common_dir(task["repo"]["path"])
        store.card_leftover(task["id"], card["id"], card["attempts"][-1]["n"], LEFT, gitdir=where)
        gitops.add_tree_worktree(task["repo"]["path"], os.path.join(cwd, CODE), a["tree"], a["worktree"]["base"])


def _tidy(store, task, card, n):
    """검증 카드의 시도 n 에 놓아 준 것을 지운다. 체크아웃은 만들기 전에 시도에 적어 두고(leftover) 지운 것을 확인하면 뗀다 — 일꾼이 죽거나 저장소가
    잠시 안 보여도 잊지 않고 다음 sweep 이 다시 한다."""
    cwd = os.path.join(attempt_dir(store, task["id"], card["id"], n), "work")
    shutil.rmtree(os.path.join(cwd, GIVEN), ignore_errors=True)
    try:
        now_ = next((a for a in find_card(store.load(task["id"]), card["id"])["attempts"] if a["n"] == n), {})
        left, gone = now_.get("leftover"), False
    except DevTrackError:  # 작업이 지워짐 — 적어 둘 곳은 없지만 저장소의 등록은 지운다
        now_ = next((a for a in card["attempts"] if a["n"] == n), {})
        left, gone = now_.get("gitdir"), True
    if not left:
        return
    err = gitops.drop_worktree(now_["gitdir"], os.path.join(cwd, CODE))
    if not gone and err != left:
        store.card_leftover(task["id"], card["id"], n, err)
        if err:
            sys.stderr.write("[card] {} {} 의 임시 체크아웃을 지우지 못함: {}\n".format(task["id"], card["id"], err))


def leftovers(task):
    """치울 것이 남은 (검증 카드, 시도 번호) — 지금 도는 시도는 뺀다."""
    return [(c, a["n"]) for c in task.get("cards") or [] for a in c.get("attempts") or []
            if a.get("leftover") and not (c["status"] == "running" and a is c["attempts"][-1])]


def work(store, tid, cid, lid):
    """카드 하나를 한 번 돌린다 (delegate --worker). 0 등록함 · 1 실패로 등록 · 2 실행권을 잃어 등록하지 않음."""
    cancel, stop_beat, state = threading.Event(), threading.Event(), {"lost": False, "child": None}
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: cancel.set())
    task = store.load(tid)
    tid, cid = task["id"], normalize_card_id(cid)
    card = store.attach_card(tid, cid, lid)
    if not card or not renew(store, tid, cid, lid):
        return 2

    def beat():
        due = time.time() + beat_seconds()
        while not stop_beat.wait(min(STOP_CHECK, beat_seconds())):
            try:
                if _told_to_stop(store, tid, cid):  # 보통은 실행기가 먼저 멈춘다. 실행권은 '중지됨' 으로 등록할 때까지 지킨다
                    cancel.set()
                if time.time() < due:
                    continue
                due = time.time() + beat_seconds()
                if not renew(store, tid, cid, lid, state["child"]):
                    state["lost"] = True
                    cancel.set()
                    return
                sweep(store, tid)  # 같은 작업의 다른 카드가 끊겼으면 되살린다 (기다리는 프로세스가 없을 때도)
            except Exception as e:  # noqa — 잠깐 못 읽거나 못 써도 다음 차례에
                sys.stderr.write("[card] {}\n".format(e))
    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        out, stage = _work(store, task, card, cancel, state, lid)
    except Exception as e:  # noqa — 어떤 오류든 카드가 '실행 중' 으로 남지 않게
        out, stage = {"status": "failed", "error": "failed", "message": "{}: {}".format(type(e).__name__, e)}, None
    try:  # 등록할 때까지 갱신을 이어 간다 — 기록 잠금을 오래 기다리는 사이에 기한이 지나지 않게
        done = None if state["lost"] else _hand_in(store, tid, cid, lid, out, stage)
    finally:
        stop_beat.set()
    thread.join(5)
    drop_beat(store, tid, cid, lid)
    if stage:
        shutil.rmtree(stage, ignore_errors=True)
    sweep(store, tid)  # 자리가 나기를 기다리던 카드 · 기한이 지나 등록하지 못한 이 카드
    if not done:
        return 2
    return 0 if done["status"] in ("done", "over_budget") else 1


def _hand_in(store, tid, cid, lid, out, stage):
    """결과를 등록한다. 기록 폴더에 잠깐 쓸 수 없으면(용량 · 파일시스템) 되풀이한다 — 토큰을 쓴 결과를 버리고 처음부터 다시 하지 않게.
    그 사이 실행권을 잃으면 finish_card 가 None 을 돌려준다."""
    delay, until = 1.0, time.time() + 3600
    while True:
        try:
            return store.finish_card(tid, cid, lid, out, stage)
        except TaskMissing as e:
            if e.deleted:
                return None
            err = e
        except (OSError, ValueError) as e:
            err = e
        if time.time() >= until:
            raise err
        sys.stderr.write("[card] 결과를 기록하지 못함 ({:.0f}초 뒤 다시): {}\n".format(delay, err))
        time.sleep(delay)
        delay = min(30.0, delay * 2)


def _work(store, task, card, cancel, state, lid):
    try:
        return _attempt(store, task, card, cancel, state, lid)
    finally:
        if card.get("verify"):
            _tidy(store, task, card, card["attempts"][-1]["n"])


def _attempt(store, task, card, cancel, state, lid):
    tid, cid, n = task["id"], card["id"], card["attempts"][-1]["n"]
    base_dir = attempt_dir(store, tid, cid, n)
    cwd = os.path.join(base_dir, "work")
    os.makedirs(cwd, mode=0o700)
    base = None
    if card["write"] == "worktree":
        try:
            path, branch = worktree_place(task["repo"]["path"], tid, cid, n)
            base = gitops.add_worktree(task["repo"]["path"], path, branch)
        except (DevTrackError, OSError, KeyError) as e:
            return {"status": "failed", "error": "worktree", "message": str(e)}, None
        cwd = path
        store.card_worktree(tid, cid, lid, {"path": path, "branch": branch, "base": base})
    if card.get("verify"):
        try:
            _lay_out(store, task, card, cwd)
        except (DevTrackError, OSError, KeyError) as e:
            return {"status": "failed", "error": "target", "message": str(e)}, None
        made = find_card(task, card["verify"])
        then = made["attempts"][-1].get("inputs") or {}  # 없으면 이 기록이 생기기 전의 카드 — 모두 '알 수 없음'
        stamps = stamp_inputs(made["inputs"])
        moved, _ = moved_inputs(then, stamps)
        if moved:
            return {"status": "failed", "error": "inputs_moved", "message": ", ".join(moved)}, None
    else:
        stamps = stamp_inputs(card["inputs"])

    def started(proc):
        from .store import _pid_started
        state["child"] = {"pid": proc.pid, "started": _pid_started(proc.pid)}
        try:
            held = renew(store, tid, cid, lid, state["child"])
        except (DevTrackError, OSError, ValueError):  # 잠깐 못 읽거나 못 씀 — 갱신하는 쪽(beat)이 다음 차례에
            return
        if not held:
            state["lost"] = True
            cancel.set()
    with open(os.path.join(store.task_dir(tid), "cards", cid, "card.md"), encoding="utf-8") as fh:
        prompt = fh.read()
    got = aicli.work(card["agent"], card["model"], card["effort"], prompt, base_dir, cwd, card["write"], card["minutes"] * 60,
                     cancel=cancel, on_start=started, env=dict({WORKER_ENV: "{}/{}".format(tid, cid)}, **({VERIFY_ENV: "1"} if card.get("verify") else {})),
                     caps=card.get("caps") or ())
    if card.get("verify"):  # 근거만 남긴다 — 사본 · 빌드한 저장소는 결과가 아니다
        _tidy(store, task, card, n)
        moved, unsure = moved_inputs(then, both_weak(stamps, stamp_inputs(made["inputs"])))
    out = {"usage": got["usage"], "seconds": got["seconds"], "message": got["message"], "error": got["error"]}
    if got["error"] == "cancelled":
        return dict(out, status="interrupted", message=None), None
    verdict = None
    if card.get("verify"):
        text, verdict = split_verdict(got["text"])
    else:
        text, checked = split_answer(got["text"])
    if got["ok"] and card.get("verify"):
        bad = {None: "verdict", "unverified": "unverified"}.get(verdict)
        out.update(status="failed" if bad else "done", error=bad, message=None, checked=not bad, text=text, verdict=None if bad else verdict, unsure=unsure)
        if moved:  # 검증하는 사이에 바뀜 — 무엇을 보고 낸 판정인지 알 수 없다
            out.update(status="failed", error="inputs_moved", message=", ".join(moved), checked=False, verdict=None)
    elif got["ok"]:
        out.update(status="failed" if checked is False else "done", error="incomplete" if checked is False else None, message=None,
                   checked=checked, text=text)
    else:
        out["status"] = "failed"
    if not card.get("verify"):
        out["inputs"] = settle_stamps(stamps, stamp_inputs(card["inputs"]))
    stage = os.path.join(base_dir, "stage")
    try:
        out["files"], out["skipped"], out["tree"] = _collect(card, cwd, stage, base)
        if out.get("verdict") == "pass" and not _evidence(os.path.join(stage, "files"), out["files"], text, cwd):  # 불일치는 근거가 없어도 알린다
            out.update(status="failed", error="evidence", verdict=None, checked=False)
    except (DevTrackError, OSError) as e:
        if out["status"] == "done":
            out.update(status="failed", error="files", message=str(e), verdict=None)
    return out, stage
