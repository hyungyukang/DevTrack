"""실행기(watch --claude · --codex · -- 명령) 시험: 가짜 CLI(fake_watch.py)로 실패 · 끊김 · 한도 · 다시 켜기. python3 test_watch.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, shutil, signal, socket, time
import util
from util import Box, eq, until
from devtrack import TaskMissing, cli, runner
from devtrack.store import pid_alive

FAKE = os.path.join(util.HERE, "fake_watch.py"); ONCE = ("--once", "--timeout", "8", "--interval", "1")


class WatchBox(Box):
    def __init__(self):
        Box.__init__(self); os.mkdir(self.at("log")); self.env.update(FAKE_LOG=self.at("log"), DEVTRACK_RETRY_AFTER="0.1,0.1,0.1", DEVTRACK_WATCH_PAUSE="1"); self.up = []
        for n in ("claude", "codex"): self.env["DEVTRACK_" + n.upper()] = self.put("exe/" + n, '#!/bin/sh\nexec {} {} {} "$@"\n'.format(util.PY, FAKE, n), exe=True)
    def calls(self): return [json.load(open(self.at("log", "call-%d" % i))) for i in range(sum(f.startswith("call-") and "." not in f for f in os.listdir(self.at("log"))))]
    def watch(self, *a, **env): p = self.start("watch", *(a + ("--interval", "1")), **env); self.up.append(p); return p
    def logs(self, tid="T-0001"): return [e["message"] for e in self.task(tid)["log"]]
    def done(self, tid="T-0001", n=1): until(lambda: self.task(tid)["status"] == "done" and len(self.calls()) >= n, what="완료 — " + str(self.logs(tid)[-4:]))
    def close(self):
        for p in self.up:
            if p.poll() is None: p.kill()
            p.communicate()
        for c in self.calls():
            try: os.killpg(c["pid"], signal.SIGKILL)
            except OSError: pass
        Box.close(self)


def t_once(b):
    """새 작업을 그 작업의 모델로 돌리고, 메시지는 같은 대화로. 지시문은 명령줄(ps)에 보이지 않고 128KB 를 넘어도 됨"""
    for ai, model in (("Claude", "claude-opus-5-6"), ("Codex", "gpt-6.2-sol")):
        k = len(b.calls()); t = b.new("비밀 제목 " + ai, "--agent", ai, "--model", model, "-i", "비밀 지시"); b.ok("watch", "--" + ai.lower(), *ONCE); eq(b.task(t)["status"], "done"); [b.ok("--as", "user", "comment", t, "가" * 20000 + " 끝말") for _ in range(3)]; b.ok("watch", "--" + ai.lower(), *ONCE)
        c = b.calls()[k:]; eq([(x["resume"], model in x["argv"]) for x in c], [(False, True), (True, True)]); eq(c[0]["sid"], c[1]["sid"]); assert "끝말" in c[1]["prompt"] and "비밀 지시" in c[0]["prompt"] and not any("비밀" in y or "끝말" in y for x in c for y in x["argv"]), c[0]["argv"]; eq(b.store.inbox(task=t), [])

def t_retry(b):
    """시작한 뒤 실패해도 작업이 사라지지 않음: 같은 대화로 이어서 다시. 끝내 안 되면 멈췄다고 알리고, 다시 켜면 이어서"""
    for ai in ("claude", "codex"):
        k = len(b.calls()); t = b.new("A", "--agent", ai.capitalize(), "-i", "할 일"); p = b.watch("--" + ai, FAKE_DO=",".join(["done"] * k + ["start-fail", "fail"])); b.done(t, k + 3); p.terminate(); p.wait(); c = b.calls()[k:]
        eq([x["resume"] for x in c], [False, True, True], ai); eq(len({x["sid"] for x in c}), 1); assert "할 일" not in c[0]["argv"] and "도중에 끊겨" in c[1]["prompt"] and "[새 작업]" in c[1]["prompt"], c[1]["prompt"]
        bad = [e for e in b.task(t)["log"] if "실패했습니다" in e["message"]]; eq(len(bad), 2); assert "(1/3)" in bad[0]["message"] and "모델이 바쁩니다" in bad[0]["detail"], bad[0]
    k = len(b.calls()); t = b.new("B", "--agent", "Claude", "-i", "할 일을 해 주세요"); p = b.watch("--claude", FAKE_DO=",".join(["start-fail"] * 99)); until(lambda: any("멈춥니다" in m for m in b.logs(t))); time.sleep(1.5); eq(len(b.calls()) - k, 4); p.terminate(); p.wait()
    b.watch("--claude"); b.done(t, k + 5); assert b.calls()[-1]["resume"]

def t_died(b):
    """이어 가던 대화가 한참 일하다 죽으면 처음부터 새 대화로 하지 않고 그 대화로. 정말 열지 못한 대화만 새로"""
    t = b.new("A", "--agent", "Claude", "-i", "할 일을 해 주세요"); b.ok("watch", "--claude", *ONCE); b.ok("--as", "user", "comment", t, "더"); p = b.watch("--claude", FAKE_DO="done,die"); until(lambda: len(b.calls()) == 3); until(lambda: not b.store.inbox(task=t)); p.terminate(); p.wait()
    eq([x["resume"] for x in b.calls()], [False, True, True]); eq(len({x["sid"] for x in b.calls()}), 1); b.ok("--as", "user", "comment", t, "또"); b.ok("watch", "--claude", *ONCE, FAKE_DO="done,done,done,noopen"); c = b.calls()[3:]; eq([x["resume"] for x in c], [True, False]); assert any("이어 가지 못해" in m for m in b.logs(t))

def t_killed(b):
    """실행기를 끄면(SIGTERM · 터미널 닫힘) AI 도 멈추고, 갑자기 죽어 AI 가 남았으면 다시 켤 때 멈춤. 어느 쪽이든 같은 대화로 이어 감"""
    for i, sig in enumerate((signal.SIGTERM, signal.SIGHUP, signal.SIGKILL)):
        ai = ("claude", "codex", "claude")[i]; k = len(b.calls()); t = b.new("A%d" % i, "--agent", ai.capitalize(), "-i", "할 일을 해 주세요"); p = b.watch("--" + ai, FAKE_DO=",".join(["done"] * k + ["hang"])); until(lambda: len(b.calls()) == k + 1 and b.task(t)["status"] == "in_progress"); pid = b.calls()[-1]["pid"]; time.sleep(1.2)
        p.send_signal(sig); p.wait(); eq(pid_alive(pid), sig == signal.SIGKILL, sig); eq(any("다시 켜면" in m for m in b.logs(t)), sig != signal.SIGKILL); p = b.watch("--" + ai); b.done(t, k + 2); p.terminate(); p.wait(); eq(pid_alive(pid), False); c = b.calls()[k:]; eq((c[1]["resume"], c[1]["sid"]), (True, c[0]["sid"]))

def t_storage(b):
    """기록 폴더에 잠깐 쓸 수 없어도 실행기는 끝나지 않고, 풀리면 이어서. 끝낸 일은 다시 하지 않음"""
    t = b.new("A", "--agent", "Claude", "-i", "할 일을 해 주세요"); p = b.watch("--claude"); b.done(t); time.sleep(1); d = os.path.join(b.data, ".agent"); os.chmod(d, 0o500)
    try: b.store.add_user_comment(t, "더"); time.sleep(4); eq(p.poll(), None)
    finally: os.chmod(d, 0o700)
    until(lambda: not b.store.inbox(task=t)); time.sleep(1); eq((p.poll(), len(b.calls())), (None, 2))

def t_blip(b):
    """잠깐 읽지 못한 것을 '없음' 으로 보고 끝내지 못한 실행의 기록을 지우거나 덮지 않음. 삭제가 확실한 작업 · 끝낸 것만 지움"""
    A, B, C = (b.new(x, "--agent", "Claude", "-i", "x") for x in "ABC"); st = b.store; load = st.load; u = runner.Unfinished(st, "Claude"); kept = lambda: sorted(json.load(open(u.path))); [u.begin(t, [{"task_id": t}], 0) for t in (A, B)]; [u.failed(t, "실패") for t in (A, B)]
    def blink(kind):
        def f(tid):
            if tid == A: raise kind
            return load(tid)
        return f
    for e in (TaskMissing("안 보임"), OSError(116, "Stale file handle"), ValueError("반쪽")):
        st.load = blink(e); eq((sorted(u.mine()), kept()), ([B], [A, B]), repr(e))
        try: u.items(A, []); assert 0
        except type(e): pass
        st.load = load; eq(sorted(u.mine()), [A, B])
    def broken(p, *a, **k):
        if p == u.path: raise bad
        return open(p, *a, **k)
    for bad in (FileNotFoundError(2, "없음"), OSError(116, "Stale file handle")):
        runner.open = broken
        try:
            for f in (u.mine, lambda: u.begin(C, [], 0), lambda: u.get(A)):
                try: f(); assert 0, "오류가 안 남"
                except OSError: pass
            u.child(A, 1); v = runner.Unfinished(st, "Claude"); v.restart(); u.clear(B)
        finally: del runner.open
        eq(kept(), [A, B]); eq(sorted(u.mine()), [A]); assert u.next_at() is not None and kept() == [A]; u.begin(B, [], 0); eq(sorted(u.mine()), [A, B])
        u._set(A, dict(u.get(A), stopped=True, n=4)); eq((v.get(A)["stopped"], v.get(A)["n"], sorted(v.due())), (False, 0, [A, B])); eq(v.get(A)["stopped"], False)
    b.ok("--as", "user", "delete", A, "--yes"); eq((sorted(u.mine()), kept()), ([B], [B])); open(u.path, "w").write("{반쪽"); eq(u.mine(), {}); assert "반쪽" in open(u.path + ".bad").read(); os.remove(u.path) if os.path.exists(u.path) else None; eq(u.mine(), {}); u.begin(C, [], 0); eq(kept(), [C])

def t_blip_run(b):
    """실패한 뒤 다시 할 차례에 기록을 잠깐 읽지 못해도, 풀리면 이어서 끝냄"""
    t = b.new("A", "--agent", "Claude", "-i", "할 일을 해 주세요"); p = b.watch("--claude", FAKE_DO="start-fail", DEVTRACK_RETRY_AFTER="3,3"); until(lambda: any("(1/2)" in m for m in b.logs(t))); f = os.path.join(b.data, ".agent", "watch-unfinished-Claude.json"); until(lambda: (json.load(open(f)).get(t) or {}).get("at")); os.chmod(f, 0)
    time.sleep(5); eq((p.poll(), len(b.calls())), (None, 1)); os.chmod(f, 0o600); b.done(t, 2); assert b.calls()[1]["resume"]; until(lambda: json.load(open(f)) == {})

def t_one(b):
    """같은 AI 의 실행기는 하나만: 이 컴퓨터 · 다른 로그인 노드. 다른 프로그램이 다시 쓴 번호는 막지 않음"""
    p = b.watch("--claude"); f = os.path.join(b.data, ".agent", "watch-Claude.pid"); until(lambda: os.path.exists(f)); b.no("이미 실행 중", "watch", "--claude", *ONCE); p.terminate(); p.wait(); eq(os.path.exists(f), False)
    for text in ("1", "1\n{}\n123".format(socket.gethostname())): open(f, "w").write(text); eq(b.run("watch", "--claude", "--once", "--timeout", "1")[0], 3)
    L = os.path.join(b.data, ".agent", "listeners"); os.makedirs(L, exist_ok=True); json.dump({"kind": "watch", "agent": "Claude", "pid": 5, "host": "login99"}, open(L + "/x.json", "w")); b.no("login99", "watch", "--claude", *ONCE); ls = json.dumps(b.store.listeners()); assert "login99" not in ls, ls

def t_reload(b):
    """DevTrack 이 고쳐지면 쉬는 동안 같은 PID 로 스스로 다시 켬 (켜지지 않는 코드로는 안 켬). 실패로 남긴 입력을 다시 하지는 않음"""
    for d in ("bin", "devtrack", "docs", "web"): shutil.copytree(os.path.join(util.REPO, d), b.at("app", d), ignore=shutil.ignore_patterns("__pycache__"))
    env = {"PYTHONPATH": b.at("app"), "DEVTRACK_RELOAD_AFTER": "1"}; t = b.new("A", "--agent", "Claude", "-i", "할 일을 해 주세요"); src = b.at("app", "devtrack", "__init__.py"); p = b.watch("--claude", **env); b.done(t); text = open(src).read(); open(src, "w").write("(" + text); time.sleep(4); eq(p.poll(), None); eq(b.store.listeners(seen=False)[0]["kind"], "watch")
    was = lambda: [x["started_at"] for x in b.store.listeners(seen=False)]; old = was(); open(src, "w").write(text + "\nNEW = 1\n"); until(lambda: was() and was() != old, what="다시 켬"); eq(p.poll(), None); b.ok("--as", "user", "comment", t, "더"); until(lambda: len(b.calls()) == 2 and not b.store.inbox(task=t)); p.terminate(); o = p.communicate()[0].decode(); assert "새로 고쳐져" in o, o

def t_limit(b):
    """토큰 한도 문구와 리셋 시각: Claude · Codex"""
    now = time.mktime((2026, 12, 25, 12, 0, 0, 0, 0, -1)); hour = 3600
    for text, at in (("You've hit your 5-hour limit · resets 3pm", 3 * hour), ("You've hit your usage limit. Upgrade to Pro or try again at 3:40 PM.", 3 * hour + 2400), ("You've hit your usage limit. Try again in 2 days 5 hours.", 53 * hour),
                     ("You've hit your usage limit, try again at Dec 28th, 2026 1:00 PM.", 73 * hour), ("You've reached your Fable limit for this week · resets Dec 27, 12pm", 48 * hour), ("You're out of extra usage · resets 1pm", hour)):
        line = cli._usage_limit(text); assert line, text; eq(cli._limit_reset_at(line, now) - now, at, text)
    eq(cli._usage_limit("stream error: try again"), None)

def t_command(b):
    """watch --agent <이름> -- 명령: 정한 명령으로 그 AI 의 입력만 (지시문은 마지막 인자)"""
    sh = b.put("ai.sh", '#!/bin/bash\necho "$1" >> {0}\n{1} -m devtrack start $DEVTRACK_TASK; {1} -m devtrack done $DEVTRACK_TASK -m ok\n'.format(b.at("got"), util.PY), exe=True); x = b.new("X", "--agent", "Claude", "-i", "할 일을 해 주세요"); t = b.new("B", "--agent", "Codex", "-i", "할 일을 해 주세요")
    b.ok("watch", "--agent", "Codex", *(ONCE + ("--", sh))); eq((b.task(t)["status"], b.task(x)["status"]), ("done", "queued")); assert "[새 작업]" in open(b.at("got")).read()


if __name__ == "__main__": util.main(globals(), WatchBox)
