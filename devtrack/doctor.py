"""devtrack doctor — 설치 · 실행 상태 점검. 읽기만 하고 아무것도 고치지 않는다 (고치는 명령을 알려 줄 뿐).

DevTrack 은 저장소 밖에 있는 것(훅 · 스킬 · 규칙 문구 · 켜 둔 실행기 · 공개 폴더)이 함께 맞아야 제대로 도는데, 어긋나도 알려 주는 것이 없었다.
항목은 (상태, 제목, 설명, 고치는 방법). 상태: ok · warn(동작하지만 볼 것) · bad(지금 문제) · info(정하지 않은 선택 기능)."""

import filecmp
import json
import os
import shutil
import stat
import subprocess
import time

from . import mailbox, tmux
from .store import TYPE_SKILLS

ICON = {"ok": "✓", "warn": "⚠", "bad": "✗", "info": "·"}
FULL_WARN, FULL_BAD = 85, 95  # 저장 공간(%)
MAIL_LATE = 600  # 초: 우편함을 마지막으로 확인한 지 이보다 오래면 알린다
LOST_DAYS = 7    # 일: GitHub 이 거절한 답글을 이만큼 보여 준다
CODE_SETTLE = 5  # 초: 실행기를 켠 때와 코드 수정 시각을 견줄 때의 여유


def _home(*p):
    return os.path.join(os.path.expanduser("~"), *p)


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _epoch(iso):
    try:
        import datetime
        return datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _ago(sec):
    return "{:.0f}분".format(sec / 60) if sec < 5400 else "{:.0f}시간".format(sec / 3600) if sec < 172800 else "{:.0f}일".format(sec / 86400)


# ---------------------------------------------------------------------------- 저장 공간
def _mount(path):
    """path 가 놓인 마운트 (장치, 마운트 위치). 알 수 없으면 (None, None)."""
    path, best = os.path.realpath(path), (None, None)
    for line in (_read("/proc/mounts") or "").splitlines():
        f = line.split()
        if len(f) > 1 and (path + "/").startswith(f[1].rstrip("/") + "/") and len(f[1]) >= len(best[1] or ""):
            best = (f[0], f[1])
    return best


def parse_quota(text):
    """`quota -w` 의 출력 → {장치: (쓴 KB, 한도 KB)}. 한도가 없으면(0) 뺀다."""
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 4 and f[1].rstrip("*").isdigit() and f[2].isdigit() and f[3].isdigit():
            limit = int(f[2]) or int(f[3])
            if limit:
                out[f[0]] = (int(f[1].rstrip("*")), limit)
    return out


def _quotas():
    if not shutil.which("quota"):
        return {}
    try:
        p = subprocess.run(["quota", "-w"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_quota(p.stdout.decode("utf-8", "replace"))


def usage_of(path, quotas):
    """(쓴 바이트, 한도 바이트, '할당량' | '디스크'). 사용자 할당량이 있으면 그것을, 없으면 파일시스템 전체."""
    dev = _mount(path)[0]
    if dev in quotas:
        used, limit = quotas[dev]
        return used * 1024, limit * 1024, "할당량"
    d = shutil.disk_usage(path)
    return d.total - d.free, d.total, "디스크"


def check_space(root):
    quotas, out, seen = _quotas(), [], set()
    for path, label, why in ((root, "기록 폴더", "가득 차면 기록 · 우편함 · 웹 갱신이 모두 멈춥니다"),
                             (_home(), "홈 디렉토리", "가득 차면 AI 의 대화 기록 · 설정 저장이 실패합니다")):
        dev = _mount(path)[0] or path
        if dev in seen:
            continue
        seen.add(dev)
        try:
            used, limit, kind = usage_of(path, quotas)
        except OSError as e:
            out.append(("bad", label, "저장 공간을 확인할 수 없음: {}".format(e), None))
            continue
        pct = 100.0 * used / limit if limit else 0
        state = "bad" if pct >= FULL_BAD else "warn" if pct >= FULL_WARN else "ok"
        text = "{} {:.1f} / {:.1f} GB ({:.0f}%)".format(kind, used / 1e9, limit / 1e9, pct)
        out.append((state, label + " 공간", text + (" — " + why if state != "ok" else ""),
                    None if state == "ok" else "큰 폴더 찾기: du -xh --max-depth=2 {} | sort -h | tail".format(path)))
    return out


# ---------------------------------------------------------------------------- 기록 · 공개 폴더
def check_data(store, source, others):
    if not os.access(store.root, os.W_OK):
        return [("bad", "기록 폴더", "쓸 수 없음: {} ({})".format(store.root, source), "devtrack config data <폴더>")]
    out = [("ok", "기록 폴더", "{} ({})".format(store.root, source), None)]
    loose = open_parent(store.root)
    if loose:
        out.append(("bad", "폴더 권한", "{} 에 누구나 쓸 수 있음 — 이 컴퓨터의 다른 계정이 그 안의 폴더(기록 · 웹)를 지우거나 바꿔 놓을 수 있습니다".format(loose), "chmod o-w {}".format(loose)))
    for o in others:
        out.append(("warn", "다른 기록 폴더", "{} ({}) 에도 작업 {}개".format(o["path"], o["source"], o["tasks"]), "devtrack config"))
    return out


def open_parent(path):
    """기록 폴더나 그것을 담은 폴더 가운데 다른 계정도 쓸 수 있는 것 (/tmp 처럼 남의 것은 못 지우는 sticky 폴더는 빼고). 없으면 None."""
    path = os.path.realpath(path)
    while True:
        try:
            mode = os.stat(path).st_mode
            if mode & stat.S_IWOTH and not mode & stat.S_ISVTX:
                return path
        except OSError:
            pass
        if os.path.dirname(path) == path:
            return None
        path = os.path.dirname(path)


def stale_web(web_root, dest):
    """공개 폴더의 화면 파일 가운데 저장소와 다르거나 없는 것 (상대 이름)."""
    out = []
    for base, _, names in os.walk(web_root):
        for n in names:
            src = os.path.join(base, n)
            rel = os.path.relpath(src, web_root)
            if rel == "index.html":  # 공개할 때 주소에 해시를 붙여 다시 쓰므로 내용이 다르다
                continue
            dst = os.path.join(dest, rel)
            if not os.path.isfile(dst) or not filecmp.cmp(src, dst, shallow=False):
                out.append(rel)
    return sorted(out)


def check_publish(store, web_root, dest):
    if not dest:
        return [("info", "웹 공개", "정하지 않음", "devtrack config publish <폴더>")]
    dest = os.path.abspath(os.path.expanduser(dest))
    old = stale_web(web_root, dest)
    out = [("warn", "웹 화면", "공개한 화면이 저장소보다 예전 것 — {}".format(", ".join(old[:4]) + (" 외 {}개".format(len(old) - 4) if len(old) > 4 else "")),
            "devtrack publish") if old else ("ok", "웹 화면", "저장소와 같음 ({})".format(dest), None)]
    if not store.auth():
        out.append(("warn", "웹 비밀번호", "없음 — 주소를 아는 누구나 기록을 볼 수 있음", "devtrack password"))
    return out


# ---------------------------------------------------------------------------- 실행기 · 우편함
def code_time(pkg):
    return max(os.path.getmtime(os.path.join(pkg, n)) for n in os.listdir(pkg) if n.endswith((".py", ".json")))


def check_runners(store, pkg):
    now, code = time.time(), code_time(pkg)
    runners = [x for x in store.listeners(seen=False) if x.get("kind") == "watch"]
    if not runners:
        return [("info", "실행기", "켜진 devtrack watch 가 없음 — 웹 지시는 대화를 열어야 처리됩니다", "devtrack watch --claude")]
    name = lambda x: "{}{}".format(x.get("agent") or "?", " " + x["task"] if x.get("task") else "")
    old = [x for x in runners if (_epoch(x.get("started_at")) or now) + CODE_SETTLE < code]
    if old:
        return [("warn", "실행기", "{}개 가운데 {}개가 예전 코드로 돌고 있음: {}".format(len(runners), len(old), ", ".join(sorted(map(name, old)))),
                 "실행기는 쉬는 동안 몇 분 안에 스스로 다시 켭니다. 그래도 남아 있으면(이 기능이 없던 때 켠 것) 그 터미널(tmux)에서 Ctrl-C 로 끝내고 같은 명령으로 다시 켜세요. 여러 개면 모두 끈 다음 켜세요 — 예전 코드가 하나라도 남아 있는 동안에는 GitHub 우편함을 그쪽이 맡습니다")]
    return [("ok", "실행기", "{}개 켜짐, 모두 지금 코드: {}".format(len(runners), ", ".join(sorted(map(name, runners)))), None)]


def check_stuck(store):
    """실행기가 여러 번 실패해 멈춰 둔 작업 — 메시지가 오거나 실행기를 다시 켤 때까지 아무도 하지 않는다."""
    out, d = [], os.path.join(store.root, ".agent")
    for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if n.startswith("watch-unfinished-") and n.endswith(".json"):
            try:
                data = json.loads(_read(os.path.join(d, n)) or "{}")
            except ValueError:
                continue
            for tid, info in sorted(data.items()):
                if isinstance(info, dict) and info.get("stopped"):
                    out.append(("warn", "멈춘 실행", "{} — 거듭 실패해 멈춤 ({})".format(tid, info.get("why") or "까닭 모름"),
                                "devtrack show {} 의 기록을 보고 고친 뒤 메시지를 보내거나 실행기를 다시 켜기".format(tid)))
    return out


def check_mailbox(store):
    cfg = mailbox.load_config(store.root)
    if not cfg:
        return [("info", "GitHub 우편함", "연결하지 않음", "devtrack mailbox --help")]
    st = mailbox.load_state(store.root)
    out, last = [], st.get("last_poll") or 0
    if not mailbox.load_token()[0]:
        out.append(("bad", "GitHub 우편함", "토큰이 없음 — 휴대폰 · 웹의 GitHub 지시를 읽지 못합니다", "devtrack mailbox --help"))
    elif st.get("last_error"):
        out.append(("bad", "GitHub 우편함", "마지막 확인이 실패함: {}".format(str(st["last_error"])[:200]), None))
    elif last and time.time() - last > MAIL_LATE:
        out.append(("warn", "GitHub 우편함", "{} 동안 확인하지 않음 — 실행기나 대기 모드가 켜져 있어야 확인합니다".format(_ago(time.time() - last)),
                    "devtrack watch --claude"))
    else:
        out.append(("ok", "GitHub 우편함", "{}{}".format(cfg.get("github"), " · {} 전에 확인".format(_ago(time.time() - last)) if last else ""), None))
    lost, late = st.get("unsent_lost"), st.get("unsent") or []
    if isinstance(lost, dict) and time.time() - (lost.get("at") or 0) < LOST_DAYS * 86400:
        out.append(("warn", "우편함 답글", "{} 전에 이슈 #{} 에 답하지 못함: {} — 지시는 기록됐지만 GitHub 에는 답글이 없습니다".format(
            _ago(time.time() - lost["at"]), lost.get("n"), str(lost.get("error"))[:200]), "토큰의 Issues 쓰기 권한 확인: devtrack mailbox"))
    if late:
        out.append(("warn", "우편함 답글", "아직 보내지 못한 답글 {}개 — 다음 확인 때 다시 보냅니다".format(len(late)), None))
    return out


# ---------------------------------------------------------------------------- AI 쪽 설정
AIS = (("Claude", ".claude", "CLAUDE.md", "settings.json"), ("Codex", ".codex", "AGENTS.md", "hooks.json"))


def check_ai(repo):
    """AI 마다: 규칙 문구 · 취소 훅 · 스킬. 그 AI 를 쓰지 않으면(설정 폴더 없음) 건너뛴다."""
    out = []
    want = sorted({s.lstrip("/") for s in TYPE_SKILLS.values() if s} | {"orchestrate"})
    lib = os.path.join(repo, "integrations", "claude-skills")
    for ai, folder, rules, hooks in AIS:
        base = _home(folder)
        if not os.path.isdir(base):
            continue
        text = _read(os.path.join(base, rules))
        if text is None or "devtrack" not in text:
            out.append(("warn", ai + " 규칙", "~/{}/{} 에 DevTrack 규칙이 없음 — {} 가 기록하지 않습니다".format(folder, rules, ai), "devtrack rules claude-md"))
        if "devtrack-hook" not in (_read(os.path.join(base, hooks)) or ""):
            out.append(("warn", ai + " 훅", "취소 훅이 없음 — 웹에서 취소 · 삭제해도 {} 가 다음 devtrack 명령까지 일을 계속합니다".format(ai),
                        "웹의 사용 방법 {} 대로 ~/{}/{} 에 추가".format("5-4" if ai == "Claude" else "11단계 ⑤", folder, hooks)))
        have = {n for n in want if os.path.isfile(os.path.join(base, "skills", n, "SKILL.md"))}
        gone = [n for n in want if n not in have]
        differ = [n for n in sorted(have) if os.path.isfile(os.path.join(lib, n, "SKILL.md"))
                  and not filecmp.cmp(os.path.join(lib, n, "SKILL.md"), os.path.join(base, "skills", n, "SKILL.md"), shallow=False)]
        if gone:
            out.append(("warn", ai + " 스킬", "설치되지 않음: {}".format(", ".join(gone)), "integrations/claude-skills/README.md 의 '설치'"))
        if differ:
            out.append(("info", ai + " 스킬", "저장소판과 다름 (직접 고쳤으면 그대로 두세요): {}".format(", ".join(differ)), None))
    return out


def check(store, source, others, repo, dest, sessions):
    """모든 점검. 한 점검이 뜻밖의 오류로 죽어도 나머지는 보여 준다."""
    out = []
    for f in (lambda: check_data(store, source, others), lambda: check_space(store.root),
              lambda: check_publish(store, os.path.join(repo, "web"), dest), lambda: check_runners(store, os.path.join(repo, "devtrack")),
              lambda: check_stuck(store), lambda: tmux.check(sessions), lambda: check_mailbox(store), lambda: check_ai(repo)):
        try:
            out += f()
        except Exception as e:  # noqa: BLE001 — 점검 도구가 점검 대상 때문에 멈추면 안 된다
            out.append(("bad", "점검 실패", "{}: {}".format(type(e).__name__, e), None))
    return out


def text(rows):
    lines = []
    for state, title, desc, fix in rows:
        lines.append("{} {}: {}".format(ICON[state], title, desc))
        if fix:
            lines.append("    → " + fix)
    n = {s: sum(r[0] == s for r in rows) for s in ICON}
    lines.append("문제 {bad} · 확인할 것 {warn} · 정상 {ok}".format(**n))
    return "\n".join(lines)
