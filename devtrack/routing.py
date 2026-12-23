"""모델 · 강도 선택표와 예산 — devtrack ask · council · delegate 가 함께 본다 (`devtrack tiers` · `devtrack budget`).

표는 저장소의 기본값(routing.json)에 기록 폴더의 routing.json 을 덮은 것이다. 덮어쓰는 파일에는 바꿀 칸만 적는다. 부를 때마다 읽으므로 고치면
바로 반영된다 (이미 맡긴 카드는 맡길 때의 값 그대로).

- tiers: 등급 → AI → 모델 · 강도        - budgets · minutes: 등급마다 카드 하나의 예산(환산 토큰) · 시간 제한(분)
- verify_budgets: 검증 카드(`delegate --verify`)의 예산 — budgets 대신 (budget_for). 만드는 것보다 덜 들어 따로 둔다 (시범 T-0117: 중간 등급 0.24 ~ 0.54M)
- ask_tokens: 막을 때 자문 · 토론의 답 하나에 미리 잡아 둘 몫 (부르기 전에는 얼마나 쓸지 모르므로)
- order: 다른 조건이 같을 때 맡길 AI 의 차례   - enforce: 예산을 넘으면 막기 (기본은 기록만)
- claude_input_usd: 막을 때 환산 토큰을 --max-budget-usd 로 바꾸는 입력 단가 (100만 토큰당 달러, 2026-12 공식 가격표. Haiku 5.5 는 입력이 10만을
  넘는 호출의 비싼 단가 — 싼 단가로 재면 예산보다 훨씬 일찍 멈춘다)
- muse_step_tokens: 막을 때 환산 토큰을 --max-model-steps 로 바꾸는 한 걸음의 어림값
- kinds: 일의 종류(KINDS)마다 다르게 할 칸 {"review": {"medium": {"first": "Claude", "Codex": {"model": …, "effort": …}}}} — 그 종류 · 등급의 카드에만
  (for_kind). first 는 --to auto 가 먼저 고를 AI. 실적표의 제안(record.py)이 승인되면 여기에 적힌다. 자문 · 토론은 종류가 없어 보지 않는다
"""

import copy
import datetime as _dt
import json
import os
import time

from . import DevTrackError, aicli, models, usage

NAMES = ("small", "medium", "large")
FILE = "routing.json"
BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), FILE)
LIMIT_HOURS = 5     # 구독 한도에 걸린 AI 를 뒤로 미루는 시간 (그 뒤 성공했으면 바로 풀림)
RECORD_MIN = 5      # 실적을 견주려면 같은 등급에서 끝난 시도가 이만큼은 있어야 한다
KINDS = {"code": "구현", "review": "리뷰", "verify": "검증", "analysis": "분석", "writing": "글쓰기", "search": "조사", "other": "기타"}  # 일의 종류 (delegate --kind)
NOT_AI = ("limit", "budget_cap", "missing", "spawn", "worktree", "target", "inputs_moved")  # AI 의 실적으로 치지 않는 실패


def _bad(path, why, en):
    return DevTrackError("선택표가 잘못되었습니다 ({}): {}".format(path, why), en="Invalid routing table ({}): {}".format(path, en))


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except ValueError as e:
        raise _bad(path, "JSON 오류 — {}".format(e), "JSON error — {}".format(e))
    if not isinstance(data, dict):
        raise _bad(path, "맨 바깥은 { } 여야 합니다", "the top level must be an object")
    return data


def _merge(base, over, path, at=""):
    for k, v in over.items():
        name = at + k
        if k not in base and at not in ("claude_input_usd.", "kinds."):
            raise _bad(path, "모르는 칸 '{}' (있는 칸: {})".format(name, ", ".join(sorted(base))),
                       "unknown key '{}' (known: {})".format(name, ", ".join(sorted(base))))
        if isinstance(base.get(k), dict):
            if not isinstance(v, dict):
                raise _bad(path, "'{}' 은(는) {{ }} 여야 합니다".format(name), "'{}' must be an object".format(name))
            _merge(base[k], v, path, name + ".")
        else:
            base[k] = v


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x < float("inf")


def _check_cell(ai, cell, at, path):
    if not isinstance(cell, dict) or set(cell) != {"model", "effort"} or not all(isinstance(cell[k], str) and cell[k].strip() for k in cell):
        raise _bad(path, at + " 의 model · effort 는 이름이어야 합니다", at + ": model and effort must be names")
    try:
        cell["model"], cell["effort"] = aicli.check_spec(ai, cell["model"], cell["effort"])
    except DevTrackError as e:
        raise _bad(path, "{} — {}".format(at, e), "{} — {}".format(at, e.en or e))
    if not cell["model"] or not cell["effort"]:  # 'default' 처럼 '정하지 않음' 을 뜻하는 말
        raise _bad(path, at + " 의 model · effort 는 실제 이름이어야 합니다 (default 는 안 됨)", at + ": model and effort must be real names, not default")


def _check_kinds(table, path):
    def known(at, d, names):
        if not isinstance(d, dict):
            raise _bad(path, "'{}' 은(는) {{ }} 여야 합니다".format(at), "'{}' must be an object".format(at))
        for k in d:
            if k not in names:
                raise _bad(path, "모르는 칸 '{}.{}' (있는 칸: {})".format(at, k, ", ".join(names)), "unknown key '{}.{}' (known: {})".format(at, k, ", ".join(names)))
    known("kinds", table["kinds"], list(KINDS))
    for kind, tiers in table["kinds"].items():
        known("kinds." + kind, tiers, NAMES)
        for tier, cells in tiers.items():
            at = "kinds.{}.{}".format(kind, tier)
            known(at, cells, ["first"] + list(aicli.AIS))
            for ai, cell in cells.items():
                if ai != "first":
                    _check_cell(ai, cell, at + "." + ai, path)
                elif cell not in table["order"]:
                    raise _bad(path, "{}.first 는 order 에 있는 AI 여야 합니다 ({})".format(at, " · ".join(table["order"])), "{}.first must be one of the AIs in order ({})".format(at, ", ".join(table["order"])))


def _check(table, path):
    for tier in NAMES:
        for ai, cell in table["tiers"][tier].items():
            _check_cell(ai, cell, "tiers.{}.{}".format(tier, ai), path)
        for part in ("budgets", "verify_budgets", "minutes"):
            if not _number(table[part][tier]):
                raise _bad(path, "{}.{} 은(는) 0보다 큰 수여야 합니다".format(part, tier), "{}.{} must be a positive number".format(part, tier))
        if table["minutes"][tier] > 1440:
            raise _bad(path, "minutes.{} 은(는) 1440 이하여야 합니다".format(tier), "minutes.{} must be at most 1440".format(tier))
    order = table["order"]
    if not isinstance(order, list) or not order or not all(isinstance(x, str) for x in order) or len(set(order)) != len(order) \
            or not set(order) <= set(aicli.AIS):
        raise _bad(path, "order 는 {} 중에서 겹치지 않게 적습니다".format(" · ".join(aicli.AIS)), "order must list distinct names from " + ", ".join(aicli.AIS))
    if not isinstance(table["enforce"], bool):
        raise _bad(path, "enforce 는 true · false 입니다", "enforce must be true or false")
    if not all(_number(x) for x in list(table["claude_input_usd"].values()) + [table["muse_step_tokens"], table["ask_tokens"]]):
        raise _bad(path, "claude_input_usd · muse_step_tokens · ask_tokens 는 0보다 큰 수여야 합니다", "claude_input_usd, muse_step_tokens and ask_tokens must be positive numbers")
    _check_kinds(table, path)
    return table


def override_path(root):
    return os.path.join(root, FILE)


def stamp(root):
    """덮어쓴 표가 바뀌었는지 보는 값 (없으면 None)."""
    try:
        st = os.stat(override_path(root))
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def load(root=None):
    """지금의 표 (기본값 + 기록 폴더의 덮어쓰기). 덮어쓴 파일이 잘못됐으면 오류 — 조용히 다른 모델을 부르지 않는다."""
    table, path = _read(BASE), override_path(root) if root else None
    if path and os.path.exists(path):
        _merge(table, _read(path), path)
        return _check(table, path)
    return _check(table, BASE)


def for_kind(table, kind):
    """이 종류의 카드가 쓸 표: kinds 의 칸을 덮고, first({등급: 먼저 맡길 AI})를 더한 사본."""
    out = dict(copy.deepcopy(table), first={})
    for tier, cells in table["kinds"].get(kind, {}).items():
        for ai, cell in cells.items():
            if ai == "first":
                out["first"][tier] = cell
            else:
                out["tiers"][tier][ai] = dict(cell)
    return out


def budget_for(table, tier, verify=False):
    """카드 하나의 기본 예산(환산 토큰). verify: 검증 카드(`--verify`)인가 — 종류만 '검증' 인 보통 카드는 아니다."""
    return table["verify_budgets" if verify else "budgets"][tier]


def slot(table, kind, tier, priced=()):
    """제안이 기댄 값 — 이 종류 · 등급의 카드가 지금 쓰는 AI 마다의 모델 · 강도와 먼저 맡길 AI, 값으로 견준 Claude 모델(record.priced)의 단가. 물은 뒤 바뀌지 않았는지 볼 때."""
    mine = for_kind(table, kind)
    return dict({ai: dict(cell) for ai, cell in mine["tiers"][tier].items()}, first=mine["first"].get(tier) or table["order"][0],
                usd={m: table["claude_input_usd"].get(m) for m in priced})


def patched(root, patch):
    """기록 폴더의 routing.json 에 바꿀 칸을 더한다 → (지금 내용, 그대로 쓰면 되는 새 내용). 다시 읽을 수 없는 표가 되면 오류."""
    def lay(base, over):
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(base.get(k), dict) and not set(v) <= {"model", "effort"}:
                lay(base[k], v)
            else:
                base[k] = copy.deepcopy(v)
        return base
    path = override_path(root)
    before = _read(path) if os.path.exists(path) else {}
    data = lay(copy.deepcopy(before), patch)
    table = _read(BASE)
    _merge(table, copy.deepcopy(data), path)
    _check(table, path)
    return before, data


# ---------------------------------------------------------------- 누구에게
def _ago(ts, hours):
    try:
        return _dt.datetime.now().astimezone() - _dt.datetime.fromisoformat(ts) < _dt.timedelta(hours=hours)
    except (TypeError, ValueError):
        return False


def settled(attempt):
    """끝까지 돈 카드 시도인가 — 도는 것과, 중지 · 끊김처럼 AI 탓이 아닌 것은 아니다."""
    return bool(attempt.get("ended_at")) and attempt.get("status") not in ("running", "lost", "stopped")


def succeeded(attempt):
    return attempt.get("status") in ("done", "over_budget") and not attempt.get("error")


def _tries(tasks):
    """모든 작업의 끝난 카드 시도 · 자문: (끝난 때, AI, 등급, 오류, 성공)."""
    for t in tasks:
        for c in t.get("cards") or []:
            for a in c.get("attempts") or []:
                if settled(a):
                    yield a["ended_at"], a.get("agent"), a.get("tier"), a.get("error"), succeeded(a)
        for q in t.get("asks") or []:
            for a in q.get("answers") or []:
                yield q.get("ts"), a.get("ai"), None, a.get("error"), bool(a.get("ok"))


def limited(tasks):
    """구독 한도에 걸려 있는 것으로 보이는 AI: 마지막 결과가 LIMIT_HOURS 안의 한도 오류."""
    last = {}
    for ts, ai, _, err, _ok in _tries(tasks):
        if ts and ts >= last.get(ai, ("",))[0]:
            last[ai] = (ts, err)
    return {ai for ai, (ts, err) in last.items() if err == "limit" and _ago(ts, LIMIT_HOURS)}


def record(tasks, tier):
    """{AI: 성공률} — 같은 등급의 끝난 카드가 RECORD_MIN 번 넘는 AI 만 (한도 · 예산 상한 · CLI 없음 등 NOT_AI 는 뺌 —
    상한은 막기를 켰을 때 Claude · Muse 에만 걸려 견줄 수 없다)."""
    n = {}
    for _, ai, tr, err, ok in _tries(tasks):
        if tr == tier and err not in NOT_AI:
            got = n.setdefault(ai, [0, 0])
            got[0] += ok
            got[1] += 1
    return {ai: g[0] / float(g[1]) for ai, g in n.items() if g[1] >= RECORD_MIN}


def _installed(ai):
    try:
        aicli.find(ai)
        return True
    except DevTrackError:
        return False


def choose(table, tasks, task, tier, avoid=()):
    """맡길 AI → (AI, 까닭). 뺄 AI(검증이면 만든 AI)를 빼고 → 한도에 안 걸린 쪽 → 이 종류에서 먼저 맡기기로 승인된 쪽(for_kind 의 first) → 그 등급의 실적(10%p 단위) → 이 작업에서 덜 맡은 쪽 → order 차례."""
    pool = [ai for ai in table["order"] if ai not in avoid and _installed(ai)]
    if not pool:
        raise DevTrackError("맡길 수 있는 AI 가 없습니다 (뺀 AI: {})".format(" · ".join(avoid) or "없음"),
                            en="No AI is available (excluded: {})".format(", ".join(avoid) or "none"))
    held, rate = limited(tasks), record(tasks, tier)
    if not all(ai in rate for ai in pool):
        rate = {}  # 견줄 만큼 쌓이지 않은 AI 가 있으면 실적으로 고르지 않는다
    lead = (table.get("first") or {}).get(tier)
    load_ = {ai: sum(c["agent"] == ai for c in task.get("cards") or []) for ai in pool}
    best = min(pool, key=lambda ai: (ai in held, bool(lead) and ai != lead, -round(rate.get(ai, 0), 1), load_[ai], table["order"].index(ai)))
    why = ["제외 {}".format(" · ".join(avoid))] if avoid else []
    why += ["한도로 미룸 {}".format(" · ".join(ai for ai in pool if ai in held))] if held & set(pool) else []
    why += ["이 종류에서 먼저 맡기기로 함"] if best == lead else []
    why += ["실적 {:.0f}%".format(100 * rate[best])] if rate else []
    return best, ", ".join(why + ["이 작업에서 맡은 카드 {}개".format(load_[best])])


def raise_card(table, tasks, task, card):
    """올림 규칙 → (AI, 등급, 단계 이름, 까닭). 같은 회사 한 등급 위로 한 번(tier) → 다른 회사 같은 등급으로 한 번(ai) → 감독에게(오류).
    구독 한도로 실패했으면 등급이 문제가 아니므로 바로 다른 회사로. 회사를 바꾼 뒤에는 더 올리지 않는다. 카드의 avoid(만든 AI)는 계속 뺀다 — 지금 맡은 AI 가 거기 들면(검증 대상을 그 AI 가 다시 만듦) 바로 다른 회사로."""
    done, tier = card.get("raises") or [], card.get("tier")
    if tier not in NAMES:
        raise DevTrackError("{} 은(는) 모델을 직접 정한 카드라 올림 규칙을 쓸 수 없습니다 — --tier 나 --model 을 적어 다시 돌리세요".format(card["id"]),
                            en="Card {} was given a model directly — retry it with --tier or --model".format(card["id"]))
    if card.get("error") != "limit" and not done and tier != NAMES[-1] and card["agent"] not in (card.get("avoid") or ()):
        up = NAMES[NAMES.index(tier) + 1]
        return card["agent"], up, "tier", "같은 AI 한 등급 위"
    if "ai" not in done:
        ai, why = choose(table, tasks, task, tier, avoid=sorted(set(card.get("avoid") or ()) | {card["agent"]}))
        return ai, tier, "ai", "다른 AI 같은 등급 ({})".format(why)
    raise DevTrackError("{} 은(는) 올림 규칙을 다 썼습니다 (한 등급 위 · 다른 AI) — 결과 보고를 보고 목표를 고치거나 카드를 다시 나누세요".format(card["id"]),
                        en="Card {} has used up the escalation steps (higher tier, other AI) — rewrite the goal or split it again".format(card["id"]))


# ---------------------------------------------------------------- 예산
def spent(task):
    """이 작업의 카드 · 자문이 쓴 환산 토큰 (감독 자신의 대화와, 별도 작업으로 맡긴 카드의 작업은 빼고)."""
    cards = sum((a.get("usage") or {}).get("weighted", 0) for c in task.get("cards") or [] for a in c.get("attempts") or [])
    return cards + sum((a.get("usage") or {}).get("weighted", 0) for q in task.get("asks") or [] for a in q.get("answers") or [])


def balance(task):
    """작업 예산의 상태 {"limit", "spent", "held"(도는 · 기다리는 카드의 예산 + 지금 묻고 있는 자문의 몫), "left"} — 예산을 정하지 않았으면 None."""
    limit = (task.get("budget") or {}).get("limit")
    if not limit:
        return None
    used, held = spent(task), sum(c["budget"] for c in task.get("cards") or [] if c["status"] in ("queued", "running"))
    held += sum(h["n"] for h in (task["budget"].get("holds") or {}).values() if h["until"] > time.time())
    return {"limit": limit, "spent": used, "held": held, "left": limit - used - held}


def enforced(table, task):
    """예산을 넘으면 막는가: 작업에 정한 값, 없으면 표의 enforce."""
    own = (task.get("budget") or {}).get("enforce")
    return table["enforce"] if own is None else own


def balance_text(b, enforce=None):
    tk = usage.fmt_tokens
    return "작업 예산 {} · 쓴 것 {} · 도는 몫 {} · 남은 것 {}{}{}".format(
        tk(b["limit"]), tk(b["spent"]), tk(b["held"]), "-" if b["left"] < 0 else "", tk(abs(b["left"])), {None: "", True: " (넘으면 막음)", False: " (기록만)"}[enforce])


def caps(table, ai, model, budget):
    """막을 때 CLI 에 줄 상한 옵션. Codex 와 단가를 모르는 Claude 모델은 없음 — 시간 제한과 끝난 뒤의 비교로만."""
    if ai == "Claude":
        usd = table["claude_input_usd"].get(model)
        return ["--max-budget-usd", "{:.4f}".format(max(budget * usd / 1e6, 0.0001))] if usd else []
    if ai == "Muse":
        return ["--max-model-steps", str(max(1, int(budget / table["muse_step_tokens"])))]
    return []
