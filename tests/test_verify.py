"""검증 카드 시험 (가짜 CLI). python3 test_verify.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, signal, subprocess, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from test_cards import Box, eq
from devtrack import cards
def made(b, mode="sumbad", *a, to="Codex"):
    open(os.path.join(b.dir, "in.txt"), "w").write("1\n2\n39\n"); b.give(mode, "--inputs", "in.txt", "--done-when", "total.txt 의 값이 in.txt 의 합과 같다", "--write", "folder", *a, to=to)
def verify(b, mode, *a, of="C1"): return b.ok("delegate", "T-0001", "--verify", of, "--goal", "MODE=" + mode, *a)
trees = lambda b: "".join(" ".join(x.split()) + "\n" for x in subprocess.run(["git", "-C", b.repo, "worktree", "list"], stdout=subprocess.PIPE).stdout.decode().splitlines())
ago = lambda b, c="C1": [(v["id"], v["verdict"]) for v in cards.verdicts(b.task(), b.card(c))]

def t_catch(b):
    """일부러 틀린 결과 → 불일치. 만든 쪽 보고는 전달 안 됨. 고친 뒤 같은 검증 카드로 다시 → 통과"""
    made(b, "sumbad,sumok"); c = b.end()[0]; eq((c["status"], c["checked"]), ("done", True), "만든 쪽은 완료라고 함"); assert "SECRET-REPORT" in b.read(c["result"])
    o = verify(b, "recheck"); assert "제외 Codex" in o and "주의" not in o, o
    v = b.end("C2")[0]; assert v["agent"] != "Codex"; eq((v["status"], v["verdict"], v["of"], v["wave"], v["tier"], v["files"], v["result"]), ("done", "mismatch", 1, 2, "medium", ["check.txt"], "cards/C2/verdict.md"))
    p, seen = b.got("C2")["prompt"], json.load(open(os.path.join(b.log, "C2-seen-0.txt")))
    eq(list(seen), ["./given/total.txt"]); eq(p, b.read("cards", "C2", "card.md"))
    for t in [p] + list(seen.values()) + b.got("C2")["argv"]: assert "SECRET-REPORT" not in t and "result.md" not in t and "sumbad" not in t and "Codex" not in t, t
    assert "total.txt 의 값이" in p and "in.txt" in p and "`given/total.txt`" in p and "/cards/T-0001/C1" not in p
    assert "내 값 42, 결과 파일 49" in b.read(v["result"]) and "판정:" not in b.read(v["result"]); assert not os.path.exists(os.path.join(b.got("C2")["cwd"], "given"))
    eq(open(os.path.join(cards.files_dir(b.store, "T-0001", "C1"), "total.txt")).read(), "49", "원래 결과는 그대로")
    e = b.events()[-1]; eq(e[:2], ("wave", 2)); assert "검증 불일치: C1" in e[2], e; assert "검증 불일치: C1" in b.ok("inbox")
    eq(ago(b), [("C2", "mismatch")]); o = b.ok("cards", "T-0001"); assert "검증 C2: 불일치" in o and "C1 판정: 불일치" in o, o
    b.ok("delegate", "T-0001", "--retry", "C1"); b.end(); eq(ago(b), [], "다시 돌리면 예전 판정은 빠짐")
    b.ok("delegate", "T-0001", "--retry", "C2"); v = b.end("C2")[0]; eq((v["verdict"], v["of"], ago(b)), ("pass", 2, [("C2", "pass")])); assert "불일치" not in b.events()[-1][2]

def t_repo(b):
    """worktree 카드: 변경이 얹힌 저장소를 주고, 끝나면 지움. 일꾼이 죽어도 다시, 남은 worktree 없음. 원본 저장소는 그대로"""
    b.give("edit", "--write", "worktree", "--done-when", "code.txt 에 고침"); b.end(); assert "검증 안 함" in b.ok("cards", "T-0001", "C1"); n = trees(b).count("\n"); head = open(os.path.join(b.repo, ".git", "HEAD")).read()
    b.give("edit,COMMIT", "--write", "worktree", "--done-when", "new.txt"); b.end("C2")
    for i, of in (("C3", "C1"), ("C4", "C2")):
        verify(b, "codecheck", of=of); v = b.end(i)[0]; eq((v["status"], v["verdict"], v["files"]), ("done", "pass", ["ev.txt"]), v)
        ev = open(os.path.join(cards.files_dir(b.store, "T-0001", i), "ev.txt")).read(); assert "고침" in ev and "새 파일" in ev and "2 files changed" in ev, ev; assert not ev.rstrip().endswith("txt"), ev
    eq(trees(b).count("\n"), n + 1, trees(b)); eq(open(os.path.join(b.repo, ".git", "HEAD")).read(), head); assert "검증 안 함" not in b.ok("cards", "T-0001", "C1")
    verify(b, "vhang,codecheck"); g = b.until(lambda: b.got("C5")); b.until(lambda: b.card("C5")["lease"]["pid"]); os.kill(b.card("C5")["lease"]["pid"], signal.SIGKILL)
    import time
    def again(): b.ok("cards", "T-0001"); time.sleep(.5); return b.card("C5")["status"] == "done"
    b.until(again, 60); eq((b.card("C5")["verdict"], len(b.card("C5")["attempts"])), ("pass", 2)); eq(trees(b).count("\n"), n + 1, trees(b))

def t_verdict(b):
    """판정 줄: 여러 모양, 없음 · 확인 못 함 · 근거 없는 통과는 실패, 근거 없는 불일치는 알림"""
    made(b, "sumok"); b.end()
    S = cards.split_verdict; eq([S("a\n" + x)[1] for x in ("판정: 통과", "**판정: 불일치**", "- 판정 : 확인 못 함", "Verdict: pass.", "verdict: MISMATCH", "`Verdict: unverified`", "판정: 통과 아님", "통과")], ["pass", "mismatch", "unverified", "pass", "mismatch", "unverified", None, None])
    for k, (mode, st, err, ver) in enumerate((("incomplete", "failed", "verdict", None), ("nostatus", "failed", "verdict", None), ("ok", "failed", "verdict", None))): verify(b, mode); v = b.end("C%d" % (k + 2))[0]; eq((v["status"], v["error"], v["verdict"]), (st, err, ver), mode)
    for k, (word, ev, st, err, ver) in enumerate((("통과", 0, "failed", "evidence", None), ("확인 못 함", 1, "failed", "unverified", None), ("불일치", 0, "done", None, "mismatch"), ("통과", 1, "done", None, "pass"))):
        verify(b, "vline%d%s" % (ev, {"통과": "p", "불일치": "m"}.get(word, "u"))); v = b.end("C%d" % (k + 5))[0]; eq((v["status"], v["error"], v["verdict"]), (st, err, ver), word)
    eq(ago(b), [("C7", "mismatch"), ("C8", "pass")], "갈린 판정은 모두 보임"); assert "근거 파일 없음" in b.ok("cards", "T-0001", "C7")
    for c, m in (("C10", "vline2p"), ("C11", "vline3p"), ("C12", "vline4p")): b.ok("delegate", "T-0001", "--card", c, "--verify", "C1", "--goal", "MODE=" + m); eq((b.end(c)[0]["error"], b.card(c)["verdict"]), ("evidence", None), m)  # 빈 파일 · 이름 안 댐 · 댄 파일이 없음
    b.ok("delegate", "T-0001", "--retry", "C2", "--goal", "MODE=error,error"); eq((b.end("C2")[0]["error"], b.card("C2")["verdict"]), ("limit", None))

def t_refuse(b):
    """거절: 안 끝남 · 검증 카드의 검증 · 결과 파일 없음 · 기준 없음 · 보고를 입력으로 · 함께 못 쓰는 옵션 · 검증 중 대상 재실행"""
    n = lambda w, *a: b.no(w, "delegate", "T-0001", *a)
    made(b, "wait"); n("끝난 카드만", "--verify", "C1"); b.go("C1"); b.end(); n("결과 파일이 없습니다", "--verify", "C1"); n("카드 C9", "--verify", "C9")
    verify(b, "vline1p", "--done-when", "답이 맞다"); b.end("C2"); assert "답이 맞다" in b.got("C2")["prompt"] and "결과 파일이 없습니다" in b.got("C2")["prompt"]; n("검증 카드입니다", "--verify", "C2")
    b.give("files", "--write", "folder"); b.end("C3"); n("완료 기준이 없습니다", "--verify", "C3")
    c = b.path("cards", "C1"); d = ("--verify", "C3", "--done-when", "x")
    for p in (c, os.path.join(c, "result.md"), b.path(), b.env["DEVTRACK_DATA"]):
        if p.startswith(c): n("결과 보고를 주지 않습니다", "--verify", "C1", "--done-when", "x", "--inputs", p)
        else: n("결과 보고를 주지 않습니다", *(d + ("--inputs", p)))
    os.symlink(b.path("cards", "C3", "result.md"), os.path.join(b.dir, "link")); n("결과 보고를 주지 않습니다", *(d + ("--inputs", "link")))
    n("--write", *(d + ("--write", "none"))); n("--write", *(d + ("--as-task",))); n("--retry", "--verify", "C3", "--retry", "C2"); n("맡길 수 있는 AI", *(d + ("--avoid", "Claude", "Muse")))
    eq(len(b.task()["cards"]), 3)
    assert "같은 회사" in b.ok("delegate", "T-0001", *(d + ("--to", "Codex", "--goal", "MODE=wait"))); n("검증하는 카드(C4)", "--retry", "C3"); b.go("C4"); b.end("C4"); b.ok("delegate", "T-0001", "--retry", "C3"); b.end("C3")
    p = b.got("C4")["prompt"]; assert "`given/x.html`" in p and "`given/sub/b.csv`" in p and "leak" not in p

def t_peek(b):
    """검증자는 devtrack 으로 다른 카드의 기록을 볼 수 없음 · 올림도 만든 AI 를 계속 뺌 · 같은 묶음"""
    made(b, "sumok"); b.end(); verify(b, "peek"); verify(b, "nostatus", "--to", "auto"); b.end("C2", "C3"); r = json.load(open(os.path.join(b.log, "peek.json"))); assert all("보여 주지 않습니다" in x for x in r), r
    eq([b.card(c)["wave"] for c in ("C1", "C2", "C3")], [1, 2, 2]); a0 = b.card("C3")["agent"]; b.ok("delegate", "T-0001", "--retry", "C3", "--up"); eq(b.end("C3")[0]["tier"], "large")
    b.ok("delegate", "T-0001", "--retry", "C3", "--up"); a = b.end("C3")[0]["agent"]; assert a not in ("Codex", a0), a; eq(b.got("C2")["env"], {"DEVTRACK_CARD": "T-0001/C2", "DEVTRACK_CARD_VERIFY": "1"})
    b.ok("delegate", "T-0001", "--retry", "C2", "--done-when", "더할 기준", "--goal", "MODE=recheck"); v = b.end("C2")[0]; eq((v["verdict"], len(v["done_when"])), ("pass", 2)); assert "더할 기준" in b.got("C2", 1)["prompt"] and "SECRET" not in b.got("C2", 1)["prompt"]

def t_stale(b):
    """R1 다시 돌리기로 했지만 아직 대기 · 시작 전 중지 → 예전 판정 안 보임. R6 만든 AI 가 검증자와 같아지면 다른 회사로"""
    made(b, "sumok"); b.end(); verify(b, "recheck", "--to", "Claude"); b.end("C2"); eq(ago(b), [("C2", "pass")]); b.idle()
    b.store.retry_card("T-0001", "C1", {}, defer=True); eq((b.card()["status"], ago(b)), ("queued", [])); b.store.stop_card("T-0001", "C1"); eq((b.card()["status"], ago(b)), ("stopped", [])); b.no("끝난 카드만", "delegate", "T-0001", "--retry", "C2")
    b.ok("delegate", "T-0001", "--retry", "C1", "--to", "Claude"); eq(b.end()[0]["status"], "done")
    b.ok("delegate", "T-0001", "--retry", "C2"); v = b.end("C2")[0]; assert v["agent"] != "Claude", v["agent"]; eq((v["verdict"], v["tier"], ago(b)), ("pass", "medium", [("C2", "pass")])); assert "Claude" in v["avoid"]
    o = b.ok("delegate", "T-0001", "--retry", "C2", "--to", "Claude"); assert "같은 회사" in o; b.end("C2"); o = b.ok("delegate", "T-0001", "--retry", "C2", "--up"); v = b.end("C2")[0]; assert v["agent"] != "Claude", v; eq(v["tier"], "medium")
    try: b.store.retry_card("T-0001", "C2", {"seen": [1, "Codex"]}); raise AssertionError("받아짐")
    except Exception as e: assert "그사이" in str(e), e

def t_company(b):
    """R6 만든 AI 가 검증자와 같아진 뒤 모델만 정하면 거절 · 회사까지 정하면 됨"""
    made(b, "sumok"); b.end(); verify(b, "recheck", "--to", "Claude"); b.end("C2"); b.ok("delegate", "T-0001", "--retry", "C1", "--to", "Claude"); b.end()
    b.no("다른 회사를 --to", "delegate", "T-0001", "--retry", "C2", "--model", "claude-haiku-5-5"); b.ok("delegate", "T-0001", "--retry", "C2", "--to", "Codex", "--model", "gpt-6-luna"); eq(b.end("C2")[0]["agent"], "Codex"); eq(b.card("C2")["avoid"], ["Claude"], "예전에 만든 AI 는 다시 후보")

def t_inputs(b):
    """R2 만든 뒤 입력이 바뀌면 재현 불가 · 폴더 입력 · 표시가 없는 예전 카드"""
    src = os.path.join(b.dir, "in.txt"); made(b, "sumok"); b.end(); open(src, "a").write("5\n"); verify(b, "recheck"); v = b.end("C2")[0]; eq((v["status"], v["error"], v["verdict"]), ("failed", "inputs_moved", None)); assert "in.txt" in v["message"]; assert not os.path.exists(os.path.join(b.log, "C2-0.json")), "AI 를 부르지 않음"
    b.ok("delegate", "T-0001", "--retry", "C1"); b.end(); b.ok("delegate", "T-0001", "--retry", "C2"); eq(b.end("C2")[0]["verdict"], "pass")
    verify(b, "wait"); b.until(lambda: b.got("C3")); open(src, "a").write("6\n"); b.go("C3"); eq(b.end("C3")[0]["error"], "inputs_moved", "검증 도중에 바뀜")
    with b.store.edit("T-0001") as t: del cards.find_card(t, "C1")["attempts"][-1]["inputs"]
    verify(b, "vline1m"); eq(b.end("C4")[0]["verdict"], "mismatch"); assert "같은 입력인지 확인하지 못함: " in b.ok("cards", "T-0001") and "in.txt (no record)" in b.ok("cards", "T-0001")
    d = os.path.join(b.dir, "logs"); os.makedirs(d + "/sub"); w = lambda n, x: open(os.path.join(d, n), "w").write(x); w("sub/a", "1"); w(".conf", "k=1"); S = cards.stamp_inputs; H = lambda: S([d])[d]
    x = H(); eq(x["weak"], []); os.utime(d + "/sub/a", (1, 1)); eq(H(), x, "내용이 같으면 같음"); w(".conf", "k=2"); assert H()["hash"] != x["hash"], "숨김 설정"; x = H(); w("sub/b", "1"); assert H()["hash"] != x["hash"]; x = H()
    os.makedirs(d + "/__pycache__"); w("__pycache__/m", "1"); os.makedirs(d + "/.git"); eq((H()["hash"], H()["weak"]), (x["hash"], [".git", "__pycache__"])); x = H(); os.chmod(d + "/sub/a", 0o755); assert H()["hash"] != x["hash"], "실행 권한"; os.makedirs(d + "/in/ner/.git"); assert "in/ner/.git" in H()["weak"], "안쪽 저장소"
    B = {"p": {"hash": "1", "weak": ["large"]}}; A = {"p": {"hash": "1", "weak": ["links"]}}; eq(cards.settle_stamps(B, A), {"p": {"hash": "1", "weak": ["large", "links"]}}); os.symlink("/etc", d + "/etc"); assert "links" in H()["weak"]
    eq(S(["/none"]), {"/none": {"hash": "unreadable", "weak": ["unreadable"]}}); M = cards.moved_inputs; a, c = {"p": {"hash": "1", "weak": []}}, {"p": {"hash": "2", "weak": []}}
    eq([M(a, a), M(a, c), M({}, a), M(cards.settle_stamps(a, c), a), M({"p": {"hash": "1", "weak": ["large"]}}, a)], [([], []), (["p"], []), ([], ["p (no record)"]), (["p"], []), ([], ["p (large)"])])
    b.ok("delegate", "T-0001", "--retry", "C1", "--goal", "MODE=waitsum"); b.until(lambda: b.got("C1", 2)); open(src, "a").write("7\n"); b.go("C1"); eq(b.end()[0]["status"], "done"); b.ok("delegate", "T-0001", "--retry", "C2"); eq(b.end("C2")[0]["error"], "inputs_moved", "만드는 동안 바뀜")

def t_leak(b):
    """R3 공개 폴더의 보고 · 옮겨 둔 사본 · 저장된 추가 입력 · 품고 있는 상위 폴더"""
    pub = os.path.join(b.dir, "pub"); b.env["DEVTRACK_PUBLISH_DIR"] = pub; made(b, "sumok"); b.end(); rep = os.path.join(pub, "data/tasks/T-0001/cards/C1/result.md"); b.until(lambda: os.path.exists(rep), what="공개")
    x = os.path.join(b.dir, "x.txt"); open(x, "w").write(open(rep).read())
    for p in (rep, os.path.dirname(rep), pub, x, b.dir): b.no("결과 보고를 주지 않습니다", "delegate", "T-0001", "--verify", "C1", "--inputs", p)
    open(x, "w").write("괜찮은 자료"); verify(b, "vline1p", "--inputs", x); b.end("C2"); assert x in b.got("C2")["prompt"]; open(x, "w").write(open(rep).read()); b.no("결과 보고를 주지 않습니다", "delegate", "T-0001", "--retry", "C2"); eq(b.card("C2")["verdict"], "pass", "거절되면 그대로")
    d = os.path.join(b.dir, "pack"); os.makedirs(d + "/a/.h"); open(d + "/a/.h/note.txt", "w").write(open(rep).read()); b.no("note.txt", "delegate", "T-0001", "--verify", "C1", "--inputs", d); os.unlink(d + "/a/.h/note.txt")
    os.symlink(os.path.dirname(rep), d + "/a/ln"); b.no("결과 보고를 주지 않습니다", "delegate", "T-0001", "--verify", "C1", "--inputs", d); os.unlink(d + "/a/ln"); open(d + "/z", "w").write("1")
    b.store.start_card("T-0001", dict({k: b.card("C2")[k] for k in ("agent", "tier", "model", "effort", "budget", "minutes", "write", "verify")}, goal="", note="MODE=vline1p", inputs=[], done_when=[], wave=None, extra={"inputs": [d]}), defer=True)
    open(d + "/late", "w").write(open(rep).read()); b.ok("cards", "T-0001"); v = b.end("C3")[0]; eq((v["error"], v["status"]), ("target", "failed"), "대기하는 사이에 섞임"); assert not os.path.exists(os.path.join(b.log, "C3-0.json"))

def t_gitdir(b):
    """R3 .git 안의 사본 · 못 읽는 사본, R7 저장소 자리가 빈 폴더가 되고 상위에 다른 저장소"""
    from devtrack import gitops
    made(b, "sumok"); b.end(); rep = open(os.path.join(b.dir, "data/tasks/T-0001/cards/C1/result.md")).read(); d = os.path.join(b.dir, "pk"); f = d + "/q/.git/n"; os.makedirs(os.path.dirname(f)); open(f, "w").write(rep)
    b.no("결과 보고를 주지 않습니다", "delegate", "T-0001", "--verify", "C1", "--inputs", d); os.chmod(f, 0)
    for p in (d, f): b.no("확인하지 못했습니다", "delegate", "T-0001", "--verify", "C1", "--inputs", p)
    top = os.path.join(b.dir, "outer"); r = top + "/proj"; os.makedirs(r); g = lambda p, *a: subprocess.run(["git", "-C", p, "-c", "user.name=t", "-c", "user.email=t@t"] + list(a), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout.decode()
    for p in (top, r): g(p, "init", "-q"); g(p, "commit", "-q", "--allow-empty", "-m", "x")
    w = os.path.join(b.dir, "wt"); gitops.add_tree_worktree(r, w, g(r, "rev-parse", "HEAD^{tree}").strip(), g(r, "rev-parse", "HEAD").strip()); where = gitops.common_dir(r); eq(where, os.path.realpath(r + "/.git"))
    os.rename(r, r + "-off"); os.mkdir(r); err = gitops.drop_worktree(where, w); assert err and "not a git repository" in err, err; os.rmdir(r); os.rename(r + "-off", r); assert "/wt" in g(r, "worktree", "list"); eq(gitops.drop_worktree(where, w), None); assert "/wt" not in g(r, "worktree", "list"); eq(gitops.drop_worktree(where, w), None)

def t_named(b):
    """R5 답이 가리킨 파일 · 상한 (다른 시험과 겹치지 않게 여기서만 상수를 줄임 — 다른 프로세스에서)"""
    N = lambda rel, text: cards.named(rel, text, "/w/x/work")
    for t in ("근거: ev.txt", "`ev.txt`에 적음", "ev.txt에 있다", "[ev.txt](/w/x/work/ev.txt)", "/w/x/work/ev.txt", "./ev.txt:12", "**ev.txt**.", "(ev.txt)", "ev.txt."): assert N("ev.txt", t), t
    for t in ("prev.txt", "sub/ev.txt", "ev.txt.bak", "ev.txt2", "my-ev.txt", "/other/ev.txt", "../ev.txt", "ev", "`ev.txt copy`", "`ev.txt.이전`", "ev.txt.이전", "[ev.txt](/w/x/work/ev.txt%20copy)", "`cat ev.txt`"): assert not N("ev.txt", t), t
    assert N("ev.txt", "`ev.txt:3`") and N("a b.txt", "[x](<./a%20b.txt>)") and N("ev.txt", "[`ev.txt`](/w/x/work/ev.txt#L3)")
    assert N("sub/ev.txt", "sub/ev.txt 참고") and not N("sub/ev.txt", "ev.txt") and N("근거 표.md", "`근거 표.md`")
    d = os.path.join(b.dir, "many"); os.mkdir(d); [open(os.path.join(d, str(i)), "w").write("1") for i in range(3)]
    code = """import sys; sys.path.insert(0, sys.argv[1])
from devtrack import cards, DevTrackError
class S: root = sys.argv[2]; publish_dir = None; task_dir = lambda s, t: root
d = sys.argv[3]; cards.STAMP_BYTES = 1; assert cards.stamp_inputs([d])[d]["weak"] == ["large"]; cards.STAMP_BYTES = 99; cards.STAMP_FILES = 2; assert cards.stamp_inputs([d])[d]["weak"] == ["large"]
cards.BLIND_FILES = 2
try: cards.check_blind(S, {"id": "T-0001"}, {"id": "C1"}, [d], deep=True); sys.exit(3)
except DevTrackError as e: assert "너무 많아" in str(e)"""
    subprocess.run([sys.executable, "-c", code, cards.__file__.rsplit("/", 2)[0], b.env["DEVTRACK_DATA"], d], check=True)

def t_clean(b):
    """R4 마지막 시도까지 죽음 · 준비 뒤 예외 → 체크아웃이 안 남음. R7 자리를 비운 다른 worktree 의 등록은 그대로, 못 지우면 적어 두고 다시"""
    import time, threading
    from devtrack import aicli
    g = lambda *a: subprocess.run(["git", "-C", b.repo] + list(a), stdout=subprocess.PIPE, check=True).stdout.decode()
    b.give("edit", "--write", "worktree", "--done-when", "x"); b.end(); mine = os.path.join(b.dir, "mine"); g("worktree", "add", "-q", mine, "-b", "mine"); os.rename(mine, mine + "-away"); base = trees(b); assert "mine" in base
    verify(b, "vhang"); 
    for k in (1, 2):
        b.until(lambda: b.got("C2", k - 1)); pid = b.until(lambda: (b.card("C2")["lease"] or {}).get("pid")); assert "/C2/" in trees(b); os.kill(pid, signal.SIGKILL)
        def moved(): b.ok("cards", "T-0001"); return len(b.card("C2")["attempts"]) > k or b.card("C2")["status"] == "failed"
        b.until(moved, 60)
    eq(b.card("C2")["error"], "lease"); b.until(lambda: trees(b) == base, 20, "정리"); b.until(lambda: not any(a.get("leftover") for a in b.card("C2")["attempts"]), 10)
    verify(b, "vline1plock"); v = b.end("C3")[0]; eq(v["verdict"], "pass"); b.until(lambda: b.card("C3")["attempts"][-1].get("leftover")); assert "지우지 못함" in b.ok("cards", "T-0001"), trees(b)
    d = [os.path.join(b.repo, ".git/worktrees", x) for x in os.listdir(os.path.join(b.repo, ".git/worktrees"))]; [os.unlink(x + "/locked") for x in d if os.path.exists(x + "/locked")]; I = lambda: json.load(open(os.path.join(b.dir, "data", "index.json")))["tasks"][0]; eq((I()["cards_active"], I()["cards_left"]), (0, 1)); cards.sweep(b.store); eq(trees(b), base, "작업을 정하지 않은 전체 점검이 치움"); eq(I()["cards_left"], 0); assert "지우지 못함" not in b.ok("cards", "T-0001")
    b.store.start_card("T-0001", dict({k: b.card("C3")[k] for k in ("agent", "tier", "model", "effort", "budget", "minutes", "write", "verify")}, goal="", inputs=[], done_when=[], wave=None, extra={}), defer=True)
    c = b.store.claim_card("T-0001", "C4"); keep = aicli.work; aicli.work = lambda *a, **k: 1 / 0
    try: cards._work(b.store, b.task(), c, threading.Event(), {}, c["lease"]["id"]); raise AssertionError
    except ZeroDivisionError: eq(trees(b), base, "예외 뒤")
    finally: aicli.work = keep
    b.store.finish_card("T-0001", "C4", c["lease"]["id"], {"status": "failed", "error": "failed"})
    b.ok("delegate", "T-0001", "--retry", "C3", "--goal", "MODE=vline1plock,waitv"); b.until(lambda: b.got("C3", 1)); eq((cards.leftovers(b.task()), "/C3/" in trees(b)), ([], True), "도는 시도는 치우지 않음"); cards.sweep(b.store); assert "/C3/" in trees(b)
    os.rename(b.repo, b.repo + "-off"); b.go("C3"); b.end("C3"); eq(len(cards.leftovers(b.task())), 1); b.idle(); os.rename(b.repo + "-off", b.repo); assert "/C3/" in trees(b); cards.sweep(b.store); eq(trees(b), base, "저장소가 돌아온 뒤"); eq(cards.leftovers(b.task()), [])
    os.rename(mine + "-away", mine); subprocess.run(["git", "-C", mine, "status"], check=True, stdout=subprocess.DEVNULL)

def t_english(_):
    b = Box("Verify the totals")
    try:
        made(b); b.end(); verify(b, "recheck"); v = b.end("C2")[0]; p = b.got("C2")["prompt"]; eq(v["verdict"], "mismatch"); assert "Verdict: pass" in p and "# Verification card C2" in p
        assert not [ch for ch in p.replace("total.txt 의 값이 in.txt 의 합과 같다", "") if "가" <= ch <= "힣"], p; assert "verification mismatch: C1" in b.events()[-1][2]
    finally: b.close()

def one(kf):
    b = Box(repo=kf[0] in ("t_repo", "t_clean"))
    try: kf[1](b); return "ok   " + kf[0]
    except Exception: return "FAIL " + kf[0] + "\n" + traceback.format_exc()
    finally: b.close()
if __name__ == "__main__":
    todo = [(k, v) for k, v in list(globals().items()) if k.startswith("t_") and (not sys.argv[1:] or k[2:] in sys.argv[1:])]; bad = 0
    for r in ThreadPoolExecutor(8).map(one, todo): print(r); bad += r.startswith("FAIL")
    sys.exit(bad)
