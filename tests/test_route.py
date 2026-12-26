"""선택표 · 올림 규칙 · 예산 시험 (가짜 CLI). python3 test_route.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq, PY, HERE
from devtrack import aicli, routing, cards
from devtrack.store import now
spec = lambda c: (c["agent"], c["tier"], c["model"], c["effort"])
def table(b, data): open(os.path.join(b.dir, "data", "routing.json"), "w").write(data if isinstance(data, str) else json.dumps(data))

def t_table(b):
    """--tier 가 표대로, 표를 고치면 바로 반영, 잘못된 표는 부르기 전에 오류"""
    b.give("ok", "--tier", "small"); eq(spec(b.end()[0]), ("Codex", "small", "gpt-6-luna", "low"))
    table(b, {"tiers": {"small": {"Codex": {"model": "gpt-5.6-luna", "effort": "medium"}}}, "budgets": {"small": 400000}, "minutes": {"small": 7}})
    b.give("ok", "--tier", "small"); c = b.end("C2")[0]; eq(spec(c), ("Codex", "small", "gpt-5.6-luna", "medium")); eq((c["budget"], c["minutes"]), (400000, 7))
    a = b.got("C2")["argv"]; eq(a[a.index("-m") + 1], "gpt-5.6-luna"); assert "gpt-5.6-luna" in b.ok("tiers") and "claude-haiku-5-5" in b.ok("tiers")
    eq(b.card("C1")["model"], "gpt-6-luna", "맡긴 카드는 그대로")
    for bad, word in (("{", "JSON"), ({"tier": {}}, "모르는 칸"), ({"tiers": {"small": {"Codex": {"model": ""}}}}, "이름"), ({"tiers": {"small": {"Codex": {"effort": "슈퍼"}}}}, "tiers.small.Codex"),
                      ({"budgets": {"small": -1}}, "budgets.small"), ({"budgets": {"small": True}}, "budgets.small"), ({"minutes": {"large": 9999}}, "1440"), ({"order": ["Gemini"]}, "order"), ({"enforce": "no"}, "enforce"), ({"tiers": 3}, "tiers")):
        table(b, bad); b.no(word, "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.no(word, "ask", "T-0001", "--to", "Codex", "-q", "x")
    eq(len(b.task()["cards"]), 2)

def t_up(b):
    """올림: 같은 AI 한 등급 위 → 다른 AI 같은 등급 → 감독에게. 예산 · 시간은 새 등급 값, 직접 정한 값은 그대로"""
    b.give("incomplete", "--tier", "small", "--minutes", "3"); b.end(); want = [("Codex", "medium", "gpt-6.2-sol", "medium"), ("Claude", "medium", "claude-sonnet-5-6", "medium")]
    for w in want:
        assert "고른 까닭" in b.ok("delegate", "T-0001", "--retry", "C1", "--up"); c = b.end()[0]; eq(spec(c), w); eq((c["budget"], c["minutes"]), (1500000, 3))
    b.no("올림 규칙을 다 썼습니다", "delegate", "T-0001", "--retry", "C1", "--up"); eq(len(b.card()["attempts"]), 3); eq([a["tier"] for a in b.card()["attempts"]], ["small", "medium", "medium"])
    b.give("incomplete", "--tier", "large"); b.end("C2"); b.ok("delegate", "T-0001", "--retry", "C2", "--up"); eq(spec(b.end("C2")[0])[1], "large"); assert b.card("C2")["agent"] != "Codex"
    b.give("error,ok", "--tier", "small"); eq(b.end("C3")[0]["error"], "limit"); b.ok("delegate", "T-0001", "--retry", "C3", "--up"); c = b.end("C3")[0]; eq((c["tier"], c["raises"], c["status"]), ("small", ["ai"], "done"), "한도면 등급은 그대로"); assert c["agent"] != "Codex"
    b.give("incomplete", "--model", "gpt-6-sol"); b.end("C4"); b.no("직접 정한", "delegate", "T-0001", "--retry", "C4", "--up")
    b.no("--retry 와", "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok", "--up"); b.no("함께 쓸 수 없습니다", "delegate", "T-0001", "--retry", "C1", "--up", "--tier", "large")

def t_auto(b):
    """고르는 순서: 제외 → 한도 → 실적 → 덜 맡은 쪽 → order"""
    for i, ai in enumerate(("Codex", "Claude", "Muse", "Codex")): b.give("ok", "--tier", "small", to="auto"); eq(b.end("C%d" % (i + 1))[0]["agent"], ai)
    b.give("ok", "--tier", "small", "--avoid", "Claude", to="auto"); eq(b.end("C5")[0]["agent"], "Muse", "만든 AI 제외")
    b.no("맡길 수 있는 AI", "delegate", "T-0001", "--to", "auto", "--avoid", "Claude", "Codex", "Muse", "--goal", "x"); b.no("--to auto", "delegate", "T-0001", "--to", "Codex", "--avoid", "Muse", "--goal", "x")
    T = routing.load(); at = lambda ai, st, err=None, tier="small", ts=None: {"agent": ai, "tier": tier, "status": st, "error": err, "ended_at": ts or now()}
    os.environ.update({k: v for k, v in b.env.items() if k in ("DEVTRACK_CLAUDE", "DEVTRACK_CODEX", "DEVTRACK_MUSE")})
    pick = lambda tries, me={}, tier="small": routing.choose(T, [{"cards": [{"attempts": tries}]}], me, tier)[0]
    eq(pick([at("Codex", "failed", "limit")]), "Claude"); eq(pick([at("Codex", "failed", "limit", ts="2026-01-01T00:00:00-05:00")]), "Codex", "오래된 한도")
    eq(pick([at("Codex", "failed", "limit", ts="2026-01-01T00:00:00-05:00"), at("Codex", "done")]), "Codex"); eq(pick([at(a, "failed", "limit") for a in aicli.AIS]), "Codex", "모두 한도면 차례대로")
    good = [at("Muse", "done")] * 5 + [at("Claude", "done")] * 3 + [at("Claude", "failed", "incomplete")] * 2; eq(pick(good + [at("Codex", "failed", "incomplete")] * 5), "Muse", "실적"); eq(pick(good), "Codex", "Codex 실적이 없으면 실적을 안 봄"); eq(pick(good + [at("Codex", "failed", "incomplete")] * 5, tier="large"), "Codex", "다른 등급")

def t_budget(b):
    """작업 예산: 기본은 기록만, 막기를 켜면 카드 예산만큼 미리 빼고 거절 · CLI 상한 옵션"""
    b.no("먼저 정하세요", "budget", "T-0001", "--enforce"); b.ok("budget", "T-0001", "1M"); b.give("costly", "--tier", "small"); eq(b.end()[0]["status"], "over_budget"); assert "--max-budget-usd" not in " ".join(b.got()["argv"])
    o = b.ok("cards", "T-0001"); assert "작업 예산 1.00M · 쓴 것 900.8k" in o and "기록만" in o, o
    assert "주의: 작업 예산을 넘습니다" in b.give("wait", "--tier", "small"); assert "남은 것 -200" in b.ok("budget", "T-0001"), b.ok("budget", "T-0001"); b.go("C2"); b.end("C2")
    b.ok("budget", "T-0001", "1.5M", "--enforce"); b.no("남은 예산보다", "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.no("남은 예산보다", "delegate", "T-0001", "--retry", "C1", "--up"); b.no("남은 예산보다", "delegate", "T-0001", "--to", "Codex", "--goal", "x", "--as-task")
    eq((b.card()["status"], len(b.card()["attempts"]), len(b.task()["cards"]), len(b.store.all_tasks())), ("over_budget", 1, 2, 1), "거절되면 그대로")
    b.give("wait", "--tier", "small", to="Claude"); b.no("남은 예산보다", "delegate", "T-0001", "--to", "Muse", "--goal", "MODE=ok", "--budget", "310k"); a = b.until(lambda: b.got("C3"))["argv"]; eq(a[a.index("--max-budget-usd") + 1], "0.1500")
    b.give("ok", "--tier", "small", "--budget", "150k", to="Muse"); b.go("C3"); b.end("C3", "C4"); a = b.got("C4")["argv"]; eq(a[a.index("--max-model-steps") + 1], "10")
    b.ok("budget", "T-0001", "--record-only"); b.ok("delegate", "T-0001", "--retry", "C4"); b.end("C4"); assert "--max-model-steps" not in b.got("C4", 1)["argv"]
    o = b.ok("usage", "T-0001"); assert "카드별" in o and "C1 (묶음 1)" in o and "(300%)" in o and "시도 2번" in o, o
    b.ok("budget", "T-0001", "--off"); assert "예산 없음" in b.ok("budget", "T-0001"); table(b, {"enforce": True}); b.give("ok", to="Claude"); b.end("C5"); assert "--max-budget-usd" in b.got("C5")["argv"]
    P = os.path.join(HERE, "fixtures"); g = aicli.parse_claude(open(P + "/claude_budget.json").read()); eq(aicli.error_kind(g["error"], g["status"]), "budget_cap"); assert 5000 < g["usage"]["weighted"] < 9000, g
    g = aicli.parse_muse(open(P + "/muse_budget.jsonl").read()); eq(aicli.error_kind(g["error"]), "budget_cap"); assert g["usage"]["weighted"] > 30000

def t_capstop(b):
    """상한에 걸려 멈춘 카드는 '실패' 가 아니라 '예산 초과', 사용량도 남음"""
    exe = b.env["DEVTRACK_CLAUDE"]; open(exe, "w").write("#!/bin/sh\ncat {}\nexit 1\n".format(os.path.join(HERE, "fixtures/claude_budget.json"))); table(b, {"enforce": True})
    b.give("ok", "--tier", "small", to="Claude"); c = b.end()[0]; eq((c["status"], c["error"]), ("over_budget", "budget_cap")); assert cards.used(c) > 5000; assert "예산 상한에 걸려" in b.ok("cards", "T-0001"); eq(len(b.events()), 1)

def t_r1(b):
    """막기: 자문 · 토론 1 · 2회전도 부르기 전에 거절, 도는 동안 몫을 잡고 끝나면 풀림. 기록만이면 그대로"""
    b.ok("council", "T-0001", "--to", "Claude", "Codex", "-q", "1. x"); b.ok("budget", "T-0001", "60k", "--enforce"); n = lambda: len(os.listdir(b.log)); m = n(); a = len(b.task()["asks"])
    if routing.balance(b.task())["left"] > 40000: b.ok("budget", "T-0001", "40k")
    for x in (("ask", "T-0001", "--to", "Codex", "-q", "x"), ("council", "T-0001", "--to", "Codex", "Muse", "-q", "1. x"), ("council", "T-0001", "--round", "2", "--points", "1")): b.no("자문의 예상 몫", *x)
    eq((n(), len(b.task()["asks"])), (m, a), "부르지 않음"); b.ok("budget", "T-0001", "10M"); b.ok("ask", "T-0001", "--to", "Codex", "-q", "x"); eq(b.task()["budget"].get("holds"), {})
    with b.store.hold_budget("T-0001", 2, 60):
        eq(routing.balance(b.task())["held"], 100000); b.ok("budget", "T-0001", "300k"); b.no("남은 예산보다 카드", "delegate", "T-0001", "--to", "Codex", "--tier", "small", "--goal", "MODE=ok")
    eq(routing.balance(b.task())["held"], 0)
    with b.store.edit("T-0001") as t: t["budget"]["holds"] = {"dead": {"n": 9e9, "until": 1}}
    eq(routing.balance(b.task())["held"], 0, "죽은 예약"); b.ok("budget", "T-0001", "1k", "--record-only"); b.ok("ask", "T-0001", "--to", "Codex", "-q", "x")

def t_r2(b):
    for k in ("model", "effort"): table(b, {"tiers": {"small": {"Codex": {k: "default"}}}}); b.no("default 는 안 됨", "delegate", "T-0001", "--to", "Codex", "--tier", "small", "--goal", "x")
    table(b, {}); b.give("ok", "--model", "default", "--effort", "default"); eq(spec(b.end()[0])[2:], ("gpt-6.2-sol", "medium"))

def t_r3(b):
    T = routing.load(); at = lambda ai, st, err=None: {"agent": ai, "tier": "small", "status": st, "error": err, "ended_at": now()}
    r = lambda *a: routing.record([{"cards": [{"attempts": list(a)}]}], "small"); eq(r(*[at("Claude", "over_budget", "budget_cap")] * 6), {}); eq(r(*[at("Claude", "over_budget")] * 5), {"Claude": 1.0})

def t_r4(b):
    """검증 카드의 제외는 다시 돌려도 남음 (한도 · 올림 · --to auto), R7: 회사를 바꾼 뒤에는 더 안 올림"""
    b.give("error,incomplete", "--tier", "small", "--avoid", "Codex", to="auto"); c = b.end()[0]; eq((c["agent"], c["avoid"], c["error"]), ("Claude", ["Codex"], "limit"))
    b.ok("delegate", "T-0001", "--retry", "C1", "--up"); c = b.end()[0]; eq((c["agent"], c["tier"], c["error"]), ("Muse", "small", "incomplete")); b.no("올림 규칙을 다 썼습니다", "delegate", "T-0001", "--retry", "C1", "--up")
    b.ok("delegate", "T-0001", "--retry", "C1", "--to", "auto", "--avoid", "Muse"); c = b.end()[0]; eq((c["agent"], c["avoid"]), ("Claude", ["Codex", "Muse"]), "더 빼도 처음 뺀 AI 는 남음"); b.no("맡길 수 있는 AI", "delegate", "T-0001", "--retry", "C1", "--to", "auto", "--avoid", "Claude")
    b.ok("delegate", "T-0001", "--retry", "C1", "--to", "auto"); assert b.end()[0]["agent"] != "Codex"
    b.give("error", "--tier", "small", "--avoid", "Codex", "Muse", to="auto"); b.end("C2"); b.no("맡길 수 있는 AI", "delegate", "T-0001", "--retry", "C2", "--up"); eq(b.card("C2")["agent"], "Claude")

def t_r5(b):
    """직접 정한 값이면 기본값과 같아도 그대로, 기본값이면 표를 고친 뒤에도 새 등급 값. 예전 카드는 그대로"""
    b.give("incomplete", "--tier", "small", "--budget", "300k"); b.give("incomplete", "--tier", "small"); b.give("incomplete", "--tier", "small"); b.end("C1", "C2", "C3"); table(b, {"budgets": {"small": 350000, "medium": 1700000}})
    with b.store.edit("T-0001") as t: del cards.find_card(t, "C3")["own"]
    for c in ("C1", "C2", "C3"): b.ok("delegate", "T-0001", "--retry", c, "--up")
    eq([(c["budget"], c["minutes"]) for c in b.end("C1", "C2", "C3")], [(300000, 40), (1700000, 40), (300000, 15)])

def t_r6(b):
    b.give("ok,ok", "--tier", "small"); b.end(); b.ok("delegate", "T-0001", "--retry", "C1"); b.end(); b.ok("budget", "T-0001", "5M"); full = b.card()["attempts"]
    with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["attempts"][0]["started_at"] = "2026-01-02T00:00:00-05:00"
    g = lambda *a: json.loads(b.run("usage", "T-0001", "--json", *a)[1])["tasks"]["T-0001"]["cards"][0]
    eq((g()["attempts"], g("--since", "2026-06")["attempts"]), (2, 1)); eq(g("--since", "2026-06")["weighted"], round(full[1]["usage"]["weighted"])); assert "전체 기간" in b.ok("usage", "T-0001", "--since", "2026-06")

def t_r8(b):
    idx = lambda: json.load(open(os.path.join(b.dir, "data", "index.json")))["budget_enforce"]
    b.ok("budget", "T-0001", "5M"); eq(idx(), False); table(b, {"enforce": True}); b.ok("log", "T-0001", "x"); eq(idx(), True); table(b, "{"); b.ok("log", "T-0001", "y"); eq(idx(), False)
    table(b, {"enforce": True}); b.ok("tiers"); eq(idx(), True, "tiers 만으로")
    from devtrack import cli
    w = cli._ModelsWatch(b.store); w.maybe(); table(b, {"enforce": False}); w.next = 0; w.maybe(); eq(idx(), False, "기다리는 프로세스가 맞춤")
    table(b, {"enforce": True}); out = os.path.join(b.dir, "site"); b.ok("publish", "--to", out)
    eq((idx(), json.load(open(os.path.join(out, "data", "index.json")))["budget_enforce"]), (True, True), "publish 만으로")

def one(kf):
    b = Box()
    try: kf[1](b); return "ok   " + kf[0]
    except Exception: return "FAIL " + kf[0] + "\n" + traceback.format_exc()
    finally: b.close()
if __name__ == "__main__":
    todo = [(k, v) for k, v in list(globals().items()) if k.startswith("t_") and (not sys.argv[1:] or k[2:] in sys.argv[1:])]; bad = 0
    for r in ThreadPoolExecutor(8).map(one, todo): print(r); bad += r.startswith("FAIL")
    sys.exit(bad)
