"""devtrack doctor — 임시 홈 · 기록 폴더에서 문제를 만들어 놓고 알아내는지. python3 test_doctor.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import datetime, json, os, shutil, time
from util import REPO, Box, eq, main
from devtrack import doctor, mailbox

class Doc(Box):
    def __init__(self): Box.__init__(self); self.env["HOME"] = self.at("home"); os.mkdir(self.at("home")); self.put("bin/quota", "#!/bin/sh\n", exe=True); self.env["PATH"] = self.at("bin") + ":" + os.environ["PATH"]; self.new("A")
    def see(self, **env): o = self.run("doctor", "--json", **env)[1]; return {r["title"]: (r["state"], r["text"], r["fix"]) for r in json.loads(o)}


def t_clean(b):
    """아무것도 정하지 않은 새 설치: 문제 없음, 정하지 않은 것은 '·'. 읽기만 함"""
    before = sorted(os.listdir(b.data)); r = b.see(); assert not [k for k, v in r.items() if v[0] == "bad" and "공간" not in k], r; eq((r["실행기"][0], r["GitHub 우편함"][0], r["웹 공개"][0]), ("info", "info", "info")); eq(sorted(os.listdir(b.data)), before)
    assert "정상" in b.run("doctor")[1]

def t_folder(b):
    """기록을 담은 폴더에 누구나 쓸 수 있으면 문제(종료 코드 1). /tmp 같은 sticky 폴더는 아님"""
    eq(doctor.open_parent(b.data), None); os.chmod(b.dir, 0o777); rc, o, e = b.run("doctor"); assert rc == 1 and "chmod o-w " + b.dir in o, (rc, o, e); os.chmod(b.dir, 0o1777); eq(doctor.open_parent(b.data), None)

def t_web(b):
    """공개한 화면이 예전 것이면 알림"""
    d = b.at("www"); shutil.copytree(os.path.join(REPO, "web"), d); eq(b.see(DEVTRACK_PUBLISH_DIR=d)["웹 화면"][0], "ok"); open(os.path.join(d, "js", "app.js"), "a").write("//"); r = b.see(DEVTRACK_PUBLISH_DIR=d)["웹 화면"]; assert r[0] == "warn" and "js/app.js" in r[1], r

def t_runners(b):
    """예전 코드로 도는 실행기 · 거듭 실패해 멈춘 작업"""
    at = lambda s: (datetime.datetime.now().astimezone() + datetime.timedelta(seconds=s)).isoformat(timespec="seconds")
    b.store.touch_listener("watch", "Claude", started_at=at(60)); eq(doctor.check_runners(b.store, os.path.join(REPO, "devtrack"))[0][0], "ok"); b.store.touch_listener("watch", "Claude", started_at="2020-01-01T00:00:00+00:00"); r = doctor.check_runners(b.store, os.path.join(REPO, "devtrack"))[0]; assert r[0] == "warn" and "Claude" in r[2], r
    json.dump({"T-0001": {"stopped": True, "why": "종료 코드 1"}, "T-0002": {"n": 1}}, open(os.path.join(b.data, ".agent", "watch-unfinished-Claude.json"), "w")); r = doctor.check_stuck(b.store); eq(len(r), 1); assert "T-0001" in r[0][2] and "종료 코드 1" in r[0][2], r

def t_mail(b):
    """우편함: 토큰 없음 · 마지막 확인 실패 · 오래 확인하지 않음"""
    real = (mailbox.load_config, mailbox.load_state, mailbox.load_token); st = {}
    try:
        mailbox.load_config, mailbox.load_state = lambda root: {"github": "o/r"}, lambda root: st; see = lambda tok, **kw: (setattr(mailbox, "load_token", lambda: tok), st.clear(), st.update(kw), doctor.check_mailbox(b.store)[0])[-1]
        ok = ("x", "파일"); eq([see((None, None))[0], see(ok, last_poll=time.time(), last_error="401")[0], see(ok, last_poll=time.time() - 4000)[0], see(ok, last_poll=time.time() - 5)[0]], ["bad", "bad", "warn", "ok"])
        see(ok, last_poll=time.time(), unsent=[{"n": 3}], unsent_lost={"n": 7, "error": "403", "at": time.time() - 60}); r = doctor.check_mailbox(b.store); eq([x[0] for x in r], ["ok", "warn", "warn"]); assert "#7" in r[1][2], r
        see(ok, last_poll=time.time(), unsent_lost={"n": 7, "error": "403", "at": time.time() - 30 * 86400}); eq(len(doctor.check_mailbox(b.store)), 1)
    finally: mailbox.load_config, mailbox.load_state, mailbox.load_token = real

def t_ai(b):
    """AI 설정: 규칙 문구 · 취소 훅 · 스킬"""
    c = b.at("home", ".claude"); os.makedirs(c); r = b.see(); eq((r["Claude 규칙"][0], r["Claude 훅"][0], r["Claude 스킬"][0]), ("warn", "warn", "warn")); assert "Codex 훅" not in r
    b.put("home/.claude/CLAUDE.md", "devtrack 규칙"); b.put("home/.claude/settings.json", '{"hooks": "bin/devtrack-hook"}'); shutil.copytree(os.path.join(REPO, "integrations", "claude-skills"), os.path.join(c, "skills")); r = b.see(); assert "Claude 규칙" not in r and "Claude 훅" not in r and "Claude 스킬" not in r, r

def t_quota(b):
    """quota -w 의 출력"""
    eq(doctor.parse_quota("Disk quotas for user x (uid 1):\n  Filesystem blocks quota limit grace files\n  nas:/home 900* 1000 1100 7days 5 0 0\n  nas:/www 5 0 0 1 0 0\n"), {"nas:/home": (900, 1000)})

if __name__ == "__main__": main(globals(), Doc)
