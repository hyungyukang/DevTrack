"""작업 언어 — 작업 지시에 쓴 언어(한국어 · 영어)를 알아내고, 영어 작업이면 DevTrack 이 자동으로 남기는 기록을 영어로 바꾼다.

AI 가 쓰는 기록 · 결과물은 AI 가 작업 언어로 쓰고 (inbox · start · show 가 알려 줌, docs/AGENT_PROTOCOL.md),
여기서는 DevTrack 자신의 정해진 기록 문구(상태 변경 · 결과물 추가 · 승인 요청 …)만 바꾼다.
store.py 의 기록 문구를 바꾸면 EN_LOG 도 함께 고칠 것 (맞는 형식이 없으면 그대로 남는다).
"""

import re

LANGS = {"ko": "한국어", "en": "영어"}
_HANGUL = re.compile("[ᄀ-ᇿ㄰-㆏가-힣]")


_EN_WORD = re.compile(r"^[(\"'“‘\[]*[A-Za-z]+(?:'[A-Za-z]+)?[)\"'”’\],.;:!?]*$")


_QUOTED = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”|「[^」\n]*」|^\s*>.*$", re.S | re.M)


def detect(text):
    """글의 언어 — 낱말로 센다: 한글이 든 낱말 vs 영어 낱말 (파일 이름 · 코드 · 숫자 · T-0005 같은 것은 세지 않음).
    따옴표 · 코드 밖에 한글 낱말이 둘 이상이면 'ko' — 한국어로 부탁하면서 영어 이름을 많이 쓰거나 영어 글을 붙여 넣는 일이 흔하다
    ('Omega PR 741 리뷰해주세요' 가 영어로 잡혀 기록 전체가 영어가 됐다). 아니면 한국어 낱말이 영어 낱말의 절반을 넘으면 'ko'
    (낱말이 없으면 'ko')."""
    for part in (_QUOTED.sub(" ", text or ""), text or ""):  # 따옴표 · 코드 밖을 보고, 거기 낱말이 없으면 전체로
        ko = en = 0
        for tok in part.split():
            if _HANGUL.search(tok):
                ko += 1
            elif _EN_WORD.match(tok):
                en += 1
        if ko or en:
            return "ko" if ko >= 2 or ko * 2 > en else "en"
    return "ko"


def task_lang(t):
    """작업 언어 (예전 작업은 제목 · 지시로 알아낸다)."""
    lg = (t or {}).get("lang")
    return lg if lg in LANGS else detect("{} {}".format((t or {}).get("title", ""), (t or {}).get("instruction", "")))


def norm(lang):
    v = str(lang or "").strip().lower()
    v = {"한국어": "ko", "korean": "ko", "kr": "ko", "영어": "en", "english": "en"}.get(v, v)
    return v if v in LANGS else None


# ---------------------------------------------------------------------------- 자동 기록 문구 → 영어
_STATUS = {"대기": "Queued", "진행 중": "In progress", "승인 대기": "Awaiting approval", "수정 요청": "Changes requested",
           "막힘": "Blocked", "완료": "Done", "취소": "Cancelled"}
_DECISION = {"승인": "Approved", "거절": "Rejected", "수정 요청": "Changes requested"}
_VERDICT = {"통과": "pass", "수정 필요": "changes needed", "게재 가능": "accept", "소폭 수정": "minor revision",
            "대폭 수정": "major revision", "게재 불가": "reject"}
_ART = {"결과물 추가": "Artifact added", "리뷰 리포트 등록": "Review report added", "검토할 문서 등록": "Document to review added",
        "시각화 결과물 추가": "Visualization added", "결과물 갱신": "Artifact updated", "리뷰 리포트 갱신": "Review report updated",
        "검토할 문서 갱신": "Document to review updated", "시각화 결과물 갱신": "Visualization updated"}
_SEV = {"반드시 수정": "blocker", "수정 권장": "major", "개선 제안": "minor", "사소함": "nit", "질문": "question"}


def _withdrawn(m):
    return " (approval requests {} withdrawn)".format(m) if m else ""


def _verdict(v):
    """'통과' → 'pass', '대폭 수정 (major revision)' → 'major revision'"""
    if v in _VERDICT:
        return _VERDICT[v]
    m = re.match(r"^[^(]*\(([A-Za-z ]+)\)$", v)
    return m.group(1) if m else v


def _st(s):
    return _STATUS.get(s, s)


def _again(v):
    """실행기가 실패한 뒤 어떻게 하는지 (runner.Unfinished.after) → 영어"""
    for rx, en in ((r"다시 해도 같으므로 멈춥니다\..*", "stopped, since trying again would fail the same way. Fix it, then send a message or restart the runner to continue"),
                   (r"실행기를 다시 켜면 이어서 합니다", "it continues when the runner is started again"),
                   (r"(\S+?)(분|초) 뒤 이어서 다시 합니다 \((\d+/\d+)\)", "trying again in {0} {1} ({2})"),
                   (r"(\d+)번 다시 해도 안 되어 멈춥니다\..*", "stopped after {0} more attempts. Send a message or restart the runner to continue")):
        m = re.match(rx + "$", v)
        if m:
            return en.format(*[{"분": "min", "초": "s"}.get(x, x) for x in m.groups()])
    return v


def _why(v):
    """'종료 코드 1' · '띄우지 못함' 처럼 실행이 실패한 까닭 → 영어"""
    v = v.replace("종료 코드 ", "exit code ")
    return {"띄우지 못함": "could not be started", "실패": "failed"}.get(v, v)


EN_LOG = [
    (r"대상 저장소: (.*)", "Repository: {}"),
    (r"작업 언어: (.*)", lambda g: "Task language: {}".format({"한국어": "Korean", "영어": "English"}.get(g[0], g[0]))),
    (r"(\S+) 실행 요약", lambda g: "{} run summary".format(g[0])),
    (r"(\S+) 실행이 실패했습니다 \((.*?)\) — (.*)", lambda g: "{} run failed ({}) — {}".format(g[0], _why(g[1]), _again(g[2]))),
    (r"(\S+) 실행이 끝났지만 작업이 아직 '대기' 상태입니다 — 시작하지 못한 것 같습니다",
     lambda g: "The {} run ended but the task is still queued — it does not seem to have started".format(g[0])),
    (r"작업이 (취소되어|완료로 처리되어) (\S+) 실행을 중단했습니다",
     lambda g: "Stopped the {} run: the task was {}".format(g[1], "cancelled" if g[0] == "취소되어" else "marked done")),
    (r"실행기가 꺼져 (\S+) 실행을 멈췄습니다 — 다시 켜면 이어서 합니다",
     lambda g: "The runner was turned off, so the {} run stopped — it continues when the runner is started again".format(g[0])),
    (r"이전 (\S+) 대화를 이어 가지 못해 새 대화로 실행합니다", lambda g: "Could not continue the previous {} conversation — running in a new one".format(g[0])),
    (r"(\S+) 이\(가\) 토큰 한도에 걸렸습니다 — (.+) 쯤 (같은 대화로|다시 실행해) 자동으로 이어 갑니다",
     lambda g: "{} hit its token limit — continuing by itself around {} ({})".format(
         g[0], g[1], "same conversation" if g[2] == "같은 대화로" else "running again")),
    (r"토큰 한도 리셋 시각이 지나 (\S+) 실행을 (같은 대화로|다시) 이어 갑니다",
     lambda g: "The token limit has reset — continuing the {} run{}".format(g[0], " in the same conversation" if g[1] == "같은 대화로" else "")),
    (r"토큰 한도가 (\d+)일 넘게 풀리지 않아 자동 재개를 멈춥니다",
     lambda g: "The token limit has not reset for over {} days — no longer continuing by itself".format(g[0])),
    (r"결과물로 올리지 못한 파일 (\d+)개", lambda g: "Files that could not be added as artifacts: {}".format(g[0])),
    (r"끝났는지 모르던 Muse 실행\((.*)\)을 놓아 줌 — 다음에 실행기를 켜면 새로 실행합니다",
     lambda g: "Let go of the Muse run on {} whose end was unknown — it runs afresh when the runner is started".format(g[0])),
    (r"작업 폴더가 바뀌어 지난 실행이 남긴 파일은 올리지 않습니다",
     lambda g: "The working folder changed, so files left by the last run are not added"),
    (r"결과물 폴더가 없어졌거나 링크로 바뀌어 결과물을 올리지 않았습니다",
     lambda g: "The output folder is gone or became a link, so no artifacts were added"),
    (r"리뷰 리포트 PDF 변환 실패", lambda g: "Could not make a PDF of the review report"),
    (r"사용자가 새 작업을 지시했습니다", lambda g: "The user created this task"),
    (r"(.+) 이\(가\) (.+) 에게 맡긴 작업입니다", lambda g: "{} handed this task to {}".format(g[0], g[1])),
    (r"작업을 시작했습니다", lambda g: "Started the task"),
    (r"작업 계획 수립 \((\d+)단계\)", lambda g: "Plan set ({} steps)".format(g[0])),
    (r"계획 단계 추가 \((\d+)단계\)", lambda g: "Plan steps added ({} steps)".format(g[0])),
    (r"관련 작업 연결: (.*)", lambda g: "Linked related tasks: {}".format(g[0])),
    (r"관련 작업 연결 해제: (.*)", lambda g: "Unlinked related tasks: {}".format(g[0])),
    (r"관련 작업 (\S+) 이\(가\) 삭제되어 연결을 해제했습니다", lambda g: "Related task {} was deleted and unlinked".format(g[0])),
    (r"상태 변경: (.+) → (.+)", lambda g: "Status: {} → {}".format(_st(g[0]), _st(g[1]))),
    (r"모델 지정 해제 — 어떤 모델이든 처리", lambda g: "Model cleared — any model"),
    (r"모델 지정: (.*)", lambda g: "Model set: {}".format(g[0])),
    (r"(.+) 이\(가\) 작업을 맡았습니다", lambda g: "{} took the task".format(g[0])),
    (r"담당 AI 변경: (.+) → (.+)", lambda g: "Assigned AI: {} → {}".format(g[0], g[1])),
    (r"작업 예산을 없앴습니다", lambda g: "Removed the task budget"),
    (r"작업 예산: (\S+?)( \(넘으면 막음\)| \(기록만\))?", lambda g: "Task budget: {}{}".format(
        g[0], {" (넘으면 막음)": " (blocks when exceeded)", " (기록만)": " (record only)"}.get(g[1], ""))),
    (r"감독 모드로 진행하기로 함", lambda g: "To be done in supervisor mode"),
    (r"전용 대화로 진행하기로 함", lambda g: "To be done in a dedicated conversation"),
    (r"전용 대화: (.+) 의 대화가 맡음", lambda g: "Dedicated conversation: a {} conversation took the task".format(g[0])),
    (r"전용 대화를 다른 대화로 옮김 \((.+)\)",
     lambda g: "Dedicated conversation moved to another {} conversation".format(g[0])),
    (r"전용 대화 묶임 해제 \(담당 AI 변경\) — 새 담당 AI 의 대화가 맡습니다",
     lambda g: "Dedicated conversation unbound (assigned AI changed) — a conversation of the new AI takes it"),
    (r"전용 대화 해제", lambda g: "Dedicated conversation released"),
    (r"작업 재개(?:: (.*))?", lambda g: "Task resumed" + (": " + g[0] if g[0] else "")),
    (r"작업 취소(?:: (.*?))?(?: \(승인 요청 (.+) 철회\))?",
     lambda g: "Task cancelled" + (": " + g[0] if g[0] else "") + _withdrawn(g[1])),
    (r"(사용자가 완료로 처리|완료 처리)(?:: (.*?))?(?: \(승인 요청 (.+) 철회\))?",
     lambda g: ("Marked done by the user" if g[0].startswith("사용자") else "Marked done") + (": " + g[1] if g[1] else "")
     + _withdrawn(g[2])),
    (r"(사용자가 )?인계 메모를 (고쳤습니다|남겼습니다) \(([\d,]+)자\)",
     lambda g: "{} the handoff note ({} chars)".format(("The user " if g[0] else "") + ("updated" if g[1] == "고쳤습니다"
                                                                                       else "wrote"), g[2]).capitalize()),
    (r"인계 메모를 지웠습니다", lambda g: "Cleared the handoff note"),
    (r"보낸 파일 새 버전 \(v(\d+)\): (.*)", lambda g: "Sent file, new version (v{}): {}".format(g[0], g[1])),
    (r"보낸 파일: (.*)", lambda g: "Sent file: {}".format(g[0])),
    (r"(\d+)차 리뷰 요청 → (.*?) \((.*?)\) · 파일 (\d+)개 (.*)",
     lambda g: "Review round {} requested → {} ({}) · {} file{} {}".format(g[0], g[1], g[2], g[3], "" if g[3] == "1" else "s",
                                                                         g[4])),
    (r"(\d+)차 심사 요청 → (.*?) \((.*?)\) · 원고 (.*)",
     lambda g: "Journal review round {} requested → {} ({}) · manuscript {}".format(*g)),
    (r"(\d+)차 원고 그림 (\d+)개 \(새로 붙임 (\d+) · 바뀜 (\d+)\)",
     lambda g: "Round {} manuscript figures: {} (new {} · changed {})".format(*g)),
    (r"개발한 대화가 리뷰해도 됨 \(사용자 허락\)", lambda g: "The developing conversation may review (allowed by the user)"),
    (r"(\d+)차 (리뷰|심사) 결과: (.+) \(열린 항목 (\d+)개\) → (\S+)",
     lambda g: "Round {} {} result: {} ({} open) → {}".format(g[0], "journal review" if g[1] == "심사" else "review",
                                                                _verdict(g[2]), g[3], g[4])),
    (r"연관 결과물로 묶음: (\S+) ← (.*)", lambda g: "Grouped under {}: {}".format(g[0], g[1])),
    (r"연관 결과물 묶음 해제: (.*)", lambda g: "Ungrouped: {}".format(g[0])),
    (r"다음 입력부터 새 대화로 시작합니다 — 실행기\(devtrack watch\)가 이전 대화를 이어 가지 않고 인계 메모부터 읽는 대화를 엽니다",
     lambda g: "From the next input this task starts a new conversation — the runner (devtrack watch) opens one that "
               "reads the handoff note instead of continuing the old conversation"),
    (r"새 대화 예약을 취소했습니다 — 다음 입력도 이전 대화로 이어 갑니다",
     lambda g: "New conversation cancelled — the next input continues the old conversation"),
    (r"인계 메모가 최신이라 바로 새 (.+) 대화로 시작합니다",
     lambda g: "The handoff note is up to date — starting a new {} conversation".format(g[0])),
    (r"새 대화로 넘기기 전에 이전 대화가 인계 메모를 정리했습니다",
     lambda g: "Before moving to a new conversation, the old conversation updated the handoff note"),
    (r"이전 대화가 인계 메모를 고치지 못했습니다 — 새 대화가 기록을 보고 먼저 채웁니다",
     lambda g: "The old conversation did not update the handoff note — the new conversation fills it in from the records first"),
    (r"새 대화가 기록을 보고 인계 메모부터 채웁니다",
     lambda g: "The new conversation fills in the handoff note from the records first"),
    (r"새 (.+) 대화로 시작했습니다 — 이전 대화는 이어 가지 않고 인계 메모부터 읽습니다",
     lambda g: "Started a new {} conversation — it reads the handoff note instead of continuing the old one".format(g[0])),
    (r"단계 완료 취소: (.*)", lambda g: "Step undone: {}".format(g[0])),
    (r"단계 완료: (.*)", lambda g: "Step done: {}".format(g[0])),
    (r"문제 발견: (.*)", lambda g: "Issue: {}".format(g[0])),
    (r"문제 해결: (.*)", lambda g: "Issue resolved: {}".format(g[0])),
    (r"(결과물 갱신|리뷰 리포트 갱신|검토할 문서 갱신|시각화 결과물 갱신) \(v(\d+)\): (.*)",
     lambda g: "{} (v{}): {}".format(_ART[g[0]], g[1], g[2])),
    (r"(결과물 추가|리뷰 리포트 등록|검토할 문서 등록|시각화 결과물 추가): (.*)", lambda g: "{}: {}".format(_ART[g[0]], g[1])),
    (r"LaTeX 컴파일 성공: (\S+) \((\S+)쪽(?:, 경고 (\d+))?\)",
     lambda g: "LaTeX build succeeded: {} ({} pages{})".format(g[0], g[1], ", {} warnings".format(g[2]) if g[2] else "")),
    (r"LaTeX 컴파일 실패: (.*)", lambda g: "LaTeX build failed: {}".format(g[0])),
    (r"검토 결과 기록: 항목 (\d+)개(?: — (.*?))?(?: \(상태 변경: (.*)\))?",
     lambda g: "Review findings recorded: {} items{}{}".format(
         g[0], " — " + re.sub("|".join(map(re.escape, _SEV)), lambda m: _SEV[m.group(0)], g[1]) if g[1] else "",
         " (status changes: {})".format(g[2]) if g[2] else "")),
    (r"선택표 변경 적용: (.*)", lambda g: "Routing change applied: {}".format(g[0])),
    (r"승인 요청 철회: (.*)", lambda g: "Approval request withdrawn: {}".format(g[0])),
    (r"승인 요청: (.*)", lambda g: "Approval requested: {}".format(g[0])),
    (r"(승인|거절|수정 요청): (.*?)(?: \(선택: (.*)\))?",
     lambda g: "{}: {}{}".format(_DECISION[g[0]], g[1], " (selected: {})".format(g[2]) if g[2] else "")),
    (r"승인한 변경과 다른 내용을 커밋함 \(--force\) — 실제 변경 (F-\d+)",
     lambda g: "Committed something other than the approved changes (--force) — what was committed: {}".format(g[0])),
    (r"커밋 완료, 푸시 실패: (.*) \((\w+)\)", lambda g: "Committed, push failed: {} ({})".format(g[0], g[1])),
    (r"커밋( 및 푸시)? 완료: (.*) \((\w+)\)",
     lambda g: "Committed{}: {} ({})".format(" and pushed" if g[0] else "", g[1], g[2])),
]
_EN_LOG = [(re.compile("^" + p + "$", re.S), f) for p, f in EN_LOG]
_EN_DETAIL = [("- 정의되지 않은 인용: ", "- Undefined citations: "), ("- 정의되지 않은 참조: ", "- Undefined references: "),
              ("메모에서 빠진 것: ", "Missing from the note: "), ("종료 코드 ", "exit code "), ("예전 폴더: ", "Old folder: "),
              ("diff 에서 뺀 파일: ", "Left out of the diff: "), ("빌드 결과물 제외: ", "Build outputs left out: ")]


def en_log(message):
    """DevTrack 의 자동 기록 문구를 영어로 (맞는 형식이 없으면 그대로)."""
    if not message or not _HANGUL.search(message):
        return message
    for rx, f in _EN_LOG:
        m = rx.match(message)
        if m:
            return f(m.groups())
    return message


def en_detail(detail):
    if not detail or not _HANGUL.search(detail):
        return detail
    for ko, en in _EN_DETAIL:
        detail = detail.replace(ko, en)
    return re.sub(r"- Overfull box (\d+)개", r"- Overfull boxes: \1", detail)
