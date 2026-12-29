"""devtrack tmux — 세션 메모 · 다시 켜기 · 끊긴 실행 알림. 시험마다 따로 켠 tmux 서버(소켓)와 임시 홈을 쓴다. python3 test_tmux.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import datetime, json, os, shutil, signal, subprocess, sys, time
from util import HERE, PY, REPO, Box, eq, main, until
from devtrack import DevTrackError, doctor, tmux

SLEEP = "import time; time.sleep(400)"


class T(Box):
    def __init__(self):
        Box.__init__(self); self.memo = self.at("cfg", "devtrack", "sessions.txt"); os.makedirs(self.at("home")); self.store.ensure()
        self.env.update(HOME=self.at("home"), DEVTRACK_TMUX_SOCKET=self.at("s"), DEVTRACK_TMUX_SETTLE="2"); self.login()
    def login(self, **more):  # 켤 때 읽는 로그인 환경
        keep = {k: v for k, v in self.env.items() if k.startswith(("DEVTRACK_", "XDG_", "CLAUDE_", "CODEX_", "PYTHON"))}
        self.put("home/.bash_profile", "".join("export {}='{}'\n".format(k, v) for k, v in dict(keep, PATH=":".join((REPO + "/bin", os.path.dirname(PY), os.environ["PATH"])), **more).items()))
    def tm(self, *a): return subprocess.run(["tmux", "-S", self.at("s")] + list(a), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
    def open(self, name, *cmd, cwd=None): self.tm("new-session", "-d", "-s", name, "-c", cwd or self.at("cwd"), *cmd)
    def write(self, *lines): self.put("cfg/devtrack/sessions.txt", "\n".join(lines) + "\n")
    def text(self): return open(self.memo, encoding="utf-8").read()
    def see(self, *a, **env): return json.loads(self.run("tmux", "--json", *a, **env)[1])
    def states(self, *a, **env): return {x["name"]: x["state"] for x in self.see(*a, **env)["sessions"]}
    def crash(self):  # 컴퓨터가 꺼진 것처럼: 이 시험의 프로세스를 모두 SIGKILL
        from util import stop_left; stop_left(self.data)
    def pane(self, name): return int(self.tm("list-panes", "-t", "=" + name + ":", "-F", "#{pane_pid}"))


def t_save(b):
    """메모: 폴더 · 따옴표 · 환경 변수까지 그대로, 셸만 뜬 창은 뺌, 직접 쓴 줄과 순서는 남김, 꺼진 것은 --drop 때만 지움"""
    d = b.at("cwd", "my dir"); os.mkdir(d); b.put("cwd/loop.sh", "#!/bin/bash\nsleep 400\n", exe=True)
    b.no("돌고 있는 tmux 세션이 없습니다", "tmux", "save"); assert not os.path.exists(b.memo)
    b.open("one", "bash", "--norc", "-i", cwd=d); b.tm("send-keys", "-t", "one", "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 {} -c '{}' 'a b|c'".format(PY, SLEEP), "Enter")
    b.open("two", "./loop.sh"); b.open("three", "sleep 401; exec bash"); b.open("idle", "bash", "--norc", "-i"); b.open("multi", PY, "-c", "import time\ntime.sleep(400)")
    until(lambda: tmux.foreground(b.pane("one")) and tmux.foreground(b.pane("three")), 10, "명령이 뜨지 않음"); o = b.ok("tmux", "save"); assert "세션 3개" in o and "multi 의 명령은 한 줄로" in o, o
    data = "DEVTRACK_DATA={} ".format(b.data); assert b.text().count(data) == 3  # 시험의 환경에 있으므로 함께 적힌다
    s = {m["name"]: (m["cwd"], m["command"].replace(data, "")) for m in tmux.memo_sessions(tmux.read_memo(b.memo))}
    eq(s, {"one": (d, "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 {} -c '{}' 'a b|c'".format(PY, SLEEP)), "two": (b.at("cwd"), "/bin/bash ./loop.sh"), "three": (b.at("cwd"), "sleep 401")}); assert "노드: " + tmux.here() in b.text()
    b.write("# 내 줄", "gone | /tmp | sleep 1", "two | /old | old", "nodes: " + tmux.here()); o = b.ok("tmux", "save"); assert "남김  gone" in o and "바뀜  two" in o and "더함  one" in o, o
    eq([x.split(" |")[0] for x in b.text().splitlines()], ["# 내 줄", "노드: " + tmux.here(), "gone", "two", "one", "three"]); assert "old" in open(b.memo + ".bak").read()
    b.ok("tmux", "save", "--drop"); assert "gone" not in b.text(); b.tm("kill-server"); was = b.text(); b.no("메모는 그대로", "tmux", "save", "--drop"); eq(b.text(), was)
    b.write("one | /tmp"); b.no("1번째 줄", "tmux"); b.no("함께 씁니다", "tmux", "save", "one"); b.no("함께 씁니다", "tmux", "--drop")

def t_start(b):
    """켜기: 도는 것은 그대로, 부른 쪽의 AI 환경은 섞이지 않음, 바로 끝난 것은 까닭을 보이고 창을 닫아 다시 켤 수 있음, Ctrl-C 뒤에도 창은 남음"""
    flag = b.at("ready"); b.write("a | {0} | X=1 {1} -c '{2}' 'q r'".format(b.at("cwd"), PY, SLEEP), "bad | {} | test -e {} && sleep 400 # 메모".format(b.at("cwd"), flag), "nodir | {} | sleep 400".format(b.at("none")))
    eq(b.states("start", "-n"), {"a": "off", "bad": "off", "nodir": "nodir"}); eq(b.tm("ls").count("windows"), 0); b.no("메모에 없는 이름", "tmux", "start", "zz")
    rc, o, e = b.run("tmux", "start", CLAUDE_CODE_SESSION_ID="leak", TERM="tmux-256color"); assert rc == 1 and "켰음    a" in o and "실패    bad" in o and "종료 코드" not in o and "nodir" in o and "1개를 켰습니다 · 1개 실패" in o, (rc, o, e)
    pid = tmux.foreground(b.pane("a")); env = tmux.environ(pid); eq((env["X"], env["TERM"], env.get("CLAUDE_CODE_SESSION_ID"), tmux.proc(pid)[3][-1], os.readlink("/proc/%d/cwd" % pid)), ("1", tmux.TERM, None, "q r", b.at("cwd")))
    open(flag, "w").close(); o = b.run("tmux", "start", "bad", "a"); assert o[0] == 0 and "그대로  a" in o[1] and "켰음    bad" in o[1], o; eq(tmux.foreground(b.pane("a")), pid)
    b.tm("send-keys", "-t", "a", "C-c"); until(lambda: tmux.ENDED in b.tm("capture-pane", "-p", "-S", "-", "-t", "a"), 10, "Ctrl-C"); eq(b.states(), {"a": "idle", "bad": "running", "nodir": "off"}); rc, o, e = b.run("tmux", "start"); assert rc == 1 and "빈 창이 있음" in o, o

def t_reboot(b):
    """모두 갑자기 꺼진 뒤: 끊긴 실행을 알리고, 다시 켠 실행기가 하던 일은 같은 대화로 잇고 끊긴 실행은 [실행 알림] 으로 담당 AI 를 깨움"""
    b.put("ai/claude", "#!/bin/sh\nexec '{}' '{}' claude \"$@\"\n".format(PY, os.path.join(HERE, "fake_watch.py")), exe=True); la, lb = b.at("la"), b.at("lb"); os.mkdir(la); os.mkdir(lb); b.env["DEVTRACK_CLAUDE"] = b.at("ai", "claude"); b.login()
    a = b.new("A", "--dedicated", "--agent", "Claude"); r = b.new("B", "--agent", "Claude"); b.ok("start", r); b.ok("run", r, "--name", "긴 계산", "--no-wait", "--", "sleep", "400"); b.write(*("{} | {} | FAKE_LOG={} FAKE_DO=hang,hang devtrack watch --claude{}".format(n, b.at("cwd"), log, x) for n, log, x in (("wa", la, " --task " + a), ("wb", lb, ""))))
    call = lambda d, n: json.load(open(os.path.join(d, "call-%d" % n))) if os.path.exists(os.path.join(d, "call-%d" % n)) else None
    b.ok("tmux", "start"); first = until(lambda: call(la, 0), 20, "실행기가 AI 를 부르지 않음"); until(lambda: b.task(a)["status"] == "in_progress", 20, "시작"); eq(b.see()["runs"], [])
    b.crash(); s = b.see(); eq(([x["state"] for x in s["sessions"]], [(x["task"], x["run"], x["state"], x["wait"]) for x in s["runs"]]), (["off", "off"], [(r, "R-1", "gone", None)])); o = b.ok("tmux"); assert "긴 계산" in o and "꺼진 세션 2개" in o and "watch 가 꺼져 있어" in o, o
    o = b.ok("tmux", "start"); assert "저절로 다시 돌지 않는 실행 1개" in o, o
    again = until(lambda: call(la, 1), 30, "하던 일을 잇지 않음"); eq((again["resume"], again["sid"]), (True, first["sid"])); told = until(lambda: call(lb, 0), 30, "끊긴 실행을 알리지 않음"); assert "[실행 알림]" in told["prompt"] and "긴 계산" in told["prompt"], told["prompt"][:800]
    eq([x["state"] for x in b.see()["runs"]], ["told"])

def t_shutdown(b):
    """종료 신호를 받고 꺼진 뒤(보통의 재부팅): '중지됨' 으로 적힌 실행도 AI 가 확인할 때까지 알림. 사용자가 멈춘 것은 알리지 않음"""
    a = b.new("A", "--agent", "Claude"); b.ok("start", a); run = lambda i: [r for r in b.task(a)["runs"] if r["id"] == i][0]; b.write("w | {} | sleep 400".format(b.at("cwd")))
    for i, name in (("R-1", "긴 계산"), ("R-2", "멈춘 계산")): b.ok("run", a, "--name", name, "--no-wait", "--", "sleep", "400"); until(lambda: run(i)["status"] == "running", 20, "시작")
    b.ok("runs", a, "R-2", "--stop"); until(lambda: run("R-2")["status"] == "stopped", 20, "중지"); eq(b.see()["runs"], [])
    os.kill(run("R-1")["runner"]["pid"], signal.SIGTERM); until(lambda: run("R-1")["status"] == "stopped", 20, "종료 신호")
    eq([(x["run"], x["state"]) for x in b.see()["runs"]], [("R-1", "told")]); o = b.ok("tmux"); assert "실행 1개" in o and "긴 계산" in o and "아직 확인 전" in o and "멈춘 계산" not in o, o
    b.ok("inbox", "--task", a); b.ok("inbox", "--task", a, "--ack"); eq(b.see()["runs"], [])

def t_nodes(b):
    """다른 노드: 그곳에서 도는 것은 켜지 않음, 접속하지 못한 곳은 알림. 노드 이름 풀기"""
    b.put("ssh/ssh", "#!/bin/bash\nfor a; do last=$a; done\nn=${@: -2:1}; echo \"$n\" >> '%s'\n[ \"$n\" = far1 ] || exit 255\nDEVTRACK_TMUX_SOCKET='%s' exec sh -c \"echo 환영합니다; $last\"\n" % (b.at("asked"), b.at("s2")), exe=True); b.env["PATH"] = b.at("ssh") + ":" + b.env["PATH"]
    subprocess.check_call(["tmux", "-S", b.at("s2"), "new-session", "-d", "-s", "w", "-c", b.at("cwd"), "sleep", "400"], env=b.env)
    b.write("노드: far1-far3", "w | {} | sleep 400".format(b.at("cwd"))); s = b.see(); eq((s["sessions"][0]["state"], s["sessions"][0]["node"], sorted(s["silent"])), ("running", "far1", ["far2", "far3"])); eq(sorted(open(b.at("asked")).read().split()), ["far1", "far2", "far3"])
    o = b.ok("tmux", "start"); assert "far1 에서 이미 실행 중" in o and "접속하지 못한 노드: far2 far3" in o, o; eq(b.tm("ls").count("windows"), 0)
    b.ok("tmux", "save", "--nodes", "far[1-2]"); assert "노드: far[1-2]\n" in b.text(), b.text()
    eq(tmux.expand_nodes("login08-login10 a[1-2],b login09"), ["login08", "login09", "login10", "a1", "a2", "b"]); eq(tmux.expand_nodes("aurora-uan-0009 login01-03"), ["aurora-uan-0009", "login01", "login02", "login03"])
    for bad in ("-oProxyCommand=x", "n1-9999", "a;b"):
        try: tmux.expand_nodes(bad)
        except DevTrackError: continue
        raise AssertionError(bad)

def t_runs(b):
    """끊긴 실행 가려내기: 그 노드에 없음 · 이미 알림 · 볼 수 없음. 카드 · AI 가 확인한 것 · 다른 기록 폴더의 같은 번호는 따로"""
    t = b.new("A"); ago = lambda s: (datetime.datetime.now().astimezone() - datetime.timedelta(seconds=s)).isoformat(timespec="seconds")
    R = lambda i, host="n1", **k: dict({"id": i, "status": "running", "every": 600.0, "started_at": ago(9000), "checked_at": ago(300), "runner": {"host": host + ".site", "pid": 1}, "name": i}, **k)
    p = os.path.join(b.data, "tasks", t, "task.json"); d = json.load(open(p)); d["runs"] = [R("R-1"), R("R-2"), R("R-3", "n9"), R("R-4", card="C1"), R("R-5", mode="slurm", job="77"), R("R-6", status="done"), R("R-7", status="lost"), R("R-8", status="lost"), R("R-9", checked_at=ago(4000)), R("R-10", status="starting", runner=None), R("R-11", status="stopped"), R("R-12", status="stopped", stop_requested={"by": "user"}), R("R-13", status="stopped", mode="slurm", job="78", slurm={"state": "CANCELLED by 1"}), R("R-14", status="stopped")]
    d["log"] += [{"ack": a, "meta": {"run": i, "run_event": ev}, "id": "L-9" + i[2:], "ts": ago(1), "message": "x", "kind": "run"} for i, a, ev in (("R-7", False, "lost"), ("R-8", True, "lost"), ("R-11", False, "stopped"), ("R-12", False, "stopped"), ("R-13", False, "stopped"), ("R-14", True, "stopped"))]; json.dump(d, open(p, "w")); b.store.rebuild_index()
    seen = {"n1": [[t, "R-1", b.data], [t, "R-2", b.at("cwd")]], "n9": None}; got = lambda w: {x["run"]: (x["state"], x["wait"] if x["wait"] is None else round(x["wait"] / 60)) for x in tmux.broken_runs(b.store, seen, w)}
    eq(got({"n2"}), {"R-2": ("gone", 25), "R-5": ("gone", 25), "R-7": ("told", None), "R-11": ("told", None), "R-9": ("gone", 0), "R-3": ("unknown", None)}); eq((got({"n1"})["R-2"], got(set())["R-2"]), (("gone", 0), ("gone", None)))
    o = tmux.runs_text(tmux.broken_runs(b.store, seen, {"n2"})); assert "실행 5개" in o and "알 수 없는 실행 1개" in o and "약 25분 뒤" in o and "Slurm 작업 77" in o, o
    shutil.move(b.data, b.data + "x"); eq(tmux._broken(b.store, seen, set())[0], []); assert "읽지 못해" in tmux._broken(b.store, seen, set())[1][0]; shutil.move(b.data + "x", b.data)

def t_doctor(b):
    """점검: 메모 없음 · 지금 도는 것과 다름 · 같음 · 읽을 수 없는 줄"""
    os.environ["DEVTRACK_TMUX_SOCKET"] = b.at("s"); see = lambda: tmux.check(b.memo)[0][0]
    try:
        eq(see(), "info"); b.open("w", "sleep", "400"); b.write("v | /tmp | sleep 1"); eq(see(), "warn"); b.ok("tmux", "save"); eq(see(), "ok"); assert "tmux 세션 메모" in b.run("doctor")[1]; b.write("w |"); eq(see(), "warn")
    finally: del os.environ["DEVTRACK_TMUX_SOCKET"]


if __name__ == "__main__":
    if not shutil.which("tmux") or not os.path.isdir("/proc/self"): print("ok   건너뜀 0.0s tmux 나 /proc 이 없음"); sys.exit(0)
    main(globals(), T)
