"""검증 카드 예산(verify_budgets) 시험 (가짜 CLI). python3 test_budget.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq
from test_route import table
from test_verify import made, verify
def bud(b, *ids): return [(c["budget"], c["minutes"]) for c in b.end(*ids)]

def t_default(b):
    """기본값: 보통 카드 그대로(종류만 '검증' 인 카드도), 검증 카드는 0.3 · 0.6 · 2M. 모델을 직접 정한(등급 없는) 검증 카드도 0.6M"""
    made(b, "sumok"); eq(bud(b), [(1500000, 40)])
    assert "예산 600.0k" in verify(b, "recheck"); eq(bud(b, "C2"), [(600000, 40)]); assert "600.0k" in b.read("cards", "C2", "card.md")
    verify(b, "recheck", "--tier", "small"); verify(b, "recheck", "--tier", "large"); eq(bud(b, "C3", "C4"), [(300000, 15), (2000000, 60)])
    verify(b, "recheck", "--to", "Claude", "--model", "claude-sonnet-5-6", "--effort", "low"); c = b.end("C5")[0]; eq((c["tier"], c["budget"]), (None, 600000))
    b.give("ok", "--kind", "verify"); b.give("ok", "--tier", "large"); eq(bud(b, "C6", "C7"), [(1500000, 40), (5000000, 60)])

def t_own(b):
    """--budget 으로 정한 값은 그대로 — 다시 돌려도, 등급을 올려도. 다시 돌릴 때 정한 값도"""
    made(b, "sumok"); b.end()
    verify(b, "recheck", "--budget", "1.5M"); eq(bud(b, "C2"), [(1500000, 40)])
    b.ok("delegate", "T-0001", "--retry", "C2"); eq(bud(b, "C2"), [(1500000, 40)])
    b.ok("delegate", "T-0001", "--retry", "C2", "--tier", "large"); eq(bud(b, "C2"), [(1500000, 60)])
    b.ok("delegate", "T-0001", "--retry", "C2", "--budget", "200k"); eq(bud(b, "C2"), [(200000, 60)])

def t_retry(b):
    """그냥 다시 돌리면 0.6M 그대로(표를 고쳐도), 등급을 바꾸거나 --up 이면 새 등급의 검증 예산. 보통 카드의 --up 은 보통 예산. 예전 카드(1.5M)는 그대로"""
    made(b, "sumok"); b.end(); verify(b, "recheck"); b.end("C2")
    table(b, {"verify_budgets": {"medium": 700000}}); b.ok("delegate", "T-0001", "--retry", "C2"); eq(bud(b, "C2"), [(600000, 40)])
    b.ok("delegate", "T-0001", "--retry", "C2", "--tier", "medium"); eq(bud(b, "C2"), [(700000, 40)])
    b.ok("delegate", "T-0001", "--retry", "C2", "--up"); c = b.end("C2")[0]; eq((c["tier"], c["budget"]), ("large", 2000000))
    with b.store.edit("T-0001") as t: t["cards"][1].update(budget=1500000, tier="medium")
    b.ok("delegate", "T-0001", "--retry", "C2"); eq(b.end("C2")[0]["budget"], 1500000)
    b.give("incomplete", "--tier", "small"); b.end("C3"); b.ok("delegate", "T-0001", "--retry", "C3", "--up"); eq(b.end("C3")[0]["budget"], 1500000)

def t_table(b):
    """선택표로 바꾸면 검증 카드만 바뀜, budgets 만 바꾸면 보통 카드만. 잘못된 값 · 모르는 칸은 오류. tiers 에 나옴. 막기의 상한도 새 예산으로"""
    table(b, {"verify_budgets": {"medium": 800000}}); made(b, "sumok"); eq(bud(b), [(1500000, 40)]); verify(b, "recheck"); eq(bud(b, "C2"), [(800000, 40)]); assert "검증 카드 800.0k" in b.ok("tiers")
    table(b, {"budgets": {"medium": 900000}}); b.give("ok"); verify(b, "recheck"); eq(bud(b, "C3", "C4"), [(900000, 40), (600000, 40)])
    for bad, word in (({"verify_budgets": {"small": 0}}, "verify_budgets.small"), ({"verify_budgets": {"huge": 1}}, "verify_budgets.huge"), ({"verify_budgets": 5}, "verify_budgets")):
        table(b, bad); b.no(word, "delegate", "T-0001", "--verify", "C1")
    table(b, {}); b.ok("budget", "T-0001", "20M", "--enforce"); verify(b, "recheck", "--to", "Claude"); c = b.end("C5")[0]; eq(c["caps"], ["--max-budget-usd", "1.2000"])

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
