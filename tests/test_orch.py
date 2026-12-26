"""감독 모드 시험 (가짜 CLI). python3 test_orch.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, re, shutil, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.abspath(os.path.join(HERE, ".."))
sys.path[:0] = [REPO, HERE]
import devtrack.cards, devtrack.store, devtrack.mailbox  # test_cards 가 자기 저장소를 앞에 넣기 전에
import test_cards as tc
tc.REPO = REPO
from test_cards import Box, eq, PY
from devtrack import mailbox
from devtrack.store import Store, TASK_TYPES

def idle(b):
    """끝난 카드의 감시 프로세스까지 끝날 때까지 — 끝나면서 대기 카드를 띄우므로(바깥 실행기의 몫) 그 앞에 맡기면 '대기' 를 볼 수 없다"""
    b.until(lambda: not any(os.path.exists("/proc/%d" % r["runner"]["pid"]) for r in b.task()["runs"] if r.get("runner")), what="감시 끝")

def t_option(b):
    b.ok("new", "감독 작업", "--queued", "--agent", "Claude", "--orchestrate", "-i", "해 주세요")
    b.no("감독이 될 수 없습니다", "new", "x", "--queued", "--agent", "누구나", "--orchestrate")
    b.no("감독이 될 수 없습니다", "new", "x", "--queued", "--agent", "Muse", "--orchestrate")
    b.no("감독이 될 수 없습니다", "assign", "T-0002", "Muse", "--by-user")
    b.ok("assign", "T-0002", "Codex", "--by-user"); b.ok("assign", "T-0002", "Claude", "--by-user")
    o = b.ok("inbox"); eq(o.count("감독 모드: /orchestrate T-0002"), 1, o)
    assert "감독 모드: /orchestrate" in b.ok("start", "T-0002")
    b.ok("comment", "T-0002", "하나"); b.ok("comment", "T-0002", "둘")
    o = b.ok("inbox"); eq(o.count("감독 모드: /orchestrate"), 1, o)
    for a in ([], ["--brief"]): assert "감독 모드: 켬" in b.ok("show", "T-0002", *a)
    assert "감독 모드" not in b.ok("show", "T-0001") + b.ok("show", "T-0001", "--brief")
    assert "카드 계획" in b.ok("note", "T-0002", "--template") and "카드 계획" not in b.ok("note", "T-0001", "--template")
    assert json.load(open(os.path.join(b.dir, "data", "index.json")))["tasks"]
    assert "단계" in b.ok("rules", "orchestrate")
    b.ok("inbox", "--ack"); b.store.cancel_task("T-0002", author="user"); assert "[취소]" in b.ok("inbox"); assert "감독 모드:" not in b.ok("inbox")

def t_english(b):
    t = b.store.create_task("Write the halo exchange plan", instruction="Do it well please", status="queued", created_by="user", orchestrate=True)
    eq(t["log"][-1]["message"], "To be done in supervisor mode")

def t_mailbox(b):
    f = lambda body, title="제목": mailbox.parse_issue(title, body, task_types=TASK_TYPES)
    eq(f("감독 모드: 켬\n담당: Codex\n\n할 일").get("orchestrate"), True)
    eq(f("Supervisor mode: on\nagent: Claude\n\nwork").get("orchestrate"), True)
    eq(f("감독 모드: 끔\n\n할 일").get("orchestrate"), False)
    assert not f("할 일").get("orchestrate")
    a = f("[DevTrack 새 작업 지시]\n제목: 가\n유형: 코드 개발 (code)\n담당 AI: Claude\n감독 모드: 켬 (devtrack new 에 --orchestrate) — 설명\n전용 대화: 켬 (devtrack new 에 --dedicated) — 설명\n\n지시 내용:\n나\n\ndevtrack 으로 작업을 등록하고, 진행. 감독 모드는 /orchestrate")
    eq((a["orchestrate"], a["dedicated"], a["instruction"], a["title"]), (True, True, "나", "가"))
    tid, reply = mailbox.apply(b.store, a, 7, "user")
    assert "감독 모드 · 전용 대화" in reply and b.store.load(tid)["orchestrate"], reply

SUP = r'''
import json, os, re, subprocess, sys
a = sys.argv[1:]
if a == ["--version"]: print("fake 9"); sys.exit(0)
p = sys.stdin.read(); sid = a[a.index("--resume") + 1] if "--resume" in a else a[a.index("--session-id") + 1]
log = os.environ["FAKE_LOG"]; n = len([f for f in os.listdir(log) if f.startswith("sup-")])
kind = "handoff" if "인계 메모만 최신으로" in p else "input"
json.dump({"kind": kind, "resume": "--resume" in a, "sid": sid, "prompt": p}, open(os.path.join(log, "sup-%d.json" % n), "w"))
d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "x"); os.makedirs(d, exist_ok=True); open(os.path.join(d, sid + ".jsonl"), "a").write("{}\n")
def dt(*c, i=None): 
    r = subprocess.run([sys.executable, "-m", "devtrack"] + list(c), input=(i or "").encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    open(os.path.join(log, "sup.log"), "ab").write(r.stdout); assert r.returncode == 0, 'rc=%s %s %s' % (r.returncode, c, r.stdout.decode())
NOTE = "## 결정 · 사용자 지시\n- 없음\n## 주의할 점\n- 없음\n## 카드 계획\n- 묶음 1: C1 C2\n"
if "[새 작업] T-" in p:
    dt("start", "T-0002"); dt("note", "T-0002", "-", i=NOTE)
    for c in ("C1", "C2"): dt("delegate", "T-0002", "--card", c, "--wave", "1", "--to", "Codex", "--goal", "MODE=wait")
    dt("watch", "--fresh", "T-0002")
elif "[실행 알림] T-" in p and kind == "input":
    dt("cards", "T-0002", "--wave", "1"); dt("inbox", "--ack"); dt("done", "T-0002", "-m", "끝")
print(json.dumps({"type": "result", "result": "요약", "is_error": False}))
'''
def t_fresh(b):
    """맡김 → 메모 → 새 대화 예약 → 카드 끝 → 이전 대화를 부르지 않고 새 대화가 통합 · 완료"""
    s = os.path.join(b.dir, "sup.py"); open(s, "w").write(SUP); exe = os.path.join(b.dir, "claude")
    open(exe, "w").write("#!/bin/sh\nexec {} {} \"$@\"\n".format(PY, s))
    b.env["CLAUDE_CONFIG_DIR"] = os.path.join(b.dir, "cc")
    b.ok("new", "감독 작업", "--queued", "--agent", "Claude", "--orchestrate", "-i", "나눠 주세요")
    b.ok("watch", "--claude", "--once"); eq([c["status"] for c in b.task(2)["cards"]] and len(b.task(2)["cards"]), 2)
    eq(b.store.note_handoff_gaps(b.task(2)), [], "카드가 도는 동안"); assert b.task(2).get("fresh")
    for c in ("C1", "C2"): b.go(c)
    b.until(lambda: all(c["status"] == "done" for c in b.task(2)["cards"]))
    eq(b.store.note_handoff_gaps(b.task(2)), [], "카드가 끝난 뒤")
    b.ok("watch", "--claude", "--once")
    S = [json.load(open(os.path.join(b.log, "sup-%d.json" % i))) for i in range(len([f for f in os.listdir(b.log) if f.startswith("sup-")]))]
    eq([(x["kind"], x["resume"]) for x in S], [("input", False), ("input", False)]); assert S[0]["sid"] != S[1]["sid"]
    assert "감독 모드: /orchestrate T-0002" in S[1]["prompt"] and "새 대화로 시작했습니다" in S[1]["prompt"]
    eq((b.task(2)["status"], b.task(2).get("fresh")), ("done", None))
    b.store.edit  # 메모에 카드 계획이 비면 빠진 것으로 본다
    b.ok("new", "둘째", "--queued", "--agent", "Claude", "--orchestrate"); b.store.set_note("T-0003", "## 결정\n- 없음\n## 주의\n- 없음\n")
    eq(b.store.note_handoff_gaps(b.task(3)), ["'카드 계획' 칸 비어 있음"])
    b.store.add_log("T-0002", "x")

def t_sandbox(b):
    """Codex 샌드박스(다른 프로세스 번호 공간) 안의 감독: 카드는 '대기' 로만 — 바깥 실행기가 띄우고, 안에서는 거두지도 않음"""
    out = {"DEVTRACK_PIDNS": os.readlink("/proc/self/ns/pid")}
    def inside(*a):
        p = subprocess.run(["unshare", "-Urpf", "--mount-proc", PY, "-m", "devtrack"] + list(a), env=dict(b.env, **out), cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=60)
        o = p.stdout.decode(); assert p.returncode == 0, o; return o
    assert "대기 — devtrack watch" in inside("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=wait"); eq((b.card()["status"], b.card()["attempts"]), ("queued", []))
    eq(b.store.note_handoff_gaps(b.task()), ["메모 없음"]); assert "대기" in inside("cards", "T-0001"); eq(b.card()["status"], "queued", "안의 cards 가 띄우지 않음")
    b.ok("cards", "T-0001"); b.until(lambda: b.card()["status"] == "running" and b.card()["lease"]["pid"], what="바깥이 띄움")
    inside("cards", "T-0001", "--wave", "1"); inside("runs", "T-0001"); inside("show", "T-0001", "--brief"); eq((b.card()["status"], b.card()["lost"]), ("running", 0), "안에서 도는 카드를 거두지 않음")
    b.go("C1"); eq(b.end()[0]["status"], "done"); idle(b)
    inside("delegate", "T-0001", "--retry", "C1"); eq(b.card()["status"], "queued"); b.ok("cards", "T-0001"); eq(b.end()[0]["status"], "done"); eq(len(b.card()["attempts"]), 2)
    b.ok("new", "둘째", "--agent", "Claude"); b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok", DEVTRACK_PIDNS=out["DEVTRACK_PIDNS"]); eq(b.end("C2")[0]["status"], "done", "같은 공간이면 바로"); idle(b)
    inside("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.store.cancel_task("T-0001", author="user"); b.ok("cards", "T-0001"); eq(b.card("C3")["status"], "stopped", "시도 없는 대기 카드를 닫음")

CHAIN = SUP[:SUP.index("NOTE = ")] + r'''
def box(*c):
    r = subprocess.run((["unshare", "-Urpf", "--mount-proc"] if os.environ.get("SBOX") else []) + [sys.executable, "-m", "devtrack"] + list(c), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    open(os.path.join(log, "sup.log"), "ab").write(r.stdout); assert r.returncode == 0, 'rc=%s %s %s' % (r.returncode, c, r.stdout.decode())
def give(w):
    box("delegate", "T-0002", "--card", "C%d" % w, "--wave", str(w), "--to", "Codex", "--goal", "MODE=ok")
    dt("note", "T-0002", "-", i="## 결정 · 사용자 지시\n- 없음\n## 주의할 점\n- 없음\n## 카드 계획\n- 묶음 %d\n" % w); dt("watch", "--fresh", "T-0002")
if kind == "input":
    if "[새 작업] T-" in p: dt("start", "T-0002"); give(1)
    elif "묶음 1 끝남" in p: dt("inbox", "--ack"); give(2)
    elif "묶음 2 끝남" in p: dt("inbox", "--ack"); dt("done", "T-0002", "-m", "끝")
print(json.dumps({"type": "result", "result": "요약", "is_error": False}))
'''
def chain(b, **env):
    s = os.path.join(b.dir, "sup.py"); open(s, "w").write(CHAIN); exe = os.path.join(b.dir, "claude")
    open(exe, "w").write("#!/bin/sh\nexec {} {} \"$@\"\n".format(PY, s))
    b.env["CLAUDE_CONFIG_DIR"] = os.path.join(b.dir, "cc"); b.env.update(env)
    b.ok("new", "감독 작업", "--queued", "--agent", "Claude", "--orchestrate", "-i", "나눠 주세요")
    for w in (1, 2):
        OUT = b.ok("watch", "--claude", "--once")
        if not b.task(2).get("cards"):
            L = b.env["FAKE_LOG"]; print("DBG", w, OUT, sorted(os.listdir(L)), open(os.path.join(L, "sup.log")).read() if os.path.exists(os.path.join(L, "sup.log")) else "-", [(e["ts"] if "ts" in e else "", e["message"]) for e in b.task(2)["log"]], flush=True)
        b.until(lambda: len(b.task(2)["cards"]) == w and b.task(2)["cards"][-1]["status"] == "done", what="묶음 %d" % w)
        assert b.task(2).get("fresh"), "예약이 남아 있음"
    b.ok("watch", "--claude", "--once"); eq(b.task(2)["status"], "done"); assert not b.task(2).get("fresh")
    log = b.env["FAKE_LOG"]; calls = [json.load(open(os.path.join(log, f))) for f in sorted(os.listdir(log)) if re.match(r"sup-\d+\.json", f)]
    eq([(c["kind"], c["resume"]) for c in calls], [("input", False)] * 3); eq(len({c["sid"] for c in calls}), 3, "세 번 모두 다른 대화")

def t_chain(b): "R1: 새 대화가 도는 동안 한 예약이 남는다"; chain(b)
def t_once(b): "R2: 샌드박스 안에서 맡긴 카드를 --once 실행기가 바로 띄운다"; chain(b, SBOX="1")

def t_runlost(b):
    """R3: 샌드박스에서 띄운 일반 실행 — 살아 있으면 그대로, 샌드박스가 끝나면 바깥에서 감시 끊김"""
    ns = os.readlink("/proc/self/ns/pid"); env = dict(b.env, DEVTRACK_PIDNS=ns); st = lambda: b.task()["runs"][-1]["status"]
    U = ["unshare", "-Urpf", "--mount-proc"]
    p = subprocess.Popen(U + ["sh", "-c", PY + " -m devtrack run T-0001 -- sleep 300 & read x"], env=env, cwd=b.dir, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    b.until(lambda: b.task().get("runs") and st() == "running", what="실행 시작"); assert b.task()["runs"][-1]["runner"]["ns"] != ns
    b.ok("runs", "T-0001"); eq(st(), "running", "살아 있음"); subprocess.run(U + [PY, "-m", "devtrack", "runs", "T-0001"], env=env, cwd=b.dir, stdout=subprocess.DEVNULL); eq(st(), "running", "다른 샌드박스는 판단하지 않음")
    p.communicate(b"\n"); b.ok("runs", "T-0001"); eq(st(), "lost")
    # 같은 샌드박스 안에서 실행기만 죽음
    subprocess.run(U + ["sh", "-c", PY + " -m devtrack run T-0001 -- sleep 300 & sleep 3; pkill -9 -f '[-]-runner'; sleep 1; " + PY + " -m devtrack runs T-0001"], env=env, cwd=b.dir, stdout=subprocess.DEVNULL, timeout=60)
    eq((len(b.task()["runs"]), st()), (2, "lost")); eq([e["meta"]["run_event"] for e in b.task()["log"] if (e.get("meta") or {}).get("run_event")], ["lost", "lost"])

def t_container(b):
    """R3: 실행기가 컨테이너(자기 번호 공간) 안에 있을 때 — 그 안의 샌드박스가 살아 있으면 그대로, 끝나면 끊김, 별개 샌드박스는 판단하지 않음"""
    U = ["unshare", "-Urpf", "--mount-proc"]; s = os.path.join(b.dir, "box.py"); open(s, "w").write(BOXED)
    p = subprocess.run(U + [PY, s], env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60); assert p.returncode == 0, p.stdout.decode()
    eq(json.loads(p.stdout.decode().splitlines()[-1]), ["running", "running", "lost"])
BOXED = r"""
import json, os, subprocess, sys, time
ns = os.readlink("/proc/self/ns/pid"); assert ns != "pid:[4026531836]"; env = dict(os.environ, DEVTRACK_PIDNS=ns); U = ["unshare", "-Urpf", "--mount-proc"]; DT = [sys.executable, "-m", "devtrack"]
runs = lambda: json.load(open(os.path.join(os.environ["DEVTRACK_DATA"], "tasks/T-0001/task.json"))).get("runs") or []
def look(pre=[]): subprocess.run(pre + DT + ["runs", "T-0001"], env=env, stdout=subprocess.DEVNULL, check=True); out.append(runs()[-1]["status"])
p = subprocess.Popen(U + ["sh", "-c", " ".join(DT) + " run T-0001 -- sleep 300 & read x"], env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL); out = []; end = time.time() + 20
while not (runs() and runs()[-1]["status"] == "running"): assert time.time() < end; time.sleep(.1)
look(); p.communicate(b"\n"); look(U); look(); print(json.dumps(out))
"""

def t_stoprace(b):
    """R7: 중지와 실행권 거두기가 겹쳐도 다시 시작하지 않는다 (두 순서 모두)"""
    b.env["DEVTRACK_CARD_LEASE"] = "600"; st = b.store
    for order in ("expire-stop", "stop-expire"):
        b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=wait"); c = b.task()["cards"][-1]["id"]
        b.until(lambda: (b.card(c).get("lease") or {}).get("pid"), what="일꾼"); le = b.card(c)["lease"]; b.until(lambda: b.task()["runs"][-1].get("runner"), what="실행기"); [os.kill(x, 9) for x in (b.task()["runs"][-1]["runner"]["pid"], le["pid"])]  # 실행기 먼저 — 살아 있으면 스스로 거두고 다시 띄운다
        if os.getpid() == 1: time.sleep(1); os.waitpid(le["pid"], 0)  # 컨테이너의 1번 프로세스면 고아가 된 일꾼을 직접 거둔다 (좀비로 남지 않게)
        b.until(lambda: not devtrack.cards.lease_alive(st, "T-0001", b.card(c)), what="실행권 만료")
        if order == "expire-stop":
            assert st.expire_card("T-0001", c, le["id"]); eq(b.card(c)["status"], "queued"); eq(st.stop_card("T-0001", c, author="user"), "stopped")
        else:
            eq(st.stop_card("T-0001", c, author="user"), "running"); assert st.expire_card("T-0001", c, le["id"])
        assert st.claim_card("T-0001", c) is None; eq((b.card(c)["status"], len(b.card(c)["attempts"])), ("stopped", 1), order)
    # 읽은 뒤 잠금이 풀린 틈이 없는지: 중지가 잠금을 한 번만 잡는다
    b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=wait"); c = b.task()["cards"][-1]["id"]; b.until(lambda: (b.card(c).get("lease") or {}).get("pid"), what="일꾼")
    n, real = [], st.locked
    def locked(*a, **k): n.append(1); return real(*a, **k)
    st.locked = locked; st.stop_card("T-0001", c, author="user"); st.locked = real; eq(len(n), 1); b.until(lambda: b.card(c)["status"] == "stopped", what="멈춤")

def t_stopqueued(b):
    """R4: 시작 전 카드 하나만 멈추기 (CLI · 서버), 앞선 시도의 결과는 그대로"""
    env = dict(b.env, DEVTRACK_PIDNS="pid:[1]")
    def inside(*a): r = subprocess.run([PY, "-m", "devtrack"] + list(a), env=env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT); assert not r.returncode, r.stdout.decode(); return r.stdout.decode()
    for i in range(2): inside("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok")
    assert "시작 전" in b.ok("cards", "T-0001", "C1", "--stop"); eq([b.card(c)["status"] for c in ("C1", "C2")], ["stopped", "queued"])
    b.no("도는 중이 아닙니다", "cards", "T-0001", "C1", "--stop")
    import socket, urllib.request; s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([PY, "-m", "devtrack", "serve", "--port", str(port)], env=b.env, cwd=b.dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        url = "http://127.0.0.1:%d/" % port
        def up():
            try: return urllib.request.urlopen(url + "api/health").status == 200
            except OSError: return False
        b.until(up, what="서버")
        r = urllib.request.Request(url + "api/tasks/T-0001/cards/C2/stop", b"{}", {"Content-Type": "application/json"}); eq(json.load(urllib.request.urlopen(r))["card"]["status"], "stopped")
    finally: p.terminate(); p.wait()
    b.ok("cards", "T-0001"); eq(b.card("C2")["attempts"], [], "그 뒤에도 시작하지 않음"); eq(sum((e.get("meta") or {}).get("run_event") == "wave" for e in b.task()["log"]), 1)
    b.ok("delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"); b.until(lambda: b.card("C3")["status"] == "done"); idle(b); inside("delegate", "T-0001", "--retry", "C3"); b.ok("cards", "T-0001", "C3", "--stop")
    eq((b.card("C3")["status"], b.card("C3")["attempts"][-1]["status"]), ("stopped", "done"))

def t_take(b):
    """R5: Muse 는 대신 맡기로도 감독이 될 수 없다"""
    b.ok("new", "감독 작업", "--queued", "--agent", "Claude", "--orchestrate", "-i", "해 주세요")
    b.no("감독이 될 수 없습니다", "--as", "Muse", "start", "T-0002", "--take"); eq((b.task(2)["agent"], b.task(2)["status"]), ("Claude", "queued"))
    b.ok("--as", "Codex", "start", "T-0002", "--take"); eq(b.task(2)["agent"], "Codex")

if __name__ == "__main__":
    bad = 0
    from concurrent.futures import ThreadPoolExecutor
    def one(kf):
        k, f = kf; b = Box()
        try: f(b); return "ok   " + k
        except Exception:
            import traceback; return "FAIL " + k + "\n" + traceback.format_exc()
        finally: b.close()
    todo = [(k, v) for k, v in list(globals().items()) if k.startswith("t_") and (not sys.argv[1:] or k[2:] in sys.argv[1:])]
    for r in ThreadPoolExecutor(5).map(one, todo): print(r); bad += r.startswith("FAIL")
    sys.exit(bad)
