"""명령줄의 동작: 받은 편지함 처리 표시, 취소된 작업, 언어, 오류 문구, show · note · artifact. python3 test_cmd.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import ast, json, os, re, subprocess
from util import PY, REPO, Box, eq, main
from devtrack import cli, lang

class Cmd(Box):
    def __init__(self): Box.__init__(self); self.env.update(DEVTRACK_AGENT="Claude", DEVTRACK_SESSION="s1"); self.t = self.new("A", "--agent", "Claude", "-i", "할 일을 해 주세요"); self.ok("start", self.t)
    def say(self, text, t=None): return self.ok("--as", "user", "comment", t or self.t, text, DEVTRACK_SESSION="").strip()
    def left(self): return [it["message"] for it in self.store.inbox(task=self.t) if it["type"] == "comment"]


def t_ack(b):
    """읽지 않은 메시지는 --ack 로 처리되지 않고 알려 줌. 읽었거나 실행기가 지시문에 넣어 준 것 · 채팅으로 받아 대신 적은 것만"""
    b.say("하나"); assert "하나" in b.ok("inbox"); b.say("둘"); o = b.ok("inbox", "--ack"); eq(b.left(), ["둘"]); assert "1건" in o and "읽지 않아" in o, o
    assert "📬" in b.ok("step", b.t, "일"); b.ok("inbox"); b.ok("inbox", "--ack"); eq(b.left(), [])
    e = b.say("셋"); key = "comment:{}:{}".format(b.t, e); o = b.ok("step", b.t, "일", DEVTRACK_GIVEN=key, DEVTRACK_SESSION="s2"); assert "📬" not in o, o
    b.ok("inbox", "--task", b.t, "--ack", DEVTRACK_GIVEN=key, DEVTRACK_SESSION="s2"); eq(b.left(), [])
    b.ok("comment", b.t, "채팅에서 한 말"); assert "📬" not in b.ok("step", b.t, "일"); b.ok("inbox", "--ack"); eq(b.left(), [])
    b.say("넷"); b.ok("inbox", "--ack", DEVTRACK_SESSION=""); eq(b.left(), [])
    b.say("다섯"); b.ok("inbox", "--ack", DEVTRACK_WATCH="1", DEVTRACK_GIVEN=""); eq(b.left(), ["다섯"]); b.ok("inbox", "--ack", DEVTRACK_WATCH="1"); eq(b.left(), [])  # 넘긴 것을 알려 주지 않는 예전 실행기

def t_cancelled(b):
    """취소된 작업은 한 대화가 확인했어도 다른 대화가 이어 하지 못함. 재개하면 됨 · 끝난 작업의 단계는 기록만"""
    b.ok("--as", "user", "cancel", b.t, "-m", "그만"); b.no("inbox --task", "step", b.t, "x"); b.ok("inbox", "--ack"); b.no("resume", "step", b.t, "x", "-p", "60", DEVTRACK_SESSION="s2"); b.no("resume", "start", b.t, DEVTRACK_SESSION="s2"); eq(b.task()["status"], "cancelled")
    b.ok("--as", "user", "resume", b.t); b.ok("start", b.t); b.ok("done", b.t); b.ok("step", b.t, "뒷정리", "-p", "40"); t = b.task(); eq((t["status"], t["progress"], t.get("current_step"), t["log"][-1]["message"]), ("done", 100, "", "뒷정리"))

def t_deleted(b):
    """전용 대화의 작업을 지우면 그 대화만 확인할 수 있고, 그 대화가 멈춤"""
    b.ok("dedicate", b.t); b.ok("--as", "user", "delete", b.t, "--yes", DEVTRACK_SESSION=""); o = b.ok("inbox", "--ack", DEVTRACK_SESSION="s2"); assert b.store.stop_notice(b.t), o; b.no("inbox --task", "step", b.t, "x"); assert "[삭제]" in b.ok("inbox", "--ack"); eq(b.store.stop_notice(b.t), None)

def t_session(b):
    """거절된 명령은 남의 작업을 이 대화의 작업으로 만들지 않음"""
    t = b.new("B", "--agent", "Codex"); b.no("Codex", "start", t, DEVTRACK_SESSION="s3"); eq(b.store.session_tasks("s3"), []); b.ok("log", b.t, "x", DEVTRACK_SESSION="s3"); eq(b.store.session_tasks("s3"), [b.t])

def t_dedicated(b):
    """전용 대화는 새 작업을 바로 시작하지 못하고(--queued 는 됨), 다른 대화는 그 작업의 메모를 고치지 못함"""
    b.ok("dedicate", b.t); b.no("전용", "new", "딴 일"); eq(len(b.store.task_ids()), 1); b.ok("new", "딴 일", "--queued"); b.no("전용", "note", b.t, "-", DEVTRACK_SESSION="s2", stdin="메모"); b.no("전용", "note", b.t, "--clear", DEVTRACK_SESSION="s2"); b.ok("note", b.t, "-", stdin="메모"); assert "메모" in b.ok("note", b.t, DEVTRACK_SESSION="s2")

def t_lang(b):
    """한국어로 부탁하면 영어 이름 · 붙여 넣은 영어 글이 많아도 한국어 작업. 영어 부탁에 한국어를 인용해도 영어. 나중에 바꿀 수 있음"""
    abstract = "We present a new time stepping scheme for the barotropic mode of the ocean model and evaluate it in detail. " * 4
    for s, want in (("Omega PR 741 Polaris PR 900 을 리뷰해주세요", "ko"), ("이 초록을 고쳐 주세요: " + abstract, "ko"), (abstract, "en"), ('Translate "안녕하세요 여러분 반갑습니다" to English', "en"), ("Fix the label `진행 중 작업 목록` in app.js", "en"), ("Omega PR 667 review", "en"), ("", "ko"), ("리뷰", "ko")): eq(lang.detect(s), want, s[:40])
    b.ok("status", b.t, "--lang", "en"); eq((b.task()["lang"], b.task()["log"][-1]["message"]), ("en", "Task language: English"))

def t_repo(b):
    """저장소 경로 없이 지시받은 작업에 나중에 정함 → 리뷰를 요청할 수 있음. 없는 폴더는 거절"""
    r = b.at("repo"); os.mkdir(r); git = lambda *a: subprocess.run(["git", "-C", r] + list(a), env=b.env, check=True, stdout=subprocess.PIPE); git("init", "-q", "-b", "main"); b.put("repo/a.py", "1\n"); git("add", "."); git("commit", "-qm", "0"); b.put("repo/a.py", "2\n")
    b.no("--repo", "review-request", b.t, "--reviewer", "Codex"); b.no("없습니다", "status", b.t, "--repo", b.at("nope")); b.ok("status", b.t, "--repo", r); eq((b.task()["repo"], b.task()["log"][-1]["message"]), ({"path": r, "branch": "main"}, "대상 저장소: " + r)); b.ok("review-request", b.t, "--reviewer", "Codex")

def t_choices(b):
    """검토 항목이 있는 작업에서도 'E3=실험 3' 은 그대로 E3"""
    f = b.put("cwd/f.json", json.dumps([{"title": "ㄱ", "severity": "major"}, {"title": "ㄴ", "severity": "minor"}, {"title": "ㄷ", "severity": "minor"}])); b.ok("review", b.t, "--findings", f)
    b.ok("request", b.t, "고르기", "--choices", "E3=실험 3", "S1=가 1", "E1=실험 1"); eq([c["id"] for c in b.task()["approvals"][-1]["choices"]], ["E3", "S1", "E1"]); b.ok("request", b.t, "고르기", "--choices", "1", "R2"); eq([c["id"] for c in b.task()["approvals"][-1]["choices"]], ["R1", "R2"])

def t_errors(b):
    """없는 파일 · 폴더 · UTF-8 이 아닌 파일은 한 줄 오류로. 읽는 쪽이 먼저 닫아도 조용히"""
    bad = b.put("cwd/bad.txt", ""); open(bad, "wb").write(b"\xff\xfe\xff")
    for a in (("log", b.t, "x", "--detail-file", "없음.txt"), ("note", b.t, "없음.md"), ("note", b.t, "."), ("note", b.t, "bad.txt")): o = b.no("오류:", *a); assert "Traceback" not in o and o.count("\n") == 1, (a, o)
    for i in range(300): b.store.add_log(b.t, "긴 기록 " * 40) if i < 3 else None
    p = subprocess.run("{} -m devtrack show {} --full -n 500 | true".format(PY, b.t), shell=True, env=b.env, cwd=b.at("cwd"), stderr=subprocess.PIPE); eq(p.stderr.decode(), "")

def t_show(b):
    """긴 메모 · 많은 결과물은 줄여 보이고 --full 로 모두. -n 0 은 기록을 뺌"""
    b.ok("note", b.t, "-", stdin="첫 줄\n" + "가나다라 마바사\n" * 1000 + "끝 줄"); f = b.put("cwd/a.md", "x")
    for i in range(18): b.store.add_artifact(b.t, path=f, title="결과 %d" % i, group=False)
    o = b.ok("show", b.t); assert "첫 줄" in o and "끝 줄" not in o and "앞부분만" in o and "결과 17" in o and "결과 0\n" not in o and "앞의 3개는 생략" in o, o[-1500:]
    o = b.ok("show", b.t, "--full", "-n", "0"); assert "끝 줄" in o and "결과 0\n" in o and "최근 기록" not in o

def t_with(b):
    """--with 의 파일이 하나라도 없으면 아무것도 올리지 않음"""
    r, c = b.put("cwd/r.md", "x"), b.put("cwd/a.csv", "1"); b.no("없음.png", "artifact", b.t, r, "--with", c, "없음.png"); eq(b.task().get("artifacts") or [], []); b.ok("artifact", b.t, r, "--with", c); eq(len(b.task()["artifacts"]), 2)

def t_hook(b):
    """멈춘 뒤에는 devtrack 만: 주석 뒤에 숨은 다음 줄까지 봄"""
    for s, ok in (("# 확인\ndevtrack inbox --ack", True), ("devtrack inbox --ack # x\nrm -rf build", False), ("devtrack inbox --task T-1 --ack | tail -3", True), ("rm x; devtrack inbox", False)): eq(cli._devtrack_only(s), ok, s)

def t_english(b):
    """실행기가 남기는 기록은 모두 영어 문구가 있음"""
    def text(n):
        if isinstance(n, ast.Constant): return n.value if isinstance(n.value, str) else ""
        return text(n.func.value) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format" else ""
    seen = 0
    for n in ast.walk(ast.parse(open(os.path.join(REPO, "devtrack", "cli.py"), encoding="utf-8").read())):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_watch_log" and len(n.args) > 2:
            s = re.sub(r"\{\}", "1", text(n.args[2])); seen += bool(s); s = s.replace("쯤 1 자동", "쯤 같은 대화로 자동").replace("실행을 1 이어", "실행을 다시 이어").replace("작업이 1 1", "작업이 취소되어 1")
            assert not lang._HANGUL.search(lang.en_log(s)), (n.lineno, s)
    assert seen >= 15, seen
    from devtrack.runner import Unfinished
    u = Unfinished(b.store, "Claude")
    for a in (u.after(0), u.after(1), u.after(9), u.after(0, True), u.after(0, False, False)): s = lang.en_log("Claude 실행이 실패했습니다 (종료 코드 1) — " + a); assert not lang._HANGUL.search(s), s

if __name__ == "__main__": main(globals(), Cmd)
