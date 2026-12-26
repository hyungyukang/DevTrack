"""devtrack delegate · cards 를 가짜 CLI 로 시험. python3 test_cards.py [이름 …] — 시나리오를 동시에 돌린다."""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import concurrent.futures, json, os, shutil, signal, subprocess, sys, tempfile, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.abspath(os.path.join(HERE, "..")); PY = sys.executable
sys.path.insert(0, REPO)
from devtrack import cards
from devtrack.store import Store
from util import stop_left

class Box:
    def __init__(self, title="카드 시험 작업", repo=False, **env):
        self.dir = tempfile.mkdtemp(prefix="cardtest-"); self.log = os.path.join(self.dir, "log"); os.mkdir(self.log)
        open(os.path.join(self.log, "repo"), "w").write(REPO)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("DEVTRACK", "FAKE_", "CLAUDE", "CODEX"))}
        self.env.update(DEVTRACK_DATA=os.path.join(self.dir, "data"), XDG_CONFIG_HOME=os.path.join(self.dir, "cfg"), PYTHONPATH=REPO,
                        FAKE_LOG=self.log, PYTHONDONTWRITEBYTECODE="1", DEVTRACK_SESSION="s-test", DEVTRACK_RUN_POLL="0.2",
                        DEVTRACK_CARD_BEAT="0.5", DEVTRACK_CARD_LEASE="6", **env)
        for name in ("claude", "codex", "muse"):
            exe = os.path.join(self.dir, name)
            open(exe, "w").write("#!/bin/sh\nexec {} {} {} \"$@\"\n".format(PY, os.path.join(HERE, "fake_ai.py"), name))
            os.chmod(exe, 0o755); self.env["DEVTRACK_" + name.upper()] = exe
        a = ["new", title]
        if repo:
            self.repo = os.path.join(self.dir, "proj"); os.mkdir(self.repo); open(os.path.join(self.repo, "code.txt"), "w").write("원본\n")
            for c in (["init", "-q"], ["config", "user.email", "a@b"], ["config", "user.name", "t"], ["add", "-A"], ["commit", "-qm", "1"]):
                subprocess.run(["git", "-C", self.repo] + c, check=True)
            a += ["--repo", self.repo]
        self.ok(*a)
        self.store = Store(self.env["DEVTRACK_DATA"])
    def run(self, *a, **env):
        p = subprocess.run([PY, "-m", "devtrack"] + list(a), env=dict(self.env, **env), cwd=self.dir, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=90)
        return p.returncode, p.stdout.decode(), p.stderr.decode()
    def ok(self, *a, **env):
        rc, o, e = self.run(*a, **env); assert rc == 0, (a, rc, o, e); return o + e
    def no(self, word, *a, **env):
        rc, o, e = self.run(*a, **env); assert rc != 0 and word in o + e, (a, word, rc, o, e)
    def give(self, mode, *a, to="Codex"): return self.ok("delegate", "T-0001", "--to", to, "--goal", "MODE=" + mode, *a)
    def task(self, n=1): return self.store.load(n)
    def card(self, cid="C1"): return cards.find_card(self.task(), cid)
    def path(self, *p): return os.path.join(self.dir, "data", "tasks", "T-0001", *p)
    def read(self, *p): return open(self.path(*p), encoding="utf-8").read()
    def got(self, cid="C1", n=0): return json.load(open(os.path.join(self.log, "{}-{}.json".format(cid, n))))
    def go(self, cid): open(os.path.join(self.log, "go-" + cid), "w").close()
    def until(self, f, secs=40, what=""):
        end = time.time() + secs
        while time.time() < end:
            try:
                v = f()
                if v: return v
            except (OSError, ValueError, StopIteration): pass
            time.sleep(0.1)
        raise AssertionError("시간 초과: {} · {}".format(what, [(c["id"], c["status"], c.get("error"), c.get("message")) for c in self.task().get("cards", [])]))
    def end(self, *cids): return [self.until(lambda c=c: self.card(c)["status"] not in cards.ACTIVE and self.card(c), what=c) for c in cids or ("C1",)]
    def idle(self):
        """앞선 카드의 실행기가 모두 끝나기를 기다린다 — 끝나며 부르는 sweep 이 시험이 일부러 둔 대기 카드를 띄우지 않게."""
        self.until(lambda: not any(alive((r.get("runner") or {}).get("pid")) for r in self.task().get("runs") or [] if (r.get("runner") or {}).get("pid")), what="실행기 끝")
    def events(self, un=False): return [(e["meta"]["run_event"], e["meta"].get("wave"), e["message"]) for e in self.task()["log"]
                                         if (e.get("meta") or {}).get("run_event") and (not un or e.get("ack") is False)]
    def close(self):
        for t in self.store.all_tasks():
            for r in t.get("runs") or []:
                for pid in ((r.get("runner") or {}).get("pid"), r.get("pid")):
                    if pid and r["status"] in ("running", "starting"):
                        try: os.killpg(pid, signal.SIGKILL)
                        except OSError: pass
        for f in os.listdir(self.log):
            if f.startswith("C") and f.endswith(".json"):
                try: os.killpg(json.load(open(os.path.join(self.log, f)))["pid"], signal.SIGKILL)
                except (OSError, ValueError): pass
        stop_left(self.env["DEVTRACK_DATA"]); shutil.rmtree(self.dir, ignore_errors=True)
def eq(a, b, what=""): assert a == b, "{}: {!r} != {!r}".format(what, a, b)
def alive(pid):
    try: return open("/proc/{}/stat".format(pid)).read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError: return False

def t_ok(b):
    """세 AI 성공: 지시서만 전달 · 명령 옵션 · 환경 · 결과 · 사용량 · 묶음 알림 한 번"""
    open(os.path.join(b.dir, "in.txt"), "w").write("x\n")
    for ai in ("Claude", "Codex", "Muse"):
        out = b.give("wait", "--inputs", "in.txt:1-1", "--done-when", "기준하나", "기준둘", "--write", "folder", to=ai)
    for c in ("C1", "C2", "C3"): b.go(c)
    for c in b.end("C1", "C2", "C3"):
        eq((c["status"], c["checked"], c["wave"], c["lease"]), ("done", True, 1, None)); assert b.read(c["result"]).startswith("기다렸다 끝남"), c
        assert "상태:" not in b.read(c["result"])
        g = b.got(c["id"]); eq(g["prompt"], b.read("cards", c["id"], "card.md")); assert "기준둘" in g["prompt"] and "in.txt:1-1" in g["prompt"]
        assert not any("MODE=" in a for a in g["argv"]); eq(g["env"], {"DEVTRACK_CARD": "T-0001/" + c["id"]})
        assert ".agent/cards/T-0001/{}/1/work".format(c["id"]) in g["cwd"], g["cwd"]
    a = {c: b.got(c)["argv"] for c in ("C1", "C2", "C3")}
    assert "--tools=Read,Grep,Glob,Edit,Write,Bash" in a["C1"] and "--setting-sources=" in a["C1"] and "workspace-write" in a["C2"] and "--ignore-user-config" in a["C2"] and "--ignore-rules" in a["C2"] and "sandbox_workspace_write.writable_roots=[]" in a["C2"] and b.got("C2")["cwd"] in a["C2"]
    eq(a["C3"][a["C3"].index("--workspace") + 1], b.got("C3")["cwd"]); assert "--contributor-mode" in a["C3"] and "--disable-shell" not in a["C3"]
    eq([e[:2] for e in b.events()], [("wave", 1)]); assert "3개" in b.events()[0][2]
    u = b.task()["usage"]["sessions"]; eq(sorted((x["agent"], x["mode"], x["calls"]) for x in u), [("Claude", "card", 1), ("Codex", "card", 1), ("Muse", "card", 1)])
    box = b.ok("inbox"); assert "[실행 알림] T-0001 묶음 1 끝남" in box and "devtrack cards T-0001 --wave 1" in box, box
    assert "기다렸다 끝남" in b.ok("cards", "T-0001", "--wave", "1"); assert "카드: 3개" in b.ok("show", "T-0001")
    b.ok("usage", "T-0001", "--save"); eq(len(b.task()["usage"]["sessions"]), 3, "저장 뒤")
    b.until(lambda: all(r["status"] == "done" for r in b.task()["runs"]), what="실행 기록"); eq(b.ok("runs", "T-0001").count("끝남"), 3)
    assert not [e for e in b.task()["log"] if "실행 끝남" in e["message"]]

def t_readonly(b):
    """쓰기 없음: 세 CLI 모두 읽기 전용 옵션"""
    for ai in ("Claude", "Codex", "Muse"): b.give("ok", to=ai)
    b.end("C1", "C2", "C3"); a = {c: b.got(c)["argv"] for c in ("C1", "C2", "C3")}
    assert "--tools=Read,Grep,Glob" in a["C1"] and "--permission-mode" not in a["C1"] and "read-only" in a["C2"]
    assert "--disable-shell" in a["C3"] and "--disable-write" in a["C3"]

def t_fail(b):
    """실패 종류 · 상태 줄 · 예산 · 긴 답"""
    for m in ("incomplete", "error", "crash"): b.give(m, "--wave", "1")
    c = b.end("C1", "C2", "C3"); eq([(x["status"], x["error"]) for x in c], [("failed", "incomplete"), ("failed", "limit"), ("failed", "failed")])
    assert "panic" in c[2]["message"] and "테스트 실패" in b.read(c[0]["result"])
    b.give("nostatus", "--wave", "2"); b.give("costly", "--wave", "2", "--budget", "300k"); b.give("long", "--wave", "2")
    c = b.end("C4", "C5", "C6"); eq([x["status"] for x in c], ["done", "over_budget", "done"]); eq(c[0]["checked"], None)
    r = b.read(c[2]["result"]).splitlines(); eq(len(r), 20); assert "answer.md" in r[-1] and "줄 59" in b.read(c[2]["answer"])
    assert "예산 300.0k" in b.ok("cards", "T-0001") and "완료 기준을 직접 확인" in b.ok("cards", "T-0001", "C4")

def t_wave(b):
    """묶음 알림: 다른 묶음은 따로 · 도중 실패는 바로 한 번 · 다 끝나면 한 번 · 카드를 더하면 예전 알림을 거둠"""
    b.give("wait", "--wave", "1"); b.give("incomplete", "--wave", "1"); b.end("C2"); eq([e[:2] for e in b.events()], [("card", 1)])
    b.give("crash", "--wave", "1"); b.end("C3"); eq(len(b.events()), 1, "도는 묶음에 더한 카드의 실패는 다시 알리지 않음"); eq(len(b.events(True)), 1, "안 읽은 첫 알림은 남음")
    b.give("ok", "--wave", "2"); b.end("C4"); eq([e[:2] for e in b.events(True)], [("card", 1), ("wave", 2)])
    b.go("C1"); b.end("C1"); eq([e[:2] for e in b.events(True)], [("wave", 2), ("wave", 1)]); assert "완료 1 · 실패 2" in b.events()[-1][2]
    b.give("ok", "--wave", "2"); b.end("C5"); eq([e[:2] for e in b.events(True)], [("wave", 1), ("wave", 2)])

def t_wake(b):
    """inbox --wait 가 묶음 알림으로 깨어남"""
    p = subprocess.Popen([PY, "-m", "devtrack", "inbox", "--wait", "--interval", "1"], env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        b.give("wait"); time.sleep(1.5); eq(p.poll(), None); b.go("C1"); o = p.communicate(timeout=40)[0].decode(); assert "묶음 1 끝남" in o, o
    finally: p.kill()

def t_lost(b):
    """일꾼이 kill -9: 바로 되살려 재시도 1회, CLI 도 정리, 또 죽으면 실패"""
    b.give("hang,hang"); g = b.until(lambda: b.got("C1", 0)); b.until(lambda: (cards.read_beat(b.store, "T-0001", "C1", b.card()["lease"]["id"]) or {}).get("child"))
    os.kill(b.card()["lease"]["pid"], signal.SIGKILL); g2 = b.until(lambda: b.got("C1", 1), what="두 번째 시도")
    b.until(lambda: not alive(g["pid"]), what="남은 CLI"); c = b.card(); eq((c["status"], [a["status"] for a in c["attempts"]]), ("running", ["lost", "running"])); eq(b.events(), [])
    assert g["cwd"] != g2["cwd"]
    b.until(lambda: (cards.read_beat(b.store, "T-0001", "C1", b.card()["lease"]["id"]) or {}).get("child"))
    os.kill(b.until(lambda: b.card()["lease"]["pid"]), signal.SIGKILL); c = b.end()[0]; eq((c["status"], c["error"], len(c["attempts"])), ("failed", "lease", 2)); eq([e[0] for e in b.events()], ["wave"])
    b.until(lambda: not alive(g2["pid"]), what="남은 CLI 2")

def t_expire(b):
    """갱신이 끊긴 실행권(일꾼 정지)은 만료 → 다른 시도가 이어 받고, 깨어난 예전 시도의 결과는 등록되지 않음"""
    b.give("wait,ok"); b.until(lambda: b.got("C1", 0)); old = b.until(lambda: b.card()["lease"]["pid"] and b.card()["lease"])
    os.kill(old["pid"], signal.SIGSTOP); b.go("C1")
    try:
        time.sleep(1); b.ok("cards", "T-0001"); eq(b.card()["lease"]["id"], old["id"], "기한 전에는 그대로")
        b.until(lambda: "실행" in b.ok("cards", "T-0001") and len(b.card()["attempts"]) == 2, what="만료"); c = b.end()[0]
        eq((c["status"], b.read(c["result"]).splitlines()[0]), ("done", "결론 1")); before = b.read("task.json")
    finally: os.kill(old["pid"], signal.SIGCONT)
    b.until(lambda: not alive(old["pid"]), what="예전 일꾼 종료"); time.sleep(0.5)
    c = b.card(); eq((c["status"], b.read(c["result"]).splitlines()[0], c["attempts"][0]["status"]), ("done", "결론 1", "lost")); eq(len(b.events()), 1)

def t_fence(b):
    """등록은 지금 실행권만: 틀린 id · 두 번 등록 · 붙은 실행권에 다시 붙기"""
    b.give("wait"); le = b.until(lambda: b.card()["lease"]["pid"] and b.card()["lease"]); n = len(b.task()["log"])
    out = {"status": "done", "text": "가짜"}
    eq(b.store.finish_card("T-0001", "C1", "nope", out), None); eq(b.store.finish_card("T-0001", "C1", None, out), None); eq(b.store.attach_card("T-0001", "C1", le["id"]), None)
    eq(b.store.expire_card("T-0001", "C1", le["id"]), False); eq(b.store.claim_card("T-0001", "C1"), None); eq(len(b.task()["log"]), n)
    b.go("C1"); b.end(); eq(b.store.finish_card("T-0001", "C1", le["id"], out), None); assert "가짜" not in b.read("cards/C1/result.md"); eq(b.store.finish_card("T-0099", "C1", "x", out), None)

def t_limits(b):
    """동시 3 · 작업당 12 · 같은 ID · 없는 입력 · 저장소 없는 worktree · 도는 카드가 있으면 완료 거절"""
    b.no("찾을 수 없", "delegate", "T-0001", "--to", "Codex", "--goal", "x", "--inputs", "없는파일"); b.no("git 저장소", "delegate", "T-0001", "--to", "Codex", "--goal", "x", "--write", "worktree")
    b.no("부를 수 있는 AI", "delegate", "T-0001", "--to", "Gemini", "--goal", "x"); b.no("--budget", "delegate", "T-0001", "--to", "Codex", "--goal", "x", "--budget", "많이")
    b.no("필요합니다", "delegate", "T-0001", "--to", "Codex"); eq(b.task().get("cards"), None)
    for i in range(3): b.give("wait", "--card", "c{}".format(i + 1))
    b.no("3개까지", "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok")
    b.no("끝나지 않은 카드", "done", "T-0001"); b.no("아직 도는", "delegate", "T-0001", "--retry", "C1")
    for i in range(3): b.go("C{}".format(i + 1))
    b.end("C1", "C2", "C3"); b.no("이미 있는", "delegate", "T-0001", "--card", "C2", "--to", "Codex", "--goal", "x")
    with b.store.edit("T-0001") as t: t["cards"] += [dict(t["cards"][0], id="C{}".format(i)) for i in range(4, 13)]
    b.no("12개까지", "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.ok("done", "T-0001"); b.no("완료 작업", "delegate", "T-0001", "--to", "Codex", "--goal", "x")

def t_sneak(b):
    """일꾼은 카드 생성 · 기록 · 중지를 못 하고 보기만"""
    b.give("sneak"); b.end(); r = json.load(open(os.path.join(b.log, "sneak.json"))); assert all("카드(T-0001/C1)" in x for x in r[:3]) and "카드 시험 작업" in r[3], r; eq(len(b.task()["cards"]), 1)

def t_files(b):
    """결과 파일: 보통 파일만, 링크 · 숨김 제외, 읽기 권한"""
    b.give("files", "--write", "folder"); c = b.end()[0]; eq(c["files"], ["a.txt", "sub/b.csv", "x.html"]); eq(sorted(os.listdir(b.path("cards/C1/files"))), ["1.bin", "2.bin", "3.bin"])
    mine = cards.files_dir(b.store, "T-0001", "C1"); eq((b.read("cards/C1/files/2.bin"), open(os.path.join(mine, "sub/b.csv")).read()), ("1,2", "1,2")); assert mine in b.ok("cards", "T-0001", "C1")
    b.give("ok", "--write", "folder", "--card", "C9"); b.end("C9"); assert "만든 파일 없음" in b.ok("cards", "T-0001", "C9") and "만든 파일 없음" not in b.ok("cards", "T-0001", "C1")
    b.give("html", "--card", "C2"); c = b.end("C2")[0]; assert b.read(c["result"]).startswith("# C2") and b.read(c["answer"]).startswith("# C2"); r = b.read(c["result"]).splitlines(); eq(len(r), 20); assert "answer.md" in r[-1]
    eq((os.stat(b.path("cards/C1/files/2.bin")).st_mode & 0o777, os.stat(os.path.join(b.dir, "data/.agent/cards/T-0001")).st_mode & 0o077), (0o644, 0))

def t_worktree(b):
    """worktree: 저장소는 그대로, 바뀐 것은 diff 로 (커밋해 버려도)"""
    open(os.path.join(b.repo, "code.txt"), "a").write("커밋 안 함\n"); assert "커밋하지 않은" in b.give("edit", "--write", "worktree"); b.give("edit,COMMIT", "--write", "worktree")
    for c in b.end("C1", "C2"):
        eq((c["status"], c["files"]), ("done", ["changes.diff"])); d = open(os.path.join(cards.files_dir(b.store, "T-0001", c["id"]), "changes.diff")).read(); eq(d, b.read("cards", c["id"], "files/1.bin")); assert "+고침" in d and "+새 파일" in d and "커밋 안 함" not in d
        w = c["attempts"][0]["worktree"]; eq((w["path"], w["branch"]), (os.path.join(b.dir, "proj-cards", "T-0001-{}-1".format(c["id"])), "card/T-0001-{}-1".format(c["id"]))); eq(b.got(c["id"])["cwd"], os.path.realpath(w["path"]))
    eq(open(os.path.join(b.repo, "code.txt")).read(), "원본\n커밋 안 함\n"); assert "proj-cards" in b.ok("cards", "T-0001", "C1")

def t_stop(b):
    """중지 요청: SIGTERM 을 무시하는 CLI 까지 멈추고 재시도 없음 · 시간 초과"""
    b.give("stubborn"); g = b.until(lambda: b.got()); b.ok("cards", "T-0001", "C1", "--stop"); c = b.end()[0]; eq((c["status"], len(c["attempts"])), ("stopped", 1)); b.until(lambda: not alive(g["pid"]), what="CLI")
    eq([e[0] for e in b.events()], ["wave"]); b.no("도는 중이 아닙니다", "cards", "T-0001", "C1", "--stop")

def t_timeout(b):
    """시간 초과 → 실패, --retry 로 등급을 올려 다시"""
    b.give("hang,ok", "--minutes", "0.1", "--tier", "small")
    with b.store.edit("T-0001"): pass
    c = b.until(lambda: b.card()["status"] == "failed" and b.card(), secs=80); eq(c["error"], "timeout"); assert 5 < c["attempts"][0]["seconds"] < 15
    b.ok("delegate", "T-0001", "--retry", "C1", "--tier", "large", "--budget", "5M"); c = b.end()[0]
    eq((c["status"], c["model"], c["budget"], c["minutes"], len(c["attempts"])), ("done", "gpt-6.3-astra", 5000000, 0.1, 2)); eq(len(b.events(True)), 1)

def t_cancel(b):
    """작업 취소 · 삭제: 일꾼과 CLI 가 멈추고 알림 없음"""
    b.give("hang"); g = b.until(lambda: b.got()); b.store.cancel_task("T-0001", author="user"); c = b.end()[0]; eq((c["status"], b.events()), ("stopped", [])); b.until(lambda: not alive(g["pid"]), what="CLI")
    b.ok("resume", "T-0001"); b.ok("inbox", "--ack"); b.give("hang"); g = b.until(lambda: b.got("C2")); b.store.delete_task("T-0001", author="user")
    end = time.time() + 40
    while alive(g["pid"]) and time.time() < end: time.sleep(0.2)
    assert not alive(g["pid"]); assert not os.path.exists(b.path())

def t_astask(b):
    """--as-task: 별도 작업이 생기고, 끝나면 카드가 닫히며 알림 · 거기서는 위임 못 함 · 취소면 실패"""
    b.ok("delegate", "T-0001", "--to", "Claude", "--goal", "큰 덩어리", "--done-when", "문서 완성", "--as-task"); c = b.card(); eq((c["task"], c["status"]), ("T-0002", "running")); s = b.task(2)
    eq((s["status"], s["agent"], s["related"], s["card_of"]), ("queued", "Claude", ["T-0001"], {"task": "T-0001", "card": "C1"})); assert "문서 완성" in s["instruction"]
    assert "[새 작업] T-0002" in b.ok("inbox"); b.ok("start", "T-0002"); b.no("카드에서 다시", "delegate", "T-0002", "--to", "Codex", "--goal", "x"); b.ok("cards", "T-0001"); eq(b.card()["status"], "running")
    b.ok("done", "T-0002", "-m", "결론: 됨"); eq((b.card()["status"], b.read("cards/C1/result.md")), ("done", "결론: 됨\n")); eq([e[0] for e in b.events()], ["wave"])
    b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "둘째", "--as-task"); b.ok("cancel", "T-0003"); eq((b.card("C2")["status"], b.card("C2")["error"]), ("failed", "task"))
    b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "셋째", "--as-task"); b.ok("delete", "T-0004", "--yes"); eq(b.card("C3")["message"], "삭제됨")

def t_race(b):
    """동시에 다섯 번 맡겨도 3개만 · 여러 프로세스가 함께 거둬도 재시도 하나"""
    ps = [subprocess.Popen([PY, "-m", "devtrack", "delegate", "T-0001", "--to", "Codex", "--goal", "MODE=hang,wait"], env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(5)]
    eq(sorted(p.wait(60) for p in ps), [0, 0, 0, 1, 1]); eq(len(b.task()["cards"]), 3)
    b.until(lambda: b.got("C1")); runner = b.until(lambda: b.card()["lease"]["pid"]); mon = next(r for r in b.task()["runs"] if r["card"] == "C1")["runner"]["pid"]
    os.kill(mon, signal.SIGKILL); os.kill(runner, signal.SIGKILL)
    ps = [subprocess.Popen([PY, "-m", "devtrack", "cards", "T-0001"], env=b.env, cwd=b.dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(4)]
    for p in ps: p.wait(60)
    b.until(lambda: b.got("C1", 1)); eq(len(b.card()["attempts"]), 2); b.go("C1"); eq(b.end()[0]["status"], "done")

def t_missing(b):
    """CLI 가 없음 → 실패로 닫힘"""
    b.env["DEVTRACK_MUSE"] = "/nope"; b.env["PATH"] = "/usr/bin:/bin"; b.env["HOME"] = b.dir; b.give("ok", to="Muse"); eq(b.end()[0]["error"], "missing")

def t_english(b):
    """영어 작업의 지시서 · 기록 · 알림"""
    b.give("edit" if False else "ok", "--done-when", "tests pass"); c = b.end()[0]; p = b.read("cards/C1/card.md"); assert "## Done when" in p and "Status: done" in p and "목표" not in p
    assert "Wave 1 finished: 1 card(s) — done 1" == b.events()[0][2], b.events()

def t_server(b):
    """결과 파일은 실시간 서버에서 내려받기로만"""
    import http.client, socket
    b.give("files", "--write", "folder"); b.end(); s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([PY, "-m", "devtrack", "serve", "--port", str(port)], env=b.env, cwd=b.dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def get(path):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5); c.request("GET", path); r = c.getresponse(); r.read(); return r
    try:
        for path in ("/data/tasks/T-0001/cards/C1/files/3.bin", "/data/tasks/T-0001/cards/C1/%66iles/3.bin"):
            r = b.until(lambda: get(path)); eq((r.status, r.getheader("Content-Type"), r.getheader("Content-Disposition")), (200, "application/octet-stream", "attachment"))
        eq(get("/data/tasks/T-0001/cards/C1/result.md").getheader("Content-Disposition"), None); eq(get("/data/tasks/T-0001/cards/C1/files/x.html").status, 404)
    finally: p.kill()

def t_nospawn(b):
    """실행기가 일꾼을 띄우지 못함: 바로 실패 · 종료 코드 1 · 알림, 재시도 없음"""
    from devtrack import runs
    real = b.store._give_lease
    def bad(t, card, author=None): real(t, card, author); t["runs"][-1]["cwd"] = "/없는폴더"
    b.store._give_lease = bad
    card = b.store.start_card("T-0001", {"wave": None, "agent": "Codex", "tier": "small", "model": "m", "effort": "low", "goal": "MODE=ok", "inputs": [], "done_when": [], "budget": 100000, "minutes": 1, "write": "none"})
    with b.store.edit("T-0001") as t: pass
    saved = dict(os.environ); os.environ.update(b.env)
    try:  # 실행기 자신은 떠야 하므로 spawn 의 cwd 만 바꾼다
        import subprocess as sp; P = sp.Popen
        runs.subprocess.Popen = lambda *a, **k: P(*a, **dict(k, cwd=b.dir)); c = cards.launch(b.store, "T-0001", card)
    finally: runs.subprocess.Popen = P; os.environ.clear(); os.environ.update(saved)
    eq((c["status"], c["error"], len(c["attempts"])), ("failed", "spawn", 1)); assert "없는폴더" in c["message"], c; eq([e[0] for e in b.events()], ["wave"]); b.until(lambda: b.task()["runs"][0]["status"] == "failed", what="실행 기록")

def t_nomonitor(b):
    """실행기만 kill -9: 일꾼이 계속 돌고, 감시 끊김으로 표시된 뒤에도 중지가 됨 · 작업 취소도"""
    for cid, stop in (("C1", lambda: b.ok("cards", "T-0001", "C1", "--stop")), ("C2", lambda: b.store.cancel_task("T-0001", author="user"))):
        b.give("hang"); g = b.until(lambda: b.got(cid)); run = lambda: next(r for r in b.task()["runs"] if r["card"] == cid)
        os.kill(b.until(lambda: run()["runner"]["pid"]), signal.SIGKILL); time.sleep(0.5); b.ok("runs", "T-0001"); eq((run()["status"], b.card(cid)["status"]), ("lost", "running"))
        stop(); c = b.end(cid)[0]; eq((c["status"], len(c["attempts"])), ("stopped", 1)); b.until(lambda: not alive(g["pid"]), what="CLI")
    b.no("이미 끝난", "runs", "T-0001", "--stop", "R-1")

def t_stopdone(b):
    """결과를 다 받은 뒤라도 등록 전에 중지 · 취소됐으면 결과를 올리지 않음"""
    b.give("wait"); b.until(lambda: b.got("C1")); le = b.card()["lease"]; mon = b.task()["runs"][0]["runner"]["pid"]  # CLI 가 뜬 뒤에 — 실행권을 적는 도중에 얼리면 기록 잠금을 쥔 채 멈춘다
    os.kill(mon, signal.SIGKILL); os.kill(le["pid"], signal.SIGSTOP); b.ok("cards", "T-0001", "C1", "--stop")
    try:
        with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["lease"]["pid"] = None
        c = b.store.finish_card("T-0001", "C1", le["id"], {"status": "done", "text": "늦은 결과", "checked": True, "usage": {"calls": 1, "weighted": 5}})
    finally: os.kill(le["pid"], signal.SIGCONT)
    eq((c["status"], c.get("result"), c["attempts"][0]["usage"]["weighted"]), ("stopped", None, 5)); assert not os.path.exists(b.path("cards/C1/result.md"))

def t_stale(b):
    """기한이 지난 실행권은 아무도 거두지 않았어도 연결 · 갱신 · 등록이 안 됨. 거두면 다시 돈다"""
    spec = {"wave": None, "agent": "Codex", "tier": "small", "model": "m", "effort": "low", "goal": "MODE=ok", "inputs": [], "done_when": [], "budget": 100000, "minutes": 1, "write": "none"}
    card = b.store.start_card("T-0001", spec); lid = card["lease"]["id"]
    def until(v):
        with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["lease"]["until"] = v
    until(time.time() - 1); before = b.read("task.json")
    eq(b.store.attach_card("T-0001", "C1", lid), None); eq(cards.renew(b.store, "T-0001", "C1", lid), False); eq(b.store.finish_card("T-0001", "C1", lid, {"status": "done", "text": "늦음"}), None); eq(b.read("task.json"), before)
    until(time.time() + 60); eq(cards.renew(b.store, "T-0001", "C1", lid), True); until(0); eq(b.store.expire_card("T-0001", "C1", lid), False)
    os.unlink(cards._beat_path(b.store, "T-0001", "C1", lid)); b.ok("cards", "T-0001"); c = b.end()[0]; eq((c["status"], [a["status"] for a in c["attempts"]]), ("done", ["lost", "done"]))

def t_renew_late(b):
    """갱신을 쓰는 사이에 앞선 기한이 지나면 되살아나지 않고, 그 틈의 등록도 막힘"""
    import threading
    card = b.store.start_card("T-0001", {"wave": None, "agent": "Codex", "tier": "small", "model": "m", "effort": "low", "goal": "MODE=ok", "inputs": [], "done_when": [], "budget": 100000, "minutes": 1, "write": "none"}); lid = card["lease"]["id"]
    real, wrote = b.store._write_json, threading.Event()
    def slow(path, obj, mode=0o644):
        if "C1." not in path or wrote.is_set(): return real(path, obj, mode)
        time.sleep(1.5); real(path, obj, mode); wrote.set(); time.sleep(0.5)  # 저장이 기한을 넘기고, 다시 보기 전에 등록이 끼어듦
    with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["lease"]["until"] = time.time() + 1
    b.store._write_json = slow; got = []; th = threading.Thread(target=lambda: got.append(cards.renew(b.store, "T-0001", "C1", lid))); th.start(); assert wrote.wait(10)
    assert not cards.lease_alive(b.store, "T-0001", b.card())  # 확정되지 않은 갱신은 아무도 기한으로 읽지 않는다
    eq(b.store.finish_card("T-0001", "C1", lid, {"status": "done", "text": "늦음"}), None); th.join(); eq(got, [False]); eq(b.card()["status"], "running")
    b.store._write_json = real; eq(cards.renew(b.store, "T-0001", "C1", lid), False); eq(b.store.expire_card("T-0001", "C1", lid), True); eq(b.card()["status"], "queued")

def t_renew_frozen(b):
    """갱신을 쓴 직후 멈춘 다른 컴퓨터의 일꾼(별도 프로세스): 늦게 쓴 새 기한이 아니라 앞선 기한에 바로 거둠"""
    card = b.store.start_card("T-0001", {"wave": None, "agent": "Codex", "tier": "small", "model": "m", "effort": "low", "goal": "MODE=ok", "inputs": [], "done_when": [], "budget": 100000, "minutes": 1, "write": "none"}); lid = card["lease"]["id"]
    code = """if 1:
        import os, signal, sys, time
        from devtrack import cards
        from devtrack.store import Store
        s = Store(sys.argv[1]); real = s._write_json
        def freeze(path, obj, mode=0o644):
            time.sleep(1.5); real(path, obj, mode); os.kill(os.getpid(), signal.SIGSTOP)
        s._write_json = freeze; print(cards.renew(s, "T-0001", "C1", sys.argv[2]))"""
    with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["lease"].update(until=time.time() + 1.2, host="other-host", pid=1)
    p = subprocess.Popen([PY, "-c", code, b.env["DEVTRACK_DATA"], lid], env=b.env, stdout=subprocess.PIPE)
    try:
        b.until(lambda: cards.read_beat(b.store, "T-0001", "C1", lid).get("next"), what="첫 저장"); time.sleep(0.2)
        assert cards.read_beat(b.store, "T-0001", "C1", lid)["next"] > time.time() + 1, "새 기한이 이미 지나 시험이 안 됨"
        b.ok("cards", "T-0001"); eq(len(b.card()["attempts"]), 2); eq(b.card()["attempts"][0]["status"], "lost")
        os.kill(p.pid, signal.SIGCONT); eq(p.communicate(timeout=20)[0].decode().strip(), "False")
    finally: p.kill()
    eq(b.end()[0]["status"], "done")

def fail_save(store, tid, after=0, once=True):
    """tid 의 task.json 저장을 after 번 뒤에 실패시킨다 → 되돌리는 함수"""
    real, n = store._write_json, [0]
    def bad(path, obj, mode=0o644, **k):
        if path.endswith(os.path.join(tid, "task.json")):
            n[0] += 1
            if n[0] == after + 1 or (n[0] > after and not once): raise OSError(5, "EIO")
        return real(path, obj, mode, **k)
    store._write_json = bad
    return lambda: setattr(store, "_write_json", real)

def t_save_task(b):
    """--as-task 저장 오류: 어느 쪽이 실패해도 상대 AI 에게 카드 없는 작업이 안 감 · 다시 맡기면 하나 · 되돌리지 못해도 카드가 닫힘"""
    spec = {"id": None, "wave": None, "agent": "Codex", "tier": "medium", "model": "gpt-6.2-sol", "effort": "medium", "goal": "큰 덩어리", "inputs": [], "done_when": [], "budget": 100000, "minutes": 1, "write": "none"}
    give = lambda: b.store.create_task("큰 덩어리", agent="Codex", status="queued", related=["T-0001"], created_by="Claude", card={"task": "T-0001", "spec": spec})
    for tid in ("T-0001", "T-0002"):
        undo = fail_save(b.store, tid)
        try: give(); raise AssertionError("저장 오류가 안 남")
        except OSError: pass
        finally: undo()
        eq((b.store.task_ids(), b.task().get("cards") or []), (["T-0001"], []), tid); assert "새 작업" not in b.ok("--as", "Codex", "inbox")
    s = give(); eq((s["id"], s["card_of"]["card"], b.store.task_ids()), ("T-0002", "C1", ["T-0001", "T-0002"])); eq(b.ok("--as", "Codex", "inbox").count("[새 작업]"), 1)
    r1, r2 = fail_save(b.store, "T-0003"), fail_save(b.store, "T-0001", after=1, once=False)  # 되돌리기도 실패
    try: give(); raise AssertionError("저장 오류가 안 남")
    except OSError: pass
    finally: r2(); r1()
    eq((b.card("C2")["status"], b.store.task_ids()), ("running", ["T-0001", "T-0002"])); b.ok("new", "번호를 다시 쓴 다른 작업"); eq(b.store.load("T-0003").get("card_of"), None)
    b.ok("cards", "T-0001"); eq((b.card("C2")["status"], b.card("C2")["error"], b.card("C1")["status"]), ("failed", "task", "running"))

def t_save_retry(b):
    """--retry 저장 오류: 앞선 보고 · 파일 · 지시서가 그대로 · 저장 직후 끊기면 되살린 일꾼이 새 지시서로 돌고 앞선 파일을 지움"""
    pub = os.path.join(b.dir, "pub"); b.ok("publish", "--to", pub); b.env["DEVTRACK_PUBLISH_DIR"] = pub; b.store.publish_dir = pub
    b.give("files,hang", "--write", "folder"); b.end(); there = lambda: os.path.join(pub, "data/tasks/T-0001/cards/C1/files/1.bin"); b.until(lambda: os.path.exists(there()), what="공개")
    b.until(lambda: b.task()["runs"][0]["status"] == "done"); mine = os.path.join(cards.files_dir(b.store, "T-0001", "C1"), "a.txt")
    def tree(): return {os.path.relpath(os.path.join(r, f), b.path()): open(os.path.join(r, f)).read() for r, _, fs in os.walk(b.path()) for f in fs}
    before = tree(); undo = fail_save(b.store, "T-0001")
    try: b.store.retry_card("T-0001", "C1", {"goal": "MODE=ok 새 목표"}); raise AssertionError("저장 오류가 안 남")
    except OSError: pass
    finally: undo()
    eq(tree(), before); assert os.path.exists(mine) and os.path.exists(there()) and b.card()["status"] == "done"
    real = b.store._fresh_card_dir
    def broken(*a): raise OSError(5, "EIO")
    b.store._fresh_card_dir = broken; c = b.store.retry_card("T-0001", "C1", {"goal": "MODE=ok 새 목표"}); b.store._fresh_card_dir = real  # 정리 전에 끊김
    eq((c["result"], c["files"]), (None, [])); assert "새 목표" not in b.read("cards/C1/card.md")
    with b.store.edit("T-0001") as t: cards.find_card(t, "C1")["lease"]["until"] = 0
    b.ok("cards", "T-0001"); c = b.end()[0]; eq((c["status"], c["files"]), ("done", [])); assert "새 목표" in b.got("C1", 1)["prompt"]
    assert "새 목표" in b.read("cards/C1/card.md") and not os.path.exists(mine) and not os.path.exists(there()) and not os.path.exists(b.path("cards/C1/files"))

def t_ids(b):
    """동시에 맡겨도 번호가 겹치지 않음: 카드 3개 + 작업으로 맡긴 카드 4개, 작업 · 카드 · 지시의 번호가 서로 맞음"""
    a = [["--goal", "MODE=wait"]] * 3 + [["--goal", "덩어리", "--as-task"]] * 4
    ps = [subprocess.Popen([PY, "-m", "devtrack", "delegate", "T-0001", "--to", "Codex"] + x, env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for x in a]
    outs = [p.communicate(timeout=60)[0].decode() for p in ps]; eq([p.returncode for p in ps], [0] * 7, outs)
    cs = b.task()["cards"]; eq([c["id"] for c in cs], ["C{}".format(i) for i in range(1, 8)]); subs = [c for c in cs if c.get("task")]; eq(len({c["task"] for c in subs}), 4)
    for c in subs:
        s = b.store.load(c["task"]); eq(s["card_of"], {"task": "T-0001", "card": c["id"]}); assert "카드 {} 입니다".format(c["id"]) in s["instruction"], s["instruction"]
    n = len(b.store.task_ids()); b.no("이미 있는", "delegate", "T-0001", "--card", "C4", "--to", "Codex", "--goal", "x", "--as-task"); eq(len(b.store.task_ids()), n)

def t_retry_clear(b):
    """다시 돌린 카드: 앞선 시도의 보고 · 파일이 도는 동안에도 중지 뒤에도 안 보임 (공개 폴더도)"""
    pub = os.path.join(b.dir, "pub"); b.ok("publish", "--to", pub); b.env["DEVTRACK_PUBLISH_DIR"] = pub; there = lambda *p: os.path.exists(os.path.join(pub, "data/tasks/T-0001/cards/C1", *p))
    b.give("files,hang", "--write", "folder"); b.end(); b.until(lambda: there("files", "1.bin") and there("result.md"), what="공개")
    b.ok("delegate", "T-0001", "--retry", "C1", "--done-when", "다른 기준")
    def clean():
        c = b.card(); eq((c["result"], c["answer"], c["files"], c["checked"]), (None, None, [], None)); eq(os.listdir(b.path("cards/C1")), ["card.md"]); assert not there("files") and not there("result.md") and there("card.md")
        o = b.ok("cards", "T-0001", "C1"); assert "파일 만듦" not in o and "결과 파일" not in o, o
    clean(); b.until(lambda: b.got("C1", 1)); b.ok("cards", "T-0001", "C1", "--stop"); eq(b.end()[0]["status"], "stopped"); clean()

def t_stop_late(b):
    """결과를 등록한 카드는 실행 기록이 아직 '실행 중' 이어도 중지 요청을 거절"""
    b.give("ok"); b.end(); b.until(lambda: b.task()["runs"][0]["status"] == "done")
    with b.store.edit("T-0001") as t: t["runs"][0]["status"] = "running"
    b.no("이미 끝난", "runs", "T-0001", "--stop", "R-1"); assert not b.task()["runs"][0].get("stop_requested")
    with b.store.edit("T-0001") as t: t["runs"][0]["status"] = "done"

def t_wake_late(b):
    """멈췄다 기한 뒤에 깨어난 일꾼(거둔 쪽 없음): 예전 결과를 올리지 않고 스스로 거둬 한 번 다시"""
    b.give("wait,ok"); b.until(lambda: b.got("C1", 0)); le = b.until(lambda: b.card()["lease"]["pid"] and b.card()["lease"])
    os.kill(le["pid"], signal.SIGSTOP); b.go("C1"); time.sleep(8); eq(len(b.card()["attempts"]), 1); os.kill(le["pid"], signal.SIGCONT)
    c = b.end()[0]; eq((c["status"], b.read(c["result"]).splitlines()[0], [a["status"] for a in c["attempts"]]), ("done", "결론 1", ["lost", "done"]))

def t_wave_read(b):
    """첫 실패 알림을 읽은 뒤 도는 묶음에 카드를 더해도 다음 실패를 다시 '첫 실패' 로 알리지 않음 · 끝나면 알림"""
    b.give("wait"); b.give("incomplete"); b.end("C2"); eq(len(b.events(True)), 1); b.ok("inbox"); b.ok("inbox", "--ack"); eq(b.events(True), [])
    b.give("crash"); b.end("C3"); eq(b.events(True), []); b.ok("delegate", "T-0001", "--retry", "C2"); b.end("C2"); eq(b.events(True), [])
    b.go("C1"); b.end("C1"); eq([e[0] for e in b.events(True)], ["wave"])

if __name__ == "__main__":
    tests = {k[2:]: v for k, v in list(globals().items()) if k.startswith("t_")}
    tests = {k: v for k, v in tests.items() if not sys.argv[1:] or k in sys.argv[1:]}
    def one(item):
        name, f = item; t0 = time.time(); b = None
        try:
            b = Box("Write the halo exchange cards for the ocean model" if name == "english" else "카드 시험 작업", repo=name == "worktree"); f(b); return name, None, time.time() - t0
        except Exception: return name, traceback.format_exc(), time.time() - t0
        finally:
            if b: b.close()
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(7) as ex:
        for name, err, dt in ex.map(one, sorted(tests.items(), key=lambda x: x[0] != "timeout")):
            bad += bool(err); print("{} {:<10} {:.0f}s {}".format("FAIL" if err else "ok  ", name, dt, tests[name].__doc__), flush=True)
            if err: print(err[-1500:])
    print("실패 {} / {}".format(bad, len(tests))); sys.exit(bool(bad))
