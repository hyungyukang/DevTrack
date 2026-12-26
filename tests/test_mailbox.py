"""GitHub 우편함 시험 (가짜 GitHub 객체 — 접속 없음). python3 test_mailbox.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, signal, subprocess, sys, time
import util
from util import Box, eq
from devtrack import TaskMissing, mailbox
from devtrack.store import TASK_TYPES

T0 = "2026-12-01T00:00:00Z"; ME = {"login": "me"}


class Hub:
    """GitHub 대신: 이슈 · 댓글 · 저장소 파일. fail[메서드] = 남은 실패(GitHubError) 목록"""
    repo = "me/inbox"
    def __init__(self): self.issues, self.comments, self.said, self.closed, self.fail, self.files, self.n = {}, [], [], [], {}, {}, 0
    def _hit(self, name):
        if self.fail.get(name): raise self.fail[name].pop(0)
    def add(self, title, body="", user=ME):
        n = len(self.issues) + 1; self.issues[n] = dict(number=n, title=title, body=body, user=user, state="open", labels=[], created_at=T0, updated_at=T0); return n
    def talk(self, n, body, user=ME):
        self.n += 1; self.comments.append(dict(id=self.n, body=body, user=user, issue_url="x/issues/%d" % n, created_at=T0, updated_at=T0))
    def issues_since(self, s): self._hit("list"); return list(self.issues.values())
    def comments_since(self, s): return list(self.comments)
    def issue(self, n):
        if n in self.issues: return self.issues[n]
        raise mailbox.GitHubError("없음", 404)
    def comment(self, n, text): self._hit("comment"); self.said.append((int(n), text)); self.n += 1; return {"id": 10000 + self.n}
    def close(self, n, why): self._hit("close"); self.closed.append(int(n)); self.issues[int(n)]["state"] = "closed"
    def react(self, cid, what): pass
    def branch_head(self, b): return "h%d" % len(self.files)
    def list_dir(self, folder, ref): return [dict(path=p, name=p.rsplit("/", 1)[-1], sha="s", size=3) for p in self.files if p.startswith(folder + "/")]
    def download_path(self, path, ref, limit=None): self._hit("download"); return self.files[path]
    def download(self, rest, limit=None): p = "/".join(rest[1:]); return p, self.download_path(p, rest[0])


class MailBox(Box):
    def __init__(self):
        Box.__init__(self); self.store.ensure(); self.hub = Hub()
        mailbox.save_config(self.data, {"version": 1, "github": "me/inbox", "login": "me", "since": T0, "branch": "main"})
    def poll(self, **k): return mailbox.poll(self.store, gh=self.hub, **dict(dict(force=True), **k))
    def tasks(self): return self.store.all_tasks()
    def said(self): return "\n".join(t for _, t in self.hub.said)
    def users(self, tid="T-0001"): return [e["message"] for e in self.task(tid)["log"] if e["kind"] == "user"][1:]


ERR = lambda s=502: mailbox.GitHubError("GitHub 오류", s)


def t_basic(b):
    """새 작업 · 댓글 · 승인 · 완료, 남의 글은 건너뜀, 다시 확인해도 한 번만"""
    b.hub.add("해빙 분석", "담당: Claude\n유형: analysis\n\n그림을 그려 주세요"); b.hub.add("남의 이슈", "x", user={"login": "you"}); b.poll()
    t = b.tasks(); eq([(x["title"], x["type"], x["instruction"]) for x in t], [("해빙 분석", "analysis", "그림을 그려 주세요")])
    b.hub.talk(1, "더 크게"); b.hub.talk(1, "몰래", user={"login": "you"}); b.ok("start", "T-0001"); b.ok("request", "T-0001", "확인"); b.poll(); b.poll()
    eq(b.users(), ["더 크게"]); assert "**A-1** 승인 요청" in b.said(); b.hub.talk(1, "승인 A-1"); b.hub.talk(1, "완료"); b.poll()
    t = b.task(); eq((t["approvals"][0]["status"], t["status"]), ("approved", "done")); b.poll(); eq(b.hub.closed, [1]); eq(len(b.tasks()), 1)


def t_once(b):
    """기록한 뒤 끊기거나(kill) 디스크가 차도 같은 지시를 두 번 기록하지 않음"""
    b.hub.add("하나", "해 주세요"); real = b.store.create_task
    def cut(*a, **k): real(*a, **k); raise OSError(122, "Disk quota exceeded")
    b.store.create_task = cut; r = b.poll(); assert "quota" in r["error"], r; del b.store.create_task
    assert "quota" in mailbox.load_state(b.data)["last_error"]; r = b.poll(); eq(len(b.tasks()), 1); assert "error" not in r and "T-0001" in b.said()
    b.hub.talk(1, "메시지 하나"); say = b.store.add_user_comment
    def cut2(*a, **k): say(*a, **k); raise OSError(122, "Disk quota exceeded")
    b.store.add_user_comment = cut2; b.poll(); del b.store.add_user_comment; b.poll(); b.poll(); eq(b.users(), ["메시지 하나"])
    b.hub.talk(1, "둘"); b.store.add_user_comment = full; b.poll(); del b.store.add_user_comment; b.poll(); eq(b.users(), ["메시지 하나", "둘"], "기록 못 했으면 다시")


def full(*a, **k): raise OSError(122, "Disk quota exceeded")


def t_own_name(b):
    """끊긴 뒤 이미 기록했는지는 지시마다 다른 이름으로만 봄: 같은 때 웹에서 온 다른 메시지 · 결정을 그 지시로 알지 않음"""
    b.hub.add("하나", "해 주세요"); b.poll(); web = b.store.add_user_comment; seen = []
    for n, text in enumerate(("[다른 지시] 새 메시지", "https://example.org/x 를 봐 주세요", "<b>굵게</b>", "똑같은 글")):
        def cut(*a, **k): web("T-0001", "똑같은 글" if n == 3 else "웹에서 온 것 %d" % n); full()
        b.hub.talk(1, text); b.store.add_user_comment = cut; assert "quota" in b.poll()["error"]; del b.store.add_user_comment; b.poll(); b.poll(); seen += ["똑같은 글" if n == 3 else "웹에서 온 것 %d" % n, text]
    eq(b.users(), seen); b.ok("start", "T-0001"); b.ok("request", "T-0001", "확인"); b.hub.talk(1, "거절 A-1: 이유"); real = b.store.decide
    def cut2(*a, **k): real("T-0001", "A-1", "approve"); full()
    b.store.decide = cut2; b.poll(); del b.store.decide; n = len(b.hub.said); b.poll(); eq(b.task()["approvals"][0]["status"], "approved"); assert "이미 처리된" in b.hub.said[-1][1] and "기록" not in b.hub.said[-1][1], b.hub.said[-1]


def t_link(b):
    """링크로 보낸 파일은 작업 · 메시지와 같은 저장에: 그 사이에 끊기거나 디스크가 차면 반쪽 작업이 남지 않고 다음에 통째로, 저장한 뒤면 한 번만"""
    link = "https://github.com/me/inbox/blob/main/doc/rep.txt"; b.hub.files["doc/rep.txt"] = b"abc"; b.hub.add("하나", "이걸 봐 주세요 " + link); real = b.store._save
    b.store._save = full; assert "quota" in b.poll()["error"]; del b.store._save; eq((b.tasks(), [f for d, _, fs in os.walk(b.at("data", "tasks")) for f in fs]), ([], []))
    def after(*a): real(*a); full()
    b.store._save = after; b.poll(); del b.store._save; b.poll(); b.poll(); t = b.task(); eq((len(b.tasks()), [a["filename"] for a in t["artifacts"]], t["sent_files"]), (1, ["rep.txt"], ["F-1"])); assert "📎 F-1" in t["instruction"] and link not in t["instruction"]
    b.hub.files["doc/two.txt"] = b"def"; b.hub.talk(1, link.replace("rep", "two")); b.store._save = full; b.poll(); del b.store._save; eq((b.users(), len(b.task()["artifacts"])), ([], 1))
    b.store._save = after; b.poll(); del b.store._save; b.poll(); b.poll(); eq((len(b.users()), len(b.task()["artifacts"])), (1, 2)); assert "📎 F-2" in b.users()[0]


def t_folder_cut(b):
    """폴더에 올린 파일을 메시지로 보낸 뒤 끊겨도 한 번만. 되돌린 내용을 다시 올리면 새 버전으로"""
    b.hub.add("하나", "해 주세요"); b.poll(); b.hub.list_dir = lambda folder, ref: [dict(path=p, name=p.rsplit("/", 1)[-1], sha=str(v), size=3) for p, v in b.hub.files.items() if p.startswith(folder + "/")]; b.hub.branch_head = lambda x: str(b.hub.files)
    b.hub.files["inbox/issue-1/a.txt"] = b"one"; real = b.store.add_user_comment
    def after(*a, **k): real(*a, **k); full()
    b.store.add_user_comment = after; b.poll(); del b.store.add_user_comment; b.poll(); b.poll(); eq((len(b.users()), len(b.task()["artifacts"])), (1, 1))
    for n, x in enumerate((b"two", b"one", b"two", b"one")): b.hub.files["inbox/issue-1/a.txt"] = x; b.poll(); eq((len(b.users()), b.task()["artifacts"][0]["version"]), (n + 2, n + 2))


def folder(b):
    b.hub.add("하나", "해 주세요"); b.poll(); b.hub.list_dir = lambda folder, ref: [dict(path=p, name=p.rsplit("/", 1)[-1], sha=str(v), size=3) for p, v in b.hub.files.items() if p.startswith(folder + "/")]; b.hub.branch_head = lambda x: str(b.hub.files)

def t_folder_full(b):
    """폴더의 파일을 작업에 넣지 못하면(디스크가 참 · 작업을 잠깐 못 읽음) 본 것으로 적지 않아 다음에 다시. 넣은 뒤 끊긴 사이에 다른 파일이 더 올라와도 한 번씩만"""
    folder(b); names = lambda: sorted((a["filename"], a.get("version", 1)) for a in b.task()["artifacts"]); b.hub.files["inbox/issue-1/a.txt"] = b"one"
    b.store.add_user_comment = full; assert "quota" in b.poll()["error"]; b.poll(); del b.store.add_user_comment; eq(b.users(), []); b.poll(); b.poll(); eq((len(b.users()), names()), (1, [("a.txt", 1)]))
    real = b.store.add_user_comment
    def after(*a, **k): real(*a, **k); full()
    b.hub.files["inbox/issue-1/b.txt"] = b"two"; b.store.add_user_comment = after; b.poll(); del b.store.add_user_comment; b.hub.files["inbox/issue-1/c.txt"] = b"three"; b.poll(); b.poll(); eq((len(b.users()), names()), (3, [("a.txt", 1), ("b.txt", 1), ("c.txt", 1)]))
    b.hub.files["inbox/issue-1/d.txt"] = b"four"; load = b.store.load
    def blip(tid, *a): raise TaskMissing("작업을 찾을 수 없습니다")
    b.store.load = blip; b.hub.talk(1, "그 사이 댓글"); b.poll(); eq((b.hub.closed, "지워" in b.said()), ([], False)); del b.store.load; b.poll(); b.poll(); eq((len(b.users()), names()[-1], b.users().count("그 사이 댓글")), (5, ("d.txt", 1), 1))
    b.hub.add("둘", "함께 <!-- devtrack-files: inbox/x-1 -->"); b.hub.files["inbox/x-1/e.txt"] = b"five"; make = b.store.create_task
    def cut(*a, **k): make(*a, **k); full()
    b.store.create_task = cut; b.poll(); del b.store.create_task; b.poll(); b.poll(); t = b.task("T-0002"); eq((len(b.tasks()), [a["filename"] for a in t["artifacts"]], b.users("T-0002")), (2, ["e.txt"], []))


def t_between(b):
    """기록한 뒤 끊긴 댓글: 다음 확인에서 다른 이슈 · 댓글이 먼저 처리돼도 한 번만 (이슈 · 결정 · 새 대화로 처리할 메시지도)"""
    b.hub.add("하나", "해 주세요"); b.poll(); b.ok("start", "T-0001"); b.ok("request", "T-0001", "확인")
    for n, (name, text) in enumerate((("add_user_comment", "댓글 하나"), ("decide", "승인 A-1"), ("add_user_comment", "새 대화: 이어서 해 주세요"))):
        real = getattr(b.store, name)
        def after(*a, **k): real(*a, **k); full()
        b.hub.talk(1, text); setattr(b.store, name, after); assert "quota" in b.poll()["error"]; delattr(b.store, name); b.store.set_fresh("T-0001", on=False); b.hub.add("끼어든 것 %d" % n, "x"); b.poll(); b.poll(); eq((len(b.tasks()), bool(b.task().get("fresh"))), (n + 2, False))
    eq((b.users(), b.task()["approvals"][0]["status"], [e["kind"] for e in b.task()["log"]].count("decision")), (["댓글 하나", "이어서 해 주세요"], "approved", 1)); assert "이미 처리된" not in b.said(), b.said()
    real = b.store.create_task
    def after(*a, **k): real(*a, **k); full()
    b.hub.add("넷", "x"); b.store.create_task = after; b.poll(); del b.store.create_task; b.hub.talk(1, "먼저"); b.hub.add("다섯", "x"); b.poll(); b.poll(); eq(sorted(t["title"] for t in b.tasks())[-3:], ["끼어든 것 2", "넷", "다섯", "하나"][-3:])


def t_unsure(b):
    """이슈를 등록한 뒤 끊기고 다음 확인에서 그 작업을 못 읽으면(파일 서버의 잠깐 오류 · 반쯤 보이는 파일) 등록을 미룸 — 이슈 하나에 작업 하나. 다른 댓글은 그대로 처리하고, 오래 못 읽으면 망가진 것으로 보고 등록"""
    b.hub.add("하나", "해 주세요"); b.poll(); make, load = b.store.create_task, b.store.load
    def cut(*a, **k): make(*a, **k); full()
    def blind(why):
        def f(tid, *a):
            if tid == "T-0002": raise why
            return load(tid, *a)
        return f
    b.hub.add("둘", "x"); b.store.create_task = cut; b.poll(); del b.store.create_task; b.hub.talk(1, "댓글"); b.hub.issues[1]["updated_at"] = "2026-12-05T00:00:00Z"
    for n, why in enumerate((OSError(116, "Stale file handle"), ValueError("깨짐"), TaskMissing("없음"))): b.store.load = blind(why); r = b.poll(); eq(("error" in r, any("미룸" in x for x in r["done"])), (False, n == 0)); b.poll(); del b.store.load; eq((len(b.tasks()), b.users(), b.hub.closed), (2, ["댓글"], []))
    eq(mailbox.load_state(b.data)["since_issues"], T0); b.poll(); b.poll(); eq((sorted(t["title"] for t in b.tasks()), mailbox.load_state(b.data)["waiting"], "**T-0002**" in b.said()), (["둘", "하나"], {}, True))
    b.hub.add("셋", "x"); b.store.load = blind(ValueError("깨짐")); b.poll(); eq(len(b.tasks()), 1); st = mailbox.load_state(b.data); st["waiting"]["3"] -= mailbox.UNREAD_WAIT; mailbox.save_state(b.data, st); b.poll(); b.poll(); del b.store.load; eq(sorted(t["title"] for t in b.tasks()), ["둘", "셋", "하나"])


def t_versions(b):
    """한때에 한 판의 코드만 확인: 예전 판의 실행기가 하나라도 켜져 있으면 오래 확인하지 않아도 나서지 않고(돌아와 두 번 기록하게 되므로), 모두 꺼지면 이어받음"""
    b.hub.add("하나", "해 주세요"); p = b.put("data/.agent/listeners/watch-Claude-1.json", json.dumps({"kind": "watch", "agent": "Claude", "pid": os.getpid(), "host": __import__("socket").gethostname()}))
    def seen(ago): st = mailbox.load_state(b.data); st["last_poll"] = time.time() - ago; mailbox.save_state(b.data, st)
    seen(31); eq((b.poll(), b.poll(force=False), b.tasks()), (None, None, [])); seen(9999); eq((b.poll(), b.tasks()), (None, []))
    b.hub.add("둘", "x"); eq(b.poll(), None); os.remove(p); b.store.touch_listener("watch", "Claude"); b.poll(); eq((len(b.tasks()), b.store.listeners()[0]["mailbox"]), (2, mailbox.PROTOCOL))


def t_killed(b):
    """확인하던 프로세스가 답글을 보내다 죽으면: 이미 기록한 것은 그대로, 다음 확인은 기한을 기다리지 않음"""
    b.hub.add("하나", "해 주세요")
    code = """
import os, sys; sys.path[:0] = [{t!r}, {r!r}]
import test_mailbox as m; from devtrack.store import Store
h = m.Hub(); h.add("하나", "해 주세요"); h.comment = lambda *a: os.kill(os.getpid(), 9)
m.mailbox.poll(Store({d!r}), gh=h, force=True)""".format(t=util.HERE, r=util.REPO, d=b.data)
    p = subprocess.run([util.PY, "-c", code], env=b.env); eq(p.returncode, -signal.SIGKILL); eq(len(b.tasks()), 1)
    assert mailbox.load_state(b.data)["busy_until"] > time.time(); assert b.poll() is not None; eq(len(b.tasks()), 1)


def t_overlap(b):
    """다른 프로세스가 확인하는 중이면 --check 도 기다림"""
    b.hub.add("하나", "해 주세요"); inner = []
    say = b.hub.comment; b.hub.comment = lambda *a: (inner.append(mailbox.poll(b.store, gh=b.hub, force=True)), say(*a))[1]
    b.poll(); eq(inner, [None]); eq(len(b.tasks()), 1)


def t_bad_text(b):
    """읽지 못하는 글 하나가 우편함 전체를 막지 않음, 강도만 적은 모델 지정도 됨"""
    b.hub.add("하나", "해 주세요"); b.poll(); b.hub.add("T-0001 모델", "강도: high"); b.poll(); eq((b.task().get("model"), b.task().get("effort")), (None, "high"))
    keep = mailbox._command; mailbox._command = lambda *a: 1 / 0
    try: b.hub.add("T-0001 뭔가", "x"); b.hub.add("다음 작업", "해 주세요"); r = b.poll()
    finally: mailbox._command = keep
    assert "error" not in r; eq([t["title"] for t in b.tasks()], ["하나", "다음 작업"]); assert "글을 읽지 못했습니다" in b.said()


def t_resend(b):
    """보내지 못한 답글 · 닫기는 다음 확인 때 차례대로 다시, 고칠 수 없는 오류면 버림"""
    b.hub.add("하나", "해 주세요"); b.poll(); n = len(b.hub.said); b.ok("start", "T-0001"); b.ok("request", "T-0001", "확인")
    b.hub.fail = {"comment": [ERR()]}; b.poll(); assert "승인 요청" not in b.said() and mailbox.load_state(b.data)["last_error"]
    b.poll(); assert "**A-1** 승인 요청" in b.said(); eq(len(b.hub.said), n + 1); eq(mailbox.load_state(b.data)["last_error"], None)
    b.store.complete_task("T-0001", author="user"); b.hub.fail = {"comment": [ERR()], "close": []}; b.poll(); eq(b.hub.closed, [], "답글이 밀리면 닫기도 뒤에"); b.poll(); eq(b.hub.closed, [1])
    b.hub.add("둘", "x"); b.hub.fail = {"comment": [ERR(404)]}; b.poll(); eq(mailbox.load_state(b.data)["unsent"], [])


def t_files(b):
    """폴더에 올린 파일: 잠깐의 오류면 다음에 다시, 남은 것이 없으면 다시 보지 않음"""
    b.hub.add("하나", "해 주세요"); b.poll(); b.hub.files["inbox/issue-1/a.txt"] = b"abc"; b.hub.files["inbox/issue-1/b.txt"] = b"def"
    b.hub.fail = {"download": [ERR()]}; b.poll(); got = lambda: sorted(a["filename"] for a in b.task()["artifacts"]); eq(got(), ["b.txt"]); b.poll(); eq(got(), ["a.txt", "b.txt"])
    b.hub.list_dir = lambda *a: 1 / 0; assert "error" not in b.poll()


def t_parse(b):
    """기상 변수 · 기후 모델 이름을 작업 번호 · AI 모델로 읽지 않음, 메시지의 줄을 버리지 않음"""
    P = lambda t, x="": mailbox.parse_issue(t, x, task_types=TASK_TYPES)
    for t in ("T2m bias 분석해줘", "t2 필드 확인", "T850 온도 그림", "T-2m 오타"): eq(P(t, "본문")["kind"], "new_task", t)
    for t, w in (("T-41 메시지", "T-0041"), ("[T-0041] 그림", "T-0041"), ("T0041: 그림", "T-0041"), ("t-3", "T-0003")): eq((P(t, "본문")["kind"], P(t, "본문")["task"]), ("comment", w))
    x = "제목: Introduction 대신 Background 로 바꿔줘\n그림은 그대로"; eq(P("T-41 수정", x)["message"], x); eq(mailbox.parse_comment(x, "T-0041")["message"], x)
    eq(mailbox.parse_comment("결과물: F-3\n크게", "T-0041"), dict(kind="comment", task="T-0041", message="크게", artifact="F-3"))
    a = P("비교", "Model: E3SM v3 QU240\nType: analysis\n\nCompare them"); eq((a.get("model"), a["type"], a["instruction"]), (None, "analysis", "Model: E3SM v3 QU240\nCompare them"))
    for v, w in (("Opus 5.6", "Opus 5.6"), ("opus 로 해줘", "opus"), ("claude-opus-5-6", "claude-opus-5-6"), ("opus (빠르게)", "opus")): eq(P("x", "모델: " + v)["model"], w, v)
    eq(mailbox.parse_comment("모델: claude-opus-5-6", "T-0041")["model"], "claude-opus-5-6"); eq(mailbox.parse_comment("모델: 해제", "T-0041")["model"], None)
    eq(mailbox.parse_comment("승인 A-1", "T-0041")["decision"], "approve")


def t_hints(b):
    """번호 없는 '승인' 은 결정이 아니라 메시지 — 쓰는 법을 알림. 한 번짜리 이슈의 댓글은 그 작업에, 처리 못 한 이슈면 알림"""
    b.hub.add("하나", "해 주세요"); b.poll(); b.ok("start", "T-0001"); b.ok("request", "T-0001", "확인"); b.poll(); b.hub.talk(1, "승인합니다"); b.poll()
    eq(b.task()["approvals"][0]["status"], "pending"); assert "`승인 A-1`" in b.hub.said[-1][1] and "결정이 아니라" in b.hub.said[-1][1]
    b.hub.add("T-0001 메시지", "질문"); b.poll(); b.hub.talk(2, "덧붙임"); b.hub.add("T-0099 메시지", "x"); b.poll(); b.hub.talk(3, "왜요?"); b.poll()
    eq(b.users(), ["승인합니다", "질문", "덧붙임"]); assert "새 이슈로 보내 주세요" in b.hub.said[-1][1]


if __name__ == "__main__": util.main(globals(), MailBox, workers=1)  # 모듈 함수를 바꿔 끼우는 시험이 있어 차례로
