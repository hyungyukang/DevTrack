"""커밋 승인 · 반영(request --commit / apply)과 AI 리뷰 짝(review-request)의 시험. python3 test_approve.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import contextlib, os, signal, subprocess, sys, threading
import util
from util import Box, eq
from devtrack import DevTrackError, gitops
from devtrack.store import _approved_message


def ready(b, name="g", push=True, **files):
    """저장소 g (원격 bare 저장소와 함께) + 진행 중인 개발 작업 → (저장소, 작업)."""
    g = b.repo(name, **files)
    if push:
        b.git(b.dir, "init", "-q", "--bare", "-b", "main", b.at(name + ".git")); b.git(g, "remote", "add", "origin", b.at(name + ".git")); b.git(g, "push", "-qu", "origin", "main")
    t = b.new("개발 작업", "-t", "code", "--agent", "Claude", "--repo", g, "-i", "고쳐"); b.ok("start", t); return g, t

def ask(b, t, *a): b.ok("request", t, "커밋", "--commit", "-m", "첫 줄\n\n본문", *a); return b.task(t)["approvals"][-1]
def head(b, g, f="%s"): return b.git(g, "log", "-1", "--format=" + f).strip()
def remote(b, name="g"): return b.git(b.at(name + ".git"), "log", "-1", "--format=%H", "main").strip()
def yes(b, t, a, *m): b.ok("decide", t, a, "approve", *m)
def applied(b, t, n=-1): return b.task(t)["approvals"][n].get("applied")

_ONE = threading.RLock()
@contextlib.contextmanager
def swapped(name, make):
    """gitops.<name> 을 make(원래 함수) 로 바꿔 둔다. 시험이 스레드로 함께 돌므로 한 번에 하나만 — 이 프로세스에서 gitops 를 부르는 시험은 모두 이 안에서"""
    with _ONE:
        real = getattr(gitops, name); setattr(gitops, name, make(real))
        try: yield
        finally: setattr(gitops, name, real)

def stop_in(b, t, a, name, before=True, **k):
    """gitops.<name> 을 부르기 바로 전(before) · 뒤에 프로세스가 죽은 것처럼 apply 를 끊는다"""
    def make(real):
        def cut(*x, **y):
            if not before: real(*x, **y)
            raise KeyboardInterrupt
        return cut
    with swapped(name, make):
        try: b.store.apply_approval(t, a, **k); assert 0, "끊기지 않음"
        except KeyboardInterrupt: pass


def t_staging(b):
    """스테이징은 지문에 상관없음: 새 파일 · 이름 바꾸기 · 삭제를 승인 뒤 git add 해도 커밋되고, 추적만 끊은 파일도 그대로"""
    g, t = ready(b, **{"a.txt": "a\n", "b.txt": "b\n" * 20, "gen.txt": "g\n", "한글 이름.txt": "k\n"})
    b.put("g/a.txt", "a2\n"); b.put("g/새 파일.txt", "n\n"); b.put("g/empty", ""); os.rename(g + "/b.txt", g + "/c.txt"); os.remove(g + "/한글 이름.txt")
    b.git(g, "rm", "-q", "--cached", "gen.txt"); b.put("g/.gitignore", "gen.txt\n")
    ap = ask(b, t); before = gitops.capture_changes(g); b.git(g, "add", "-A"); eq(gitops.capture_changes(g), before, "add 뒤에도 같은 diff")
    b.git(g, "reset", "-q"); again = gitops.capture_changes(g)["diff"]; assert again != before["diff"], "reset 하면 gen.txt 를 다시 추적 (지우는 변경이 없어짐)"
    b.git(g, "rm", "-q", "--cached", "gen.txt"); b.git(g, "add", "-A"); b.ok("decide", t, ap["id"], "approve"); b.ok("apply", t, ap["id"])
    eq(b.git(g, "status", "--short"), ""); eq(sorted(b.git(g, "-c", "core.quotepath=off", "ls-files").split("\n")), ["", ".gitignore", "a.txt", "c.txt", "empty", "새 파일.txt"]); assert os.path.exists(g + "/gen.txt")
    eq((remote(b), b.task(t)["approvals"][0]["applied"]["pushed"]), (head(b, g, "%H"), True))

def t_changed(b):
    """승인 뒤 내용이 바뀌면 거절, --force 는 기록과 실제 diff 를 남김. 고친 메시지는 결정 코멘트에 있는 것만"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; b.ok("decide", t, a, "approve", "-m", "좋아요. 메시지는 `fix: 고친 제목` 으로"); b.put("g/n.txt", "n\n")
    b.no("달라졌습니다", "apply", t, a); b.no("승인받은 커밋 메시지와 다릅니다", "apply", t, a, "--force", "-m", "마음대로"); eq(head(b, g), "init")
    b.ok("apply", t, a, "--force", "-m", "fix: 고친 제목"); T = b.task(t); done = T["approvals"][0]["applied"]; eq((head(b, g), done["forced"], done["message"]), ("fix: 고친 제목", True, "fix: 고친 제목"))
    art = [x for x in T["artifacts"] if x["id"] == done["diff"]][0]; assert "n.txt" in open(os.path.join(b.store.task_dir(t), art["path"])).read(); assert any("--force" in e["message"] and e["kind"] == "warning" for e in T["log"])
    b.put("g/a.txt", "a3\n"); b.ok("request", t, "커밋", "--commit", "-m", "제목\n\nCo-Authored-By: X <x@x>"); b.ok("decide", t, "A-2", "approve", "-m", "제목: 새 제목"); b.ok("apply", t, "A-2", "-m", "새 제목\n\nCo-Authored-By: X <x@x>"); assert "X <x@x>" in head(b, g, "%B")

def t_old(b):
    """예전 방식으로 올려 둔 승인 요청(fp 없음)도 그때의 지문으로 반영되고, 바뀌면 거절"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); b.put("g/n1", "1\n"); b.put("g/n2", "2\n"); a = ask(b, t)["id"]
    out = b.git(g, "diff", "--no-color", "--no-ext-diff", "HEAD") + "".join(subprocess.run(["git", "-C", g, "diff", "--no-color", "--no-index", "--", "/dev/null", f], stdout=subprocess.PIPE).stdout.decode() for f in ("n1", "n2"))
    with b.store.edit(t) as T:
        act = T["approvals"][0]["action"]; del act["fp"], act["ahead"]; assert act["fingerprint"] != gitops.fingerprint(out); act["fingerprint"] = gitops.fingerprint(out)
    b.ok("decide", t, a, "approve"); b.put("g/n2", "x\n"); b.no("달라졌습니다", "apply", t, a); b.put("g/n2", "2\n"); b.ok("apply", t, a); eq(head(b, g), "첫 줄")

def t_push(b):
    """push 가 실패하면 같은 apply 로 올리기만 다시 (그 뒤의 커밋은 올리지 않음), 다 되면 '이미 적용됨'"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; b.ok("decide", t, a, "approve"); os.rename(b.at("g.git"), b.at("off"))
    b.no("올리기만", "apply", t, a); sha = head(b, g, "%H"); b.no("푸시 실패", "apply", t, a); eq(head(b, g, "%H"), sha); os.rename(b.at("off"), b.at("g.git"))
    b.git(g, "commit", "-q", "--allow-empty", "-m", "뒤의 것"); b.ok("apply", t, a); eq((remote(b), b.task(t)["approvals"][0]["applied"]["push_error"]), (sha, None)); b.no("이미 적용", "apply", t, a)

def t_cut(b):
    """커밋한 뒤 기록하기 전에 끊겨도 다시 실행하면 두 번 커밋하지 않고 마무리. 커밋 전에 끊긴 것은 처음부터. 훅이 막으면 표시를 남기지 않음"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; b.ok("decide", t, a, "approve"); stop_in(b, t, a, "push")
    sha = head(b, g, "%H"); assert "applying" in b.task(t)["approvals"][0] and "applied" not in b.task(t)["approvals"][0]; b.ok("apply", t, a); eq((head(b, g, "%H"), remote(b)), (sha, sha)); ap = b.task(t)["approvals"][0]; assert "applying" not in ap and ap["applied"]["pushed"]
    b.put("g/a.txt", "a3\n"); a = ask(b, t)["id"]; b.ok("decide", t, a, "approve"); hook = b.put("g/.git/hooks/pre-commit", "#!/bin/sh\necho no; exit 1\n", exe=True); b.no("커밋을 막았습니다", "apply", t, a); assert "applying" not in b.task(t)["approvals"][1]; os.remove(hook)
    with b.store.edit(t) as T: T["approvals"][1]["applying"] = {"head": sha, "tree": "x", "at": "", "by": ""}
    b.ok("apply", t, a); eq(b.git(g, "rev-list", "--count", "HEAD").strip(), "3")

def t_ahead(b):
    """올리지 않은 앞선 커밋은 요청에 적고, 요청 뒤에 생긴 것은 확인 없이 올리지 않음"""
    g, t = ready(b); b.git(g, "commit", "-q", "--allow-empty", "-m", "앞선 것"); b.put("g/a.txt", "a2\n"); b.ok("request", t, "커밋", "--commit", "-m", "m"); ap = b.task(t)["approvals"][0]; eq([c["subject"] for c in ap["action"]["ahead"]], ["앞선 것"])
    b.ok("decide", t, "A-1", "approve"); b.git(g, "stash", "-q"); b.git(g, "commit", "-q", "--allow-empty", "-m", "몰래"); b.git(g, "stash", "pop", "-q"); b.no("몰래", "apply", t, "A-1"); b.git(g, "push", "-q"); b.ok("apply", t, "A-1"); eq(remote(b), head(b, g, "%H"))

def t_ahead_many(b):
    """앞선 커밋이 아주 많아도 하나도 빠뜨리지 않고 견줌: 이름은 앞의 몇 개만, 수는 모두. 목록이 잘린 예전 요청은 거절"""
    g, t = ready(b); [b.git(g, "commit", "-q", "--allow-empty", "-m", "c%d" % n) for n in range(53)]; b.put("g/a.txt", "a2\n"); assert "53개" in b.ok("request", t, "커밋", "--commit", "-m", "m"); act = b.task(t)["approvals"][0]["action"]
    eq((len(act["ahead"]), act["ahead_count"], act["ahead"][0]["subject"], "ahead_unknown" in act), (50, 53, "c52", False)); yes(b, t, "A-1"); src = act["ahead_from"]
    with b.store.edit(t) as T: del T["approvals"][0]["action"]["ahead_from"]
    b.no("없던 커밋 3개", "apply", t, "A-1")
    with b.store.edit(t) as T: T["approvals"][0]["action"]["ahead_from"] = src
    b.git(g, "push", "-q", "origin", "HEAD~20:main"); b.ok("apply", t, "A-1"); eq(remote(b), head(b, g, "%H"))

def t_ahead_unknown(b):
    """원격을 가져온 적이 없으면 모든 커밋이 새로 올라가는 것으로 보고 알림 — 그 뒤에 생긴 커밋은 역시 거절. git 이 답하지 못하면 오류"""
    g, t = ready(b, push=False); b.git(b.dir, "init", "-q", "--bare", "-b", "main", b.at("g.git")); b.git(g, "remote", "add", "origin", b.at("g.git")); b.put("g/a.txt", "a2\n"); assert "가져온 적이 없어" in b.ok("request", t, "커밋", "--commit", "-m", "m")
    act = b.task(t)["approvals"][0]["action"]; eq((act["ahead_unknown"], [c["subject"] for c in act["ahead"]]), (True, ["init"])); yes(b, t, "A-1"); b.git(g, "stash", "-q"); b.git(g, "commit", "-q", "--allow-empty", "-m", "몰래"); b.git(g, "stash", "pop", "-q"); b.no("몰래", "apply", t, "A-1"); b.git(g, "stash", "-q"); b.git(g, "reset", "-q", "--hard", "HEAD~"); b.git(g, "stash", "pop", "-q"); b.ok("apply", t, "A-1"); eq(remote(b), head(b, g, "%H"))
    try: gitops.unpushed(g, "origin", ["0" * 40]); assert 0
    except DevTrackError: pass

def t_same_subject(b):
    """커밋하기 전에 끊긴 자리에 메시지만 · 내용만 같은 다른 커밋이 생기면 승인한 것으로 보지 않고 올리지 않음"""
    g, t = ready(b); was = remote(b); b.put("g/a.txt", "승인한 것\n"); a = ask(b, t)["id"]; yes(b, t, a); stop_in(b, t, a, "land"); b.put("g/a.txt", "다른 것\n"); b.git(g, "commit", "-qam", "첫 줄\n\n본문"); b.no("승인한 것과 다릅니다", "apply", t, a); eq((remote(b), applied(b, t)), (was, None))
    b.put("g/a.txt", "승인한 것\n"); b.no("승인", "apply", t, a); eq(remote(b), was)
    g, t = ready(b, "h"); was = remote(b, "h"); b.put("h/a.txt", "승인한 것\n"); a = ask(b, t)["id"]; yes(b, t, a); stop_in(b, t, a, "land"); b.git(g, "commit", "-qam", "다른 제목"); b.no("다른 제목", "apply", t, a); eq((remote(b, "h"), applied(b, t)), (was, None))

def t_cut_id(b):
    """커밋을 놓은 바로 뒤 · 올리기 전에 끊겨도 그 커밋을 찾아 마무리하고, 그 위에 쌓인 다른 커밋은 올리지 않음. 되돌려 없앤 커밋은 다시 만듦"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; yes(b, t, a); stop_in(b, t, a, "land", before=False); sha = head(b, g, "%H"); eq(b.task(t)["approvals"][0]["applying"]["commit"], sha); b.git(g, "commit", "-q", "--allow-empty", "-m", "위의 것"); b.ok("apply", t, a); eq((remote(b), applied(b, t)["commit"]), (sha, sha)); b.git(g, "push", "-q")
    b.put("g/a.txt", "a3\n"); a = ask(b, t)["id"]; yes(b, t, a); stop_in(b, t, a, "push"); sha = head(b, g, "%H"); eq(b.task(t)["approvals"][1]["applying"]["commit"], sha); b.git(g, "commit", "-q", "--allow-empty", "-m", "또 위의 것"); b.ok("apply", t, a); eq(remote(b), sha); b.git(g, "push", "-q")
    b.put("g/a.txt", "a4\n"); a = ask(b, t)["id"]; yes(b, t, a); stop_in(b, t, a, "push"); sha = head(b, g, "%H"); b.git(g, "reset", "-q", "--soft", "HEAD~"); b.git(g, "commit", "-q", "--allow-empty", "-m", "x"); b.no("다릅니다", "apply", t, a); b.git(g, "reset", "-q", "--soft", "HEAD~"); b.ok("apply", t, a); eq((remote(b), head(b, g), b.git(g, "rev-list", "--count", "HEAD").strip()), (head(b, g, "%H"), "첫 줄", "6"))

def t_hook(b):
    """커밋 훅이 승인한 내용을 바꾸면 커밋하지 않음 (첫 커밋 · 병합도). 메시지에 꼬리말만 더하는 훅은 그대로 — 기록에는 실제 메시지. 제목 · 본문을 바꾸면 커밋하지 않음"""
    g, t = ready(b); was = remote(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; yes(b, t, a); hook = b.put("g/.git/hooks/pre-commit", "#!/bin/sh\necho 훅 >> a.txt; git add a.txt\n", exe=True)
    assert "a.txt" in b.no("커밋하지 않았습니다", "apply", t, a); eq((remote(b), head(b, g, "%H"), applied(b, t), "applying" in b.task(t)["approvals"][0]), (was, was, None, False)); eq(open(g + "/a.txt").read(), "a2\n훅\n"); os.remove(hook)
    a = ask(b, t)["id"]; yes(b, t, a); b.put("g/.git/hooks/commit-msg", "#!/bin/sh\necho >> $1; echo 'Change-Id: I1' >> $1\n", exe=True); b.ok("apply", t, a); assert "Change-Id" in head(b, g, "%B"); eq((remote(b), applied(b, t)["message"]), (head(b, g, "%H"), head(b, g, "%B"))); was = remote(b)
    b.put("g/a.txt", "a3\n"); a = ask(b, t)["id"]; yes(b, t, a)
    for text in ("echo other > $1", "sed -i 's/^본문/딴 본문/' $1", ": > $1"): b.put("g/.git/hooks/commit-msg", "#!/bin/sh\n%s\n" % text, exe=True); b.no("메시지를 바꿨습니다", "apply", t, a); eq((remote(b), head(b, g, "%H"), b.git(g, "status", "--short")), (was, was, " M a.txt\n"))
    os.remove(g + "/.git/hooks/commit-msg"); b.ok("apply", t, a); assert "message" not in applied(b, t)
    n = b.at("new"); os.mkdir(n); b.git(n, "init", "-q", "-b", "main"); b.put("new/x", "1\n"); t = b.new("첫 커밋", "-t", "code", "--agent", "Claude", "--repo", n, "-i", "x"); b.ok("start", t); b.ok("request", t, "c", "--commit", "-m", "m", "--no-push"); yes(b, t, "A-1"); hook = b.put("new/.git/hooks/pre-commit", "#!/bin/sh\necho 2 >> x; git add x\n", exe=True); b.no("커밋하지 않았습니다", "apply", t, "A-1"); eq(gitops.head_commit(n), None); os.remove(hook); b.put("new/x", "1\n"); b.ok("apply", t, "A-1"); eq(head(b, n), "m")

def t_moving(b):
    """검사한 뒤 바뀐 파일은 커밋에 들어가지 않음: 트리를 만들기 전이면 거절, 만든 뒤면 승인한 내용 그대로"""
    g, t = ready(b); b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; yes(b, t, a)
    with swapped("snapshot_tree", lambda real: lambda *x: b.put("g/a.txt", "끼어듦\n") and real(*x)):
        try: b.store.apply_approval(t, a); assert 0
        except DevTrackError as e: assert "적용하는 사이 파일이" in str(e), e
    b.put("g/a.txt", "a2\n")
    with swapped("snapshot_tree", lambda real: lambda *x: (real(*x), b.put("g/a.txt", "나중 것\n"))[0]): b.store.apply_approval(t, a)
    eq((b.git(g, "show", "HEAD:a.txt"), open(g + "/a.txt").read(), remote(b), b.git(g, "status", "--short")), ("a2\n", "나중 것\n", head(b, g, "%H"), " M a.txt\n"))

def t_forced_cut(b):
    """--force 로 커밋한 뒤 끊겨도 다시 실행하면 강제 적용 표시 · 경고 · 실제 diff 가 남음"""
    for n, (name, before) in enumerate((("push", True), ("land", False))):
        g, t = ready(b, "g%d" % n); b.put("g%d/a.txt" % n, "a2\n"); a = ask(b, t)["id"]; yes(b, t, a); b.put("g%d/a.txt" % n, "강제\n"); stop_in(b, t, a, name, before, force=True); b.put("g%d/a.txt" % n, "그 뒤\n"); b.ok("apply", t, a); T = b.task(t); d = applied(b, t); eq((d["forced"], d["pushed"]), (True, True))
        text = open(os.path.join(b.store.task_dir(t), [x for x in T["artifacts"] if x["id"] == d["diff"]][0]["path"])).read(); assert "+강제" in text and "그 뒤" not in text, text; assert any("--force" in e["message"] and e["kind"] == "warning" for e in T["log"])

def t_merge(b):
    """병합하던 중의 커밋: 함께 올라갈 커밋을 요청에 적고 병합 커밋으로 반영. 요청 뒤에 시작한 병합은 거절. 훅이 바꾸면 병합하던 상태로"""
    g, t = ready(b); b.git(g, "checkout", "-qb", "dev"); b.put("g/a.txt", "dev\n"); b.git(g, "commit", "-qam", "dev 것"); b.git(g, "checkout", "-q", "main"); b.put("g/b.txt", "m\n"); a = ask(b, t)["id"]; yes(b, t, a); b.git(g, "stash", "-q"); b.git(g, "merge", "-q", "--no-commit", "--no-ff", "dev"); b.no("달라졌습니다", "apply", t, a)
    b.put("g/a.txt", "합침\n"); a = ask(b, t)["id"]; act = b.task(t)["approvals"][1]["action"]; eq(([c["subject"] for c in act["ahead"]], len(act["merge"])), (["dev 것"], 1)); yes(b, t, a); hook = b.put("g/.git/hooks/pre-merge-commit", "#!/bin/sh\necho 훅 >> a.txt; git add a.txt\n", exe=True); os.link(hook, g + "/.git/hooks/pre-commit"); b.no("커밋하지 않았습니다", "apply", t, a); eq(gitops.merge_heads(g), act["merge"]); [os.remove(g + "/.git/hooks/" + h) for h in ("pre-merge-commit", "pre-commit")]
    b.put("g/a.txt", "합침\n"); b.ok("apply", t, a); eq((len(head(b, g, "%P").split()), remote(b), b.git(g, "show", "HEAD:a.txt")), (2, head(b, g, "%H"), "합침\n"))

def t_switch(b):
    """적용하는 사이 다른 브랜치로 바뀌어도(훅 · 다른 터미널) 두 브랜치의 커밋이 모두 그대로: 놓기 전이면 거절, 놓은 뒤면 그 커밋만 올림"""
    g, t = ready(b); b.git(g, "checkout", "-qb", "other"); b.put("g/c.txt", "c\n"); b.git(g, "add", "c.txt"); b.git(g, "commit", "-qm", "other 것"); tip = head(b, g, "%H"); b.git(g, "checkout", "-q", "main"); was = remote(b); main = lambda: b.git(g, "rev-parse", "main", "other").split()
    b.put("g/a.txt", "a2\n"); a = ask(b, t)["id"]; yes(b, t, a); hook = b.put("g/.git/hooks/pre-commit", "#!/bin/sh\nunset GIT_INDEX_FILE; git checkout -q other\n", exe=True); b.no("현재 브랜치(other)", "apply", t, a); eq((main(), remote(b)), ([was, tip], was)); os.remove(hook); b.git(g, "checkout", "-q", "main")
    b.put("g/.git/hooks/post-commit", "#!/bin/sh\ngit checkout -q other\n", exe=True); b.ok("apply", t, a); new = main(); eq((new[1], remote(b), applied(b, t)["commit"], b.git(g, "log", "-1", "--format=%P", "main").strip(), b.git(g, "branch", "--show-current").strip(), b.git(g, "status", "--short")), (tip, new[0], new[0], was, "other", ""))

def t_push_moved(b):
    """push 를 부르기 바로 전에 브랜치에 다른 커밋이 쌓여도 승인한 커밋까지만 올라감 (다시 올릴 때도). 처음 올린 브랜치는 따라갈 곳이 정해짐"""
    g, t = ready(b); b.git(g, "checkout", "-qb", "새-가지"); there = lambda: b.git(b.at("g.git"), "rev-parse", "새-가지").strip()
    def make(real):
        def run(repo, args, *x, **k):
            if args[0] == "push": b.git(g, "commit", "-q", "--allow-empty", "-m", "몰래")
            return real(repo, args, *x, **k)
        return run
    for n in range(2):
        b.put("g/a.txt", "a%d\n" % n); b.git(g, "push", "-q", "origin", "HEAD"); a = ask(b, t)["id"]; yes(b, t, a)
        if n: os.rename(b.at("g.git"), b.at("off")); b.no("푸시 실패", "apply", t, a); os.rename(b.at("off"), b.at("g.git"))
        with swapped("_run", make): b.store.apply_approval(t, a)
        eq((there(), head(b, g), b.git(g, "rev-parse", "HEAD~").strip()), (applied(b, t)["commit"], "몰래", applied(b, t)["commit"]))
    eq(b.git(g, "rev-parse", "--abbrev-ref", "@{u}").strip(), "origin/새-가지")

def t_index(b):
    """거절하거나 실패하면 사용자의 스테이징이 그대로이고, 반영한 뒤에는 커밋한 파일만 새 내용으로 — 다른 스테이징은 남음"""
    g, t = ready(b, **{"a.txt": "a\n", "b.txt": "b\n", "c.txt": "c\n", "d/x": "x\n", "f": "f\n"}); b.put("g/c.txt", "c2\n"); b.git(g, "add", "c.txt"); b.put("g/c.txt", "c3\n"); b.put("g/a.txt", "a2\n"); a = ask(b, t, "--files", "a.txt")["id"]; yes(b, t, a); staged = lambda: b.git(g, "diff", "--cached")
    was = staged(); assert "+c2" in was
    def make(real):
        def holds(*x): r = real(*x); b.put("g/b.txt", "남의 것\n"); b.git(g, "commit", "-qm", "남의 것", "--", "b.txt"); return r
        return holds
    with swapped("holds", make):
        try: b.store.apply_approval(t, a); assert 0
        except DevTrackError as e: assert "다른 커밋" in str(e), e
    eq((staged(), b.git(g, "status", "--short"), head(b, g), "applying" in b.task(t)["approvals"][0]), (was, " M a.txt\nMM c.txt\n", "남의 것", False)); b.git(g, "push", "-q")
    with swapped("land", lambda real: lambda *x: b.git(g, "commit", "-q", "--allow-empty", "--only", "-m", "또") and None or real(*x)):
        try: b.store.apply_approval(t, a); assert 0
        except DevTrackError as e: assert "다른 커밋" in str(e), e
    eq((staged(), head(b, g), "applying" in b.task(t)["approvals"][0]), (was, "또", False)); b.git(g, "push", "-q"); b.put("g/.git/index.lock", "")
    with swapped("_take_lock", lambda real: lambda p: real(p, 0)):
        try: b.store.apply_approval(t, a); assert 0
        except DevTrackError as e: assert "다른 git 명령" in str(e), e
    os.remove(g + "/.git/index.lock"); b.ok("apply", t, a); eq((staged(), b.git(g, "status", "--short"), remote(b), os.path.exists(g + "/.git/index.lock")), (was, "MM c.txt\n", head(b, g, "%H"), False))
    b.git(g, "checkout", "-q", "HEAD", "--", "c.txt"); os.remove(g + "/f"); b.put("g/f/y", "y\n"); os.remove(g + "/d/x"); os.rmdir(g + "/d"); b.put("g/d", "d\n"); b.put("g/run 한글.sh", "#!/bin/sh\n", exe=True); os.symlink("a.txt", g + "/ln"); b.git(g, "add", "ln"); a = ask(b, t)["id"]; yes(b, t, a); b.ok("apply", t, a)
    eq((b.git(g, "status", "--short"), b.git(g, "-c", "core.quotepath=off", "ls-tree", "-r", "--format=%(objectmode) %(path)", "HEAD").split("\n")), ("", ["100644 a.txt", "100644 b.txt", "100644 c.txt", "100644 d", "100644 f/y", "120000 ln", "100755 run 한글.sh", ""])); b.git(g, "fsck", "--strict")

def left(g): return [f for f in os.listdir(g + "/.git") if f.startswith("devtrack-") or f == "index.lock"]

def t_settle(b):
    """브랜치를 옮긴 뒤 스테이징을 바꾸지 못하고 끊기면 다시 실행할 때 마저: 커밋한 것을 되돌리는 변경이 스테이징에 남지 않고, 그 사이 사용자가 스테이징 · 커밋한 것은 그대로. 못 바꾸는 동안에는 올리지 않음"""
    g, t = ready(b, **{f: f + "\n" for f in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt", "다")}); staged = lambda: b.git(g, "-c", "core.quotepath=off", "diff", "--cached", "--name-only").split(); was = remote(b)
    b.put("g/a.txt", "중간\n"); b.git(g, "add", "a.txt"); [b.put("g/" + f, "2\n") for f in ("a.txt", "b.txt", "c.txt", "다")]; os.remove(g + "/d.txt"); b.put("g/새것", "새\n"); a = ask(b, t)["id"]; yes(b, t, a)
    def broken(real):
        def replace(x, y):
            if str(y).startswith(g) and str(y).endswith("/index"): raise OSError(5, "I/O")
            return real(x, y)
        return replace
    with _ONE:
        old, os.replace = os.replace, broken(os.replace)
        try: b.store.apply_approval(t, a); assert 0
        except DevTrackError as e: assert "스테이징을 마무리하지" in str(e), e
        finally: os.replace = old
    sha = head(b, g, "%H"); eq((remote(b), applied(b, t), sorted(staged()), len(left(g))), (was, None, sorted(["a.txt", "b.txt", "c.txt", "d.txt", "다", "새것"]), 1))
    b.put("g/b.txt", "b3\n"); b.git(g, "add", "b.txt"); b.put("g/e.txt", "e2\n"); b.git(g, "add", "e.txt"); b.put("g/c.txt", "c3\n"); b.git(g, "commit", "-qm", "또", "--", "c.txt"); b.ok("apply", t, a)
    eq((applied(b, t)["commit"], remote(b), sorted(staged()), b.git(g, "show", ":b.txt"), b.git(g, "status", "--short").split("\n"), left(g)), (sha, sha, ["b.txt", "e.txt"], "b3\n", ["M  b.txt", "M  e.txt", ""], []))

def t_merge_part(b):
    """병합 중 일부 파일만 승인: 병합과 상관없는 스테이징은 그대로 남음. 합치는 쪽의 변경이 빠지거나 충돌이 풀리지 않았으면 요청할 때부터 거절 — 풀면 그대로 됨. cherry-pick 도"""
    g, t = ready(b, **{"a.txt": "a\n", "b.txt": "b\n", "c.txt": "c\n", "x.txt": "x\n"}); b.git(g, "checkout", "-qb", "dev"); [b.put("g/" + f, "dev\n") for f in ("a.txt", "x.txt")]; b.git(g, "commit", "-qam", "dev 것"); b.git(g, "checkout", "-q", "main"); b.put("g/x.txt", "main\n"); b.git(g, "commit", "-qam", "main 것"); b.git(g, "push", "-q", "origin", "main", "dev")
    merge = lambda *x: subprocess.run(["git", "-C", g] + list(x), env=b.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); want = lambda *x: ("request", t, "x", "--commit", "-m", "합침") + x
    merge("merge", "--no-commit", "dev"); b.put("g/b.txt", "중간\n"); b.git(g, "add", "b.txt"); b.put("g/b.txt", "나중\n"); was = b.git(g, "status", "--short")
    b.no("x.txt (충돌이 풀리지 않음)", *want()); b.no("a.txt (합치는 쪽의 변경인데", *want("--files", "x.txt")); b.no("x.txt (충돌이", *want("--files", "a.txt")); b.git(g, "checkout", "--ours", "x.txt"); b.no("x.txt (충돌이", *want("--files", "a.txt")); eq(b.git(g, "status", "--short"), was)
    b.put("g/x.txt", "둘 다\n"); a = ask(b, t, "--files", "a.txt", "x.txt")["id"]; yes(b, t, a); b.ok("apply", t, a)
    eq((len(head(b, g, "%P").split()), remote(b), b.git(g, "show", ":b.txt"), b.git(g, "status", "--short"), gitops.merge_heads(g), left(g)), (2, head(b, g, "%H"), "중간\n", "MM b.txt\n", [], []))
    b.git(g, "checkout", "-q", "HEAD", "--", "b.txt"); b.git(g, "checkout", "-qb", "p", "HEAD~"); b.put("g/x.txt", "p\n"); b.put("g/c.txt", "p\n"); b.git(g, "commit", "-qam", "p"); b.git(g, "checkout", "-q", "main"); merge("cherry-pick", "p"); b.no("x.txt (충돌이", *want("--files", "c.txt")); b.put("g/x.txt", "풂\n"); a = ask(b, t)["id"]; yes(b, t, a); b.ok("apply", t, a); eq((head(b, g, "%P").count(" "), b.git(g, "status", "--short"), os.path.exists(g + "/.git/CHERRY_PICK_HEAD")), (0, "", False))

_TERM = """import os, signal, sys
from devtrack import gitops, store
real = gitops._run
def run(repo, args, *x, **k):
    r = real(repo, args, *x, **k)
    if args[0] == "update-ref": os.kill(os.getpid(), signal.SIGTERM)
    return r
gitops._run = run; store.Store(sys.argv[1]).apply_approval(*sys.argv[2:])"""

def t_signal(b):
    """브랜치를 옮긴 바로 뒤 중지 신호가 와도 index 까지 바꾼 다음에 멈추고(잠금 파일 · 거꾸로 된 스테이징이 남지 않음) 다시 실행하면 그 커밋으로 마무리. 그때 난 오류도 '커밋 안 됨' 으로 보지 않음"""
    g, t = ready(b); b.put("g/a.txt", "s\n"); a = ask(b, t)["id"]; yes(b, t, a); eq(subprocess.run([sys.executable, "-c", _TERM, b.data, t, a], env=b.env).returncode, -signal.SIGTERM)
    eq((b.git(g, "status", "--short"), os.path.exists(g + "/.git/index.lock"), b.task(t)["approvals"][0]["applying"]["commit"], applied(b, t)), ("", False, head(b, g, "%H"), None)); b.ok("apply", t, a); eq((applied(b, t)["commit"], remote(b)), (head(b, g, "%H"),) * 2)
    def make(real):
        def run(repo, args, *x, **k):
            r = real(repo, args, *x, **k)
            if args[0] == "update-ref": raise DevTrackError("git 실패")
            return r
        return run
    b.put("g/a.txt", "s2\n"); a = ask(b, t)["id"]; yes(b, t, a)
    with swapped("_run", make): b.store.apply_approval(t, a)
    eq((applied(b, t)["commit"], remote(b), "applying" in b.task(t)["approvals"][1], left(g), b.git(g, "status", "--short")), (head(b, g, "%H"),) * 2 + (False, [], ""))

def t_like_git(b):
    """git commit 이 하던 대로: 서명 설정 · cherry-pick 의 지은이 · 병합 표시 지우기 · reflog · 훅이 받는 것. git hook run 이 없는 예전 git 도"""
    g, t = ready(b); b.git(g, "checkout", "-qb", "dev"); b.put("g/a.txt", "dev\n"); b.git(g, "commit", "-qam", "dev 것", "--author", "딴사람 <x@x>"); b.git(g, "checkout", "-q", "main"); b.put("g/a.txt", "main\n"); b.git(g, "commit", "-qam", "main 것"); b.git(g, "push", "-q")
    subprocess.run(["git", "-C", g, "cherry-pick", "dev"], env=b.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); b.put("g/a.txt", "합침\n"); gpg = b.put("gpg", "#!/bin/sh\ncat > /dev/null; echo '[GNUPG:] SIG_CREATED x' >&2; echo SIGNED\n", exe=True); b.git(g, "config", "gpg.program", gpg); b.git(g, "config", "commit.gpgsign", "true")
    b.put("g/.git/hooks/pre-commit", "echo \"$(git symbolic-ref HEAD) $(git diff --cached --name-only) $GIT_EDITOR $#\" >> .git/seen\n", exe=True); b.put("g/.git/hooks/prepare-commit-msg", "#!/bin/sh\necho \"$(head -1 $1) $2 $#\" >> .git/seen\n", exe=True); b.put("g/.git/hooks/post-commit", "#!/bin/sh\necho $(git log -1 --format=%s) >> .git/seen; exit 1\n", exe=True)
    want = "refs/heads/main a.txt : 0\n첫 줄 message 2\n첫 줄\n"; a = ask(b, t)["id"]; yes(b, t, a); b.ok("apply", t, a)
    eq((head(b, g, "%an %cn %s"), "SIGNED" in b.git(g, "cat-file", "commit", "HEAD"), os.path.exists(g + "/.git/CHERRY_PICK_HEAD"), b.git(g, "reflog", "-1", "--format=%gs").strip(), open(g + "/.git/seen").read()), ("딴사람 t 첫 줄", True, False, "commit (cherry-pick): 첫 줄", want)); b.git(g, "config", "commit.gpgsign", "false"); os.remove(g + "/.git/seen")
    b.put("g/a.txt", "a9\n"); a = ask(b, t)["id"]; yes(b, t, a)
    with swapped("git", lambda real: lambda repo, *x: "git version 2.35.3" if x == ("--version",) else real(repo, *x)): b.store.apply_approval(t, a)
    eq((open(g + "/.git/seen").read(), "SIGNED" in b.git(g, "cat-file", "commit", "HEAD"), remote(b)), (want, False, head(b, g, "%H")))

def t_submodule(b):
    """하위 모듈: 그 안의 커밋하지 않은 변경은 커밋에 들어가지 않을 뿐 반영을 막지 않고, 가리키는 커밋이 바뀐 것은 들어감"""
    b.repo("sub"); g, t = ready(b, push=False); b.git(g, "-c", "protocol.file.allow=always", "submodule", "add", "-q", b.at("sub"), "s"); b.git(g, "commit", "-qm", "s"); b.put("g/s/a.txt", "고침\n"); b.put("g/a.txt", "a2\n"); C = ("--no-push",)
    a = ask(b, t, *C)["id"]; yes(b, t, a); b.ok("apply", t, a); eq(b.git(g, "status", "--short"), " m s\n"); b.git(g + "/s", "commit", "-qam", "안"); b.put("g/s/b.txt", "또\n"); a = ask(b, t, *C)["id"]; yes(b, t, a); b.ok("apply", t, a); eq(b.git(g, "ls-tree", "HEAD", "s").split()[2], head(b, g + "/s", "%H"))

def t_message(b):
    """고친 커밋 메시지: 메시지라고 밝혀 적은 글 전체와 같을 때만. 코멘트의 한 토막은 안 됨. 제목만 바꾸고 본문 · 꼬리말은 그대로 둘 수 있음"""
    asked = "원래 제목\n\n본문\n\nRefs: #1\nCo-Authored-By: X <x@x>"; tail = "Refs: #1\nCo-Authored-By: X <x@x>"
    def may(comment, m):
        try: return _approved_message({"action": {"message": asked}, "comment": comment}, m) == m
        except DevTrackError: return False
    yes_ = [("커밋 메시지: fix: 새 것", "fix: 새 것"), ("좋아요\n- 제목: 새 것\n그리고 b.txt 도 봐 주세요", "새 것"), ("메시지는 `fix: a` 로 해 주세요", "fix: a"), ("commit message: Fix it\n\nBody line", "Fix it\n\nBody line"), ("Use the title \"Fix it\" please", "Fix it"),
            ("커밋 메시지:\n```\n새 것\n\n본문 둘\n```\n고마워요", "새 것\n\n본문 둘"), ("제목: 새 것", "새 것\n\n" + tail), ("제목: 새 것", "새 것\n\n본문\n\n" + tail), ("아무 말", asked), ("", "")]
    no_ = [("좋아요. 그대로 진행하세요", "좋아요"), ("좋아요. 그대로 진행하세요", "좋아요. 그대로 진행하세요"), ("`config.json` 은 빼 주세요", "config.json"), ("커밋 메시지: fix: 새 것으로", "fix: 새 것"), ("메시지는 좋아요", "좋아요"), ("제목: 새 것", "새 것\n\n다른 본문"), ("제목: 새 것", "새 것\n\nCo-Authored-By: X <x@x>\nRefs: #1"), ("제목: 새 것", "새 것\n\nCo-Authored-By: Y <y@y>"), ("", "새 것")]
    eq([c for c in yes_ if not may(*c) and c[1]], []); eq([c for c in no_ if may(*c)], [])

def t_refuse(b):
    """틀린 브랜치 · 원격 · 파일은 요청할 때 드러나고, 브랜치가 없으면 --no-push 만, 취소된 작업은 요청 · 반영 안 됨"""
    g, t = ready(b, push=False); b.put("g/a.txt", "a2\n"); C = ("request", t, "c", "--commit", "-m", "m")
    b.no("원격 저장소 origin", *C); b.no("지금 브랜치는 main", *(C + ("--no-push", "--branch", "x"))); b.no("없습니다: typo", *(C + ("--no-push", "--files", "typo.txt"))); assert not b.task(t)["approvals"]
    b.git(g, "checkout", "-q", "--detach"); b.no("detached HEAD", *C); b.ok(*(C + ("--no-push",))); b.ok("decide", t, "A-1", "approve"); b.ok("apply", t, "A-1"); eq((head(b, g), b.task(t)["approvals"][0]["applied"]["branch"]), ("m", None))
    b.put("g/a.txt", "a3\n"); b.ok(*(C + ("--no-push",))); b.ok("decide", t, "A-2", "approve"); b.ok("cancel", t); b.no("취소된 작업", "apply", t, "A-2"); b.no("취소된 작업", *(C + ("--no-push",)))

def t_secret(b):
    """추적 안 된 비밀 파일은 diff · 커밋에서 빠지고 (예시 파일 · 이름을 적은 것은 넣음) 새 파일이 많아도 git 을 몇 번만 부름"""
    g, t = ready(b, push=False); b.put("g/.env", "TOKEN=abc\n"); b.put("g/k/server.pem", "abc\n"); b.put("g/.env.example", "TOKEN=\n"); [b.put("g/d/%d.txt" % n, "x\n") for n in range(500)]; calls = []
    with swapped("_run", lambda real: lambda *a, **k: calls.append(a) or real(*a, **k)): c = gitops.capture_changes(g)
    assert len(calls) < 25, len(calls); assert "abc" not in c["diff"] and ".env.example" in c["diff"]; eq(sorted(e["path"] for e in c["excluded"]), [".env", "k/server.pem"]); eq(len(c["paths"]), 501); assert "TOKEN=abc" in gitops.capture_changes(g, [".env"])["diff"]
    b.put(".x", ""); b.ok("request", t, "c", "--commit", "-m", "m", "--no-push"); b.ok("decide", t, "A-1", "approve"); b.ok("apply", t, "A-1"); eq(b.git(g, "status", "--short").split(), ["??", ".env", "??", "k/"])

def t_withdraw(b):
    """요청을 거두면 요청 전 상태로"""
    g, t = ready(b, push=False); b.ok("status", t, "blocked"); b.ok("request", t, "질문"); eq(b.task(t)["status"], "awaiting_approval"); b.ok("withdraw", t, "A-1"); T = b.task(t); eq((T["status"], "status_before_approval" in T), ("blocked", False))

def reviewed(b, *a):
    g, t = ready(b, push=False); b.put("g/a.txt", "a2\n"); b.ok("review-request", t, "--reviewer", "Codex", *a); return g, t, b.task(t)["review_loop"]["task"]
def told(b, t): return [e["message"] for e in b.task(t)["log"] if e["kind"] == "agent" and not e.get("ack")]

def t_pair(b):
    """리뷰 작업이 취소 · 삭제 · 판정 없이 끝나면 개발 AI 에게 알리고 다시 요청할 수 있음. 판정하고 끝난 것은 그대로"""
    g, t, r = reviewed(b); b.no("기다리는 중", "review-request", t); b.ok("--as", "user", "cancel", r); L = b.task(t)["review_loop"]; eq((L["history"], L["state"]), ([], "planned")); assert "취소됨" in told(b, t)[-1] and r in told(b, t)[-1]
    b.ok("review-request", t); r2 = b.task(t)["review_loop"]["task"]; assert r2 != r; b.ok("delete", r2, "--yes"); assert "삭제됨" in told(b, t)[-1]; b.ok("review-request", t); r3 = b.task(t)["review_loop"]["task"]; b.ok("--as", "Codex", "start", r3); b.ok("--as", "Codex", "done", r3); assert "판정 없이" in told(b, t)[-1]
    b.ok("review-request", t); eq((b.task(t)["review_loop"]["task"], b.task(r3)["status"]), (r3, "in_progress")); b.ok("--as", "Codex", "review-done", r3, "--verdict", "approve"); L = b.task(t)["review_loop"]; eq((L["state"], len(L["history"]), b.task(r3)["status"]), ("approved", 1, "done")); assert "오지 않습니다" not in told(b, t)[-1]

def t_dev_ends(b):
    """개발 작업이 끝나거나 지워지면 하던 리뷰는 취소(리뷰어가 멈춤), 수정을 기다리던 리뷰는 완료"""
    for n, how in enumerate((("cancel",), ("done",), ("delete", "--yes"))):
        g, t = ready(b, "g%d" % n, push=False); b.put("g%d/a.txt" % n, "a2\n"); b.ok("review-request", t, "--reviewer", "Codex"); r = b.task(t)["review_loop"]["task"]; b.ok("--as", "user", how[0], t, *how[1:]); R = b.task(r); eq((R["status"], R["cancelled"]["agent_ack"]), ("cancelled", False), how); assert t in R["cancelled"]["reason"]
    g, t, r = reviewed(b); b.ok("--as", "Codex", "review", r, "--findings", b.put("f.json", '[{"id": "R1", "title": "x", "severity": "major", "status": "open"}]')); b.ok("--as", "Codex", "review-done", r, "--verdict", "changes"); eq(b.task(r)["status"], "in_progress"); b.ok("done", t); eq(b.task(r)["status"], "done")

def t_reviewer(b):
    """리뷰어를 바꾸면 이어지던 리뷰 작업의 담당 · 모델도 바뀜. 다른 AI 의 모델은 고를 수 없고, 담당을 바꾸면 앞 AI 의 모델은 풀림"""
    g, t, r = reviewed(b, "--model", "gpt-6.2-sol", "--effort", "high"); b.ok("--as", "Codex", "review", r, "--findings", b.put("f.json", '[{"id": "R1", "title": "x", "severity": "major", "status": "open"}]')); b.ok("--as", "Codex", "review-done", r, "--verdict", "changes"); b.put("g/a.txt", "a3\n")
    b.ok("review-request", t, "--reviewer", "Claude", "--same-session"); R = b.task(r); eq((R["agent"], R["model"], R["effort"]), ("Claude", None, None)); b.no("의 모델이 아닙니다", "model", t, "gpt-6.2-sol"); b.ok("model", t, "claude-opus-5-6"); b.ok("--as", "user", "assign", t, "Codex"); eq((b.task(t)["agent"], b.task(t)["model"]), ("Codex", None))

def t_gc(b):
    """지난 차례의 트리가 git gc 로 지워져도 다음 리뷰를 요청할 수 있음"""
    g, t, r = reviewed(b); b.ok("--as", "Codex", "review", r, "--findings", b.put("f.json", '[{"id": "R1", "title": "x", "severity": "major", "status": "open"}]')); b.ok("--as", "Codex", "review-done", r, "--verdict", "changes"); b.put("g/a.txt", "a3\n"); b.git(g, "gc", "-q", "--prune=now"); b.ok("review-request", t); eq((b.task(t)["review_round"] if "review_round" in b.task(t) else b.task(t)["review_loop"]["round"], b.task(t)["review_loop"]["history"][-1]["since"]), (2, None))


if __name__ == "__main__": util.main(globals())
