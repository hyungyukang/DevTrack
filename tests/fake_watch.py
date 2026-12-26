"""watch 가 띄우는 claude · codex 흉내. 차례마다 $FAKE_DO 의 다음 말대로 한다 (쉼표로 나눔, 다 쓰면 done).
done 시작하고 끝냄 · start-fail 시작만 하고 실패 · fail 실패 · die 일하다 SIGKILL · hang 시작하고 멈춰 있음 · limit 토큰 한도 · noopen 대화를 못 엶"""
import json, os, signal, subprocess, sys, time, uuid
name, a, log = sys.argv[1], sys.argv[2:], os.environ["FAKE_LOG"]
if a == ["--version"]: print("codex-cli 9.9.9"); sys.exit(0)
text = sys.stdin.read(); n = len([f for f in os.listdir(log) if f.startswith("call-")]); do = ([x for x in os.environ.get("FAKE_DO", "").split(",") if x] + ["done"] * 99)[n]; tid = os.environ["DEVTRACK_TASK"]
cont = "--resume" in a or "resume" in a; sid = (a[a.index("--resume") + 1] if "--resume" in a else a[a.index("--session-id") + 1]) if name == "claude" else (a[-2] if cont else str(uuid.uuid4()))
json.dump({"argv": a, "prompt": text, "resume": cont, "sid": sid, "do": do, "pid": os.getpid()}, open(os.path.join(log, "call-%d.tmp" % n), "w")); os.rename(os.path.join(log, "call-%d.tmp" % n), os.path.join(log, "call-%d" % n))
def dt(*c): return subprocess.run([sys.executable, "-m", "devtrack"] + list(c), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=dict(os.environ, **({"CLAUDE_CODE_SESSION_ID": sid} if name == "claude" else {"CODEX_THREAD_ID": sid})))
def out(ev): print(json.dumps(ev)); sys.stdout.flush()
if do == "noopen": sys.stderr.write("No conversation found\n"); sys.exit(1)
d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "p") if name == "claude" else os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "12", "25"); os.makedirs(d, exist_ok=True)
with open(os.path.join(d, ("%s.jsonl" if name == "claude" else "rollout-x-%s.jsonl") % sid), "a") as f: f.write("{}\n")
if name == "codex": out({"type": "thread.started", "thread_id": sid})
if do in ("start-fail", "die", "hang", "done"): dt("start", tid)
if do == "die": os.kill(os.getpid(), signal.SIGKILL)
if do == "hang": time.sleep(60)
if do == "done": dt("inbox", "--ack"); dt("inbox", "--ack"); dt("done", tid, "-m", "끝")
bad = do != "done"; why = {"limit": "You've hit your usage limit. Try again in 1 minute."}.get(do, "모델이 바쁩니다")
if name == "claude": print(json.dumps({"result": why if bad else "요약", "session_id": sid, "is_error": bad}))
else:
    if bad: out({"type": "turn.failed", "error": {"message": why}})
    else: open(a[a.index("-o") + 1], "w").write("요약")
sys.exit(int(bad))
