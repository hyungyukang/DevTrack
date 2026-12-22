"""AI 간 짧은 자문(devtrack ask)과 구조화 토론(devtrack council) — 질문 틀 · 파일 발췌 · 답 나란히 놓기.

부르는 일은 aicli.py, 저장은 Store.add_ask 가 한다 (작업의 asks 목록 Q-n, 전문은 tasks/<T>/asks/Q-n.md · .json).
토론은 모델을 더 부르지 않고 정리한다: 답을 번호 붙인 항목으로 받아 (질문에 번호가 있으면 그 번호대로) 같은 번호끼리 나란히 놓고,
갈린 번호는 부른 AI 가 읽고 고른다. 반박(2회전)은 고른 번호만 서로 보여 주고 한 번.
파일을 실은 자문은 답 · 오류 문구에도 파일 내용이 옮겨질 수 있어, 공개 기록에는 질문 · 파일 이름 · 상태 · 사용량만 남기고
답과 다시 실을 발췌는 웹에 공개되지 않는 기록 폴더의 .agent/asks/<T>/<Q>.json · <Q>.answers.md 에 둔다 (rec["private"]).
"""

import os
import re

from . import DevTrackError, aicli, models, usage

MAX_WORDS = 250          # 답 길이 (낱말)
FILES_MAX = 100 * 1000   # --files 로 싣는 글자 수의 합 (약 2.5만 ~ 5만 토큰)
COUNCIL_MAX = 3          # 토론에 부르는 AI 수
SUMMARY_LINES = 40       # 토론 요약의 줄 수 상한
LINE_CHARS = (120, 400)  # 요약 한 줄의 글자 수 (항목이 많으면 짧게)

TEXT = {
    "ko": {
        "ask": "다른 AI 가 작업 중에 묻는 짧은 자문입니다. 도구 · 명령 · 파일 찾기 없이 아래 내용만 보고 답하세요. "
               "결론부터 {words}단어 이내로 쓰고, 인사 · 되묻기 · 질문 반복은 빼세요. 추정은 추정이라고 밝히고, "
               "내용이 모자라 답할 수 없으면 무엇이 더 필요한지 적으세요. 한국어로 답하세요.",
        "council": "같은 질문을 여러 AI 에게 따로 보냈습니다. 답은 번호를 붙인 항목으로만 쓰세요: 질문에 번호가 있으면 그 번호대로, "
                   "없으면 중요한 순서로 1. 2. 3. (6개 이하). 항목의 첫 줄은 `1. 결론 한 문장`, 다음 줄에 근거 한두 문장.",
        "rebut": "1회전에서 여러 AI 가 같은 질문에 따로 답했고, 의견이 갈린 번호만 다시 묻습니다. 번호마다 같은 번호로 답하세요: "
                 "첫 줄은 `2. 유지 — 한 문장` 처럼 유지 · 수정 · 철회 중 하나로 시작하고, 다음 줄에 근거 한두 문장. "
                 "상대가 맞으면 받아들이고, 틀렸으면 근거를 들어 반박하세요. 새 쟁점은 더하지 마세요.",
        "question": "## 질문", "files": "## 참고 파일", "first": "## 1회전 질문",
        "mine": "## 당신의 1회전 답 (번호 {points})", "other": "## 다른 AI 의 1회전 답 — {ai} (번호 {points})",
        "none": "(이 번호의 답 없음)", "loose": "(번호 없이 쓴 답) ",
        "head": "토론 {id} · {round}회전", "failed": "실패: {why}", "more": "… 항목 {n}개 더 — 원문에서 보세요",
        "full": "원문: {path}", "next": "갈린 번호만 반박 (1회): devtrack council {tid} --round 2 --points \"<번호,번호>\"",
        "log_ask": "자문 {id} → {who}", "log_council": "토론 {id} ({round}회전) → {who}",
        "log_bad": "{log} 실패 — {why}", "tokens": "입력 {inp} · 출력 {out}", "secs": "{n:g}초",
        "q": "**질문**", "a": "**답**", "answer_of": "답 — {who}", "refs": "참고 파일: {files}",
        "missing": "CLI 를 찾지 못함", "timeout": "시간 초과", "cancelled": "중단됨", "limit": "사용량 한도",
        "transient": "일시적 오류 (다시 불러도 실패)", "failed_kind": "오류", "points": "번호 {points}",
        "title": "{id} — {what} ({ts})", "what_ask": "자문", "what_council": "토론 {round}회전", "of": "{of} 의 반박",
        "retried": "{n}번 부름",
        "hidden": "답은 공개하지 않습니다 — 실은 파일의 내용이 들어 있을 수 있습니다. 원문은 기록 폴더의 `{path}` (웹에서 열리지 않음)",
    },
    "en": {
        "ask": "This is a short consultation from another AI agent in the middle of a task. Answer from the text below only — no "
               "tools, commands or file searches. Lead with the conclusion, stay within {words} words, and skip greetings, "
               "follow-up offers and restating the question. Mark guesses as guesses; if something needed is missing, say what. "
               "Answer in English.",
        "council": "The same question went separately to several AIs. Answer only as numbered items: follow the numbers in the "
                   "question if it has them, otherwise 1. 2. 3. by importance (6 at most). First line of an item: "
                   "`1. one-sentence conclusion`; then one or two sentences of evidence.",
        "rebut": "In round 1 several AIs answered the same question separately; only the numbers they disagree on are asked again. "
                 "Answer under the same numbers: start the first line with keep, revise or withdraw, as in `2. Keep — one sentence`, "
                 "then one or two sentences of evidence. Accept the other side where it is right; where it is wrong, rebut "
                 "it with evidence. Do not add new points.",
        "question": "## Question", "files": "## Reference files", "first": "## Round 1 question",
        "mine": "## Your round 1 answer (points {points})", "other": "## Another AI's round 1 answer — {ai} (points {points})",
        "none": "(no answer under this number)", "loose": "(answer without numbers) ",
        "head": "Council {id} · round {round}", "failed": "failed: {why}", "more": "… {n} more items — see the full text",
        "full": "Full text: {path}", "next": "Rebut only the disputed numbers (once): devtrack council {tid} --round 2 --points \"<N,N>\"",
        "log_ask": "Consultation {id} → {who}", "log_council": "Council {id} (round {round}) → {who}",
        "log_bad": "{log} failed — {why}", "tokens": "input {inp} · output {out}", "secs": "{n:g}s",
        "q": "**Question**", "a": "**Answer**", "answer_of": "Answer — {who}", "refs": "Reference files: {files}",
        "missing": "CLI not found", "timeout": "timed out", "cancelled": "interrupted", "limit": "usage limit",
        "transient": "temporary error (retry failed too)", "failed_kind": "error", "points": "points {points}",
        "title": "{id} — {what} ({ts})", "what_ask": "consultation", "what_council": "council round {round}",
        "of": "rebuttal of {of}", "retried": "called {n} times",
        "hidden": "The answers are not published — they may repeat the attached files. Full text: `{path}` in the records folder "
                  "(not served on the web)",
    },
}


def texts(lang):
    return TEXT["en" if lang == "en" else "ko"]


# ---------------------------------------------------------------- 파일 발췌
_RANGE_RE = re.compile(r"^(.+?):(\d+)(?:-(\d+))?$")


def read_files(specs, base=None):
    """--files 경로[:줄-줄] → [(적은 그대로의 이름, 줄 번호를 붙인 내용)]. 없는 파일 · 바이너리 · 범위 밖 · 너무 큰 합은 오류."""
    out, size = [], 0
    for spec in specs or []:
        path, first, last = spec, None, None
        m = _RANGE_RE.match(spec)
        if m and not os.path.exists(os.path.join(base or "", os.path.expanduser(spec))):
            path, first = m.group(1), int(m.group(2))
            last = int(m.group(3) or first)
        full = os.path.join(base or "", os.path.expanduser(path))
        try:
            with open(full, "rb") as fh:
                raw = fh.read(20 * 1024 * 1024)
        except OSError as e:
            raise DevTrackError("파일을 읽을 수 없습니다: {} ({})".format(path, e.strerror),
                                en="Cannot read the file: {} ({})".format(path, e.strerror))
        if b"\0" in raw[:8192]:
            raise DevTrackError("글 파일만 실을 수 있습니다: {}".format(path), en="Only text files can be included: {}".format(path))
        lines = raw.decode("utf-8", "replace").splitlines()
        if first is not None and not 1 <= first <= last <= len(lines):
            raise DevTrackError("줄 범위가 맞지 않습니다: {} (파일은 {}줄)".format(spec, len(lines)),
                                en="Bad line range: {} (the file has {} lines)".format(spec, len(lines)))
        start = first or 1
        text = "\n".join("{}: {}".format(start + i, ln) for i, ln in enumerate(lines[start - 1:last]))
        size += len(text)
        if size > FILES_MAX:
            raise DevTrackError("--files 가 너무 큽니다 (합 {:,}자 넘음) — 필요한 줄만 경로:시작-끝 으로 적으세요".format(FILES_MAX),
                                en="--files is too large (over {:,} characters) — give only the lines you need as "
                                   "path:start-end".format(FILES_MAX))
        out.append((spec, text))
    return out


def _fence(text):
    longest = max([len(m) for m in re.findall(r"`{3,}", text)] or [0])
    return "`" * max(3, longest + 1)


# ---------------------------------------------------------------- 보낼 글
def body(question, files, lang):
    """질문 + 파일 발췌 (토론 2회전에서도 그대로 다시 싣는 부분)."""
    parts = [question.strip()]
    if files:
        parts.append(texts(lang)["files"])
        for name, text in files:
            f = _fence(text)
            parts.append("### {}\n{}\n{}\n{}".format(name, f, text, f))
    return "\n\n".join(parts)


def ask_prompt(content, words, lang, council=False):
    t = texts(lang)
    head = t["ask"].format(words=words) + ("\n" + t["council"] if council else "")
    return "{}\n\n{}\n{}\n".format(head, t["question"], content)


def points_text(points):
    return ",".join(str(n) for n in points)


def rebut_prompt(content, points, ai, items, words, lang):
    """2회전: 원래 질문 + 내 답과 다른 AI 의 답에서 고른 번호만. items: {AI: {번호: 글}}"""
    t = texts(lang)
    pts = points_text(points)

    def picked(who):
        return "\n\n".join("{}. {}".format(n, items[who].get(n) or t["none"]) for n in points)
    parts = [t["ask"].format(words=words) + "\n" + t["rebut"], t["first"] + "\n" + content,
             t["mine"].format(points=pts) + "\n" + picked(ai)]
    parts += [t["other"].format(ai=who, points=pts) + "\n" + picked(who) for who in items if who != ai]
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------- 답을 번호로 나누기 · 나란히 놓기
_ITEM_RE = re.compile(r"^( {0,3})(?:#{1,4} +)?(?:\*\*|__)?(\d{1,2})[.)](?:\*\*|__)?(?:\s+|$)(.*)$")


def split_items(text):
    """답 → ({번호: 글}, 첫 번호 앞의 글). 번호가 커지고 첫 항목보다 더 들여 쓰지 않은 줄만 새 항목으로 본다
    (항목 안의 작은 번호 목록은 그 항목에 둠)."""
    items, lead, cur, fence, indent = {}, [], None, False, 0
    for line in (text or "").splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else _ITEM_RE.match(line)
        n = int(m.group(2)) if m else 0
        if m and n > (cur or 0) and (cur is None or len(m.group(1)) <= indent):
            if cur is None:
                indent = len(m.group(1))
            cur = n
            items[cur] = [m.group(3)]
        elif cur is None:
            lead.append(line)
        else:
            items[cur].append(line)
    return {n: "\n".join(v).strip() for n, v in items.items()}, "\n".join(lead).strip()


def flat(text, limit):
    s = re.sub(r"\s+", " ", re.sub(r"\*\*|__", "", text or "")).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def why_text(a, t):
    kind = a.get("error") or "failed"
    base = t["failed_kind"] if kind == "failed" else t.get(kind, kind)
    return base + (": " + flat(a["message"], 200) if a.get("message") and kind != "missing" else "")


def cost_text(a, t):
    """'12.7초 · 입력 16.3k · 출력 336'"""
    bits = [t["secs"].format(n=a.get("seconds") or 0)]
    u = a.get("usage")
    if u:
        bits.append(t["tokens"].format(inp=usage.fmt_tokens(u["ctx"] if u["calls"] == 1 else
                                                            u["input"] + u["cache_write"] + u["cache_read"]),
                                       out=usage.fmt_tokens(u["output"])))
    if (a.get("attempts") or 0) > 1:
        bits.append(t["retried"].format(n=a["attempts"]))
    return " · ".join(bits)


def who_text(a):
    return "{} ({})".format(a["ai"], models.spec_label(a.get("model"), a.get("effort")))


def summary(rec, answers, path, tid, lang, points=None):
    """토론의 답을 번호마다 나란히 놓은 글 — SUMMARY_LINES 줄 이내, 모델을 더 부르지 않는다. answers 는 text 가 있는 답."""
    t = texts(lang)
    good = [a for a in answers if a["ok"]]
    split = {a["ai"]: split_items(a["text"]) for a in good}
    numbers = sorted({n for items, _ in split.values() for n in items} if points is None else set(points))
    width = max(len(a["ai"]) for a in answers)
    lines = ["{}{}".format(t["head"].format(id=rec["id"], round=rec["round"]),
                           " · " + t["points"].format(points=points_text(points)) if points else "")]
    for a in answers:
        lines.append("  {} — {}".format(who_text(a), cost_text(a, t) if a["ok"] else t["failed"].format(why=why_text(a, t))))
    tail = [t["full"].format(path=path)]
    if rec["round"] == 1 and len(good) > 1 and numbers:
        tail.append(t["next"].format(tid=tid))
    loose = [a["ai"] for a in good if not split[a["ai"]][0]]  # 번호 없이 답함 — 글 전체를 한 줄로
    room = SUMMARY_LINES - len(lines) - len(tail) - len(loose) - 1
    shown = numbers[:max(0, room // (1 + len(good)))] if good else []
    limit = max(LINE_CHARS[0], min(LINE_CHARS[1], 6000 // max(1, len(shown) * len(good))))
    for n in shown:
        lines.append("{}.".format(n))
        for a in good:
            if a["ai"] not in loose:
                lines.append("  {}  {}".format(a["ai"].ljust(width), flat(split[a["ai"]][0].get(n), limit) or t["none"]))
    if len(numbers) > len(shown):
        lines.append(t["more"].format(n=len(numbers) - len(shown)))
    for a in good:
        if a["ai"] in loose:
            lines.append("  {}  {}{}".format(a["ai"].ljust(width), t["loose"], flat(a["text"], LINE_CHARS[1])))
    return "\n".join(lines + tail)


# ---------------------------------------------------------------- 기록 문구
def public_answers(answers):
    """파일을 실은 자문의 공개 기록용 답 — 글과 오류 문구를 빼고 상태 · 사용량만."""
    return [{k: v for k, v in a.items() if k not in ("text", "message")} for a in answers]


def _quote_cut(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def log_message(rec, answers, lang):
    """(진행 기록 한 줄, 종류) — 하나라도 답했으면 info, 모두 실패면 warning."""
    t = texts(lang)
    head = t["log_" + rec["kind"]].format(id=rec["id"], round=rec.get("round"), who=" · ".join(who_text(a) for a in answers))
    good = [a for a in answers if a["ok"]]
    if not good:
        return t["log_bad"].format(log=head, why=" · ".join(why_text(a, t) for a in answers)), "warning"
    if rec["kind"] == "ask":
        return "{} · {}".format(head, cost_text(answers[0], t)), "info"
    bits = ["{} {}".format(a["ai"], cost_text(a, t) if a["ok"] else t["failed"].format(why=why_text(a, t))) for a in answers]
    return "{} · {}".format(head, " / ".join(bits)), "info"


def log_detail(rec, question, answers, lang):
    t = texts(lang)
    parts = ["{}\n\n{}".format(t["q"], _quote_cut(question, 600))]
    if rec.get("files"):
        parts.append(t["refs"].format(files=", ".join("`{}`".format(f) for f in rec["files"])))
    if rec.get("private"):
        return "\n\n".join(parts + [t["hidden"].format(path=rec["private"])])
    for a in answers:
        head = t["a"] if len(answers) == 1 else "**{}**".format(t["answer_of"].format(who=a["ai"]))
        parts.append("{}\n\n{}".format(head, _quote_cut(a["text"], 1500 if len(answers) == 1 else 800) if a["ok"]
                                       else t["failed"].format(why=why_text(a, t))))
    parts.append(t["full"].format(path="`{}`".format(rec["file"])))
    return "\n\n".join(parts)


def markdown(rec, question, answers, lang, public=True):
    """사람이 읽는 전문 (tasks/<T>/asks/Q-n.md) — 파일 발췌는 싣지 않고 이름만 적는다. 비공개 자문의 공개판에는 답도 싣지 않는다."""
    t = texts(lang)
    hide = public and rec.get("private")
    what = t["what_" + rec["kind"]].format(round=rec.get("round"))
    if rec.get("of"):
        what += " · {} · {}".format(t["of"].format(of=rec["of"]), t["points"].format(points=points_text(rec["points"])))
    parts = ["# " + t["title"].format(id=rec["id"], what=what, ts=rec["ts"][:16].replace("T", " ")),
             t["question"] + "\n\n" + question.strip()]
    if rec.get("files"):
        parts.append(t["refs"].format(files=", ".join("`{}`".format(f) for f in rec["files"])))
    if hide:
        parts.append(t["hidden"].format(path=rec["private"]))
    for a in answers:
        body_text = t["failed"].format(why=why_text(a, t)) if not a["ok"] else "" if hide else a["text"]
        parts.append("\n\n".join(x for x in ("## " + t["answer_of"].format(who=who_text(a)), cost_text(a, t), body_text) if x))
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------- 토론 준비
def council_ais(names):
    ais = [aicli.ai_name(n) for n in names or []]
    if len(set(ais)) != len(ais):
        raise DevTrackError("같은 AI 를 두 번 부를 수 없습니다: {}".format(" ".join(ais)),
                            en="The same AI cannot be called twice: {}".format(" ".join(ais)))
    if not 2 <= len(ais) <= COUNCIL_MAX:
        raise DevTrackError("토론은 AI 2 ~ {} 개를 부릅니다 (--to Codex Muse) — 하나면 devtrack ask".format(COUNCIL_MAX),
                            en="A council calls 2 to {} AIs (--to Codex Muse) — for one, use devtrack ask".format(COUNCIL_MAX))
    return ais


def parse_points(value):
    nums = re.findall(r"\d+", value or "")
    if not nums or re.sub(r"[\d,\s]", "", value):
        raise DevTrackError("--points 는 반박할 번호를 \"2,3\" 처럼 적으세요", en="Give --points as numbers, like \"2,3\"")
    return sorted({int(n) for n in nums})


def first_round(task, of=None):
    """반박할 1회전 토론의 기록 (of 를 안 적으면 마지막 것). 이미 반박했으면 오류 — 반박은 한 번뿐이다."""
    asks = task.get("asks") or []
    rounds = [q for q in asks if q.get("kind") == "council" and q.get("round") == 1 and (not of or q["id"] == of)]
    if not rounds:
        raise DevTrackError("반박할 1회전 토론이 없습니다{}".format(": " + of if of else ""),
                            en="There is no round 1 council to rebut{}".format(": " + of if of else ""))
    rec = rounds[-1]
    done = next((q for q in asks if q.get("of") == rec["id"] and any(a.get("ok") for a in q.get("answers") or [])), None)
    if done:
        raise DevTrackError("{} 의 반박은 이미 했습니다 ({}) — 반박은 한 번입니다. 그래도 갈리면 사용자에게 물으세요".format(
            rec["id"], done["id"]), en="{} was already rebutted ({}) — only one rebuttal round. If it is still split, ask the "
                                       "user".format(rec["id"], done["id"]))
    return rec
