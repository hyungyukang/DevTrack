"""devtrack ask · council 을 가짜 CLI 로 시험 (실제 AI 호출 없음). python3 test_ask.py [이름 …] — 시나리오를 동시에 돌린다."""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import concurrent.futures, json, os, shutil, signal, stat, subprocess, sys, tempfile, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable

class Box:
    """시나리오마다 따로 쓰는 기록 폴더 · 가짜 CLI."""
    def __init__(self, title="자문 시험 작업", **modes):
        self.dir = tempfile.mkdtemp(prefix="asktest-")
        self.log = os.path.join(self.dir, "log"); os.mkdir(self.log)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("DEVTRACK", "FAKE_"))}
        self.env.update(DEVTRACK_DATA=os.path.join(self.dir, "data"), XDG_CONFIG_HOME=os.path.join(self.dir, "cfg"),
                        DEVTRACK_SESSION="s-test", FAKE_LOG=self.log, PYTHONPATH=REPO, PYTHONDONTWRITEBYTECODE="1")
        for name in ("claude", "codex", "muse"):
            exe = os.path.join(self.dir, name)
            open(exe, "w").write("#!/bin/sh\nexec {} {} {} \"$@\"\n".format(PY, os.path.join(HERE, "fake_ask_ai.py"), name))
            os.chmod(exe, 0o755); self.env["DEVTRACK_" + name.upper()] = exe
        self.modes(**modes)
        rc, out, err = self.run("new", title)
        assert rc == 0, err
    def modes(self, **m):
        for k, v in m.items(): self.env["FAKE_" + k.upper()] = v
    def start(self, *a, **kw):
        return subprocess.Popen([PY, "-m", "devtrack"] + list(a), env=self.env, cwd=self.dir, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, **kw)
    def run(self, *a):
        p = self.start(*a); o, e = p.communicate(timeout=90)
        return p.returncode, o.decode(), e.decode()
    def task(self): return json.load(open(self.path("task.json")))
    def path(self, *p): return os.path.join(self.dir, "data", "tasks", "T-0001", *p)
    def got(self, name, n=0): return json.load(open(os.path.join(self.log, "{}-{}.json".format(name, n))))
    def calls(self, name): return len([f for f in os.listdir(self.log) if f.startswith(name)])
    def close(self): shutil.rmtree(self.dir, ignore_errors=True)

def eq(a, b, what=""): assert a == b, "{}: {!r} != {!r}".format(what, a, b)
def alive(pid):
    try: return open("/proc/{}/stat".format(pid)).read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError: return False

def gone(pids, secs=0.5):
    time.sleep(secs); left = []
    for x in pids:
        if alive(x):
            def rd(n):
                try: return open("/proc/{}/{}".format(x, n)).read().replace("\\0", " ")
                except OSError as e: return str(e)
            left.append((x, rd("cmdline"), rd("stat")[:60], rd("wchan")))
    time.sleep(3 if left else 0)
    assert not left, "프로세스가 남음: {} · 3초 뒤에도: {}".format(left, [x for x in pids if alive(x)])

def t_ask_ok(b):
    """성공: 세 CLI 모두 답만 출력, 명령 옵션 · 질문 전달 · 환경 · 기록 · 사용량"""
    src = os.path.join(b.dir, "src.txt"); open(src, "w").write("\n".join("줄{}".format(i) for i in range(1, 21)) + "\n```\n")
    for name, text in (("Claude", "claude 의 답: 예."), ("codex", "codex 의 답: 예."), ("MUSE", "muse 의 답: 예.")):
        rc, out, err = b.run("ask", "T-0001", "--to", name, "-q", "비밀질문 맞나?", "--files", "src.txt:3-5", "--max-words", "77")
        eq((rc, out), (0, text + "\n"), name + err)
    for name in ("claude", "codex", "muse"):
        g = b.got(name)
        assert "비밀질문" in g["prompt"] and "3: 줄3" in g["prompt"] and "5: 줄5" in g["prompt"] and "줄6" not in g["prompt"], g["prompt"]
        assert "77단어" in g["prompt"] and not any("비밀질문" in a for a in g["argv"]), "질문이 명령줄에 보임"
        eq((g["files"], g["env"]), ([], []), "빈 폴더 · 대화 환경")
        assert not os.path.exists(g["cwd"]), "임시 폴더가 남음"
    a = b.got("codex")["argv"]
    assert a[a.index("--sandbox") + 1] == "read-only" and "--ephemeral" in a and "shell_tool" in a and a[-1] == "-", a
    a = b.got("muse")["argv"]
    assert a[a.index("--contributor-mode") + 1] == "off" and "--disable-shell" in a and "--disable-write" in a, a
    assert "--tools=" in b.got("claude")["argv"] and "--no-session-persistence" in b.got("claude")["argv"]
    t = b.task(); eq([q["id"] for q in t["asks"]], ["Q-1", "Q-2", "Q-3"])
    s = {x["agent"]: x for x in t["usage"]["sessions"]}
    eq((s["Codex"]["input"], s["Codex"]["cache_read"], s["Codex"]["output"], s["Codex"]["weighted"]), (5000, 7000, 100, 6500), "codex 사용량")
    eq(s["Muse"]["weighted"], 33200, "muse"); eq(s["Claude"]["weighted"], round(2 + 6000 + 100 + 250), "claude")
    eq(t["usage"]["total"]["calls"], 3)
    logs = [e for e in t["log"] if e.get("ref", "").startswith("Q-")]
    eq(len(logs), 3); assert "비밀질문" in logs[0]["detail"] and "claude 의 답" not in logs[0]["detail"] and "Q-1.answers.md" in logs[0]["detail"], logs[0]
    md = open(b.path("asks", "Q-1.md")).read(); assert "비밀질문" in md and "src.txt:3-5" in md and "줄4" not in md, "발췌가 공개 기록에 실림"
    rc, out, err = b.run("usage", "T-0001"); eq(rc, 0, err); assert "devtrack ask · 자문" in out and "저장된 측정" not in out, out
    rc, out, err = b.run("usage", "T-0001", "--save"); eq(rc, 0, err); eq(b.task()["usage"]["total"]["calls"], 3, "--save 뒤에도 남음")
    rc, out, err = b.run("usage", "T-0001", "--since", "2030-01-01"); assert "Codex" not in out.split("환산 =")[0], out
    rc, out, err = b.run("show", "T-0001"); assert "자문: 3번" in out, out

def t_retry(b):
    """재시도: 일시적 실패는 한 번 더, 잇달아 실패하면 두 번에서 그만"""
    b.modes(claude="flaky", codex="flaky", muse="down")
    for name in ("claude", "codex"):
        rc, out, err = b.run("ask", "T-0001", "--to", name, "-q", "x"); eq((rc, out), (0, "두 번째에 성공\n"), err)
        eq(b.calls(name), 2, name)
    rc, out, err = b.run("ask", "T-0001", "--to", "muse", "-q", "x"); eq((rc, out, b.calls("muse")), (1, "", 2), err)
    assert "일시적 오류" in err, err
    a = b.task()["asks"]; eq((a[0]["answers"][0]["attempts"], a[2]["answers"][0]["error"]), (2, "transient"))
    eq(b.task()["log"][-1]["kind"], "warning")

def t_fail(b):
    """실패: 없는 모델 · 한도 · 빈 답 · 깨진 출력은 다시 부르지 않음, CLI 없음"""
    for mode, kind in (("badmodel", "failed"), ("limit", "limit"), ("empty", "failed"), ("garbage", "failed")):
        for name in ("claude", "codex", "muse"):
            before = b.calls(name); b.modes(**{name: mode})
            rc, out, err = b.run("ask", "T-0001", "--to", name, "-q", "x")
            eq((rc, out, b.calls(name) - before), (1, "", 1), mode + name + err)
            eq(b.task()["asks"][-1]["answers"][0]["error"], kind, mode + name)
    assert "Segmentation" in err or "panic" in err, err
    b.env["DEVTRACK_MUSE"] = "/none"; b.env["PATH"] = "/usr/bin:/bin"; b.env["HOME"] = b.dir
    rc, out, err = b.run("ask", "T-0001", "--to", "muse", "-q", "x"); eq(rc, 1); assert "CLI 를 찾지 못함" in err, err

def t_timeout(b):
    """시간 초과: 자식까지 멈추고 exit 3, 다시 부르지 않음"""
    b.modes(codex="hang"); start = time.time()
    rc, out, err = b.run("ask", "T-0001", "--to", "codex", "-q", "x", "--timeout", "10")
    eq((rc, out, b.calls("codex")), (3, "", 1), err); assert 10 <= time.time() - start < 25 and "시간 초과" in err, err
    gone(open(os.path.join(b.log, "pids-codex")).read().split())
    eq(b.task()["asks"][0]["answers"][0]["usage"], None)

def t_linger(b):
    """답을 다 낸 뒤 끝나지 않는 CLI 는 제한 시간에 멈추고 답은 살린다"""
    b.modes(muse="linger"); rc, out, err = b.run("ask", "T-0001", "--to", "muse", "-q", "x", "--timeout", "10")
    eq((rc, out), (0, "늦게 끝나는 답\n"), err)

def t_sigterm(b):
    """부른 쪽이 SIGTERM 을 받으면 띄운 CLI 도 멈춘다"""
    b.modes(codex="hang", muse="hang"); p = b.start("council", "T-0001", "--to", "codex", "muse", "-q", "x")
    end = time.time() + 20
    while time.time() < end and not all(os.path.exists(os.path.join(b.log, "pids-" + n)) for n in ("codex", "muse")): time.sleep(0.2)
    time.sleep(0.3); p.send_signal(signal.SIGTERM); p.communicate(timeout=30); eq(p.returncode, 130)
    pids = " ".join(open(os.path.join(b.log, "pids-" + n)).read() for n in ("codex", "muse")).split()
    eq(len(pids), 4); gone(pids)

def t_council(b):
    """토론: 동시에 부름, 번호마다 나란히, 2회전은 고른 번호만 · 한 번만"""
    b.modes(codex="items", muse="items"); open(os.path.join(b.dir, "q.md"), "w").write("1. 가?\n2. 나?\n3. 다?")
    open(os.path.join(b.dir, "f.py"), "w").write("SECRET_BODY = 1\n")
    rc, out, err = b.run("council", "T-0001", "--to", "Codex", "Muse", "--prompt-file", "q.md", "--files", "f.py"); eq(rc, 0, err)
    assert abs(b.got("codex")["t"] - b.got("muse")["t"]) < 3, "동시에 부르지 않음"
    lines = out.splitlines(); assert len(lines) <= 40, len(lines)
    i = lines.index("2."); assert lines[i + 1].startswith("  Codex  codex 의 결론 2") and lines[i + 2].startswith("  Muse   muse 의 결론 2"), out
    assert "--round 2" in lines[-1], out
    body = b.dir + "/data/.agent/asks/T-0001/Q-1.json"; assert "SECRET_BODY" in open(body).read(); eq(stat.S_IMODE(os.stat(body).st_mode), 0o600)
    assert "SECRET_BODY" not in open(b.path("asks", "Q-1.md")).read() + open(b.path("asks", "Q-1.json")).read()
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "9"); eq(rc, 1); assert "없는 번호" in err, err
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "2,3"); eq(rc, 0, err)
    g = b.got("codex", 1)["prompt"]
    assert "muse 의 결론 2" in g and "codex 의 결론 3" in g and "결론 1\n" not in g and "SECRET_BODY" in g, g
    assert g.index("당신의 1회전 답") < g.index("codex 의 결론 2") < g.index("다른 AI 의 1회전 답 — Muse"), g
    assert "2회전" in out and "\n1.\n" not in out, out
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "2"); eq(rc, 1); assert "이미 했습니다" in err, err
    eq(b.task()["usage"]["total"]["calls"], 4)
    rc, out, err = b.run("delete", "T-0001", "--yes"); eq(rc, 0, err); assert not os.path.exists(os.path.dirname(body)), "비공개 발췌가 남음"

def t_council_edge(b):
    """토론: 항목이 많아도 40줄 이내, 한쪽 실패 · 번호 없는 답 · 모두 실패"""
    b.modes(claude="many", codex="many", muse="many")
    rc, out, err = b.run("council", "T-0001", "--to", "Claude", "Codex", "Muse", "-q", "x"); eq(rc, 0, err)
    assert len(out.splitlines()) <= 40 and "개 더" in out, out
    b.modes(codex="items", muse="limit", claude="loose")
    rc, out, err = b.run("council", "T-0001", "--to", "Claude", "Codex", "Muse", "-q", "x"); eq(rc, 0, err)
    assert "Muse (muse-ember-1.1 · Medium) — 실패: 사용량 한도" in out and "경고: 답하지 못한 AI — Muse" in err and "(번호 없이 쓴 답) 번호 없이" in out, out
    b.modes(claude="badmodel", codex="badmodel")
    rc, out, err = b.run("council", "T-0001", "--to", "Claude", "Codex", "-q", "x"); eq(rc, 1, err)

def t_args(b):
    """잘못 쓴 명령은 부르기 전에 거절 (토큰을 쓰지 않음)"""
    open(os.path.join(b.dir, "bin"), "wb").write(b"\0\1"); open(os.path.join(b.dir, "big"), "w").write("x\n" * 60000)
    for a in (["ask", "T-0001", "--to", "Gemini", "-q", "x"], ["ask", "T-0001", "--to", "Codex"], ["ask", "T-0001", "--to", "Codex", "-q", " "],
              ["ask", "T-0001", "--to", "Codex", "-q", "x", "--tier", "small", "--model", "gpt-6-sol"],
              ["ask", "T-0001", "--to", "Codex", "-q", "x", "--effort", "wow"], ["ask", "T-0001", "--to", "Muse", "-q", "x", "--effort", "persistent"],
              ["ask", "T-0001", "--to", "Codex", "-q", "x", "--files", "none.txt"], ["ask", "T-0001", "--to", "Codex", "-q", "x", "--files", "big:9-3"],
              ["ask", "T-0001", "--to", "Codex", "-q", "x", "--files", "bin"], ["ask", "T-0001", "--to", "Codex", "-q", "x", "--files", "big"],
              ["ask", "T-0001", "--to", "Codex", "--prompt-file", "none.md"], ["ask", "T-0009", "--to", "Codex", "-q", "x"],
              ["council", "T-0001", "--to", "Codex", "-q", "x"], ["council", "T-0001", "--to", "Codex", "codex", "-q", "x"],
              ["council", "T-0001", "-q", "x"], ["council", "T-0001", "--round", "2", "--points", "1"], ["council", "T-0001", "--to", "Codex", "Muse"],
              ["council", "T-0001", "--to", "Codex", "Muse", "-q", "x", "--points", "1"]):
        rc, out, err = b.run(*a); assert rc == 1 and err.startswith("오류:") and "Traceback" not in err, (a, rc, err)
    eq((b.calls("codex"), b.calls("muse")), (0, 0)); assert "asks" not in b.task()
    rc, out, err = b.run("ask", "T-0001", "--to", "Codex", "-q", "x", "--model", "GPT-6-Sol", "--json"); eq(rc, 0, err)
    r = json.loads(out); eq((r["answers"][0]["model"], r["answers"][0]["effort"], r["answers"][0]["text"]), ("gpt-6-sol", "low", "codex 의 답: 예."))
    rc, out, err = b.run("cancel", "T-0001"); rc, out, err = b.run("ask", "T-0001", "--to", "Codex", "-q", "x"); eq((rc, b.calls("codex")), (1, 1), err)

def t_kinds(b):
    """실패 문구 가르기 (호출 없음)"""
    code = """
from devtrack import aicli, ask
for m, s, k in (("API Error: 529 Overloaded", None, "transient"), ("request timed out", None, "transient"), ("ETIMEDOUT", None, "transient"),
                ("rpc error: deadline exceeded", None, "transient"), ("Service temporarily unavailable", None, "transient"),
                ("Please try again later", None, "transient"), ("http status: 503", None, "transient"), ("x", 500, "transient"), ("rate limit", 429, "transient"),
                ("Please try again with a different model", None, "failed"), ("cannot write temporary file", None, "failed"),
                ("Not logged in", 401, "failed"), ("model not found", 404, "failed"), ("request id 1503-a", None, "failed"),
                ("You've hit your weekly limit, try again later", 429, "limit"), ("insufficient_quota: quota exceeded", 429, "limit")):
    assert aicli.error_kind(m, s) == k, (m, aicli.error_kind(m, s))
items, lead = ask.split_items("서론\\n**1.** 가\\n   1. 안\\n   2. 안2\\n## 2) 나\\n```\\n3. 코드\\n```\\n3. 다")
assert sorted(items) == [1, 2, 3] and lead == "서론" and "안2" in items[1] and "3. 코드" in items[2], items
""".replace("\\\\n", "\\n")
    p = subprocess.run([PY, "-c", code], env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT); eq(p.returncode, 0, p.stdout.decode())

def t_english(b):
    """영어 작업: 보내는 글 · 기록 · 요약이 영어"""
    b.modes(codex="items", muse="items"); rc, out, err = b.run("council", "T-0001", "--to", "Codex", "Muse", "-q", "1. Is it stable? 2. Why?"); eq(rc, 0, err)
    assert out.startswith("Council Q-1 · round 1"), out
    g = b.got("codex")["prompt"]; assert "Answer in English" in g and not any("가" <= c <= "힣" for c in g), g
    assert b.task()["log"][-1]["message"].startswith("Council Q-1 (round 1)"), b.task()["log"][-1]
t_english.title = "Check the solver stability"

def t_private(b):
    """R1: 파일을 옮긴 답 · 오류가 공개 기록 어디에도 없고, 비공개 원문 · 반박에는 있다"""
    open(os.path.join(b.dir, "f.py"), "w").write("SECRET_BODY = 1\n"); pub = os.path.join(b.dir, "pub"); b.env["DEVTRACK_PUBLISH_DIR"] = pub
    b.modes(claude="quote", codex="quote", muse="quoteerr")
    rc, out, err = b.run("ask", "T-0001", "--to", "claude", "-q", "x", "--files", "f.py"); eq(rc, 0, err); assert "SECRET_BODY" in out
    rc, out, err = b.run("ask", "T-0001", "--to", "muse", "-q", "x", "--files", "f.py"); eq(rc, 1, err); assert "SECRET_BODY" in err, err
    rc, out, err = b.run("council", "T-0001", "--to", "Claude", "Codex", "Muse", "-q", "x", "--files", "f.py"); eq(rc, 0, err)
    assert "SECRET_BODY" in out and ".agent/asks/T-0001/Q-3.answers.md" in out, out
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "1"); eq(rc, 0, err); eq(b.calls("claude"), 3)
    assert "인용 1: SECRET" in b.got("codex", 1)["prompt"].split("다른 AI 의 1회전 답")[1], "반박에 1회전 답이 없음"
    rc, out, err = b.run("publish", "--to", pub); eq(rc, 0, err)
    private = os.path.join(b.dir, "data", ".agent", "asks", "T-0001"); seen = 0
    for top in (os.path.join(b.dir, "data"), pub):
        for d, _, names in os.walk(top):
            for n in names:
                p = os.path.join(d, n); hit = b"SECRET_BODY" in open(p, "rb").read()
                if d == private: seen += hit; eq(stat.S_IMODE(os.stat(p).st_mode), 0o600, p)
                else: assert not hit, "공개 기록에 발췌: " + p
    assert os.path.exists(os.path.join(pub, "data", "tasks", "T-0001", "asks", "Q-1.md")), "공개 폴더를 보지 못함"
    eq(stat.S_IMODE(os.stat(private).st_mode), 0o700); eq(seen, 8, '기록 4개의 json · answers.md')
    b.modes(claude="quote"); rc, out, err = b.run("ask", "T-0001", "--to", "claude", "-q", "파일 없는 질문"); eq(rc, 0, err)
    assert "인용 없음" in open(b.path("asks", "Q-5.md")).read(), "파일 없는 자문의 답은 그대로 공개"

def t_orphan_timeout(b):
    """R2: 대표가 먼저 끝나고 자식만 SIGTERM 을 무시해도 남지 않는다 — 시간 초과"""
    pf = os.path.join(b.log, "pids-codex"); b.modes(codex="orphan")
    rc, out, err = b.run("ask", "T-0001", "--to", "codex", "-q", "x", "--timeout", "10"); eq(rc, 3, err); gone(open(pf).read().split())

def t_orphan_sigterm(b):
    """R2: 같은 경우 — 부른 쪽이 SIGTERM 을 받음"""
    pf = os.path.join(b.log, "pids-codex"); b.modes(codex="orphan"); p = b.start("ask", "T-0001", "--to", "codex", "-q", "x")
    while not os.path.exists(pf) or not open(pf).read(): time.sleep(0.2)
    p.send_signal(signal.SIGTERM); p.communicate(timeout=30); eq(p.returncode, 130); gone(open(pf).read().split())

def t_orphan_done(b):
    """R2: 답을 내고 스스로 끝난 CLI 가 남긴 자식"""
    b.modes(codex="leave"); rc, out, err = b.run("ask", "T-0001", "--to", "codex", "-q", "x"); eq((rc, out), (0, "답하고 끝남\n"), err)
    gone(open(os.path.join(b.log, "pids-codex")).read().split())

def t_deadline(b):
    """R3: codex 를 찾다가 시간이 다 되거나 취소되면 자문을 시작하지 않는다"""
    b.env.pop("DEVTRACK_CODEX"); b.env.update(HOME=b.dir, PATH="/usr/bin:/bin")
    for i in range(3):
        d = os.path.join(b.dir, ".vscode/extensions/openai.chatgpt-{}/bin/linux".format(i)); os.makedirs(d); exe = os.path.join(d, "codex")
        open(exe, "w").write("#!/bin/sh\necho \"$@\" >> {}/started\nexec sleep 60\n".format(b.dir)); os.chmod(exe, 0o755)
    start = time.time(); rc, out, err = b.run("ask", "T-0001", "--to", "codex", "-q", "x", "--timeout", "12"); took = time.time() - start
    eq(rc, 3, err); assert took < 20, took
    eq(open(os.path.join(b.dir, "started")).read().split(), ["--version"] * 2, "버전 확인 둘 뒤에는 아무것도 시작하지 않음")
    a = b.task()["asks"][0]["answers"][0]; eq((a["error"], a["attempts"]), ("timeout", 0))
    p = b.start("ask", "T-0001", "--to", "codex", "-q", "x"); time.sleep(3); start = time.time(); p.send_signal(signal.SIGTERM); p.communicate(timeout=30)
    eq(p.returncode, 130); assert time.time() - start < 5, "버전 확인 중 취소가 늦음"

def t_rebut_race(b):
    """R4: 동시에 반박하면 하나만 부른다. 실패 · 중단된 반박은 다시 할 수 있다"""
    b.modes(codex="slow", muse="slow"); rc, out, err = b.run("council", "T-0001", "--to", "Codex", "Muse", "-q", "x"); eq(rc, 0, err)
    go = ("council", "T-0001", "--round", "2", "--points", "1,2"); lock = os.path.join(b.dir, "data/.agent/asks/T-0001/Q-1.rebut")
    b.modes(codex="badmodel", muse="badmodel"); rc, out, err = b.run(*go); eq(rc, 1, err); assert not os.path.exists(lock)
    b.modes(codex="slow", muse="slow"); p = b.start(*go)
    while not os.path.exists(lock): time.sleep(0.1)
    p.kill(); p.communicate(); assert os.path.exists(lock); time.sleep(6); n = b.calls("codex")
    ps = [b.start(*go) for _ in range(3)]; res = [(q.communicate(timeout=60), q.returncode) for q in ps]
    eq(sorted(r[1] for r in res), [0, 1, 1], res); eq(b.calls("codex") - n, 1)
    assert all("진행 중" in r[0][1].decode() or "이미 했습니다" in r[0][1].decode() for r in res if r[1]), res
    eq(len([q for q in b.task()["asks"] if q.get("of") and any(a["ok"] for a in q["answers"])]), 1); assert not os.path.exists(lock)

def t_usage_rows(b):
    """R5: 저장된 사용량에 빈 줄이 있어도 집계 · 저장이 된다"""
    t = b.task(); row = {"key": "k1", "agent": "Claude", "mode": "chat", "entry": "cli", "calls": 2, "weighted": 10, "input": 1, "cache_write": 0, "cache_read": 0,
                         "output": 1, "first": "2026-01-01T00:00:00Z", "last": "2026-01-01T00:00:00Z", "max_ctx": 1, "tasks": 1}
    t["usage"] = {"sessions": [None, row, "x"], "total": {}}; json.dump(t, open(b.path("task.json"), "w"))
    rc, out, err = b.run("usage", "T-0001"); eq(rc, 0, err)
    rc, out, err = b.run("ask", "T-0001", "--to", "codex", "-q", "x"); eq(rc, 0, err)
    rc, out, err = b.run("usage", "T-0001", "--save"); eq(rc, 0, err)
    eq(sorted(s["mode"] for s in b.task()["usage"]["sessions"]), ["ask", "chat"]); eq(b.task()["usage"]["total"]["calls"], 3)

def py(b, code):
    p = subprocess.run([PY, "-c", code], env=b.env, cwd=b.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60); eq(p.returncode, 0, p.stdout.decode())

def t_prepare(b):
    """R3: 준비(질문 파일 쓰기 · 명령 조립)하는 사이 기한이 지나거나 취소되면 실행하지 않는다. 대기는 준비에 쓴 시간을 뺀 종료 시각까지"""
    py(b, """
import subprocess, threading, time
from devtrack import aicli
real, ran = aicli.command, []
popen = subprocess.Popen
def spy(cmd, **kw):
    ran.append(cmd); return popen(cmd, **kw)
aicli.subprocess.Popen = spy
def slow(*a):
    time.sleep(1.2); return real(*a)
aicli.command = slow
r = aicli.call("Claude", "x", "m", "low", timeout=1)
assert (r["error"], r["attempts"], r["ok"], ran) == ("timeout", 0, False, []), (r, ran)
cancel = threading.Event()
def cancelling(*a):
    cancel.set(); return real(*a)
aicli.command = cancelling
r = aicli.call("Claude", "x", "m", "low", timeout=60, cancel=cancel)
assert (r["error"], r["attempts"], ran) == ("cancelled", 0, []), (r, ran)
aicli.command, env = real, aicli.clean_env                       # 환경 변수를 정리하는 사이
cancel = threading.Event()
aicli.clean_env = lambda: (cancel.set(), env())[1]
r = aicli.call("Claude", "x", "m", "low", timeout=60, cancel=cancel)
assert (r["error"], r["attempts"], ran) == ("cancelled", 0, []), (r, ran)
aicli.clean_env = lambda: (time.sleep(1.2), env())[1]
r = aicli.call("Claude", "x", "m", "low", timeout=1)
assert (r["error"], r["attempts"], ran) == ("timeout", 0, []), (r, ran)
aicli.clean_env = env
aicli.command = lambda *a: (time.sleep(1.5), (["sleep", "60"], None))[1]
start = time.monotonic(); r = aicli.call("Claude", "x", "m", "low", timeout=3); took = time.monotonic() - start
assert (r["error"], r["attempts"], len(ran)) == ("timeout", 1, 1) and 2.9 < took < 4, (r, took)
""")

LEASE = """
import json, os, socket, subprocess, sys, time
from devtrack import DevTrackError, store as S
s = S.Store(os.environ["DEVTRACK_DATA"])
def ans(text, ok=True):
    return [{"ai": a, "model": "m", "effort": "low", "ok": ok, "text": text if ok else "", "usage": None, "seconds": 1, "attempts": 1,
             "error": None if ok else "failed", "message": None if ok else text} for a in ("Codex", "Muse")]
def fails(fn, *words):
    try: fn()
    except DevTrackError as e: assert any(w in str(e) for w in words), e; return
    raise AssertionError("거절하지 않음")
one = {"kind": "council", "round": 1, "tier": "medium", "files": []}
"""
def t_lease(b):
    """R4: 살아 있는 예약은 시간이 지나도 유효, 다른 컴퓨터의 예약은 갱신이 끊기면 넘어가고, 넘겨준 쪽은 저장하지 못한다"""
    py(b, LEASE + """
s.add_ask("T-0001", one, "q", ans("1. a")); two = dict(one, round=2, of="Q-1", points=[1])
path = s._ask_private("T-0001", "Q-1.rebut"); read = lambda: json.load(open(path))
def put(**kw): json.dump(dict(read(), **kw), open(path, "w"))
t1 = s.reserve_rebut("T-0001", "Q-1"); put(until=time.time() - 9999)
fails(lambda: s.reserve_rebut("T-0001", "Q-1"), "진행 중")                          # 같은 컴퓨터 · 살아 있음 · 기한 지남
put(started=1); t2 = s.reserve_rebut("T-0001", "Q-1"); assert t2 != t1                 # 번호만 같은 다른 프로세스
fails(lambda: s.add_ask("T-0001", two, "q", ans("late"), token=t1), "넘겨받았")
assert not s.renew_rebut("T-0001", "Q-1", t1) and read()["token"] == t2
s.release_rebut("T-0001", "Q-1", t1); assert read()["token"] == t2                     # 예전 주인은 풀지도 못함
put(host="other-node", until=time.time() + 5); fails(lambda: s.reserve_rebut("T-0001", "Q-1"), "진행 중")
put(until=time.time() - 1); assert s.renew_rebut("T-0001", "Q-1", t2)
fails(lambda: s.reserve_rebut("T-0001", "Q-1"), "진행 중")                          # 갱신했으므로 유효
json.dump({"until": time.time() - 1}, open(path + "." + t2, "w"))                      # 갱신이 끊김
write, got = s._write_private, []
def late(tid, name, text):                                                             # t2 의 갱신이 읽기와 쓰기 사이에 멈춘 동안 t3 이 넘겨받음
    s._write_private = write; got.append(s.reserve_rebut("T-0001", "Q-1")); write(tid, name, text)
s._write_private = late; s.renew_rebut("T-0001", "Q-1", t2); t3 = got[0]
assert read()["token"] == t3, "늦은 갱신이 새 예약을 덮어씀"
fails(lambda: s.add_ask("T-0001", two, "q", ans("late"), token=t2), "넘겨받았")
assert s.add_ask("T-0001", two, "q", ans("1. ok"), token=t3)["id"] == "Q-2"
fails(lambda: s.add_ask("T-0001", two, "q", ans("1. ok"), token=t3), "이미 했습니다"); s.release_rebut("T-0001", "Q-1", t3); s.release_rebut("T-0001", "Q-1", t2)
assert not [n for n in os.listdir(os.path.dirname(path)) if ".rebut" in n]
assert len(s.load("T-0001")["asks"]) == 2 and not os.path.exists(path)
S.REBUT_RENEW = 0.2; s.add_ask("T-0001", one, "q", ans("1. a"))                       # 기다리는 동안 저절로 갱신 · 끝나면 풀림
with s.rebut_lease("T-0001", "Q-3") as tok:
    p3 = s._ask_private("T-0001", "Q-3.rebut"); u = json.load(open(p3))["until"]; time.sleep(1); assert json.load(open(p3 + "." + tok))["until"] > u + 0.5
time.sleep(0.5); assert not [n for n in os.listdir(os.path.dirname(p3)) if ".rebut" in n]
""")

def t_stale_record(b):
    """R6: 비공개 자문의 저장이 중간에 실패해 번호가 다시 쓰여도 그 답을 다른 토론의 답으로 읽지 않는다"""
    b.modes(codex="items", muse="items")
    py(b, LEASE + """
log = S.Store._log; priv = s._ask_private("T-0001", "Q-1.json")
def broken(*a, **k): raise OSError("disk full")
S.Store._log = broken
try: s.add_ask("T-0001", dict(one, files=["f.py"]), "q", ans("1. SECRET_BODY"), body="SECRET_BODY"); raise AssertionError
except OSError: pass
S.Store._log = log; assert "SECRET_BODY" in open(priv).read() and not s.load("T-0001").get("asks")
open(os.environ["FAKE_LOG"] + "/../stale", "w").write(open(priv).read())
""")
    rc, out, err = b.run("council", "T-0001", "--to", "Codex", "Muse", "-q", "x"); eq(rc, 0, err); eq(b.task()["asks"][0]["id"], "Q-1")
    priv = b.dir + "/data/.agent/asks/T-0001/Q-1.json"; assert not os.path.exists(priv), "실패한 기록의 파일이 남음"
    shutil.copy(b.dir + "/stale", priv)  # 지우지 못하고 남았다 해도
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "2"); eq(rc, 0, err)
    g = b.got("codex", 1)["prompt"]; assert "SECRET_BODY" not in g and "muse 의 결론 2" in g, g
    open(os.path.join(b.dir, "f.py"), "w").write("X = 1\n")
    rc, out, err = b.run("council", "T-0001", "--to", "Codex", "Muse", "-q", "x", "--files", "f.py"); eq(rc, 0, err); n = b.calls("codex")
    shutil.copy(b.dir + "/stale", b.dir + "/data/.agent/asks/T-0001/Q-3.json")  # 비공개 기록의 파일이 다른 기록 것이면 거절
    rc, out, err = b.run("council", "T-0001", "--round", "2", "--points", "2"); eq((rc, b.calls("codex")), (1, n), err); assert "읽을 수 없습니다" in err, err

def run(fn):
    start = time.time()
    try:
        b = Box(getattr(fn, "title", "자문 시험 작업"))
        try: fn(b)
        finally: b.close()
        return fn.__name__, None, time.time() - start
    except Exception:
        return fn.__name__, traceback.format_exc(limit=-2), time.time() - start
tests = [f for n, f in sorted(globals().items()) if n.startswith("t_") and callable(f)]
if len(sys.argv) > 1: tests = [f for f in tests if f.__name__[2:] in sys.argv[1:]]
bad = 0
with concurrent.futures.ThreadPoolExecutor(8) as ex:
    for name, err, sec in ex.map(run, tests):
        print("{} {:<16} {:.1f}s".format("FAIL" if err else "ok  ", name, sec)); bad += bool(err)
        if err: print(err)
print("{} 통과 · {} 실패".format(len(tests) - bad, bad)); sys.exit(bool(bad))
