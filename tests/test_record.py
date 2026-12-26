"""실적표 · 선택표 변경 제안 시험 (가짜 CLI). python3 test_record.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq
from devtrack import cards, record, routing
from devtrack.store import now
M = {"Codex": ("gpt-6.2-sol", "medium"), "Claude": ("claude-sonnet-5-6", "medium"), "Muse": ("muse-ember-1.1", "medium")}
def at(ai="Codex", ok=True, tokens=1000, tier="medium", err="incomplete", spec=None, n=1, **k):
    m = spec or M[ai]
    return dict({"n": n, "agent": ai, "tier": tier, "model": m[0], "effort": m[1], "status": "done" if ok else "failed", "error": None if ok else err,
                 "started_at": now(), "ended_at": now(), "seconds": 60, "usage": {"weighted": tokens} if tokens is not None else None}, **k)
def card(*tries, kind="review", **k): return dict({"id": "C1", "wave": 1, "agent": tries[-1]["agent"], "kind": kind, "write": "none", "status": tries[-1]["status"],
                                                  "budget": 1, "goal": "x", "attempts": [dict(a, n=i + 1) for i, a in enumerate(tries)]}, **k)
def task(*cs, type="other", tid="T-0009"): return {"id": tid, "type": type, "cards": [dict(c, id="C%d" % (i + 1)) for i, c in enumerate(cs)]}
def many(ai, n, bad=0, tokens=1000, **k): kind = k.pop("kind", "review"); return [card(at(ai, i >= bad, tokens, **k), kind=kind) for i in range(n)]
def offer(cs, over=None):
    T = routing.load()
    if over: T["kinds"] = over; routing._check(T, "x")
    return [(p["kind"], p["tier"], p["what"], p["new"]["ai"], p["new"]["model"]) for p in record.proposals(T, record.stats(record.rows([task(*cs)])))]
rows = lambda b: record.rows(b.store.all_tasks())
def put(b, cs, tid="T-0001"):
    with b.store.edit(tid) as t: t["cards"] = task(*cs)["cards"]
def table(b, data=None):
    p = os.path.join(b.dir, "data", "routing.json")
    if data is not None: open(p, "w").write(json.dumps(data))
    return json.load(open(p)) if os.path.exists(p) else None

def t_line(b):
    """카드가 끝날 때마다 한 줄: 종류 · 회사 · 모델 · 강도 · 토큰 · 시간 · 첫 시도 · 검증. 한도 · 끊김은 세지 않고, 되돌려 보낸 완료는 통과가 아님"""
    get = lambda r, *k: tuple(r[x] for x in k)
    b.give("ok", "--kind", "review"); b.end(); r = rows(b)[0]
    eq(get(r, "task", "card", "kind", "guessed", "ai", "model", "effort", "tier", "tokens", "first", "passed", "verdict"), ("T-0001", "C1", "review", False, "Codex", "gpt-6.2-sol", "medium", "medium", b.card()["attempts"][0]["usage"]["weighted"], True, True, None)); assert r["seconds"] is not None
    b.give("incomplete,ok", "--kind", "code"); b.end("C2"); b.ok("delegate", "T-0001", "--retry", "C2"); b.end("C2")
    eq([get(r, "try", "first", "passed", "error") for r in rows(b) if r["card"] == "C2"], [(1, True, False, "incomplete"), (2, False, True, None)])
    b.give("error,ok", "--kind", "code"); b.end("C3"); eq([r for r in rows(b) if r["card"] == "C3"], [], "한도는 실적이 아님"); b.ok("delegate", "T-0001", "--retry", "C3", "--up"); b.end("C3")
    r = [r for r in rows(b) if r["card"] == "C3"]; eq([(x["n"], x["try"], x["first"], x["passed"]) for x in r], [(2, 1, True, True)], "한도 뒤가 첫 시도"); assert r[0]["ai"] != "Codex"
    b.give("costly", "--tier", "small"); b.end("C4"); eq([(x["status"], x["passed"]) for x in rows(b) if x["card"] == "C4"], [("over_budget", True)])
    b.give("ok,ok", "--kind", "other"); b.end("C5"); b.ok("delegate", "T-0001", "--retry", "C5"); b.end("C5"); eq([(x["passed"], x["sent_back"]) for x in rows(b) if x["card"] == "C5"], [(False, True), (True, False)], "완료였지만 다시 맡김")
    b.give("hang"); b.until(lambda: b.got("C6")); b.ok("cards", "T-0001", "C6", "--stop"); b.end("C6"); eq([x for x in rows(b) if x["card"] == "C6"], [], "중지")
    o = b.ok("route", "--stats", "--rows"); assert "되돌려 보냄" in o and "구현" in o and "변경 제안 없음" in o and "완료 기준을 못 맞춤" in o, o
    j = json.loads(b.run("route", "--rows", "--json", "--kind", "code")[1]); eq((len(j["rows"]), {c["kind"] for c in j["cells"]}, j["proposals"]), (3, {"code"}, []))

def t_verify(b):
    """검증 판정이 그 시도에 붙는다. 대상을 고친 뒤 다시 검증해도 앞 시도의 불일치가 남고, 검증 카드는 되돌려 보낸 것으로 치지 않음"""
    open(os.path.join(b.dir, "in.txt"), "w").write("1\n2\n39\n")
    b.give("sumbad,sumok", "--inputs", "in.txt", "--done-when", "total.txt = in.txt 의 합", "--write", "folder", "--kind", "analysis"); b.end()
    b.no("--kind", "delegate", "T-0001", "--verify", "C1", "--kind", "code"); b.ok("delegate", "T-0001", "--verify", "C1", "--goal", "MODE=recheck"); b.end("C2")
    eq([(r["kind"], r["passed"], r["verdict"]) for r in rows(b)], [("analysis", False, "mismatch"), ("verify", True, None)])
    b.ok("delegate", "T-0001", "--retry", "C1"); b.end(); b.ok("delegate", "T-0001", "--retry", "C2"); b.end("C2")
    eq([(r["card"], r["try"], r["passed"], r["verdict"]) for r in rows(b)], [("C1", 1, False, "mismatch"), ("C2", 1, True, None), ("C1", 2, True, "pass"), ("C2", 2, True, None)])
    eq([(a["of"], a["verdict"]) for a in b.card("C2")["attempts"]], [(1, "mismatch"), (2, "pass")])
    b.ok("delegate", "T-0001", "--retry", "C2"); b.end("C2"); eq([r["passed"] for r in rows(b) if r["card"] == "C2"], [True, False, True], "같은 결과를 다시 검증시킴 = 앞 판정을 믿지 않음")
    open(os.path.join(b.dir, "in.txt"), "w").write("5\n"); b.ok("delegate", "T-0001", "--retry", "C2"); eq(b.end("C2")[0]["error"], "inputs_moved"); b.ok("delegate", "T-0001", "--retry", "C1"); b.end()
    eq([(r["n"], r["passed"], r["sent_back"]) for r in rows(b) if r["card"] == "C1"], [(1, False, False), (2, True, False), (3, True, False)], "입력이 바뀌어 다시 돌린 것은 되돌려 보낸 것이 아님")
    b.no("늘 '검증'", "cards", "T-0001", "C2", "--kind", "code")
    old = task(card(at(), files=["a"]), dict(card(at("Claude")), verify="C1", of=1, verdict="mismatch")); old["cards"][1]["attempts"][0].pop("of", None)
    eq([(r["kind"], r["passed"], r["verdict"]) for r in record.rows([old])], [("review", False, "mismatch"), ("verify", True, None)], "시도에 판정을 적기 전의 카드")
    cut = lambda **k: record.rows([task(card(at()), dict(card(at("Claude", of=1, verdict="pass"), at("Claude", **k)), verify="C1", of=1))])
    for k in (dict(status="lost", of=1), dict(status="lost"), dict(status="stopped", of=1), dict(ok=False, err="limit", of=1, verdict=None)):  # 끊김 · 중지 · 한도는 앞 판정을 지우지 않는다
        eq([(r["passed"], r["verdict"]) for r in cut(**k)], [(True, "pass"), (False, None)], k)
    eq(cut(ok=False, of=1, verdict=None)[0]["verdict"], None, "다시 봤지만 확인하지 못했으면 앞 통과도 확인된 것이 아님"); eq(cut(of=1, verdict="mismatch")[0]["verdict"], "mismatch", "마지막 판정")
    eq(record.rows([task(card(at()), dict(card(at("Claude", of=1, verdict=None)), verify="C1", of=1, verdict="pass"))])[0]["verdict"], None, "시도에 적힌 '판정 없음' 이 카드에 남은 판정보다 먼저")
    two = task(card(at()), *[dict(card(at("Claude", of=1, verdict=v)), verify="C1", of=1) for v in ("mismatch", "pass")]); eq(record.rows([two])[0]["verdict"], "mismatch", "갈린 판정은 통과가 아님")

def t_cut(b):
    """통과한 검증을 다시 돌리다 중지하면: 그 시도가 무엇을 보던 것인지 남고, 앞선 통과는 그대로"""
    open(os.path.join(b.dir, "in.txt"), "w").write("1\n2\n39\n")
    b.give("sumok", "--inputs", "in.txt", "--done-when", "total.txt = in.txt 의 합", "--write", "folder", "--kind", "analysis"); b.end(); b.ok("delegate", "T-0001", "--verify", "C1", "--goal", "MODE=recheck,hang"); b.end("C2")
    eq([(r["card"], r["passed"], r["verdict"]) for r in rows(b)], [("C1", True, "pass"), ("C2", True, None)])
    b.ok("delegate", "T-0001", "--retry", "C2"); b.until(lambda: b.got("C2", 2)); eq(b.card("C2")["attempts"][1]["of"], 1, "시작할 때 적음"); b.ok("cards", "T-0001", "C2", "--stop"); b.end("C2")
    eq([(a["status"], a["of"], a.get("verdict")) for a in b.card("C2")["attempts"]], [("done", 1, "pass"), ("lost", 1, None)], "중지한 시도는 lost 로 적힘"); eq(b.card("C2")["status"], "stopped")
    eq([(r["card"], r["passed"], r["verdict"]) for r in rows(b)], [("C1", True, "pass"), ("C2", False, None)], "대상의 판정은 그대로, 다시 시킨 검증은 통과로 안 침")

def t_kind(b):
    """종류 짐작과 직접 정하기"""
    k = lambda type, **c: record.kind_of({"type": type}, c)
    eq([k("code"), k("code", write="worktree"), k("model", write="folder"), k("review"), k("docreview"), k("analysis"), k("paper"), k("brainstorm"), k("review", verify="C1"), k("review", kind="search"), k("review", kind="엉뚱")],
       [("search", True), ("code", True), ("code", True), ("review", True), ("review", True), ("analysis", True), ("writing", True), ("other", True), ("verify", False), ("search", False), ("review", True)])
    assert "짐작" in b.give("ok"); b.end(); assert "짐작" not in b.give("ok", "--kind", "writing"); b.end("C2"); eq(b.card("C2")["kind"], "writing")
    b.ok("delegate", "T-0001", "--retry", "C2", "--kind", "analysis"); eq(b.end("C2")[0]["kind"], "analysis"); b.ok("delegate", "T-0001", "--retry", "C2"); eq(b.end("C2")[0]["kind"], "analysis")
    b.ok("cards", "T-0001", "C1", "--kind", "verify"); eq([(r["kind"], r["guessed"]) for r in rows(b) if r["card"] == "C1"], [("verify", False)]); b.no("카드를 정해서", "cards", "T-0001", "--kind", "code"); b.no("기록하거나", "cards", "T-0001", "C1", "--kind", "code", DEVTRACK_CARD="T-0001/C1"); eq(b.card()["kind"], "verify")
    b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "x", "--as-task", "--kind", "code"); eq((b.card("C3")["kind"], [r for r in rows(b) if r["card"] == "C3"]), ("code", []))

def t_stats(b):
    """통과율 · 통과 1건당 비용 = 첫 시도가 쓴 것 전부 ÷ 통과 수. 다시 맡긴 시도는 따로 셈, 쓴 양을 모르는 시도가 있어도 싸 보이지 않음"""
    S = lambda *cs: record.stats(record.rows([task(*cs)]))
    c, = S(card(at(tokens=1000)), card(at(ok=False, tokens=3000), at(tokens=9000)), card(at(tokens=2000)))
    eq((c["n"], c["passed"], c["cost"], c["tokens"], c["again"], c["seconds"]), (3, 2, 3000.0, 2000.0, 1, 60.0))
    c, = S(card(at(tokens=1000)), card(at(tokens=None))); eq((c["cost"], c["known"]), (1000.0, 1)); c, = S(card(at(tokens=None))); eq(c["cost"], None); c, = S(card(at(ok=False))); eq((c["cost"], c["rate"]), (record.INF, 0.0))
    eq([(c["kind"], c["tier"], c["ai"]) for c in S(card(at("Claude", tier=None)), card(at("Claude")), card(at(), kind="code"), card(at(tier="small")))], [("code", "medium", "Codex"), ("review", "small", "Codex"), ("review", "medium", "Claude"), ("review", None, "Claude")])
    put(b, [card(at(ok=False)), card(at(tokens=None)), card(at(tier=None))]); o = b.ok("route"); assert "100%" in o and "50%" in o, o; json.loads(b.run("route", "--json")[1])
    put(b, [card(at(ok=False))]); assert "통과 없음" in b.ok("route"); assert "Infinity" not in b.run("route", "--json")[1]; put(b, []); assert "끝난 카드가 없습니다" in b.ok("route")

def t_when(b):
    """제안 조건: 두 칸 모두 5건 이상 · 더 쌈 · 통과율이 같거나 높음. 하나라도 모자라면 없음"""
    base = many("Codex", 5, tokens=2000); yes = [("review", "medium", "first", "Claude", M["Claude"][0])]
    eq(offer(base + many("Claude", 5)), yes); eq(offer(base + many("Claude", 4)), [], "4건"); eq(offer(base[:4] + many("Claude", 9)), [], "지금 모델이 4건")
    eq(offer(base + many("Claude", 5, tokens=2000)), [], "같은 비용"); eq(offer(base + many("Claude", 5, tokens=3000)), [], "더 비쌈"); eq(offer(base + many("Claude", 6, 1, 100)), [], "싸지만 통과율이 낮음")
    eq(offer(many("Codex", 6, 1, 2000) + many("Claude", 12, 2)), yes, "통과율이 같음"); eq(offer(many("Codex", 5, 5) + many("Claude", 5, 4, 90000)), yes, "지금 모델은 통과가 없음"); eq(offer(many("Codex", 5, 5) + many("Claude", 5, 5)), [])
    eq(offer(base + many("Claude", 5, kind="code")), [], "다른 종류"); eq(offer(base + many("Claude", 5, tier="small")), [], "다른 등급"); eq(offer(many("Codex", 5, tokens=2000, tier=None) + many("Claude", 5, tier=None)), [], "모델을 직접 정한 카드")
    eq(offer(base + many("Claude", 4) + [card(at("Claude", ok=False), at("Claude"), at("Claude"))]), [], "다시 맡긴 시도는 5건에 안 듦"); eq(offer(base + many("Claude", 4) + many("Claude", 1, tokens=None)), [], "쓴 양을 아는 것이 4건")
    eq(offer(base + many("Claude", 5) + many("Muse", 5, tokens=500)), [yes[0][:3] + ("Muse", M["Muse"][0])], "가장 싼 쪽 하나만"); eq(offer(base + many("Claude", 5, spec=("claude-opus-5-6", "high"))), [], "지금 표가 쓰지 않는 다른 회사 모델")
    old, haiku = ("claude-sonnet-5-5", "medium"), ("claude-haiku-5-5", "low"); mix = lambda n: many("Claude", 5, tokens=1000) + many("Claude", 5, spec=haiku, tokens=300) + many("Claude", 5, spec=("claude-opus-5-6", "high"), tokens=100) + many("Claude", n, spec=old, tokens=200)
    for n in (5, 6, 9): eq([p[4] for p in offer(mix(n))], ["claude-haiku-5-5"], "단가를 모르는 모델이 몇 건이든 추천이 같음")
    eq(offer(many("Claude", 5) + many("Claude", 5, spec=old, tokens=1)), [], "단가를 모르면 견주지 않음"); use = {"review": {"medium": {"Claude": {"model": old[0], "effort": "medium"}}}}
    eq(offer(many("Claude", 5, spec=old) + many("Claude", 5, tokens=1), use), [], "지금 모델의 단가를 모름"); eq(offer(many("Claude", 5, spec=old) + many("Claude", 5, spec=(old[0], "low"), tokens=500), use), [("review", "medium", "swap", "Claude", old[0])], "같은 모델의 강도끼리는 견줌")
    eq(offer(base + many("Claude", 5, spec=old), use), [("review", "medium", "first", "Claude", old[0])], "다른 회사와는 환산 토큰으로")
    put(b, many("Claude", 5) + many("Claude", 5, spec=old, tokens=1)); assert "견주지 않음: claude-sonnet-5-5" in b.ok("route"); b.no("claude_input_usd", "route", "--propose", "T-0001"); table(b, {"claude_input_usd": {old[0]: 2}}); assert "→ claude-sonnet-5-5" in b.ok("route").lower().replace("sonnet 5.5", "claude-sonnet-5-5"), b.ok("route")
    luna = ("gpt-6-luna", "low"); opus = ("claude-opus-5-6", "high"); swap = [("review", "medium", "swap", "Codex", "gpt-6-luna")]
    eq(offer(base + many("Codex", 5, spec=luna)), swap); eq(offer(base + many("Codex", 5, spec=luna, tokens=2500)), [])
    eq(offer(many("Claude", 5, tokens=2000) + many("Claude", 5, spec=opus, tokens=1100)), [], "토큰은 적지만 단가가 두 배"); eq(offer(many("Claude", 5, tokens=2000) + many("Claude", 5, spec=opus, tokens=900))[0][2:], ("swap", "Claude", "claude-opus-5-6"))
    eq(offer(base + many("Codex", 5, spec=luna, tokens=500) + many("Claude", 5)), swap, "모델을 바꾸면 Codex 가 더 싸므로 차례는 그대로"); eq(offer(base + many("Codex", 5, spec=luna, tokens=1500) + many("Claude", 5)), swap + yes)
    eq(offer(base + many("Claude", 5), {"review": {"medium": {"first": "Claude"}}}), [], "이미 바꿈"); eq(offer(many("Codex", 5, tokens=500) + many("Claude", 5), {"review": {"medium": {"first": "Claude"}}}), [("review", "medium", "first", "Codex", M["Codex"][0])], "되돌리는 제안")
    lied = [card(at("Claude", tokens=100)) for _ in range(5)]; bad = dict(card(at("Codex", of=1, verdict="mismatch")), verify="C1", of=1)
    t = task(*lied, *base, bad); t["cards"][-1]["kind"] = None; eq(record.proposals(routing.load(), record.stats(record.rows([t]))), [], "'완료' 라고 했지만 검증에서 틀린 것은 통과가 아님")

def t_ask(b):
    """승인 전에는 표가 그대로, 승인 뒤 apply 로만 바뀜. 조건 미달 · 겹친 요청 · 표가 바뀐 뒤는 거절"""
    b.no("제안할 변경이 없습니다", "route", "--propose", "T-0001"); eq((b.task().get("approvals") or [], b.task()["status"]), ([], b.task()["status"]))
    table(b, {"budgets": {"small": 400000}, "kinds": {"review": {"medium": {"Codex": {"model": M["Codex"][0], "effort": "medium"}}, "small": {"first": "Muse"}}}}); was = table(b)
    put(b, many("Codex", 4, tokens=2000) + many("Claude", 5)); b.no("5건 이상이어야", "route", "--propose", "T-0001"); eq(len(b.task().get("approvals") or []), 0)
    b.ok("new", "둘째 작업"); b.ok("new", "Second task in English only please"); put(b, many("Codex", 5, tokens=2000) + many("Claude", 5)); o = b.ok("route", "--stats"); assert "변경 제안: 리뷰 · medium" in o and "50% 싸면서" in o and "--propose" in o, o
    b.ok("route", "--propose", "T-0001"); ap = b.task()["approvals"][0]; eq((ap["status"], ap["kind"], ap["routing"]["patch"]), ("pending", "general", {"kinds": {"review": {"medium": {"first": "Claude"}}}})); eq((table(b), b.task()["status"]), (was, "awaiting_approval"))
    for w in ("5/5 (100%)", "| 0건 |", '"first": "Claude"', "2.0k", "1.0k", "검증하지 않은 통과"): assert w in ap["description"], (w, ap["description"])
    b.no("이미 결정을 기다립니다", "route", "--propose", "T-0002"); b.no("승인되지 않은", "apply", "T-0001", "A-1"); eq(table(b), was); assert "결정을 기다림 (T-0001 A-1)" in b.ok("route") and "사용자에게 묻기" not in b.ok("route")
    b.ok("decide", "T-0001", "A-1", "reject"); b.no("승인되지 않은", "apply", "T-0001", "A-1"); eq(table(b), was); assert "받아들이지 않음" in b.ok("route"); b.no("--again", "route", "--propose", "T-0003"); b.no("--propose 와", "route", "--again")
    b.ok("route", "--propose", "T-0003", "--again"); ap = b.task(3)["approvals"][0]; assert not any("가" <= ch <= "힣" for ch in ap["title"] + ap["description"]), ap; assert "earlier rejected: T-0001 A-1" in ap["description"], ap
    b.ok("decide", "T-0003", "A-1", "approve"); b.no("이미 승인됐습니다", "route", "--propose", "T-0002"); assert "→ devtrack apply T-0003 A-1" in b.ok("inbox"); assert "이렇게 바뀔 예정" in b.ok("apply", "T-0003", "A-1", "--dry-run"); eq(table(b), was)
    table(b, dict(was, tiers={"medium": {"Claude": {"model": "claude-opus-5-6"}}})); b.no("바뀌었습니다", "apply", "T-0003", "A-1"); table(b, dict(was, order=["Muse", "Codex", "Claude"])); b.no("바뀌었습니다", "apply", "T-0003", "A-1")
    was = dict(was, budgets={"small": 500000}); table(b, was); b.ok("apply", "T-0003", "A-1")  # 상관없는 칸이 바뀐 것은 괜찮다
    want = json.loads(json.dumps(was)); want["kinds"]["review"]["medium"]["first"] = "Claude"; eq(table(b), want, "다른 칸은 그대로"); b.no("이미 적용", "apply", "T-0003", "A-1"); assert "apply" not in b.ok("inbox", "--task", "T-0003"); assert "Routing change applied" in b.task(3)["log"][-1]["message"]
    put(b, []); o = b.give("ok", "--kind", "review", to="auto"); assert "먼저 맡기기로" in o, o; eq(b.end()[0]["agent"], "Claude"); b.give("ok", "--kind", "review", to="auto"); eq(b.end("C2")[0]["agent"], "Claude", "덜 맡은 쪽보다 앞섬"); b.give("ok", "--kind", "code", to="auto"); eq(b.end("C3")[0]["agent"], "Codex", "다른 종류는 그대로")
    b.give("ok", "--kind", "review", "--tier", "large", to="auto"); assert "먼저 맡기기로" not in b.ok("cards", "T-0001"); eq(b.end("C4")[0]["agent"] == "Claude", False); b.give("ok", "--kind", "review", "--avoid", "Claude", to="auto"); assert b.end("C5")[0]["agent"] != "Claude"; assert "리뷰 · medium 카드만: 먼저 Claude" in b.ok("tiers")

def t_slots(b):
    """종류 · 등급마다 승인 요청 하나. 하나만 승인해도 적용되고, 하나를 적용한 뒤에도 다른 하나를 적용할 수 있음. --force"""
    luna = ("gpt-6-luna", "low"); cs = many("Codex", 5, tokens=2000) + many("Codex", 5, spec=luna, tokens=1500) + many("Claude", 5) + many("Codex", 5, tokens=2000, kind="code") + many("Muse", 5, kind="code")
    put(b, cs); b.ok("new", "물을 작업"); o = b.ok("route", "--propose", "T-0002"); ids = [x for x in o.split() if x in ("A-1", "A-2", "A-3")]; A = b.task(2)["approvals"]; eq(len(A), 2, o)
    eq([a["routing"]["patch"]["kinds"] for a in A], [{"code": {"medium": {"first": "Muse"}}}, {"review": {"medium": {"Codex": {"model": "gpt-6-luna", "effort": "low"}, "first": "Claude"}}}]); assert "외 1건" in A[1]["title"] and A[1]["description"].count("###") == 2
    b.ok("decide", "T-0002", "A-1", "reject"); b.ok("decide", "T-0002", "A-2", "approve"); b.ok("apply", "T-0002", "A-2"); eq(table(b), {"kinds": A[1]["routing"]["patch"]["kinds"]}); b.no("승인되지 않은", "apply", "T-0002", "A-1")
    b.no("받아들이지 않은", "route", "--propose", "T-0002"); b.ok("route", "--propose", "T-0002", "--again", "--kind", "code"); b.no("제안할 변경이", "route", "--propose", "T-0002", "--kind", "writing"); b.ok("decide", "T-0002", "A-3", "approve")
    d = table(b); d["kinds"]["code"] = {"medium": {"first": "Claude"}}; table(b, d); b.no("바뀌었습니다", "apply", "T-0002", "A-3"); b.ok("apply", "T-0002", "A-3", "--force"); d["kinds"]["code"]["medium"]["first"] = "Muse"; eq(table(b), d)

def t_cell(b):
    """종류별 칸의 모델이 그 종류의 카드에만. 잘못된 칸은 부르기 전에 오류"""
    table(b, {"kinds": {"code": {"small": {"Codex": {"model": "gpt-6.2-sol", "effort": "low"}}}, "verify": {"medium": {"first": "Muse"}}}}); spec = lambda c: (c["model"], c["effort"])
    b.give("ok", "--tier", "small", "--kind", "code"); b.give("ok", "--tier", "small", "--kind", "review"); eq([spec(c) for c in b.end("C1", "C2")], [("gpt-6.2-sol", "low"), ("gpt-6-luna", "low")])
    b.ok("delegate", "T-0001", "--retry", "C2", "--kind", "code", "--tier", "small"); eq(spec(b.end("C2")[0]), ("gpt-6.2-sol", "low")); b.ok("delegate", "T-0001", "--verify", "C1", "--goal", "MODE=vline1p", "--done-when", "x"); eq(b.end("C3")[0]["agent"], "Muse")
    for bad, w in (({"엉뚱": {}}, "모르는 칸 'kinds.엉뚱'"), ({"code": {"huge": {}}}, "모르는 칸 'kinds.code.huge'"), ({"code": {"small": {"Gemini": {}}}}, "모르는 칸"), ({"code": {"small": {"first": "Gemini"}}}, "first"), ({"code": {"small": {"Codex": {"model": "x"}}}}, "이름"),
                   ({"code": {"small": {"Codex": {"model": "gpt-6-luna", "effort": "default"}}}}, "default"), ({"code": 3}, "여야"), ({"code": {"small": []}}, "여야"), (3, "kinds")):
        table(b, {"kinds": bad}); b.no(w, "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.no(w, "route")
    table(b, {"kinds": {}}); r = lambda *a: routing.record([task(card(*a))], "medium"); eq(r(*[at("Claude", False, err="inputs_moved")] * 6), {}, "입력이 바뀐 검증은 실적이 아님")

def t_base(b):
    """근거와 적용할 때 견주는 값이 같은 표에서: 계산 → 등록 사이에 표가 바뀌면 거절, 견준 단가가 바뀌어도 거절 (R1)"""
    luna = ("gpt-6-luna", "low"); opus = ("claude-opus-5-6", "high"); root = os.path.join(b.dir, "data")
    def work(): T = routing.load(root); return (T,) + record.by_slot(record.proposals(T, record.stats(rows(b))))[0]
    def refused(got, over):
        table(b, over); n = len(b.task().get("approvals") or [])
        try: b.store.request_routing("T-0001", *got)
        except Exception as e: assert "사이 선택표" in str(e) and "run it again" in e.en, e
        else: raise AssertionError("받아들임: {}".format(over))
        eq(len(b.task().get("approvals") or []), n)
    put(b, many("Codex", 5, tokens=2000) + many("Codex", 5, spec=luna)); got = work(); refused(got, {"kinds": {"review": {"medium": {"Codex": {"model": "gpt-6.2-sol", "effort": "high"}}}}}); refused(got, {"kinds": {"review": {"medium": {"first": "Muse"}}}})
    table(b, {"budgets": {"small": 1}, "kinds": {"code": {"medium": {"first": "Muse"}}}}); eq(b.store.request_routing("T-0001", *got)["routing"]["base"]["usd"], {}, "상관없는 칸은 괜찮고, 단가로 견주지 않았으면 적지 않음")
    put(b, many("Claude", 5, tokens=2000) + many("Claude", 5, spec=opus, tokens=900)); table(b, {}); got = work(); refused(got, {"claude_input_usd": {opus[0]: 20}}); table(b, {}); eq(b.store.request_routing("T-0001", *got)["routing"]["base"]["usd"], {M["Claude"][0]: 2, opus[0]: 4})
    b.ok("decide", "T-0001", "A-2", "approve"); table(b, {"claude_input_usd": {opus[0]: 20}}); b.no("단가가 바뀌었습니다", "apply", "T-0001", "A-2"); eq(table(b), {"claude_input_usd": {opus[0]: 20}}); table(b, {"claude_input_usd": {"claude-haiku-5-5": 3}}); b.ok("apply", "T-0001", "A-2")

def t_stale(b):
    """승인된 뒤 표가 바뀌어 적용할 수 없게 된 요청은 새 요청을 막지 않고 기록은 남음. 같은 변경을 다시 물은 뒤에는 앞 승인을 쓸 수 없음 (R2)"""
    muse = lambda m: {"kinds": {"review": {"medium": {"Muse": {"model": m, "effort": "medium"}}}}}; put(b, many("Codex", 5, tokens=2000) + many("Claude", 5)); b.ok("new", "둘째 작업")
    b.ok("route", "--propose", "T-0001"); b.ok("decide", "T-0001", "A-1", "approve"); b.no("이미 승인됐습니다", "route", "--propose", "T-0002"); a1 = b.task()["approvals"][0]
    table(b, muse("muse-ember-1.0")); b.no("바뀌었습니다", "apply", "T-0001", "A-1"); o = b.ok("route"); assert "승인됐지만 그 뒤" in o and "사용자에게 묻기" in o, o
    b.ok("route", "--propose", "T-0002"); a2 = b.task(2)["approvals"][0]; assert "전에 승인: T-0001 A-1 (그 뒤 선택표가 바뀌어" in a2["description"], a2["description"]; eq(a2["routing"]["patch"], a1["routing"]["patch"]); eq(b.task()["approvals"][0], a1, "앞 요청의 근거 · 결정은 그대로")
    b.no("이미 결정을 기다립니다", "route", "--propose", "T-0001"); table(b, {}); b.no("뒤에 다시 물었습니다: T-0002 A-1", "apply", "T-0001", "A-1"); b.no("뒤에 다시", "apply", "T-0001", "A-1", "--force")
    o = b.ok("route"); assert "승인돼도 적용할 수 없음" in o and "사용자에게 묻기" not in o, o; b.no("withdraw T-0002 A-1", "route", "--propose", "T-0002"); b.ok("withdraw", "T-0002", "A-1"); b.no("이미 승인됐습니다", "route", "--propose", "T-0002")
    table(b, muse("muse-ember-1.0")); b.ok("route", "--propose", "T-0002"); b.ok("decide", "T-0002", "A-2", "reject"); b.no("받아들이지 않은", "route", "--propose", "T-0002"); table(b, {}); b.no("뒤에 다시", "apply", "T-0001", "A-1")  # 나중의 거절이 앞선다
    b.ok("route", "--propose", "T-0002", "--again"); b.ok("decide", "T-0002", "A-3", "approve"); b.ok("apply", "T-0002", "A-3"); eq(table(b), {"kinds": a1["routing"]["patch"]["kinds"]}); b.no("뒤에 다시", "apply", "T-0001", "A-1"); table(b, {}); b.ok("route", "--propose", "T-0001")  # 적용한 것을 사용자가 되돌렸으면 새 일

def t_old(b):
    """시도마다 판정을 적기 전에 끝난 검증 카드를 다시 돌려도(중지 · 대기만) 앞 판정이 남음 (R3)"""
    open(os.path.join(b.dir, "in.txt"), "w").write("1\n2\n39\n"); seen = lambda: [(r["n"], r["passed"], r["verdict"]) for r in rows(b) if r["card"] == "C1"]
    b.give("sumbad", "--inputs", "in.txt", "--done-when", "total.txt = in.txt 의 합", "--write", "folder", "--kind", "analysis"); b.end(); b.ok("delegate", "T-0001", "--verify", "C1", "--goal", "MODE=recheck,hang"); b.end("C2")
    def strip():
        with b.store.edit("T-0001") as t:
            for k in ("of", "verdict"): cards.find_card(t, "C2")["attempts"][0].pop(k)
    strip(); eq(seen(), [(1, False, "mismatch")]); b.ok("delegate", "T-0001", "--retry", "C2"); b.until(lambda: b.got("C2", 2)); eq(seen(), [(1, False, "mismatch")], "도는 동안"); b.ok("cards", "T-0001", "C2", "--stop"); b.end("C2")
    eq([(a["of"], a.get("verdict")) for a in b.card("C2")["attempts"]], [(1, "mismatch"), (1, None)]); eq(seen(), [(1, False, "mismatch")], "중지한 뒤"); eq(b.card("C2")["verdict"], None)
    keep = lambda a, **c: b.store._keep_verdict(dict({"verify": "C1", "of": 1, "verdict": "pass", "attempts": [a]}, **c)) or a
    eq(keep(at("Claude", of=1, verdict=None))["verdict"], None, "적힌 '판정 없음' 은 그대로"); eq(keep(at("Claude", of=2, verdict="mismatch"))["of"], 2); a = keep(at("Claude", status="lost")); eq((a["of"], "verdict" in a), (1, False), "끊긴 시도에는 판정을 만들지 않음"); assert "of" not in keep(at(), verify=None)
    with b.store.edit("T-0001") as t: c = cards.find_card(t, "C2"); c["attempts"][1:] = []; c.update(status="done", verdict="mismatch", of=1)
    strip(); b.idle(); b.store.retry_card("T-0001", "C2", {"budget": 1000}, defer=True); eq((b.card("C2")["status"], len(b.card("C2")["attempts"])), ("queued", 1)); eq(seen(), [(1, False, "mismatch")], "대기만"); b.store.stop_card("T-0001", "C2"); eq(seen(), [(1, False, "mismatch")])

def t_plain(b):
    """종류별 칸은 등급이 있는 카드에만: 모델 · 강도만 직접 정한 카드의 나머지는 기본 표에서 (R4)"""
    table(b, {"kinds": {"review": {"medium": {"first": "Muse", "Codex": {"model": "gpt-6-luna", "effort": "low"}, "Claude": {"model": "claude-haiku-5-5", "effort": "low"}}}}}); spec = lambda c: (c["tier"], c["model"], c["effort"]); K = ("--kind", "review")
    b.give("ok", *K); b.give("ok", "--effort", "high", *K); b.give("ok", "--model", "gpt-6.2-sol", *K); eq([spec(c) for c in b.end("C1", "C2", "C3")], [("medium", "gpt-6-luna", "low"), (None, "gpt-6.2-sol", "high"), (None, "gpt-6.2-sol", "medium")])
    b.ok("delegate", "T-0001", "--retry", "C2", "--to", "Claude"); eq(spec(b.end("C2")[0]), (None,) + M["Claude"]); b.ok("delegate", "T-0001", "--retry", "C1", "--to", "Claude", "--effort", "high"); eq(spec(b.end("C1")[0]), (None, M["Claude"][0], "high"))
    o = b.ok("delegate", "T-0001", "--retry", "C3", "--to", "auto"); assert "먼저 맡기기로" not in o, o; b.end("C3"); o = b.ok("delegate", "T-0001", "--retry", "C3", "--to", "auto", "--tier", "medium"); assert "먼저 맡기기로" in o, o; eq(b.end("C3")[0]["agent"], "Muse")
    b.ok("delegate", "T-0001", "--retry", "C1", "--to", "Codex", "--tier", "medium"); eq(spec(b.end("C1")[0]), ("medium", "gpt-6-luna", "low"))

def t_order(b):
    """다른 작업에 같은 초에(또는 시계가 뒤처진 컴퓨터에서) 다시 물어도 나중에 등록한 요청의 결정이 유효 (R2)"""
    muse = {"kinds": {"review": {"medium": {"Muse": {"model": "muse-ember-1.0", "effort": "medium"}}}}}; b.ok("new", "둘째 작업"); b.ok("new", "셋째 작업"); put(b, many("Codex", 5, tokens=2000) + many("Claude", 5))
    b.ok("route", "--propose", "T-0003"); b.ok("decide", "T-0003", "A-1", "approve"); table(b, muse); b.ok("route", "--propose", "T-0001"); b.ok("decide", "T-0001", "A-1", "reject"); table(b, {})
    eq([b.task(n)["approvals"][0]["routing"]["seq"] for n in (3, 1)], [1, 2]); when = b.task(3)["approvals"][0]["created_at"]
    for other in (when, "2020-01-01T00:00:00-05:00"):
        with b.store.edit("T-0001") as t: t["approvals"][0]["created_at"] = other
        for more in ((), ("--dry-run",), ("--force",)): b.no("뒤에 다시 물었습니다: T-0001 A-1", "apply", "T-0003", "A-1", *more)
        assert "받아들이지 않음 — 다시 묻지 않음 (T-0001 A-1)" in b.ok("route"); b.no("T-0001 A-1", "route", "--propose", "T-0002")
    eq(table(b), {}); b.ok("route", "--propose", "T-0002", "--again"); eq(b.task(2)["approvals"][0]["routing"]["seq"], 3); b.ok("decide", "T-0002", "A-1", "approve"); b.no("T-0002 A-1", "apply", "T-0003", "A-1"); b.ok("apply", "T-0002", "A-1")

def t_undo(b):
    """되돌리는 방법은 적용 직전의 파일에서: 요청 · 승인 뒤에 적은 칸도(기본값과 같아도) 돌려놓고, 이번에 생긴 칸만 지움 — 기록에 남은 대로 하면 원래 표 (R5)"""
    luna = ("gpt-6-luna", "low"); cell = lambda ai, m, e: {"kinds": {"review": {"medium": {ai: {"model": m, "effort": e}}}}}; same = cell("Codex", *M["Codex"]); b.ok("new", "Another task written in English")
    def back(n):  # 진행 기록의 안내를 그대로 따라 한 표
        d, now_ = b.task(n)["log"][-1]["detail"], table(b)
        for x in d.split("\n"):
            if not x.startswith("- `"): continue
            name, rest = x[3:].split("`", 1); at_ = now_; path = name.split(".")
            for k in path[:-1]: at_ = at_[k]
            if "`" in rest: at_[path[-1]] = json.loads(rest.split("`")[1])
            else: at_.pop(path[-1])
        return d, now_
    def go(n, asked, then, *force, spec=M["Codex"]):
        table(b, asked); put(b, many("Codex", 5, spec=spec, tokens=3000) + many("Codex", 5, spec=luna, tokens=2000)); b.ok("route", "--propose", "T-000%d" % n, "--again"); a = b.task(n)["approvals"][-1]; b.ok("decide", "T-000%d" % n, a["id"], "approve")
        table(b, then); dry = b.ok("apply", "T-000%d" % n, a["id"], "--dry-run", *force); eq(table(b), then); o = b.ok("apply", "T-000%d" % n, a["id"], *force); d, got = back(n); assert d.split("\n\n")[1] in o and d.split("\n\n")[1] in dry, (d, o, dry); return a["description"], d, got
    text, d, got = go(1, {}, same); eq(got, same, "승인 뒤 기본값과 같은 값을 적었으면 그 값으로"); assert "바꾸기 전의 값" in d and "지움" not in d, d; assert "진행 기록에 남깁니다" in text and "바꾸기 전" not in text and "지움" not in text, text
    text, d, got = go(1, same, {"kinds": {"review": {"medium": {}}}}); eq(got, {"kinds": {"review": {"medium": {}}}}, "승인 뒤 지웠으면 다시 지움"); assert "처음 생긴 칸이므로 지움" in d, d
    text, d, got = go(1, {}, cell("Codex", "gpt-6.2-sol", "high"), "--force"); eq(got, cell("Codex", "gpt-6.2-sol", "high"), "--force 로 더해도 바로 전의 값")
    low = cell("Codex", "gpt-6.2-sol", "low"); low["kinds"]["review"]["medium"]["Muse"] = {"model": M["Muse"][0], "effort": "low"}; text, d, got = go(2, low, low, spec=("gpt-6.2-sol", "low")); eq(got, low, "상관없는 칸은 그대로"); assert "set it back to `" in d and "Muse" not in d and "activity log" in text and not any("가" <= ch <= "힣" for ch in text + d), (text, d)
    table(b, low); put(b, many("Codex", 5, spec=("gpt-6.2-sol", "low"), tokens=3000) + many("Codex", 5, spec=luna, tokens=2000) + many("Claude", 5)); b.ok("route", "--propose", "T-0001"); a = b.task()["approvals"][-1]["id"]; b.ok("decide", "T-0001", a, "approve"); b.ok("apply", "T-0001", a); d, got = back(1); eq(got, low, "값을 고치는 칸과 새 칸이 함께"); assert "바꾸기 전의 값" in d and "`kinds.review.medium.first`: 이번에 처음" in d, d

def t_gone(b):
    """거절이 적힌 작업을 지워도 앞 승인은 되살아나지 않고(--force 도) 다시 묻지 않음. 정하거나 적용할 수 없게 된 요청은 새 요청을 막지 않음 (R6)"""
    muse = {"kinds": {"review": {"medium": {"Muse": {"model": "muse-ember-1.0", "effort": "medium"}}}}}; put(b, many("Codex", 5, tokens=2000) + many("Claude", 5)); [b.ok("new", "작업 %d" % n) for n in range(2, 8)]
    seqs = lambda: [ap["routing"]["seq"] for t in b.store.routing_tasks() for ap in t.get("approvals") or []]; kill = lambda n: b.ok("delete", "T-000%d" % n, "--yes"); left = lambda n: [d for d in b.store.deleted_tasks() if d["id"] == "T-000%d" % n][0].get("routing")
    b.ok("route", "--propose", "T-0001"); b.ok("decide", "T-0001", "A-1", "approve"); table(b, muse); b.ok("route", "--propose", "T-0002"); b.ok("decide", "T-0002", "A-1", "reject"); table(b, {}); b.no("뒤에 다시 물었습니다: T-0002 A-1 —", "apply", "T-0001", "A-1")
    real = b.store.task_dir
    def cut(tid): raise OSError(5, "EIO")
    b.store.task_dir = cut  # 폴더를 지우다 끊김: 결정은 이미 남았고, 남은 작업의 것을 두 번 세지 않음
    try: b.store.delete_task("T-0002")
    except OSError: pass
    else: raise AssertionError("끊기지 않음")
    b.store.task_dir = real; eq((left(2)[0]["status"], sorted(seqs())), ("rejected", [1, 2])); b.no("T-0002 A-1 —", "apply", "T-0001", "A-1")
    kill(2); eq((sorted(seqs()), set(left(2)[0])), ([1, 2], {"id", "status", "routing", "deleted"})); assert not os.path.exists(real("T-0002"))
    for more in ((), ("--dry-run",), ("--force",)): b.no("T-0002 A-1 (삭제된 작업)", "apply", "T-0001", "A-1", *more)
    b.no("받아들이지 않은 변경입니다: T-0002 A-1 (삭제된 작업)", "route", "--propose", "T-0003"); o = b.ok("route"); assert "다시 묻지 않음 (T-0002 A-1 (삭제된 작업))" in o and "사용자에게 묻기" not in o, o; b.ok("inbox", "--all-agents", "--ack"); b.no("삭제된 작업", "apply", "T-0001", "A-1"); eq(table(b), {})
    b.ok("route", "--propose", "T-0003", "--again"); a = b.task(3)["approvals"][0]; assert "T-0002 A-1 (삭제된 작업)" in a["description"], a["description"]; eq(a["routing"]["seq"], 3); kill(3); eq(left(3)[0]["status"], "withdrawn", "결정 전에 지움")
    b.no("T-0002 A-1", "route", "--propose", "T-0004"); b.ok("route", "--propose", "T-0004", "--again"); eq(b.task(4)["approvals"][0]["routing"]["seq"], 4); b.ok("decide", "T-0004", "A-1", "approve"); kill(4); eq(left(4)[0]["status"], "withdrawn", "승인만 되고 지움"); b.no("T-0002 A-1", "apply", "T-0001", "A-1")
    b.ok("route", "--propose", "T-0005", "--again"); b.ok("decide", "T-0005", "A-1", "approve"); b.ok("apply", "T-0005", "A-1"); kill(5); eq((left(5)[0]["status"], "applied" in left(5)[0]["routing"]), ("approved", True)); table(b, {})
    b.no("T-0005 A-1 (삭제된 작업)", "apply", "T-0001", "A-1"); b.ok("route", "--propose", "T-0006"); eq(b.task(6)["approvals"][0]["routing"]["seq"], 6)  # 적용까지 끝난 일은 새로 물을 수 있음
    b.ok("decide", "T-0006", "A-1", "approve")
    with b.store.edit("T-0006") as t: t["approvals"][0]["routing"]["applying"] = {"at": now(), "by": "x", "was": {"kinds": {}}}
    kill(6); eq([k in left(6)[0]["routing"] for k in ("applied", "applying")], [True, False]); b.no("T-0006 A-1", "apply", "T-0001", "A-1"); kill(7); eq(left(7), None, "선택표를 묻지 않은 작업"); eq(sorted(seqs()), [1, 2, 3, 4, 5, 6])

def t_half(b):
    """적용 도중 저장하지 못하고 끊겨도 다시 실행하면 마무리되고, 되돌리는 방법은 원래 값 (R7)"""
    luna = ("gpt-6-luna", "low"); was = {"kinds": {"review": {"medium": {"Codex": {"model": M["Codex"][0], "effort": M["Codex"][1]}}}}}; new = {"model": luna[0], "effort": luna[1]}; review = lambda T: T["kinds"]["review"]["medium"]
    put(b, many("Codex", 5, tokens=3000) + many("Codex", 5, spec=luna, tokens=2000) + many("Claude", 5)); real = b.store._write_json; n = [0]
    def cut(at_, tid="T-0001"):  # 적용하는 동안 at_ 번째 쓰기(작업 · 선택표만 셈)가 실패
        seen = []
        def write(path, obj, *a, **k):
            name = os.path.basename(path)
            if name in ("task.json", "routing.json"):
                seen.append(name)
                if len(seen) == at_: raise OSError(28, "No space left on device")
            return real(path, obj, *a, **k)
        b.store._write_json = write
        try: b.store.apply_approval(tid, aid)
        except OSError: pass
        else: raise AssertionError("끊기지 않음")
        finally: b.store._write_json = real
        return seen
    def ask_(start):
        table(b, start); b.ok("route", "--propose", "T-0001", "--again"); a = b.task()["approvals"][-1]["id"]; b.ok("decide", "T-0001", a, "approve"); return a
    info = lambda: b.task()["approvals"][-1]["routing"]; detail = lambda: b.task()["log"][-1]["detail"]; good = lambda d: "바꾸기 전의 값 `{}`".format(json.dumps(review(was)["Codex"], sort_keys=True)) in d and "`kinds.review.medium.first`: 이번에 처음" in d
    aid = ask_(was); eq(cut(1), ["task.json"]); eq((table(b), "applying" in info()), (was, False), "이전 값을 못 적으면 선택표를 건드리지 않음")
    eq(cut(2), ["task.json", "routing.json"]); eq((table(b), info()["applying"]["was"], "applied" in info()), (was, was, False), "선택표를 못 씀"); eq(len([e for e in b.task()["log"] if "선택표 변경 적용" in e["message"]]), 0)
    eq(cut(3), ["task.json", "routing.json", "task.json"]); done = table(b); eq((review(done), info()["applying"]["was"], "applied" in info()), ({"Codex": new, "first": "Claude"}, was, False), "선택표는 썼고 적용 표시를 못 남김")
    o = b.ok("apply", "T-0001", aid, "--dry-run"); assert good(o), o; assert "applying" in info(); eq(cut(1), ["task.json"], "마무리는 저장 한 번"); o = b.ok("apply", "T-0001", aid); assert good(o) and good(detail()), (o, detail())
    eq((table(b), "applying" in info(), info()["applied"]["by"]), (done, False, info()["applied"]["by"])); b.no("이미 적용", "apply", "T-0001", aid)
    aid = ask_(was); cut(3); other = json.loads(json.dumps(table(b))); other["budgets"] = {"small": 1}; table(b, other); b.ok("apply", "T-0001", aid); eq(table(b), other, "그사이 다른 칸을 고쳤으면 그대로"); assert good(detail()), detail()
    aid = ask_(was); cut(3); mine = json.loads(json.dumps(table(b))); review(mine)["first"] = "Muse"; table(b, mine); b.no("바뀌었습니다", "apply", "T-0001", aid); eq(table(b), mine, "바뀌는 칸을 그사이 고쳤으면 다시 물음")
    b.ok("apply", "T-0001", aid, "--force"); eq(review(table(b)), {"Codex": new, "first": "Claude"}); d = detail(); assert json.dumps(review(was)["Codex"], sort_keys=True) in d and '`"Muse"`' in d and "처음 생긴" not in d, d  # 그때 쓴 칸은 원래 값, 사용자가 고친 칸은 고친 값
    aid = ask_(was); cut(2); table(b, {}); o = b.ok("apply", "T-0001", aid); assert "바꾸기 전의 값" not in o and "처음 생긴" in o, o  # 쓰기 전에 끊긴 뒤 값이 지워졌으면(실제로 쓰이는 값은 같음) 지금 파일 기준

if __name__ == "__main__":
    names = sys.argv[1:] or [k[2:] for k in list(globals()) if k.startswith("t_")]
    def one(n):
        b = Box()
        try: globals()["t_" + n](b); return n, None
        except Exception: return n, traceback.format_exc()
        finally: b.close()
    with ThreadPoolExecutor(8) as ex: res = list(ex.map(one, names))
    for n, e in res: print("{} {}{}".format("ok  " if not e else "FAIL", n, "\n" + e if e else ""))
    bad = [n for n, e in res if e]; print("{}개 중 실패 {}".format(len(res), bad)); sys.exit(bool(bad))
