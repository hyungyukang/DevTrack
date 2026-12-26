"""교차 리뷰 기록 시험. python3 test_dual.py"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq
from devtrack import cli
C, X = {"by": "Claude", "id": "C1", "severity": "major"}, {"by": "Codex", "id": "X1", "severity": "minor"}
ok = lambda by="Codex", v="valid": {"by": by, "verdict": v, "note": "a.cpp:3"}
def put(b, *fs, **top):
    p = os.path.join(b.dir, "f.json"); json.dump(dict({"findings": list(fs)}, **top), open(p, "w")); return p
def rv(b): return b.store.load("T-0001")["review"]
f = lambda i=1, **k: dict({"id": "R%d" % i, "severity": "major", "title": "t%d" % i}, **k)

def t_save(b):
    """찾은 쪽 · 판정 · 리뷰어가 남고, 상태만 고쳐도 유지. 우리말 판정 이름. 교차 리뷰가 아닌 항목은 예전 그대로"""
    b.ok("review", "T-0001", "--findings", put(b, f(1, found=[C, X], checks=[ok(v="타당")]), f(2), reviewers=[{"by": "Claude", "count": 1, "x": 1}, {"by": "Codex", "card": "C1"}]))
    eq(rv(b)["reviewers"], [{"by": "Claude", "count": 1}, {"by": "Codex", "card": "C1"}]); r = rv(b)["findings"]; eq((r[0]["found"], r[0]["checks"][0]["verdict"]), ([C, X], "valid")); assert not {"found", "checks", "split"} & set(r[1])
    b.ok("review", "T-0001", "--findings", put(b, {"id": "R1", "status": "commented"})); r = rv(b)["findings"][0]; eq((r["status"], r["found"]), ("commented", [C, X])); assert rv(b)["reviewers"]

def t_guard(b):
    """스스로 확인 · 근거 없음 · 모르는 판정 · 이름 없음은 거절. 틀림인데 열려 있으면 거절(게시 상태로 바꿀 때도), dismissed · split 은 됨"""
    no = lambda word, *a, **k: b.no(word, "review", "T-0001", "--findings", put(b, *a, **k))
    no("다른 AI", f(found=[C], checks=[ok("Claude")])); no("근거", f(found=[C], checks=[{"by": "Codex", "verdict": "valid"}])); no("근거", f(found=[C], checks=[ok(v="maybe")]))
    no("다른 AI", f(found=[C], checks=[ok("claude")])); no("true 또는", f(found=[C], checks=[ok(v="wrong")], split="false")); no("목록", f(found=["Claude"])); no("목록", f(found=[{"id": "C1"}])); no("목록", reviewers=["Claude"]); no("틀림으로", f(found=[C], checks=[ok(v="wrong")])); assert not b.store.load("T-0001").get("review")
    b.ok("review", "T-0001", "--findings", put(b, f(1, found=[C], checks=[ok(v="wrong")], status="dismissed"), f(2, found=[C], checks=[ok(v="틀림")], split=True)))
    no("틀림으로", {"id": "R1", "status": "commented"}); no("틀림으로", {"id": "R1", "status": "open"}); no("틀림으로", {"id": "R2", "split": False}); eq([x["status"] for x in rv(b)["findings"]], ["dismissed", "open"])

def t_choice(b):
    """코멘트 고르기: 틀린 지적은 안 나오고, 갈린 것은 미리 체크되지 않음"""
    b.ok("review", "T-0001", "--findings", put(b, f(1, found=[C, X]), f(2, found=[C], checks=[ok(v="wrong")], split=True), f(3, found=[X], checks=[ok("Claude", "wrong")], status="dismissed"), f(4, found=[X], checks=[ok("Claude", "partial")])))
    b.ok("request", "T-0001", "고르기", "-k", "review", "--choices"); eq([(c["id"], c["default"], c.get("split")) for c in b.store.load("T-0001")["approvals"][-1]["choices"]], [("R1", True, None), ("R2", False, True), ("R4", True, None)])

def t_hint(b):
    """inbox 안내는 코드 리뷰 유형에서 부탁한 말에만"""
    hint = lambda text, kind="review": any("교차 리뷰 요청" in x for x in cli._skill_hints({"type": "new_task", "task_id": "T-1", "task_type": kind, "title": "x", "instruction": text}))
    for s in ("/review-pr https://github.com/o/r/pull/1 dual", "교차 리뷰로 해주세요", "Codex 와 Claude 둘 다 리뷰", "두 AI 가 각각 리뷰", "please cross-review this"): assert hint(s), s
    for s in ("/review-pr https://github.com/o/r/pull/1", "PR 1 과 2 를 둘 다 리뷰해 주세요", "Codex 말고 Claude 가 리뷰", "dual grid 코드 리뷰"): assert not hint(s), s
    assert not hint("교차 리뷰", "code"); assert "## 교차 리뷰" in b.ok("rules", "dual-review"); assert "## 코드 리뷰" in b.ok("rules", "code-review") and "found" not in b.ok("rules", "code-review")

if __name__ == "__main__":
    names = sys.argv[1:] or [k[2:] for k in list(globals()) if k.startswith("t_")]
    def go(n):
        b = None
        try: b = Box(repo=True); globals()["t_" + n](b); return n, None
        except BaseException: return n, traceback.format_exc()
        finally: b and b.close()
    with ThreadPoolExecutor(4) as ex: res = list(ex.map(go, names))
    for n, e in res: print("ok  " + n if e is None else "FAIL " + n + "\n" + e)
    sys.exit(any(e for _, e in res))
