"""watch --muse 시험 (가짜 Muse): 실행기가 요약 · 사용량 · 결과물 · 완료를 대신 적는 흐름. python3 test_muse.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, signal, subprocess, sys
import util
from util import Box, eq, until
from devtrack import muse, DevTrackError
from devtrack.store import USER

ONCE = ("watch", "--muse", "--once", "--timeout", "5", "--interval", "1")


class MuseBox(Box):
    def __init__(self):
        Box.__init__(self); self.f = self.at("f"); os.mkdir(self.f)
        self.env.update(FAKE_DIR=self.f, FAKE_DT=os.path.join(util.REPO, "bin", "devtrack"),
                        DEVTRACK_MUSE=self.put("muse", "#!/bin/sh\nexec {} {} \"$@\"\n".format(util.PY, os.path.join(util.HERE, "fake_muse.py")), exe=True))
        self.put("f/data", self.data); self.put("f/secret.txt", "SECRET")
    def give(self, title, *a): return self.new(title, "--agent", "Muse", "-i", "해 주세요", *a)
    def go(self, mode, *a): self.put("f/mode", mode); return self.run(*(ONCE + a))
    def calls(self):
        try: return [json.loads(x) for x in open(self.at("f/calls.jsonl"))]
        except FileNotFoundError: return []
    def files(self, tid): return sorted(a["filename"] for a in self.task(tid)["artifacts"])
    def leak(self): return subprocess.run(["grep", "-rl", "SECRET", self.data], stdout=subprocess.PIPE).stdout.decode()
    def interrupt(self, mode, where, what, tid):
        """watch --once 도중 store · cli 의 함수 where 가 불리는 순간 취소 · 끊김을 일으킨다"""
        self.put("f/mode", mode); code = r"""
import os, sys
from devtrack import cli, store
where, what, tid = sys.argv[1:4]; S = store.Store; owner = cli if hasattr(cli, where) else S; orig = getattr(owner, where); hit = []
def hook(*a, **k):
    if not hit:
        hit.append(1); s = S(os.environ["DEVTRACK_DATA"])
        if what.startswith("cancel"): s.cancel_task(tid, author=store.USER)
        if what == "cancelresume": s.resume_task(tid, author=store.USER)
        if what == "int": raise KeyboardInterrupt
        if what == "kill": os.kill(os.getpid(), 9)
    return orig(*a, **k)
setattr(owner, where, hook); cli.main(sys.argv[4:])"""
        return subprocess.run([util.PY, "-c", code, where, what, tid] + list(ONCE), env=self.env, cwd=self.at("cwd"), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)


def t_done(b):
    """결과물 · 인계 메모 · 사용량 · 완료를 실행기가 적고, 다음 메시지는 같은 대화로. 링크는 올리지 않음"""
    t = b.give("과제", "--model", "muse-spark-1.3", "--effort", "low"); b.go("files"); d = b.task(t)
    eq(d["status"], "done"); assert d["note"] and "report.md" in b.files(t) and "evil.txt" not in b.files(t), b.files(t)
    eq(d["usage"]["total"]["calls"], 2); b.ok("--as", "user", "comment", t, "추가 질문"); b.go("ok"); c = b.calls()
    eq(len(c), 2); sid = lambda x: x["args"][x["args"].index("--session-id") + 1]; eq(sid(c[0]), sid(c[1])); assert "추가 질문" in c[1]["prompt"]
    eq(c[0]["env"], [], "Muse 에는 DevTrack 변수를 주지 않음")


def t_edit(b):
    """저장소를 고치면 diff 를 올리고 확인 요청 (앞서 있던 변경은 뺌), 질문이면 답 요청"""
    g = b.repo(); open(g + "/b.txt", "a").write("dirty\n"); t = b.give("고치기", "-t", "code", "--repo", g); b.go("edit"); d = b.task(t)
    eq(d["status"], "awaiting_approval"); diff = [f for f in b.files(t) if f.endswith(".diff")]; eq(len(diff), 1)
    s = open(os.path.join(b.data, "tasks", t, [a for a in d["artifacts"] if a["filename"] == diff[0]][0]["path"])).read(); assert "+muse" in s and "dirty" not in s, s
    q = b.give("질문"); b.go("ask"); assert "질문" in b.task(q)["approvals"][0]["title"]


def t_failures(b):
    """실패는 다시 하고, 쓸 수 없는 모델 · 금지 옵션은 거절, 다른 모델로 답하면 완료하지 않음"""
    t = b.give("실패"); b.go("fail"); assert b.task(t)["status"] != "done"; b.go("ok"); eq(b.task(t)["status"], "done")
    m = b.give("없는 모델", "--model", "muse-nope-9"); n = len(b.calls()); b.go("ok"); eq(len(b.calls()), n); b.ok("cancel", m)
    v = b.give("다른 모델", "--model", "muse-spark-1.3"); b.go("wrong"); assert b.task(v)["status"] != "done"
    for a in (("watch", "--muse", "--once", "--", "--yolo"), ("watch", "--muse", "--codex", "--once"), ("new", "R", "--review-by", "Muse")): assert b.run(*a)[0], a


def t_escape(b):
    """결과물 폴더를 밖으로 바꿔치기하거나 하드 링크를 둬도 밖의 파일을 공개하지 않음"""
    s = b.give("S"); b.put("f/fakeout/{}/leak.md".format(s), "SECRET"); b.go("swap"); eq(b.leak(), "")
    s = b.give("S2", "--repo", b.repo()); b.go("hard"); eq(b.leak(), ""); eq(b.files(s), ["ok.md"])


def t_cancel(b):
    """도는 중 · 마무리 직전에 취소하면 올리지도 완료하지도 않음, 취소+재개면 처음 입력부터 다시"""
    t = b.give("A"); b.go("cancelfast"); eq((b.task(t)["status"], b.files(t)), ("cancelled", []))
    n = len(b.calls()); b.run("--as", "user", "comment", t, "더"); b.go("ok"); eq(len(b.calls()), n, "취소된 작업은 돌리지 않음")
    t = b.give("B"); b.interrupt("files", "add_artifact", "cancel", t); eq((b.task(t)["status"], b.files(t)), ("cancelled", []))
    t = b.give("C"); b.interrupt("ok", "runner_finish", "cancelresume", t); eq(b.task(t)["status"], "queued"); b.go("ok"); eq(b.task(t)["status"], "done")


def t_resume_int(b):
    """답을 받은 뒤 끊기면 다시 부르지 않고 그 답으로 마무리"""
    for how in ("int", "kill"):
        t = b.give("K" + how); n = len(b.calls()); b.interrupt("files", "_muse_gather", how, t); assert b.task(t)["status"] != "done"
        b.go("ok"); eq(len(b.calls()) - n, 1, how); eq(b.task(t)["status"], "done"); assert "report.md" in b.files(t)


def t_orphan(b):
    """실행기만 죽고 Muse 는 계속 돌면, 다음 실행기가 기다렸다가 그 답을 씀"""
    t = b.give("S"); b.put("f/mode", "slow"); p = b.start(*ONCE); until(b.calls, what="Muse 시작"); p.send_signal(signal.SIGKILL); p.communicate()
    b.go("ok"); eq(len(b.calls()), 1); eq((b.task(t)["status"], b.files(t)), ("done", ["slow.md"]))


def t_same_second(b):
    """완료와 같은 초에 온 메시지: 완료 뒤 질문은 처리, 완료 앞의 말은 다시 묻지 않음"""
    t = b.give("C"); from devtrack import store; old = store.now
    code = """
from devtrack import store; import os, sys
store.now = lambda: "2026-12-22T12:00:00-05:00"; s = store.Store(os.environ["DEVTRACK_DATA"]); t = sys.argv[1]
s.add_user_comment(t, "OLDMSG"); s.complete_task(t, author=store.USER); s.add_user_comment(t, "NEWMSG")"""
    subprocess.run([util.PY, "-c", code, t], env=b.env, check=True); b.go("ask"); p = b.calls()[-1]["prompt"].split("[입력]")[1]
    assert "NEWMSG" in p and "OLDMSG" not in p, p


def t_copy(b):
    """copy_out: 목록을 만든 뒤 링크로 바꿔치기해도 밖을 읽지 않음, 큰 파일 · 파이프 · 상위 경로 거절"""
    d = b.at("ws"); os.mkdir(d); out = muse.out_dir(d, "T-0001"); sec = b.at("sec"); os.mkdir(sec); dest = b.at("dest")
    for n in ("a.md", "b.md"): b.put("sec/" + n, "SECRET")
    def no(rel):
        try: muse.copy_out(d, "T-0001", rel, dest)
        except DevTrackError: return
        raise AssertionError(rel)
    b.put("ws/.devtrack-out/T-0001/s/a.md", "x"); b.put("ws/.devtrack-out/T-0001/b.md", "x"); os.mkfifo(out + "/pipe")
    eq(sorted(muse.out_files(d, "T-0001")), ["b.md", "s/a.md"]); eq(open(muse.copy_out(d, "T-0001", "s/a.md", dest)).read(), "x")
    os.rename(out + "/s", out + "/s0"); os.symlink(sec, out + "/s"); no("s/a.md")
    os.remove(out + "/b.md"); os.symlink(sec + "/b.md", out + "/b.md"); no("b.md"); os.remove(out + "/b.md"); os.link(sec + "/b.md", out + "/b.md"); no("b.md")
    no("pipe"); no("../../sec/a.md"); no("none"); keep, muse.MAX_BYTES = muse.MAX_BYTES, 10
    try: b.put("ws/.devtrack-out/T-0001/big", "x" * 11); no("big")
    finally: muse.MAX_BYTES = keep
    os.rename(out, out + "x"); os.symlink(sec, out)
    try: muse.out_dir(d, "T-0001"); raise AssertionError("링크 폴더")
    except DevTrackError: pass
    eq(len({muse.artifact_name(x) for x in ("a/b_c.csv", "a_b/c.csv", "a_b_c.csv")}), 3)


if __name__ == "__main__": util.main(globals(), MuseBox)
