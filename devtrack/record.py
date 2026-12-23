"""실적표 — 어느 일을 어느 모델이 얼마에 잘하는지 (`devtrack route`), 그것으로 선택표 변경을 제안한다.

카드가 끝날 때마다 한 줄이 생긴다. 따로 쌓는 파일은 없고 카드의 시도 기록(task.json 의 cards[].attempts — Store.finish_card 가 끝날 때 적음)이 그 줄이다:
그래서 이 기능이 생기기 전의 카드도 들어가고, 나중에 난 검증 판정도 저절로 붙는다. 지운 작업의 카드는 함께 빠진다.

- 일의 종류(routing.KINDS): 카드의 kind (`delegate --kind`), 없으면 검증 카드 · 쓰기 범위 · 작업 유형으로 짐작한다 (kind_of).
- 세지 않는 시도: 도는 것 · 중지 · 끊김, AI 탓이 아닌 실패(routing.NOT_AI), 별도 작업으로 맡긴 카드(--as-task — 쓴 양을 카드가 모른다).
- 통과: 완료(예산 초과 포함)로 끝났고, 그 결과를 본 검증이 불일치가 아니고, 감독이 되돌려 보내지(다시 맡기지) 않았다.
  '완료' 는 일꾼 스스로 적은 것이므로 검증으로 확인된 수를 늘 따로 보인다.
- 견주는 칸: 종류 × 등급 × 모델 · 강도의 **첫 시도**. 등급이 다르면 맡긴 일의 어려움이 다르고, 다시 맡긴 시도는 어려운 카드만 모인 것이라 섞지 않는다.
- 제안(proposals): 두 칸 모두 routing.RECORD_MIN 건 이상이고, 다른 모델이 통과 1건당 더 싸면서 통과율이 같거나 높을 때만. 적용은 사용자 승인 뒤에만
  (`route --propose` → Store.request_routing → `devtrack apply`).
"""

import json

from . import models, routing, usage

INF = float("inf")
_BY_TASK = {"review": "review", "docreview": "review", "analysis": "analysis", "visualization": "analysis", "paper": "writing", "slides": "writing",
            "poster": "writing", "visual": "writing"}

TEXT = {
    "ko": {
        "kinds": routing.KINDS, "swap": "{kind} · {tier}: {ai} 의 모델을 {old} → {new}", "first": "{kind} · {tier}: 맡길 AI 를 고를 때 {new} 먼저 (지금은 {old} 먼저)",
        "title": "선택표 변경 제안: {what}", "more": " 외 {n}건",
        "head": "| | 모델 | 첫 시도 통과 | 검증으로 확인 | 통과 1건당 (환산 토큰) | 평균 시간 |\n|---|---|---|---|---|---|", "now": "지금", "to": "제안",
        "row": "| {side} | {who} | {passed}/{n} ({rate:.0f}%) | {verified}건 | {cost} | {time} |", "none": "통과 없음",
        "why": "같은 종류 · 등급의 카드를 첫 시도만 견준 것입니다. 두 모델 모두 {min}건 이상 쌓였고, 제안한 모델이 통과 1건당 {save}% 싸면서 통과율이 같거나 높습니다{usd}.",
        "why_none": "같은 종류 · 등급의 카드를 첫 시도만 견준 것입니다. 두 모델 모두 {min}건 이상 쌓였고, 지금 모델은 통과한 카드가 없습니다.",
        "usd": " (Claude 모델끼리는 단가가 달라 값으로 견줌)",
        "note": "**살펴볼 것** 검증하지 않은 통과는 일꾼이 스스로 완료라고 적은 것입니다. 환산 토큰은 모델마다의 단가 차이를 담지 않습니다. 이 종류 · 등급의 카드에만 적용되고 다른 카드는 그대로입니다.",
        "patch": "**승인하면** 기록 폴더의 `routing.json` 에 아래 값을 적습니다.", "undo_later": "적용할 때 바로 전의 값을 읽어, 되돌리는 방법을 이 작업의 진행 기록에 남깁니다.",
        "undo": "되돌리려면 `routing.json` 에서:", "undo_new": "- `{cell}`: 이번에 처음 생긴 칸이므로 지움", "undo_old": "- `{cell}`: 바꾸기 전의 값 `{old}` (으)로 고침",
        "before": "전에 {state}: {ref}", "gone": " (그 뒤 선택표가 바뀌어 적용하지 못함 — 이 요청은 지금 표로 다시 견준 것)",
    },
    "en": {
        "kinds": {"code": "implementation", "review": "review", "verify": "verification", "analysis": "analysis", "writing": "writing", "search": "search", "other": "other"},
        "swap": "{kind} · {tier}: change the {ai} model from {old} to {new}", "first": "{kind} · {tier}: try {new} first when choosing an AI (now {old} first)",
        "title": "Proposed routing change: {what}", "more": " and {n} more",
        "head": "| | Model | Passed first time | Confirmed by verification | Per pass (weighted tokens) | Average time |\n|---|---|---|---|---|---|", "now": "now", "to": "proposed",
        "row": "| {side} | {who} | {passed}/{n} ({rate:.0f}%) | {verified} | {cost} | {time} |", "none": "no passes",
        "why": "First attempts on cards of the same kind and tier. Both models have at least {min} cards, and the proposed one costs {save}% less per pass with an equal or higher pass rate{usd}.",
        "why_none": "First attempts on cards of the same kind and tier. Both models have at least {min} cards, and the current one has not passed any.",
        "usd": " (Claude models are compared by price because their rates differ)",
        "note": "**Keep in mind** Unverified passes are what the workers themselves reported as done. Weighted tokens do not reflect price differences between models. Only cards of this kind and tier are affected.",
        "patch": "**If approved** these values are written to `routing.json` in the data folder.", "undo_later": "When it is applied, how to undo it is recorded in this task's activity log, using the values right before the change.",
        "undo": "To undo it, in `routing.json`:", "undo_new": "- `{cell}`: new with this change, so delete it", "undo_old": "- `{cell}`: set it back to `{old}`",
        "before": "earlier {state}: {ref}", "gone": " (the routing table changed before it was applied — this request compares against the current table)",
    },
}


# ---------------------------------------------------------------- 한 줄 = 끝난 시도 하나
def kind_of(task, card):
    """(일의 종류, 짐작했는지). 짐작: 검증 카드 → 작업 유형 → 개발 작업이면 고치는 카드는 구현, 읽기만 하는 카드는 조사."""
    if card.get("verify"):
        return "verify", False
    if card.get("kind") in routing.KINDS:
        return card["kind"], False
    if task.get("type") in ("code", "model"):
        return "search" if card.get("write", "none") == "none" else "code", True
    return _BY_TASK.get(task.get("type"), "other"), True


def _checks(task):
    """{(대상 카드, 그 시도): [검증 카드마다 마지막 판정 (pass · mismatch · None)]}, 입력이 바뀌어 다시 돌려야 했던 (카드, 시도).
    끊김 · 중지 · 한도처럼 세지 않는 시도는 아무 말도 하지 않은 것이다 — 앞선 판정을 지우지 않는다."""
    got, moved = {}, set()
    for v in task.get("cards") or []:
        if not v.get("verify"):
            continue
        last = {}
        for a in v.get("attempts") or []:
            newest = a is v["attempts"][-1]
            of = a.get("of") or (v.get("of") if newest else None)  # 시도마다 적기 전의 카드는 마지막 것만 안다
            if not of or not routing.settled(a):
                continue
            if a.get("error") == "inputs_moved":
                moved.add((v["verify"], of))
            if a.get("error") not in routing.NOT_AI:
                last[of] = a["verdict"] if "verdict" in a else v.get("verdict") if newest else None  # 적힌 None 은 확인하지 못했다는 판정
        for of, verdict in last.items():
            got.setdefault((v["verify"], of), []).append(verdict)
    return got, moved


def rows(tasks):
    """끝난 카드 시도마다 한 줄 (끝난 차례로): 종류 · 회사 · 모델 · 강도 · 환산 토큰 · 시간 · 첫 시도인지 · 통과 · 검증 판정."""
    out = []
    for t in tasks:
        checks, moved = _checks(t)
        for c in t.get("cards") or []:
            kind, guessed = kind_of(t, c)
            tries, n = c.get("attempts") or [], 0
            for i, a in enumerate(tries):
                if not routing.settled(a) or a.get("error") in routing.NOT_AI:
                    continue
                n += 1
                seen = [v for v in checks.get((c["id"], a["n"]), []) if v]
                verdict = "mismatch" if "mismatch" in seen else "pass" if seen else None  # 검증끼리 갈렸으면 통과로 치지 않는다
                later = tries[i + 1:]
                if c.get("verify"):  # 대상이 바뀌어 다시 본 것은 되돌려 보낸 것이 아니다
                    of = a.get("of")
                    later = [x for x in later if of and x.get("of", c.get("of") if x is tries[-1] else None) == of]
                back = bool(later) and verdict != "pass" and (c["id"], a["n"]) not in moved
                ok = routing.succeeded(a)
                out.append({"task": t["id"], "card": c["id"], "n": a["n"], "try": n, "first": n == 1, "kind": kind, "guessed": guessed,
                            "tier": a.get("tier"), "ai": a.get("agent"), "model": a.get("model"), "effort": a.get("effort"),
                            "tokens": (a.get("usage") or {}).get("weighted"), "seconds": a.get("seconds"), "ended_at": a["ended_at"],
                            "status": a["status"], "error": a.get("error"), "verdict": verdict, "sent_back": ok and back and verdict is None,
                            "passed": ok and verdict != "mismatch" and not back})
    return sorted(out, key=lambda r: (r["ended_at"], r["task"], r["n"]))


# ---------------------------------------------------------------- 칸 = 종류 × 등급 × 모델 · 강도
def _mean(values):
    got = [v for v in values if v is not None]
    return sum(got) / float(len(got)) if got else None


def stats(found):
    """칸마다 첫 시도의 통과율과 통과 1건당 비용. cost: 쓴 양의 평균 ÷ 통과율 (쓴 양을 못 읽은 시도가 있어도 싸 보이지 않게), 통과가 없으면 inf, 쓴 양을 모르면 None."""
    cells = {}
    for r in found:
        cells.setdefault((r["kind"], r["tier"], r["ai"], r["model"], r["effort"]), []).append(r)
    out = []
    for key, mine in cells.items():
        first = [r for r in mine if r["first"]]
        n, passed, mean = len(first), sum(r["passed"] for r in first), _mean(r["tokens"] for r in first)
        out.append(dict(zip(("kind", "tier", "ai", "model", "effort"), key), n=n, passed=passed, verified=sum(r["passed"] and r["verdict"] == "pass" for r in first),
                        mismatched=sum(r["verdict"] == "mismatch" for r in first), rate=passed / float(n) if n else None, known=sum(r["tokens"] is not None for r in first),
                        tokens=mean, cost=None if mean is None else mean * n / passed if passed else INF, seconds=_mean(r["seconds"] for r in first),
                        again=len(mine) - n, guessed=sum(r["guessed"] for r in first)))
    order = (list(routing.KINDS), list(routing.NAMES))
    return sorted(out, key=lambda c: (order[0].index(c["kind"]), order[1].index(c["tier"]) if c["tier"] in order[1] else 9, -c["n"], c["ai"], c["model"], str(c["effort"])))


def spec(cell):
    return cell["ai"], cell["model"], cell["effort"]


def _by_price(a, b):
    return a["ai"] == b["ai"] == "Claude" and a["model"] != b["model"]


def _costs(table, a, b):
    """(a 의 비용, b 의 비용, 값으로 견줬는지). Claude 의 다른 모델끼리는 단가를 곱한다 (환산 토큰은 모델 안에서만 같은 값이다). 한쪽이라도 단가를 모르면 None —
    토큰으로 대신 견주면 짝마다 재는 것이 달라져, 셋이 서로 물고 물려 어느 것이 뽑힐지 알 수 없다."""
    if _by_price(a, b):
        usd = [table["claude_input_usd"].get(c["model"]) for c in (a, b)]
        return (a["cost"] * usd[0], b["cost"] * usd[1], usd[0] != usd[1]) if all(usd) else None
    return a["cost"], b["cost"], False


def priced(changes):
    """이 제안들이 단가를 곱해 견준 Claude 모델 — 단가가 바뀌면 근거도 달라진다."""
    return sorted({c["model"] for p in changes if _by_price(p["old"], p["new"]) for c in (p["old"], p["new"])})


def unpriced(table, cells):
    """단가를 몰라 다른 Claude 모델과 견주지 못한 모델 (견줄 만큼 쌓인 칸만)."""
    return sorted({c["model"] for c in cells if c["ai"] == "Claude" and enough(c) and not table["claude_input_usd"].get(c["model"])})


def enough(cell):
    return cell["n"] >= routing.RECORD_MIN and cell["known"] >= routing.RECORD_MIN


def better(table, new, old):
    """new 로 바꿀 만한가: 둘 다 충분히 쌓였고, 통과 1건당 더 싸고(견줄 수 있을 때만), 통과율이 같거나 높다."""
    if not (enough(new) and enough(old)) or new["passed"] * old["n"] < old["passed"] * new["n"]:
        return False
    got = _costs(table, new, old)
    return bool(got) and got[0] < got[1]


def proposals(table, cells):
    """선택표 변경 제안 [{"kind", "tier", "what": swap · first, "old", "new"(칸), "patch"}]. 종류 · 등급마다: 같은 회사 안에서 모델을 바꾸는 것 →
    (그것까지 반영하고) 먼저 맡길 회사를 바꾸는 것. 지금 표가 쓰는 모델에 실적이 없거나 모자라면 견줄 수 없으므로 제안하지 않는다.
    나은 것이 여럿이면 가장 싼 것, 비용이 같으면 통과율이 높은 것 → 카드가 많은 것."""
    out, slots = [], {}
    for c in cells:
        if c["tier"] in routing.NAMES:
            slots.setdefault((c["kind"], c["tier"]), {})[spec(c)] = c
    for (kind, tier), got in slots.items():
        mine = routing.for_kind(table, kind)
        now_ = {ai: got.get((ai, x["model"], x["effort"])) for ai, x in mine["tiers"][tier].items()}

        def pick(old, pool):
            best = None
            for c in pool if old else ():
                if c and c is not old and better(table, c, old):
                    a, b, _ = _costs(table, c, best) if best else (0, 1, None)  # old 와 견줄 수 있는 것끼리는 늘 같은 자로 견줄 수 있다
                    if (a, -c["rate"]) < (b, -best["rate"] if best else 0):
                        best = c
            return best

        def add(what, old, new, patch):
            out.append({"kind": kind, "tier": tier, "what": what, "old": old, "new": new, "patch": {"kinds": {kind: {tier: patch}}}})
        for ai, old in sorted(now_.items()):
            new = pick(old, [c for c in got.values() if c["ai"] == ai])
            if new:
                add("swap", old, new, {ai: {"model": new["model"], "effort": new["effort"]}})
                now_[ai] = new
        lead = mine["first"].get(tier) or table["order"][0]
        new = pick(now_.get(lead), [now_[ai] for ai in table["order"] if ai != lead])
        if new:
            add("first", now_[lead], new, {"first": new["ai"]})
    return out


def by_slot(changes):
    """제안을 종류 · 등급마다 묶는다 — 승인 요청 하나에 한 묶음 [(제안들, routing.json 에 더할 칸)]. 사용자가 따로따로 정할 수 있게."""
    out = {}
    for p in changes:
        out.setdefault((p["kind"], p["tier"]), []).append(p)
    return [(ps, {"kinds": {kind: {tier: {k: v for p in ps for k, v in p["patch"]["kinds"][kind][tier].items()}}}}) for (kind, tier), ps in out.items()]


# ---------------------------------------------------------------- 글
def who(cell):
    return "{} {}".format(cell["ai"], models.spec_label(cell["model"], cell["effort"]) or cell["model"])


def cost_text(cell, t):
    return "?" if cell["cost"] is None else t["none"] if cell["cost"] == INF else usage.fmt_tokens(cell["cost"])


def headline(p, t):
    old, new = (p["old"], p["new"]) if p["what"] == "first" else [dict(c, ai="") for c in (p["old"], p["new"])]
    return t[p["what"]].format(kind=t["kinds"][p["kind"]], tier=p["tier"], ai=p["new"]["ai"], old=who(old).strip(), new=who(new).strip())


def reason(table, p, t):
    a, b, usd = _costs(table, p["new"], p["old"])
    if b == INF:
        return t["why_none"].format(min=routing.RECORD_MIN)
    save = int(100 * (1 - a / b))
    return t["why"].format(min=routing.RECORD_MIN, save=save or "<1", usd=t["usd"] if usd else "")


def prior(before, patch, half=None):
    """patch 가 바꾸는 칸 가운데 적용 직전의 routing.json(before)에 적혀 있던 값 {"kinds": …}. half: 적용하다 끊긴 때 적어 둔 이 값 — 지금 patch 와 같은 칸은
    그때 이미 쓴 것이므로 before 가 아니라 half 에서 (아니면 새 값을 '바꾸기 전의 값' 으로 안내한다)."""
    out = {}
    for kind, tiers in patch["kinds"].items():
        for tier, cells in tiers.items():
            now_, then = [((d or {}).get("kinds") or {}).get(kind, {}).get(tier, {}) for d in (before, half)]
            was = {k: then if half and now_.get(k) == cells[k] else now_ for k in cells}
            out.setdefault(kind, {})[tier] = {k: src[k] for k, src in was.items() if k in src}
    return {"kinds": out}


def undo_text(before, patch, lang):
    """되돌리는 방법: 적용 직전에 적혀 있던 칸(before — prior)은 그 값으로, 이번에 생긴 칸만 지운다. 기본값과 같은 값이라도 적혀 있었으면 그대로 돌려놓는다 —
    요청할 때의 표로 만들면 그 뒤에 적은 칸을 놓치므로(routing.slot 은 실제로 쓰이는 값만 견줌) 적용하면서 만든다."""
    t = TEXT["en" if lang == "en" else "ko"]
    out = [t["undo"]]
    for kind, tiers in patch["kinds"].items():
        for tier, cells in tiers.items():
            was = before.get("kinds", {}).get(kind, {}).get(tier, {})
            for k in sorted(cells):
                out.append(t["undo_old" if k in was else "undo_new"].format(cell="kinds.{}.{}.{}".format(kind, tier, k), old=json.dumps(was.get(k), ensure_ascii=False, sort_keys=True)))
    return "\n".join(out)


def request_text(table, changes, patch, lang):
    """승인 요청의 (제목, 설명) — 작업 언어로. 설명에 근거 표와 바뀌는 칸을 담는다 (되돌리는 방법은 적용할 때 — undo_text)."""
    from .runs import fmt_dur
    t = TEXT["en" if lang == "en" else "ko"]
    title = t["title"].format(what=headline(changes[0], t)) + (t["more"].format(n=len(changes) - 1) if len(changes) > 1 else "")
    parts = []
    for p in changes:
        lines = ["### " + headline(p, t), "", t["head"]]
        for side, c in ((t["now"], p["old"]), (t["to"], p["new"])):
            lines.append(t["row"].format(side=side, who=who(c), passed=c["passed"], n=c["n"], rate=100 * c["rate"], verified=c["verified"], cost=cost_text(c, t),
                                         time=fmt_dur(c["seconds"], lang == "en") if c["seconds"] is not None else "?"))
        parts.append("\n".join(lines + ["", reason(table, p, t)]))
    parts += [t["note"], t["patch"] + "\n\n```json\n" + json.dumps(patch, ensure_ascii=False, indent=2) + "\n```", t["undo_later"]]
    return title, "\n\n".join(parts)


def _requests(tasks):
    return [(t["id"], ap) for t in tasks for ap in t.get("approvals") or [] if ap.get("routing")]


def left_behind(task):
    """작업을 지울 때 삭제 기록에 남길 선택표 변경 요청 (`Store.routing_tasks` 가 작업처럼 읽음) — 거절하거나 적용한 결정은 작업을 지워도 유효해야 앞선 승인이 되살아나지 않는다.
    더는 정하거나 적용할 수 없는 것(결정 전 · 승인만 됨)은 거둔 것으로 두어 새 요청을 막지 않게 하고, 적용하다 끊긴 것은 적용한 것으로 본다."""
    out = []
    for _, ap in _requests([task]):
        info = dict(ap["routing"])
        if info.get("applying"):
            info["applied"] = info.pop("applying")
        dead = ap["status"] in ("pending", "approved") and not info.get("applied")
        out.append({"id": ap["id"], "status": "withdrawn" if dead else ap["status"], "routing": info, "deleted": True})
    return out


def ref(got, en=False):
    """(작업, 승인 요청) → 'T-0002 A-1' (지운 작업의 것이면 그렇다고)."""
    return "{} {}{}".format(got[0], got[1]["id"], (" (deleted task)" if en else " (삭제된 작업)") if got[1].get("deleted") else "")


def next_seq(tasks):
    """선택표 변경 요청의 등록 번호 (모든 작업에 걸쳐 1부터). 잠금 안에서 매긴다 — 시각은 초까지만 적고 컴퓨터마다 다를 수 있어 차례를 가리지 못한다."""
    return 1 + max([ap["routing"]["seq"] for _, ap in _requests(tasks)] or [0])


def asked(tasks, patch, applied=False):
    """같은 변경을 마지막으로 물은(등록 번호 seq 가 가장 큰) (작업, 승인 요청) — 거둔 것은 뺀다. 그것이 이미 적용됐으면 끝난 일이므로 None (applied 면 그것도)."""
    got = [x for x in _requests(tasks) if x[1]["routing"]["patch"] == patch and x[1]["status"] != "withdrawn"]
    last = max(got, key=lambda x: x[1]["routing"]["seq"]) if got else None
    return last if last and (applied or not last[1]["routing"].get("applied")) else None


def stale(table, ap):
    """물은 뒤 그 제안이 기댄 값(routing.slot)이 바뀌었나 — 승인됐어도 적용할 수 없고, 지금 표로 다시 물어야 한다."""
    info = ap["routing"]
    return routing.slot(table, info["kind"], info["tier"], info["base"]["usd"]) != info["base"]
