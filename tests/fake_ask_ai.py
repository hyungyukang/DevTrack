#!/usr/bin/env python3
"""가짜 Claude · Codex · Muse. 부른 이름(argv[1])과 FAKE_<이름> 의 방식대로 실제 CLI 와 같은 모양으로 출력하고, 받은 것을 FAKE_LOG 에 적는다."""
import json, os, signal, subprocess, sys, time
name, argv = sys.argv[1], sys.argv[2:]
if argv == ["--version"]:
    print("fake 9.9.9"); sys.exit(0)
log = os.environ["FAKE_LOG"]
mode = os.environ.get("FAKE_" + name.upper(), "ok")
stdin = sys.stdin.read()          # 표준입력이 열려 있으면 여기서 멈춘다 (codex exec 와 같은 성질)
prompt = open(argv[argv.index("--prompt-file") + 1], encoding="utf-8").read() if "--prompt-file" in argv else stdin
n = len([f for f in os.listdir(log) if f.startswith(name)])
json.dump({"argv": argv, "stdin": stdin, "prompt": prompt, "cwd": os.getcwd(), "files": os.listdir("."), "n": n, "t": time.time(),
           "env": sorted(k for k in os.environ if k.startswith("DEVTRACK") or k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"))},
          open(os.path.join(log, "{}-{}.json".format(name, n)), "w"))
def out(text=None, error=None, status=None, use=True):
    if name == "claude":
        u = {"input_tokens": 2, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 1000, "output_tokens": 50,
             "cache_creation": {"ephemeral_1h_input_tokens": 3000, "ephemeral_5m_input_tokens": 0}} if use else {}
        print(json.dumps({"type": "result", "result": text if error is None else error, "is_error": error is not None,
                          "api_error_status": status, "usage": u}))
    elif name == "codex":
        ev = [{"type": "thread.started", "thread_id": "x"}, {"type": "turn.started"}]
        if error is None:
            ev += [{"type": "item.completed", "item": {"type": "agent_message", "text": "중간 말"}},
                   {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                   {"type": "turn.completed", "usage": {"input_tokens": 12000, "cached_input_tokens": 7000, "output_tokens": 100}}]
        else:
            ev += [{"type": "error", "message": "Reconnecting... 1/5"}, {"type": "turn.failed", "error": {"message": error}}]
        print("\n".join(json.dumps(e) for e in ev))
    else:
        ev = [("run.output.delta", {"text": "부분"})]
        ev.append(("run.usage", {"models": [{"model": "m", "input_tokens": 30000, "cached_tokens": 0, "output_tokens": 400,
                                             "calls": 1}] if error is None else []}))
        ev.append(("run.terminal.completed", {"terminal": "completed", "text": text}) if error is None else
                  ("run.terminal.failed", {"terminal": "failed", "text": "", "reason": error}))
        print("\n".join(json.dumps({"payload_type": k, "payload": p}) for k, p in ev))
    sys.stdout.flush()
rebut = "keep, revise" in prompt or "유지 · 수정 · 철회" in prompt
items = "\n".join("{}. {} 의 결론 {}\n   근거 {} 문장.\n   1. 안쪽 목록".format(i, name, i, i) for i in ((2, 3) if rebut else (1, 2, 3)))
answer = {"items": items, "many": "\n".join("{}. 항목 {} {}".format(i, i, "긴 글 " * 200) for i in range(1, 31))}.get(mode, name + " 의 답: 예.")
if mode in ("ok", "items", "many"):
    out(answer)
elif mode == "loose":
    out("번호 없이 쓴 답입니다.\n둘째 줄")
elif mode == "hang":              # SIGTERM 을 무시하는 자식까지 남기고 멈춤
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(["sleep", "300"])
    open(os.path.join(log, "pids-" + name), "w").write("{} {}".format(os.getpid(), child.pid))
    time.sleep(300)
elif mode in ("orphan", "leave"):  # 자식만 SIGTERM 을 무시하고 대표는 끝난다 (orphan: SIGTERM 을 받아, leave: 답을 내고 스스로)
    child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(300)"],
                             stdout=subprocess.PIPE)
    child.stdout.readline()
    open(os.path.join(log, "pids-" + name), "w").write("{} {}".format(os.getpid(), child.pid))
    if mode == "leave":
        out("답하고 끝남"); sys.exit(0)
    time.sleep(300)
elif mode == "quote":             # 실은 파일의 줄을 답에 옮긴다
    q = next((l for l in prompt.splitlines() if "SECRET" in l), "없음"); out("1. 인용 {}\n2. 둘째 {}".format(q, q))
elif mode == "quoteerr":
    q = next((l for l in prompt.splitlines() if "SECRET" in l), "없음"); out(error="bad input: " + q, status=400, use=False); sys.exit(1)
elif mode == "slow":
    time.sleep(4); out(answer if rebut else "1. 가\n2. 나")
elif mode == "linger":            # 답을 다 냈는데 끝나지 않음
    out("늦게 끝나는 답"); time.sleep(300)
elif mode == "badmodel":
    out(error="model `nope` does not exist or you lack access", status=404, use=False); sys.exit(1)
elif mode == "limit":
    out(error="You've hit your 5-hour limit · resets 3am (America/New_York)", status=429, use=False); sys.exit(1)
elif mode == "flaky":             # 첫 번째만 일시적 실패
    if n == 0:
        out(error="API Error: 529 Overloaded" if name == "claude" else "stream disconnected before completion", status=529, use=False); sys.exit(1)
    out("두 번째에 성공")
elif mode == "down":
    out(error="503 service unavailable", status=503, use=False); sys.exit(1)
elif mode == "empty":
    out("")
elif mode == "garbage":
    print("Segmentation fault"); sys.stderr.write("panic: something odd\n"); sys.exit(139)
