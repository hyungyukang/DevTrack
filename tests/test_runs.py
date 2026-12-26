"""devtrack run · runs: 떼어 낸 실행, 기록 폴더 장애, 끊긴 실행기, Slurm. python3 test_runs.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, signal, subprocess, time
from util import PY, Box, eq, main, until
from devtrack import aicli, runs

SLURM = """#!{py}
import os, sys
d = os.path.dirname(os.path.abspath(__file__)); name = os.path.basename(sys.argv[0]); p = os.path.join(d, name + ".out")
lines = open(p).read().split("\\n---\\n"); n = p + ".n"; i = int(open(n).read()) if os.path.exists(n) else 0; open(n, "w").write(str(i + 1))
t = lines[min(i, len(lines) - 1)]
if t.startswith("!"): sys.stderr.write(t[1:]); sys.exit(1)
sys.stdout.write(t)
"""

class Runs(Box):
    def __init__(self):
        Box.__init__(self); self.env.update(DEVTRACK_RUN_POLL="0.1", DEVTRACK_AGENT="Claude"); self.t = self.new("A", "--agent", "Claude", "-i", "할 일"); self.ok("start", self.t)
    def run_(self, *a, **k): return self.ok("run", self.t, "--no-wait", *a, **k)
    def r(self, n=1): return next((r for r in self.task(self.t).get("runs") or [] if r["id"] == "R-%d" % n), {"status": "starting"})
    def ended(self, n=1, secs=30): return until(lambda: self.r(n)["status"] not in runs.ACTIVE and self.r(n), secs, "실행이 끝남")
    def going(self, n=1): return until(lambda: self.r(n)["status"] == "running" and self.r(n), 20, "실행이 돎")
    def events(self): return [e for e in self.task(self.t)["log"] if (e.get("meta") or {}).get("run_event")]
    def slurm(self, squeue, sacct):
        for n, seq in (("squeue", squeue), ("sacct", sacct), ("scontrol", ["!no"])):
            self.put("bin/" + n, SLURM.format(py=PY), exe=True); self.put("bin/" + n + ".out", "\n---\n".join(seq)); self.put("bin/" + n + ".out.n", "0")
        self.env["PATH"] = self.at("bin") + ":" + os.environ["PATH"]
    def close(self):
        for r in self.task(self.t).get("runs") or []:
            for p in ((r.get("runner") or {}).get("pid"), r.get("mode") == "process" and r.get("pid")):
                try: p and r["status"] in runs.ACTIVE and os.kill(p, signal.SIGKILL)
                except OSError: pass
        Box.close(self)

def kids(pid):
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdout=subprocess.PIPE).stdout.decode().split("\n"); m = {}
    for x in out:
        f = x.split(); len(f) == 2 and m.setdefault(int(f[1]), []).append(int(f[0]))
    todo, got = [pid], []
    while todo: p = todo.pop(); got.append(p); todo += m.get(p, [])
    return got


def t_waiter(b):
    """기다리던 devtrack run 을 자손까지 모두 죽여도(AI 도구의 '멈춤') 실행은 끝까지 돌고 결과가 남음"""
    p = b.start("run", b.t, "--", PY, "-c", "import time; time.sleep(3); print('끝까지')"); r = b.going(); tree = kids(p.pid); assert r["runner"]["pid"] not in tree and r["pid"] not in tree, (tree, r)
    for x in tree: os.kill(x, signal.SIGKILL)
    p.wait(); r = b.ended(); eq((r["status"], r["exit_code"], r["tail"]), ("done", 0, ["끝까지"])); eq([e["meta"]["run_event"] for e in b.events()], ["done"])
    eq(os.stat(b.at("data/.agent/runs")).st_mode & 0o777, 0o700); b.no("종료 코드 3", "run", b.t, "--", "sh", "-c", "exit 3")

def t_nostart(b):
    """실행기가 켜지지 못하면 기다리지 않고 바로 실패로"""
    t0 = time.time(); real = runs.BIN; runs.BIN = b.put("broken.py", "raise SystemExit('깨진 코드')")
    try:
        run, _ = b.store.add_run(b.t, runs.prepare(command=["true"], cwd=b.dir))
        try: runs.spawn(b.store, b.t, run["id"]); assert 0, "오류가 나야 함"
        except runs.DevTrackError as e: assert "깨진 코드" in str(e), e
    finally: runs.BIN = real
    eq(b.r()["status"], "failed"); assert time.time() - t0 < 10

def t_outage(b):
    """기록 폴더가 잠깐 안 보이거나 읽히지 않아도 도는 명령을 죽이지 않음 · 작업을 정말 지우면 멈춤"""
    b.run_("--", PY, "-c", "import time; time.sleep(4); print('ok')"); b.going(); d = b.at("data/tasks")
    os.rename(d, d + "x"); time.sleep(1); os.rename(d + "x", d); os.chmod(d, 0); time.sleep(1); os.chmod(d, 0o755); r = b.ended(); eq((r["status"], r["exit_code"]), ("done", 0))
    b.run_("--", "sleep", "60"); pid = b.going(2)["pid"]; b.ok("--as", "user", "delete", b.t, "--yes"); until(lambda: not runs.pid_alive(pid), 10, "지운 작업의 명령이 멈춤"); b.t = b.new("B")

def t_unwritable(b):
    """끝날 때 · 멈춤 의심일 때 기록할 수 없으면(용량 초과) 풀린 뒤에 남김"""
    b.run_("--", PY, "-c", "import time; time.sleep(1.5); print('ok')"); b.going(); d = b.at("data/tasks", b.t); os.chmod(d, 0o555); time.sleep(3); eq(b.r()["status"], "running"); os.chmod(d, 0o755)
    r = b.ended(); eq((r["status"], r["exit_code"]), ("done", 0)); eq([e["meta"]["run_event"] for e in b.events()], ["done"])
    b.run_("--stall", "0.02", "--", "sleep", "60"); b.going(2); os.chmod(d, 0o555); time.sleep(3); os.chmod(d, 0o755); until(lambda: b.r(2)["status"] == "stalled", 10, "멈춤 의심"); b.ok("runs", b.t, "R-2", "--stop"); eq(b.r(2)["status"], "stopped")

def t_lost(b):
    """실행기가 죽으면 기다리던 inbox --wait 가 깨어남. 다른 컴퓨터의 실행기는 오래 소식이 없을 때만"""
    b.ok("inbox", "--ack"); b.run_("--", "sleep", "60"); r = b.going(); os.kill(r["runner"]["pid"], signal.SIGKILL); o = b.ok("inbox", "--wait", "--timeout", "1"); assert "감시 끊김" in o, o; eq(b.r()["status"], "lost"); assert runs.pid_alive(r["pid"]); b.ok("runs", b.t, "R-1", "--stop"); eq((b.r()["status"], runs.pid_alive(r["pid"])), ("stopped", False))  # 명령만 남은 것도 멈출 수 있다
    b.run_("--", "sleep", "60"); r = b.going(2)
    def move(ago):
        import datetime
        with b.store.edit(b.t) as t: x = runs.find_run(t, "R-2"); x["runner"]["host"] = "다른곳"; x["status"] = "running"; x["checked_at"] = (datetime.datetime.now().astimezone() - datetime.timedelta(minutes=ago)).isoformat(timespec="seconds")
    os.kill(r["runner"]["pid"], signal.SIGKILL); os.kill(r["pid"], signal.SIGKILL); move(20); eq(runs.watch_lost(b.store), 0); move(40); eq(runs.watch_lost(b.store), 1); r = b.r(2); eq(r["status"], "lost"); assert "다른곳" in b.events()[-1]["message"], b.events()[-1]
    move(40); runs.stop(b.store, b.t, "R-2", "사용자", out=lambda *_: None); eq(b.r(2)["status"], "stopped")

def t_reused(b):
    """끝난 프로세스의 번호를 다른 프로그램이 다시 써도 살아 있다고 보지 않고, 멈출 때 그 프로그램을 건드리지 않음 · 좀비는 끝난 것"""
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        b.run_("--", "sleep", "60"); r = b.going(); os.kill(r["runner"]["pid"], signal.SIGKILL); os.kill(r["pid"], signal.SIGKILL)
        with b.store.edit(b.t) as t: x = runs.find_run(t, "R-1"); x["pid"] = other.pid; x["runner"]["pid"] = other.pid
        runs.stop(b.store, b.t, "R-1", "사용자", out=lambda *_: None); eq(b.r()["status"], "stopped"); time.sleep(0.3); assert other.poll() is None, "다른 프로그램을 멈춤"
    finally: other.kill()
    time.sleep(0.2); eq(runs.pid_alive(other.pid), False); other.wait()

def t_pid(b):
    """--pid: 등록할 때의 그 프로세스만 따라감. 번호를 다른 프로그램이 다시 쓰면 끝난 것이고, 멈추라고 해도(기다리는 사이에 바뀌어도) 신호를 보내지 않음"""
    f = b.at("ready"); mine = subprocess.Popen(["sleep", "60"], start_new_session=True); other = subprocess.Popen([PY, "-c", "import signal, time; signal.signal(15, signal.SIG_IGN); open({!r}, 'w').close(); time.sleep(60)".format(f)], start_new_session=True)  # SIGTERM 은 견디고 SIGKILL 에만 죽는다
    until(lambda: os.path.exists(f)); born = runs._started(other.pid); alive = lambda: time.sleep(0.2) or other.poll() is None
    def follow(started):  # 다른 프로세스를 가리키는 실행 R-2 를 이 프로세스에서 지켜보게 (정리할 때 자기를 끄지 않게 실행기 칸은 비움)
        with b.store.edit(b.t) as t: t["runs"] = t["runs"][:1] + [dict(t["runs"][0], id="R-2", pid=other.pid, pid_started=started, status="starting", runner=None)]
        m = runs.Monitor(b.store, b.t, "R-2"); m.begin(); m.stop_reason = "user"
        with b.store.edit(b.t) as t: runs.find_run(t, "R-2")["runner"] = None
        return m
    try:
        b.run_("--pid", mine.pid); eq(b.going()["pid_started"], runs._started(mine.pid)); assert born
        m = follow(born - 1); eq((b.r(2)["pid_started"], m._ended(True, 0)), (born - 1, {"rc": None})); m._stop(); assert alive(); runs.stop(b.store, b.t, "R-2", "사용자", out=lambda *_: None); eq(b.r(2)["status"], "stopped"); assert alive(), "다른 프로그램을 멈춤"
        m = follow(None); eq((b.r(2)["pid_started"], m._ended(True, 0)), (born, None)); m.born -= 1; eq(m._ended(True, 0), {"rc": None}); m.born += 1  # 시작 시각이 없던 예전 등록: 지켜보기 시작할 때 적고, 그 뒤로는 그것으로
        def later(alive, grace=0): m.born = born - 1; return False  # SIGTERM 뒤 기다리는 사이에 번호가 다시 쓰임
        m._wait_gone = later; m._stop(); assert alive(), "SIGKILL 을 다른 프로그램에"
    finally: other.kill(); other.wait()
    b.ok("runs", b.t, "R-1", "--stop"); eq((b.r()["status"], mine.wait(5)), ("stopped", -signal.SIGTERM)); b.no("프로세스가 없습니다", "run", b.t, "--no-wait", "--pid", mine.pid)

def t_children(b):
    """멈추면 SIGTERM 을 무시하는 자식까지"""
    f = b.at("kid"); b.run_("--", "sh", "-c", "(trap '' TERM; echo $$ > /dev/null; exec {} -c 'import os,signal,time; signal.signal(15, signal.SIG_IGN); open(\"{}\", \"w\").write(str(os.getpid())); time.sleep(60)') & wait".format(PY, f))
    pid = int(until(lambda: os.path.exists(f) and open(f).read(), what="자식")); b.ok("runs", b.t, "R-1", "--stop"); until(lambda: not runs.pid_alive(pid), 5, "자식이 멈춤")

def t_slurm(b):
    """대기열에서 막 빠져 sacct 가 아직 RUNNING 이면 더 묻고, 배열은 가장 나쁜 상태로, 다시 대기열로 가면 멈춤이 아니고, 끝내 모르면 모른다고"""
    go = "RUNNING||n1|job\n"
    b.slurm([go, go, ""], ["RUNNING|0:0\n", "!", "COMPLETED|0:0\n"]); b.run_("--every", "0.01", "--slurm", "7"); eq(b.ended()["status"], "done")
    b.slurm([go, go, ""], ["COMPLETED|0:0\nTIMEOUT|0:0\nCANCELLED by 5|0:0\n"]); b.run_("--every", "0.01", "--slurm", "7"); r = b.ended(2); eq((r["status"], r["slurm"]["state"]), ("failed", "TIMEOUT"))
    b.slurm([go, go, ""], ["!sacct: error"]); b.run_("--every", "0.01", "--slurm", "7"); r = b.ended(3); eq(r["status"], "lost"); assert "sacct -j 7" in b.events()[-1]["message"], b.events()[-1]
    b.slurm([go, go, "PENDING|Resources||job\n"], ["!x"]); log = b.put("job.log", ""); b.run_("--every", "0.01", "--slurm", "7", "--log", log, "--stall", "0.03"); time.sleep(4); eq((b.r(4)["status"], b.r(4)["stalls"]), ("running", 0)); b.put("bin/scancel", "#!/bin/sh\n", exe=True); b.ok("runs", b.t, "R-4", "--stop")

def t_sandbox(b):
    """Codex 샌드박스 안에서는 백그라운드로 띄우지 않고 까닭을 알림. 기다리는 것은 됨"""
    b.no("샌드박스", "run", b.t, "--no-wait", "--", "true", DEVTRACK_PIDNS="pid:[1]"); eq(b.task(b.t).get("runs") or [], []); assert "함께" not in b.ok("run", b.t, "--", "true", DEVTRACK_PIDNS="pid:[1]"); eq(b.r()["status"], "done")

def t_output(b):
    """AI 의 출력이 아주 커도 앞(대화 ID)과 뒤(답 · 사용량)를 읽음"""
    p = b.put("out", '{"id": "앞"}\n' + ('{"x": "' + "가" * 1000 + '"}\n') * 2000 + '{"answer": "뒤"}\n'); got = [json.loads(x) for x in aicli._read(p, 3 << 20).splitlines()]; eq((got[0], got[-1]), ({"id": "앞"}, {"answer": "뒤"})); assert len(got) < 2002

if __name__ == "__main__": main(globals(), Runs)
