"""AI 강점 참고(devtrack strengths) 시험 (가짜 CLI). python3 test_strengths.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import contextlib, io, os, sys, tempfile, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq
from test_record import many, put, table
from devtrack import cli, routing
mine = lambda b: os.path.join(b.dir, "data", "ai_strengths.md")

def t_file(b):
    """기본값 → 고친 판(통째로) → 빈 파일 → 기본값도 없음"""
    o = b.ok("strengths"); assert "| `code` |" in o and "(기본값)" in o and mine(b) in o and "아직 없음" in o, o
    open(mine(b), "w").write("# 내 표\n코드는 모두 Claude\n"); o = b.ok("strengths"); assert "코드는 모두 Claude" in o and "`code`" not in o and "사용자가 고친 판" in o, o
    open(mine(b), "wb").write(b"\xff\xfe broken"); b.ok("strengths")
    open(mine(b), "w").write(""); assert "--to auto" in b.ok("strengths")
    os.remove(mine(b)); keep, cli.DOCS_DIR, out = cli.DOCS_DIR, tempfile.mkdtemp(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out): eq(cli.cmd_strengths(b.store, None), 0)
    finally: cli.DOCS_DIR = keep
    assert "--to auto" in out.getvalue() and "(없음)" in out.getvalue(), out.getvalue()

def t_record(b):
    """같은 칸 4건은 안 나오고 5건부터 나옴. 종류가 다르면 따로"""
    n = routing.RECORD_MIN; put(b, many("Claude", n - 1) + many("Codex", n, bad=1, kind="code")); o = b.ok("strengths")
    assert "구현 (`code`) · medium: Codex" in o and "4/5 (80%)" in o and "리뷰 (`review`)" not in o and "아직 없음" not in o, o
    put(b, many("Claude", n)); assert "리뷰 (`review`) · medium: Claude" in b.ok("strengths")

def t_first(b):
    """승인된 선택표의 first 와 한도에 걸린 AI 를 알리고, 지금 쓰지 않는 모델 · 강도의 실적은 뺀다. 종류별로 바꾼 모델은 지금 것으로 봄"""
    table(b, {"kinds": {"review": {"medium": {"first": "Claude", "Claude": {"model": "claude-opus-5-6", "effort": "high"}}}}})
    lim = many("Codex", 1); lim[0]["attempts"][0].update(status="failed", error="limit"); lim[0].update(status="failed", error="limit")
    put(b, many("Claude", 6, kind="code", spec=("claude-sonnet-4-6", "medium")) + many("Claude", 6, kind="code", spec=("claude-sonnet-5-6", "low")) + many("Claude", 5, spec=("claude-opus-5-6", "high")) + lim); o = b.ok("strengths")
    assert "리뷰 (`review`) · medium: **Claude 먼저" in o and "한도에 걸린 AI: Codex" in o and "5/5" in o and "6/6" not in o and "아직 없음" not in o, o
    table(b, {"kinds": {}}); put(b, []); o = b.ok("strengths"); assert "먼저 —" not in o and "한도에 걸린" not in o and "아직 없음" in o, o

def t_auto(b):
    """파일이 있든 없든 --to auto 의 선택은 그대로, 일꾼은 이 명령을 못 씀, 지시서에 내용이 없음"""
    b.give("ok", "--to", "auto"); a = b.end()[0]["agent"]
    b.ok("cards", "T-0001"); open(mine(b), "w").write("SECRETWORD 모두 Muse\n"); eq(routing.choose(routing.load(b.store.root), [], {"cards": []}, "medium")[0], a)
    b.give("ok"); b.end("C2"); assert "SECRETWORD" not in b.read("cards", "C2", "card.md")
    old = os.environ.copy(); os.environ["DEVTRACK_CARD"] = "T-0001/C1"
    try: eq(cli.main(["--data", b.store.root, "strengths"]) != 0, True)
    except SystemExit as e: assert e.code
    finally: os.environ.clear(); os.environ.update(old)

if __name__ == "__main__":
    names, bad = sys.argv[1:] or [k[2:] for k in list(globals()) if k.startswith("t_")], 0
    for n in names:  # DOCS_DIR · 환경 변수를 바꾸므로 하나씩
        b = None
        try: b = Box(repo=True); globals()["t_" + n](b); print("ok  " + n)
        except BaseException: bad = 1; print("FAIL " + n + "\n" + traceback.format_exc())
        finally: b and b.close()
    sys.exit(bad)
