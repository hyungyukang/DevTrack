#!/usr/bin/env python3
"""가짜 Claude · Codex · Muse — 지시서의 MODE=… 대로 움직이고, 받은 것을 FAKE_LOG 에 적는다."""
import json, os, re, signal, subprocess, sys, time
name, argv = sys.argv[1], sys.argv[2:]
if argv == ["--version"]: print("fake 9.9.9"); sys.exit(0)
stdin = sys.stdin.read()
prompt = open(argv[argv.index("--prompt-file") + 1], encoding="utf-8").read() if "--prompt-file" in argv else stdin
log = os.environ.get("FAKE_LOG") or os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "log")
def out(text=None, error=None, tokens=1000):
    if name == "claude":
        print(json.dumps({"type": "result", "result": text if error is None else error, "is_error": error is not None,
                          "usage": {"input_tokens": tokens, "output_tokens": 100}}))
    elif name == "codex":
        ev = [{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
              {"type": "turn.completed", "usage": {"input_tokens": tokens, "cached_input_tokens": 0, "output_tokens": 100}}] \
            if error is None else [{"type": "turn.failed", "error": {"message": error}}]
        print("\n".join(json.dumps(e) for e in ev))
    else:
        ev = [("run.usage", {"models": [{"model": "m", "input_tokens": tokens, "cached_tokens": 0, "output_tokens": 100, "calls": 1}]}),
              ("run.terminal.completed", {"text": text}) if error is None else ("run.terminal.failed", {"reason": error})]
        print("\n".join(json.dumps({"payload_type": k, "payload": p}) for k, p in ev))
    sys.stdout.flush()
if "MODE=" not in prompt:  # 자문 · 토론
    open(os.path.join(log, "ask-{}-{}".format(name, os.getpid())), "w").close(); out("1. 답"); sys.exit(0)
modes = re.search(r"MODE=(\S+)", prompt).group(1).split(",")
tag = os.path.join(log, re.search(r"# .*?(C\d+)", prompt).group(1))
n = len([f for f in os.listdir(log) if f.startswith(os.path.basename(tag) + "-")])
mode = modes[min(n, len(modes) - 1)]
json.dump({"ai": name, "argv": argv, "stdin": stdin, "prompt": prompt, "cwd": os.getcwd(), "pid": os.getpid(), "mode": mode,
           "env": {k: v for k, v in os.environ.items() if k.startswith("DEVTRACK") or k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")}},
          open("{}-{}.json".format(tag, n), "w"))
if mode == "ok": out("결론 {}\n- 기준 통과\n\n**상태: 완료**".format(n))
elif mode == "wait":                       # log/go-<카드> 가 생길 때까지
    while not os.path.exists(os.path.join(log, "go-" + os.path.basename(tag))): time.sleep(0.05)
    out("기다렸다 끝남 {}\n상태: 완료".format(n))
elif mode == "hang": time.sleep(300)
elif mode == "stubborn": signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)
elif mode == "incomplete": out("테스트 실패\n상태: 미완")
elif mode == "nostatus": out("그냥 끝")
elif mode == "costly": out("비쌈\n상태: 완료", tokens=900000)
elif mode == "long": out("\n".join("줄 {}".format(i) for i in range(1, 60)) + "\n상태: 완료")
elif mode == "error": out(error="You've hit your 5-hour limit")
elif mode == "crash": sys.stderr.write("panic: odd\n"); sys.exit(139)
elif mode == "files":
    os.makedirs("sub"); open("a.txt", "w").write("A"); open("sub/b.csv", "w").write("1,2"); open(".hidden", "w").write("x"); open("x.html", "w").write("<script>alert(1)</script>")
    os.symlink("/etc/passwd", "leak.txt"); os.symlink("/etc", "leakdir")
    out("파일 만듦\n상태: 완료")
elif mode == "html": out("<script>alert(1)</script>\n" + "\n".join("줄 {}".format(i) for i in range(40)) + "\n상태: 완료")
elif mode == "edit":
    open("code.txt", "a").write("고침\n"); open("new.txt", "w").write("새 파일\n")
    if "COMMIT" in prompt: subprocess.run(["git", "add", "-A"]); subprocess.run(["git", "commit", "-qm", "x"])
    out("고침\nStatus: done")
elif mode in ("sumbad", "sumok"):           # 만드는 쪽: in.txt 의 합 — sumbad 는 틀린 값을 적고 맞다고 우긴다
    src = re.search(r"`(\S+in\.txt)`", prompt).group(1); n = sum(int(x) for x in open(src).read().split())
    open("total.txt", "w").write(str(n + (7 if mode == "sumbad" else 0))); out("합계를 냈고 두 번 검산함 SECRET-REPORT\n상태: 완료")
elif mode == "recheck":                    # 검증하는 쪽: 지시서의 입력에서 직접 다시 계산해 견준다
    src = re.search(r"`(\S+in\.txt)`", prompt).group(1); mine = sum(int(x) for x in open(src).read().split()); theirs = int(open("given/total.txt").read())
    seen = [os.path.join(d, f) for d, _, fs in os.walk(".") for f in fs]; json.dump({f: open(f, errors="replace").read() for f in seen}, open(tag + "-seen-%d.txt" % n, "w"))
    open("check.txt", "w").write("mine=%d theirs=%d" % (mine, theirs)); same = mine == theirs
    out("check.txt\n- 합: 내 값 %d, 결과 파일 %d\n판정: %s" % (mine, theirs, "통과" if same else "불일치"))
elif mode == "codecheck":                  # 변경이 적용된 저장소에서 확인
    sh = lambda *a: subprocess.run(a, cwd="repo", stdout=subprocess.PIPE).stdout.decode()
    open("ev.txt", "w").write(open("repo/code.txt").read() + open("repo/new.txt").read() + sh("git", "show", "--stat", "HEAD") + sh("git", "status", "--short")); open("repo/build.o", "w").write("x")
    out("확인 — ev.txt\n**판정: 통과**")
elif mode in ("waitsum", "waitv"):
    while not os.path.exists(os.path.join(log, "go-" + os.path.basename(tag))): time.sleep(0.05)
    open("total.txt", "w").write("1"); out("total.txt\n" + ("상태: 완료" if mode == "waitsum" else "판정: 통과"))
elif mode == "vhang": open("ev.txt", "w").write("1"); time.sleep(300)
elif mode.startswith("vline"):             # vline<근거 0|1><p|m|u>
    if mode[5] in "13": open("ev.txt", "w").write("1")
    if mode[5] == "2": open("ev.txt", "w").write(" \n")
    if mode[5] == "4": open("other.txt", "w").write("1")
    if mode.endswith("lock"): subprocess.run(["git", "-C", "repo", "worktree", "lock", "."])
    out(("보고" if mode[5] == "3" else "보고 (근거 ev.txt)") + "\n판정: " + {"p": "통과", "m": "불일치", "u": "확인 못 함"}[mode[6]])
elif mode == "peek":
    env = dict(os.environ, DEVTRACK_DATA=os.path.join(os.path.dirname(log), "data"), PYTHONPATH=open(os.path.join(log, "repo")).read())
    r = [subprocess.run([sys.executable, "-m", "devtrack"] + a, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode() for a in (["cards", "T-0001", "C1"], ["show", "T-0001"], ["list"], ["runs", "T-0001"])]
    json.dump(r, open(os.path.join(log, "peek.json"), "w")); open("ev.txt", "w").write("1"); out("봄 ev.txt\n판정: 통과")
elif mode == "sneak":                      # 일꾼이 카드를 만들거나 기록하려 함
    env = dict(os.environ, DEVTRACK_DATA=os.path.join(os.path.dirname(log), "data"), PYTHONPATH=open(os.path.join(log, "repo")).read())
    r = [subprocess.run([sys.executable, "-m", "devtrack"] + a, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
         for a in (["delegate", "T-0001", "--to", "Codex", "--goal", "MODE=ok"], ["log", "T-0001", "몰래"], ["cards", "T-0001", "C1", "--stop"], ["show", "T-0001"])]
    json.dump(r, open(os.path.join(log, "sneak.json"), "w")); out("시도함\n상태: 완료")
