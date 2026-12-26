"""저장 계층의 시험: 저장 · 색인 · 결과물 파일이 도중에 실패할 때. python3 test_store.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import errno, fcntl, json, os, threading
import util
from util import Box, eq
from devtrack import DevTrackError, store as S


def full(*a, **k): raise OSError(errno.EDQUOT, "Disk quota exceeded")
def task(b): return b.new("작업", "--agent", "Claude", "-i", "q")

def t_index(b):
    """task.json 은 저장됐는데 웹 요약만 실패하면 '성공' 으로 끝나고(다시 기록하지 않게), 기다리는 프로세스는 바뀐 것을 앎"""
    t = task(b); st = b.store; before = st.change_token(); real = st.rebuild_index; st.rebuild_index = full
    e = st.add_log(t, "한 번"); st.rebuild_index = real; assert e and st.change_token() != before; eq(sum(x["message"] == "한 번" for x in b.task(t)["log"]), 1)
    st.add_log(t, "다음"); assert any(x["id"] == t for x in json.load(open(st.index_path))["tasks"])

def t_replace(b):
    """결과물 새 버전이 도중에 실패하면(복사 · 이름 바꾸기 · 기록 저장) 앞 버전과 번호가 그대로"""
    t = task(b); st = b.store; f = b.put("r.md", "하나"); art = st.add_artifact(t, path=f); path = lambda: os.path.join(st.task_dir(t), b.task(t)["artifacts"][0]["path"])
    b.put("r.md", "둘"); files = lambda: sorted(x for _, _, fs in os.walk(st.task_dir(t)) for x in fs); was = (b.task(t), files())
    for where, name, bad in ((S.shutil, "copyfile", full), (st, "_write_json", full)):
        real = getattr(where, name); setattr(where, name, bad)
        try: st.add_artifact(t, path=f, replace_same_name=True); raise AssertionError("오류가 안 남")
        except OSError: pass
        finally: setattr(where, name, real)
        eq((b.task(t), files(), open(path()).read()), was + ("하나",), name)
    n, real = [0], S.os.replace
    def second(a, c):
        n[0] += 1
        if n[0] == 2: full()
        return real(a, c)
    S.os.replace = second
    try: st.add_artifact(t, path=f, replace_same_name=True); raise AssertionError("오류가 안 남")
    except OSError: pass
    finally: S.os.replace = real
    eq((b.task(t), files(), open(path()).read()), was + ("하나",)); st.add_artifact(t, path=f, replace_same_name=True); eq((open(path()).read(), b.task(t)["artifacts"][0]["version"]), ("둘", 2))

def t_sent(b):
    """보낸 파일: 안 바뀐 것이 섞여도 순서 · 수가 그대로, 이름이 같은 두 파일은 두 결과물"""
    t = task(b); f = lambda n, text: {"path": b.put("in/%s" % n, text), "filename": n.split("/")[-1]}
    def give(files):
        with b.store.edit(t) as T: return b.store._take_sent(T, files)
    a = give([f("a/p.txt", "1"), f("b/p.txt", "2"), f("q.txt", "3")]); eq((len({x["id"] for x in a}), [x["filename"] for x in a]), (3, ["p.txt", "p.txt", "q.txt"]))
    c = give([f("q.txt", "3"), f("r.txt", "4")]); eq([x["filename"] for x in c], ["q.txt", "r.txt"]); eq((c[0]["id"], len(b.task(t)["artifacts"])), (a[2]["id"], 4))

def t_blink(b):
    """잠깐의 읽기 오류(NFS)는 '없는 작업' · '삭제됨' 이 아니고, 색인에서 그 작업을 빼지도 않음. 정말 지운 것만 deleted"""
    t, u = task(b), task(b); st = b.store; real = open; was = json.load(open(st.index_path))
    def blink(p, *a, **k):
        if str(p).endswith(os.path.join(t, "task.json")): raise OSError(errno.ESTALE, "Stale file handle")
        return real(p, *a, **k)
    S.open = blink
    try:
        for f in (lambda: st.load(t), lambda: st.all_tasks(strict=True)):
            try: f(); raise AssertionError("오류가 안 남")
            except S.TaskMissing: raise AssertionError("없는 것으로 봄")
            except OSError: pass
        assert st.has_task(t); eq([x["id"] for x in st.all_tasks()], [u]); st.add_log(u, "x")
    finally: del S.open
    assert t in [x["id"] for x in json.load(open(st.index_path))["tasks"]]; st.delete_task(t)
    for tid, deleted in ((t, True), ("T-0099", False)):
        try: st.load(tid); raise AssertionError
        except S.TaskMissing as e: eq(e.deleted, deleted)

def t_delete(b):
    """폴더를 다 지우지 못해도(NFS 의 .nfs 파일) 삭제는 끝나고 남은 것은 다음 삭제 때 치움. 기록 폴더의 비공개 자리는 나만"""
    t, u = task(b), task(b); st = b.store; real = S.shutil.rmtree; S.shutil.rmtree = lambda *a, **k: None
    try: st.delete_task(t)
    finally: S.shutil.rmtree = real
    assert os.path.isdir(st.task_dir(t)) and t not in st.task_ids(); st.delete_task(u); assert not os.path.exists(st.task_dir(t)); eq([d["id"] for d in st.deleted_tasks()], [t, u])
    st.add_log(task(b), "x"); eq([oct(os.stat(os.path.join(b.data, n)).st_mode & 0o777) for n in (".agent", ".deleted.json")], ["0o700", "0o600"])

def t_lock(b):
    """잠금 서버의 잠깐 오류(ENOLCK)는 다시 시도하고, 잠금을 지원하지 않는 곳에서만 잠금 없이"""
    real, n = fcntl.flock, [0]
    def shaky(fh, op):
        n[0] += 1
        if n[0] < 4: raise OSError(errno.ENOLCK, "No locks available")
        return real(fh, op)
    try:
        fcntl.flock = shaky
        with open(b.at("l"), "w") as fh: eq((S._flock(fh), n[0]), (True, 4))
        fcntl.flock = lambda fh, op: (_ for _ in ()).throw(OSError(errno.ENOSYS, "x"))
        with open(b.at("l"), "w") as fh: eq(S._flock(fh), False)
    finally: fcntl.flock = real

def t_many(b):
    """여러 프로세스가 함께 기록해도 빠지거나 겹치지 않음"""
    t = task(b); ps = [b.start("log", t, "n%d" % n) for n in range(8)]; [p.communicate(b"", timeout=60) for p in ps]; got = [e["message"] for e in b.task(t)["log"] if e["message"].startswith("n")]; eq(sorted(got), ["n%d" % n for n in range(8)])


if __name__ == "__main__": util.main(globals(), workers=1)  # 모듈 함수를 바꿔 치우므로 하나씩
