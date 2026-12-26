"""시험 공통: 임시 기록 폴더 하나와 devtrack 부르기. 시나리오는 `t_이름(b)` 함수, 파일 끝에서 `main(globals())`."""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import concurrent.futures, json, os, shutil, signal, stat, subprocess, sys, tempfile, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(HERE); PY = sys.executable
sys.path.insert(0, REPO); sys.dont_write_bytecode = True
from devtrack.store import Store


def stop_left(data):
    """기록 폴더 data 를 쓰는 프로세스를 모두 멈춘다 — 폴더를 지우기 전에. 막 끝나던 실행기 하나라도 남으면 '기록 실패' 로 알고 12시간(runs.SAVE_HOURS) 동안
    다시 시도한다 (2026-12-25 에 시험을 스무 번 남짓 돌린 뒤 로그인 노드에 900개가 남아 있었다)."""
    mark = ("DEVTRACK_DATA=" + data).encode()
    for _ in range(20):
        left = []
        for p in os.listdir("/proc") if os.path.isdir("/proc") else []:
            try:
                if p.isdigit() and int(p) != os.getpid() and mark in open("/proc/{}/environ".format(p), "rb").read().split(b"\0"): os.kill(int(p), signal.SIGKILL); left.append(p)
            except OSError: pass
        if not left: return
        time.sleep(0.05)


class Box:
    def __init__(self, **env):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="dt-test-")); self.data = os.path.join(self.dir, "data")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("DEVTRACK", "CLAUDE", "CODEX", "FAKE_"))}
        self.env.update(DEVTRACK_DATA=self.data, XDG_CONFIG_HOME=self.at("cfg"), XDG_DATA_HOME=self.at("xdg"), PYTHONPATH=REPO,
                        PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", CLAUDE_CONFIG_DIR=self.at("claude"), CODEX_HOME=self.at("codex"),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", **env)
        os.mkdir(self.at("cwd")); self.store = Store(self.data)
    def at(self, *p): return os.path.join(self.dir, *p)
    def put(self, name, text, exe=False):
        p = self.at(name); os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f: f.write(text)
        if exe: os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
        return p
    def start(self, *a, **env):
        return subprocess.Popen([PY, "-m", "devtrack"] + [str(x) for x in a], env=dict(self.env, **env), cwd=self.at("cwd"), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    def run(self, *a, **env):
        given = env.pop("stdin", "")
        p = self.start(*a, **env); o, e = p.communicate(given.encode(), timeout=60); return p.returncode, o.decode(), e.decode()
    def ok(self, *a, **env):
        rc, o, e = self.run(*a, **env); assert rc == 0, (a, rc, o, e); return o + e
    def no(self, word, *a, **env):
        rc, o, e = self.run(*a, **env); assert rc != 0 and word in o + e, (a, word, rc, o, e); return o + e
    def new(self, title, *a, **env):
        rc, o, e = self.run("--as", "user", "new", title, "--queued", *a, **env); assert rc == 0, (o, e); return o.split()[0]
    def task(self, tid="T-0001"): return self.store.load(tid)
    def repo(self, name="g", **files):
        d = self.at(name); os.makedirs(d, exist_ok=True)
        for f, text in (files or {"a.txt": "a\n", "b.txt": "b\n"}).items(): self.put(os.path.join(name, f), text)
        self.git(d, "init", "-q", "-b", "main"); self.git(d, "add", "-A"); self.git(d, "commit", "-qm", "init"); return d
    def git(self, d, *a):
        return subprocess.run(["git", "-C", d] + list(a), env=self.env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()
    def close(self): stop_left(self.data); shutil.rmtree(self.dir, ignore_errors=True)


def eq(a, b, what=""): assert a == b, "{}: {!r} != {!r}".format(what, a, b)


def until(f, secs=30, what=""):
    end = time.time() + secs
    while time.time() < end:
        v = f()
        if v: return v
        time.sleep(0.1)
    raise AssertionError("시간 초과: " + what)


def main(names, box=Box, workers=6):
    tests = {k[2:]: v for k, v in names.items() if k.startswith("t_") and callable(v)}
    want = sys.argv[1:] or list(tests)
    def one(n):
        b, t0 = None, time.time()
        try: b = box(); tests[n](b); return n, None, time.time() - t0
        except BaseException: return n, traceback.format_exc(), time.time() - t0
        finally: b and b.close()
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        for n, err, dt in ex.map(one, want):
            bad += bool(err); print("{} {:<14} {:.1f}s {}".format("FAIL" if err else "ok  ", n, dt, (tests[n].__doc__ or "").strip()), flush=True)
            if err: print(err[-2500:])
    sys.exit(bool(bad))
