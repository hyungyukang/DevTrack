"""devtrack tmux — 로그인 노드가 다시 시작된 뒤 tmux 세션(devtrack watch 등)을 한 번에 다시 켠다.

tmux 세션은 그것을 연 컴퓨터가 꺼지면 모두 사라진다. 돌고 있을 때 이름 · 폴더 · 명령을 메모(sessions.txt)에 적어 두고, 다시 켤 때는
어느 노드에서도 돌고 있지 않은 것만 켠다. 실행기가 하던 일은 watch 가 스스로 이어 가지만(runner.Unfinished), devtrack run 으로 돌던 명령은
다시 돌지 않으므로 끊긴 것을 함께 알려 준다. 어느 프로세스가 무엇인지는 /proc 으로 본다 (리눅스에서만)."""

import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import DevTrackError, TaskMissing, runs
from .runs import BIN
from .store import same_dir

SOCKET_ENV = "DEVTRACK_TMUX_SOCKET"  # 시험용: 따로 쓰는 tmux 서버의 소켓 경로
SETTLE_ENV = "DEVTRACK_TMUX_SETTLE"  # 시험용: 켠 뒤 지켜보는 초
SETTLE = 6         # 초: 켜자마자 끝난 것(이미 다른 곳에서 실행 중 · 오류)을 가려내려고 지켜본다
MAX_NODES = 64     # 노드: 줄을 잘못 적어 수천 대에 접속하지 않게
KEEP_ENV = ("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "DEVTRACK_AGENT", "DEVTRACK_DATA")  # 명령 앞에 함께 적을 환경 변수
SHELLS = ("bash", "sh", "dash", "zsh", "tcsh", "csh", "ksh", "fish")
TERM = "screen-256color"  # tmux 기본값(tmux-256color)을 모르는 시스템은 로그인할 때 'Terminal type?' 을 묻고 멈춘다
MARK = "DEVTRACK-TMUX "
ENDED = "[devtrack] 명령이 끝났습니다"
HEAD = """# devtrack tmux 메모 — 로그인 노드가 다시 시작되면 'devtrack tmux start' 로 모두 다시 켭니다 (지금 상태 저장: devtrack tmux save)
# 이름 | 폴더 | 명령     (빼고 싶은 줄은 지우세요. 별칭(alias) 말고 실제 명령을 적습니다)
# '노드:' 줄은 세션이 있을 수 있는 컴퓨터 (예: login01-login16) — 이미 돌고 있는지 ssh 로 봅니다"""
_NODES_RE = re.compile(r"^(?:노드|nodes)\s*[:=]\s*(.*)$", re.I)


def short(host):
    return (host or "").split(".")[0]


def here():
    return short(socket.gethostname())


def tmux(*args, env=None):
    sock, env = os.environ.get(SOCKET_ENV), dict(env or os.environ)
    for k in ("TMUX", "TMUX_PANE"):  # tmux 안에서 불러도 늘 같은(기본) 서버를 본다
        env.pop(k, None)
    return subprocess.run([shutil.which("tmux") or "tmux"] + (["-S", sock] if sock else []) + list(args), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")


def need_tmux():
    if not os.path.isdir("/proc/self"):
        raise DevTrackError("devtrack tmux 는 리눅스에서만 됩니다 (/proc 으로 돌고 있는 명령을 봅니다)")
    if not shutil.which("tmux"):
        raise DevTrackError("tmux 명령을 찾을 수 없습니다 — 설치하거나 'module load tmux' 처럼 불러온 뒤 다시 실행하세요")


# ---------------------------------------------------------------------------- 지금 돌고 있는 것
def proc(pid):
    """/proc 에서 (부모, 프로세스 묶음, 터미널 앞의 묶음, 명령). 없으면 None."""
    try:
        with open("/proc/{}/stat".format(pid), encoding="utf-8", errors="replace") as fh:
            f = fh.read().rsplit(")", 1)[1].split()
        with open("/proc/{}/cmdline".format(pid), "rb") as fh:
            args = [os.fsdecode(x) for x in fh.read().split(b"\0")[:-1]]
        return int(f[1]), int(f[2]), int(f[5]), args
    except (OSError, IndexError, ValueError):
        return None


def environ(pid):
    try:
        with open("/proc/{}/environ".format(pid), "rb") as fh:
            return dict(os.fsdecode(x).split("=", 1) for x in fh.read().split(b"\0") if b"=" in x)
    except OSError:
        return {}


def _pids():
    return sorted(int(x) for x in os.listdir("/proc") if x.isdigit())


def waiting_shell(args):
    """명령을 기다리는 셸이거나 'bash -c …' 껍데기 (스크립트를 돌리는 'bash run.sh' 는 아님)."""
    return bool(args) and os.path.basename(args[0]).lstrip("-") in SHELLS and (len(args) == 1 or args[1].startswith("-"))


def foreground(pane):
    """그 창의 터미널 앞에서 돌고 있는 명령의 PID. 셸만 떠 있으면 None."""
    me = proc(pane)
    top = proc(me[2]) if me else None
    if not top:
        return None
    group = me[2]
    if not waiting_shell(top[3]):
        return group
    if not any(x.startswith("-") and "c" in x for x in top[3][1:2]):  # 'bash -c …' 껍데기가 아니면 그냥 셸 (막 로그인하는 중일 수 있다)
        return None
    for pid in _pids():
        p = proc(pid)
        if p and p[0] == group and p[1] == group:
            return None if waiting_shell(p[3]) else pid
    return None


def command_of(pid):
    args = (proc(pid) or (0, 0, 0, []))[3]
    if len(args) > 1 and os.path.basename(args[0]).startswith("python") and args[1].endswith("/bin/devtrack"):
        args = ["devtrack"] + args[2:]
    env = environ(pid)
    return " ".join(["{}={}".format(k, shlex.quote(env[k])) for k in KEEP_ENV if k in env] + [shlex.quote(x) for x in args]) if args else ""


def sessions_here():
    """[{name, cwd, command('' = 셸만 떠 있음), more(두 번째 창부터)}]"""
    out, seen = [], set()
    try:
        lines = tmux("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_current_path}").stdout.splitlines()
    except OSError:  # tmux 가 없음
        return []
    for line in lines:
        name, pane, cwd = (line.split("\t", 2) + ["", ""])[:3]
        if not pane.isdigit():
            continue
        x = {"name": name, "cwd": cwd, "command": "", "more": name in seen}
        pid = foreground(int(pane))
        if pid:
            try:
                x.update(cwd=os.readlink("/proc/{}/cwd".format(pid)), command=command_of(pid))
            except OSError:  # 그 사이 끝남
                pass
        seen.add(name)
        out.append(x)
    return out


def runs_here():
    """이 컴퓨터에서 도는 'devtrack run' 의 실행기 → [[작업, 실행, 기록 폴더]]"""
    out = []
    for pid in _pids():
        a = (proc(pid) or (0, 0, 0, []))[3]
        if len(a) == 6 and os.path.basename(a[1]) == "devtrack" and a[2] == "run" and a[4] == "--runner":
            out.append([a[3], a[5], environ(pid).get("DEVTRACK_DATA") or ""])
    return out


def scan_here():
    return {"sessions": sessions_here(), "runs": runs_here()}


def scan_text():
    """다른 노드가 ssh 로 부르는 'devtrack tmux --scan' 의 출력 (로그인 안내문과 섞여도 찾게 표시를 붙인다)."""
    return MARK + json.dumps(scan_here())


def _scan_node(host):
    if short(host) == here():
        return scan_here()
    # 로그인하지 않는 셸의 python3 은 3.7 보다 낮을 수 있다 — 지금 쓰는 파이썬을 먼저
    cmd = " || ".join("{} {} tmux --scan".format(shlex.quote(py), shlex.quote(BIN)) for py in (sys.executable or "python3", "python3"))
    try:
        r = subprocess.run(["ssh", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, cmd], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=30)
        got = [x for x in r.stdout.splitlines() if x.startswith(MARK)]
        return json.loads(got[-1][len(MARK):]) if got else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def expand_nodes(text):
    """'login01-login16 login[20-22], uan1' → 이름 목록. 숫자의 자릿수는 그대로 (01 → 02)."""
    out = []
    for w in re.split(r"[\s,]+", re.sub(r"\[(\d+)-(\d+)\]", r"\1-\2", text or "")):
        m = re.match(r"^(.*?)(\d+)-(?:\1)?(\d+)$", w)
        names = ["{}{:0{}d}".format(m.group(1), i, len(m.group(2))) for i in range(int(m.group(2)), int(m.group(3)) + 1)] if m else [w]
        out += [n for n in names if n and n not in out]
        if len(out) > MAX_NODES:
            raise DevTrackError("노드가 너무 많습니다 ({}개까지): {}".format(MAX_NODES, text))
    bad = [n for n in out if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$", n)]  # '-' 로 시작하면 ssh 옵션이 된다
    if bad:
        raise DevTrackError("노드 이름이 아닙니다: {}".format(" ".join(bad)))
    return out


def known_nodes(store, listed):
    """볼 노드: 이 컴퓨터 + 메모의 노드: 줄 + 기록에 적힌 곳(켜진 실행기 · 도는 실행). {짧은 이름: ssh 이름}"""
    hosts = [socket.gethostname()] + list(listed)
    hosts += [x.get("host") for x in store.listeners(seen=False, with_host=True)]
    try:
        hosts += [r["runner"]["host"] for _, r in _active_runs(store)]
    except (OSError, ValueError):  # 끊긴 실행을 볼 때 알린다 (_broken)
        pass
    out = {}
    for h in hosts:
        if h and re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$", h):
            out.setdefault(short(h), h)
    return out


def scan(store, listed):
    """→ ({세션 이름: {name, node, cwd, command}}, {노드: 도는 실행 — 접속하지 못했으면 None}, 알릴 말). 이름이 같으면 명령이 돌고 있는 쪽."""
    nodes = known_nodes(store, listed)
    with ThreadPoolExecutor(min(len(nodes), 32)) as ex:
        found = dict(zip(nodes, ex.map(_scan_node, nodes.values())))
    live, notes = {}, []
    for node, got in found.items():
        for x in (got or {}).get("sessions", []):
            if x["more"]:
                notes.append("! {} 의 {} 세션에는 창이 여러 개입니다 — 첫 창만 봅니다".format(node, x["name"]))
            elif x["name"] not in live or (x["command"] and not live[x["name"]]["command"]):
                live[x["name"]] = dict(x, node=node)
    silent = [n for n, got in found.items() if got is None]
    if silent:
        notes.append("! 접속하지 못한 노드: {} — 그곳에 떠 있는 세션은 알 수 없습니다".format(" ".join(silent)))
    return live, {n: got and got["runs"] for n, got in found.items()}, list(dict.fromkeys(notes))


# ---------------------------------------------------------------------------- 메모
def read_memo(path):
    """→ [줄 그대로 · {name, cwd, command} · {nodes: [...]}]. 파일이 없으면 []."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for i, line in enumerate(lines, 1):
        s = line.strip()
        m = _NODES_RE.match(s)
        part = [x.strip() for x in line.split("|", 2)]
        if not s or s.startswith("#"):
            out.append(line)
        elif m and "|" not in s:
            out.append({"nodes": expand_nodes(m.group(1)), "text": m.group(1).strip()})
        elif len(part) == 3 and all(part) and not re.search(r"[:.]", part[0]):  # tmux 는 이름의 : · . 을 바꾼다
            out.append(dict(zip(("name", "cwd", "command"), part)))
        else:
            raise DevTrackError("{} 의 {}번째 줄을 읽을 수 없습니다 (이름 | 폴더 | 명령): {}".format(path, i, line))
    return out


def memo_sessions(memo):
    return [m for m in memo if isinstance(m, dict) and "name" in m]


def memo_nodes(memo):
    return [n for m in memo if isinstance(m, dict) for n in m.get("nodes", [])]


def _write_memo(path, lines):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(path + ".tmp", path)


def save(store, path, nodes=None, drop=False):
    """지금 도는 세션을 메모에 적는다. 메모에만 있는 것은 남긴다 (drop 이면 지움) — 일부가 꺼진 때 저장해도 잃지 않게. 직접 쓴 줄 · 순서는 그대로."""
    memo = read_memo(path)
    given = expand_nodes(nodes) if nodes else None
    live, found, notes = scan(store, given or memo_nodes(memo))
    running = {n: x for n, x in live.items() if x["command"]}
    for n in [n for n, x in running.items() if "|" in n + x["cwd"] or "\n" in x["cwd"] + x["command"]]:  # 한 줄에 하나인 메모를 깨뜨린다
        notes.append("! {} 의 명령은 한 줄로 적을 수 없어 메모하지 않았습니다 — 스크립트 파일로 만들어 실행하세요".format(n))
        del running[n]
    if not running:
        raise DevTrackError("돌고 있는 tmux 세션이 없습니다 — 메모는 그대로 두었습니다. 다시 켜려면: devtrack tmux start")
    text = nodes or next((m["text"] for m in memo if isinstance(m, dict) and "nodes" in m), "")
    text = " ".join([text] + [n for n in sorted({x["node"] for x in running.values()}) if n not in map(short, expand_nodes(text))]).strip()
    line = lambda x: "{} | {} | {}".format(x["name"], x["cwd"], x["command"])
    out, had, rows, put = [], set(), [], False
    for m in memo or HEAD.splitlines():
        if isinstance(m, str):
            out.append(m)
            continue
        if not put:  # 노드: 줄은 첫 세션 위에 하나
            out.append("노드: " + text)
            put = True
        if "nodes" in m:
            continue
        x = running.get(m["name"])
        had.add(m["name"])
        what = "dropped" if not x and drop else "kept" if not x else "same" if (x["cwd"], x["command"]) == (m["cwd"], m["command"]) else "changed"
        rows.append(dict(name=m["name"], change=what))
        if what != "dropped":
            out.append(line(x or m))
    if not put:
        out.append("노드: " + text)
    for n in sorted(set(running) - had):
        out.append(line(running[n]))
        rows.append(dict(name=n, change="added", node=running[n]["node"]))
    _write_memo(path, out)
    say = {"added": "더함  {name} ({node})", "changed": "바뀜  {name}", "dropped": "지움  {name}",
           "kept": "남김  {name} (지금은 안 돌고 있음 — 필요 없으면 devtrack tmux save --drop)"}
    total = sum(r["change"] != "dropped" for r in rows)
    return {"file": path, "sessions": rows}, "\n".join(
        [say[r["change"]].format(**r) for r in rows if r["change"] in say] + notes + ["세션 {}개를 메모했습니다: {}".format(total, path)])


def _memo_or_fail(path, names=()):
    memo = read_memo(path)
    items = memo_sessions(memo)
    if not items:
        raise DevTrackError("메모한 세션이 없습니다 ({}). 세션이 돌고 있을 때 먼저: devtrack tmux save".format(path))
    unknown = [n for n in names if n not in [m["name"] for m in items]]
    if unknown:
        raise DevTrackError("메모에 없는 이름: {}".format(" ".join(unknown)))
    return memo, [m for m in items if not names or m["name"] in names]


# ---------------------------------------------------------------------------- 저절로 다시 돌지 않는 실행 (devtrack run)
def _active_runs(store, lost=False):
    """실행 중으로 적힌 (작업, 실행). lost: 끊겼다고 적혔지만 담당 AI 가 아직 확인하지 않은 것도 — 갑자기 꺼지면 '감시 끊김', 컴퓨터가
    종료 신호를 보내고 꺼지면(보통의 재부팅) 실행기가 스스로 '중지됨' 으로 적는다. 사용자가 멈춘 것 · Slurm 에서 취소된 것은 끊긴 것이 아니다.
    카드의 실행은 실행기가 스스로 다시 돌리므로(cards.sweep) 뺀다. 기록을 읽지 못하면 OSError · ValueError (아직 기록이 없는 것은 빈 목록)."""
    try:
        with open(store.index_path, encoding="utf-8") as fh:
            tasks = json.load(fh).get("tasks") or []
    except FileNotFoundError:
        if os.path.isdir(store.root):
            return []
        raise
    out = []
    for x in tasks:
        if not x.get("runs_active") and (not lost or x.get("status") in ("done", "cancelled")):
            continue
        try:
            t = store.load(x["id"])
        except (TaskMissing, OSError, ValueError):
            continue
        told = {(e.get("meta") or {}).get("run") for e in t.get("log") or []
                if (e.get("meta") or {}).get("run_event") in ("lost", "stopped") and e.get("ack") is False} if lost else ()
        cut = lambda r: r.get("status") == "lost" or (r.get("status") == "stopped" and not r.get("stop_requested")
                                                      and not str((r.get("slurm") or {}).get("state") or "").startswith("CANCEL"))
        out += [(t, r) for r in t.get("runs") or [] if not r.get("card") and (r.get("runner") or {}).get("host")
                and (r.get("status") in runs.ACTIVE or r["id"] in told and cut(r))]
    return out


def broken_runs(store, found, watchers):
    """→ [{task, run, name, host, state, at, wait, job}]. state: gone(실행 중으로 적혔지만 그 노드에 없음) · told(끊김이 받은 편지함에 있고 AI 가 확인 전) ·
    unknown(그 노드를 볼 수 없음). wait: 담당 AI 가 알기까지 남은 초 (None = 켜진 watch 가 없음)."""
    out = []
    for t, r in _active_runs(store, lost=True):
        host = short(r["runner"]["host"])
        if r["status"] not in runs.ACTIVE:
            state = "told"
        elif found.get(host) is None:
            state = "unknown"
        elif any(x[:2] == [t["id"], r["id"]] and same_dir(x[2], store.root) for x in found[host]):
            continue
        else:
            state = "gone"
        wait = None
        if state == "gone" and watchers:  # 같은 노드의 실행기는 바로 알고, 다른 노드에서는 소식이 끊긴 시간으로만 안다 (runs.silence)
            quiet = runs.run_age({"started_at": r.get("checked_at") or r["started_at"]})
            wait = 0 if host in watchers else max(0, max(3 * float(r.get("every") or 0), runs.SILENT_MIN) - quiet)
        out.append({"task": t["id"], "run": r["id"], "name": r.get("name") or r.get("command") or "", "host": host, "state": state,
                    "at": r.get("checked_at") or r.get("started_at"), "wait": wait, "job": r.get("job") if r.get("mode") == "slurm" else None})
    return sorted(out, key=lambda x: x["state"] == "unknown")


def _broken(store, found, watchers):
    """→ (끊긴 실행, 그 글)"""
    try:
        rows = broken_runs(store, found, watchers)
    except (OSError, ValueError) as e:
        return [], ["! 기록 폴더를 읽지 못해 끊긴 실행이 있는지 알 수 없습니다: {}".format(e)]
    return rows, [runs_text(rows)] if rows else []


def runs_text(rows):
    lines, known = [], sum(x["state"] != "unknown" for x in rows)
    for i, x in enumerate(rows):
        if i == 0 and known:
            lines.append("\n🔔 저절로 다시 돌지 않는 실행 {}개 — 담당 AI 가 알림을 받고 다시 돌릴지 정합니다".format(known))
        if i == known:
            lines.append("\n! 도는지 알 수 없는 실행 {}개".format(len(rows) - known))
        if x["state"] == "told":
            why = "{} 에서 끊김 · 담당 AI 의 받은 편지함에 알림이 있고 아직 확인 전".format(x["host"])
        elif x["state"] == "unknown":
            why = "{} 에 접속하지 못함".format(x["host"])
        elif x["wait"] is None:
            why = "{} 에서 끊김 · devtrack watch 가 꺼져 있어 담당 AI 는 아직 모름".format(x["host"])
        else:
            why = "{} 에서 끊김 · 담당 AI 에게 {} 알림이 감".format(x["host"], "약 {}분 뒤".format(round(x["wait"] / 60)) if x["wait"] > 90 else "곧")
        name = x["name"] if len(x["name"]) <= 80 else x["name"][:79] + "…"
        lines += ["  {} {}  {}".format(x["task"], x["run"], name),
                  "      {} · 마지막 확인 {}{}".format(why, (x["at"] or "")[5:16].replace("T", " "),
                                                " · Slurm 작업 {} 은 계속될 수 있음".format(x["job"]) if x["job"] else "")]
    return "\n".join(lines)


def _watching(live):
    return {x["node"] for x in live.values() if re.search(r"(?:^|\s)devtrack watch\b", x["command"])}


# ---------------------------------------------------------------------------- 보기 · 켜기
def status(store, path):
    memo, items = _memo_or_fail(path)
    live, found, notes = scan(store, memo_nodes(memo))
    broken, said = _broken(store, found, _watching(live))
    rows = []
    for m in items:
        x = live.pop(m["name"], None)
        rows.append(dict(m, state="off" if not x else "running" if x["command"] else "idle", node=x and x["node"]))
    extra = [x for _, x in sorted(live.items()) if x["command"]]
    say = {"off": "꺼짐", "running": "{} 에서 실행 중", "idle": "{} 에 창만 있음"}
    lines = ["{:<12} {:<20} {}".format(r["name"], say[r["state"]].format(r["node"]), r["command"]) for r in rows]
    lines += ["{:<12} 메모에 없음 ({}) — 더하기: devtrack tmux save".format(x["name"], x["node"]) for x in extra]
    off = sum(r["state"] == "off" for r in rows)
    lines += notes + said
    if off:
        lines.append("\n🔔 꺼진 세션 {}개 — 다시 켜기: devtrack tmux start".format(off))
    return {"sessions": rows, "extra": extra, "runs": broken, "silent": [n for n, got in found.items() if got is None]}, "\n".join(lines)


def login_env():
    """로그인 셸의 환경을 한 번만 읽어 모든 세션에 쓴다. 세션마다 로그인하면 느리고, 로그인 설정이 그 폴더에 파일을 쓰는 곳에서는 서로 덮는다.
    빈 환경에서 시작한다 — 이 명령을 부른 쪽(AI 대화 · VS Code)의 환경이 섞이면 실행기의 일이 그 대화의 것으로 기록된다."""
    user = pwd.getpwuid(os.getuid())
    home = os.path.expanduser("~")
    shell = user.pw_shell if os.path.basename(user.pw_shell) in ("bash", "zsh") else "bash"
    base = {"HOME": home, "USER": user.pw_name, "LOGNAME": user.pw_name, "SHELL": user.pw_shell or "/bin/sh", "TERM": TERM, "PATH": "/usr/local/bin:/usr/bin:/bin"}
    base.update({k: os.environ[k] for k in ("LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TZ", "TMUX_TMPDIR") if k in os.environ})
    try:
        r = subprocess.run([shell, "-lic", "printf 'DEVTRACK-ENV\\0'; env -0"], env=base, cwd=home, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120, start_new_session=True)
        env = dict(os.fsdecode(x).split("=", 1) for x in r.stdout.split(b"DEVTRACK-ENV\0")[-1].split(b"\0") if b"=" in x)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DevTrackError("로그인 셸의 환경을 읽지 못했습니다: {}".format(e))
    if "PATH" not in env:
        raise DevTrackError("로그인 셸의 환경을 읽지 못했습니다 ({} -lic)".format(shell))
    for k in ("SHLVL", "PWD", "OLDPWD", "_"):
        env.pop(k, None)
    return dict(env, TERM=TERM)


def _screen(name):
    return tmux("capture-pane", "-p", "-S", "-200", "-t", "={}:".format(name)).stdout


def _launch(items):
    """세션을 켜고 잠시 지켜본다 → {이름: 실패한 까닭 (켜졌으면 None)}. 바로 끝난 것은 창을 닫는다 — 고친 뒤 start 를 다시 부르면 켜지게."""
    env, why = login_env(), {}
    tail = 'exec "${SHELL:-bash}" -l'
    for m in items:
        # 명령이 끝나거나 Ctrl-C 로 멈춰도 창은 남는다. 셸이 신호를 무시(trap '')하면 명령도 물려받으므로 빈 일(:)을 걸어 둔다
        line = "export TERM={}; trap : INT; {}\necho \"{} (종료 코드 $?)\"; trap - INT; {}".format(TERM, m["command"], ENDED, tail)
        r = tmux("new-session", "-d", "-s", m["name"], "-c", m["cwd"], "bash", "-c", line, env=env)
        why[m["name"]] = (r.stderr.strip() or "tmux 종료 코드 {}".format(r.returncode)) if r.returncode else None
        time.sleep(0.2)
    end = time.time() + float(os.environ.get(SETTLE_ENV) or SETTLE)
    while time.time() < end:
        time.sleep(0.2)
    alive = {x["name"] for x in sessions_here() if x["command"]}
    for name in [n for n in why if not why[n]]:
        seen = _screen(name)
        if ENDED in seen or name not in alive:
            said = [x for x in seen.split(ENDED)[0].splitlines() if x.strip()][-6:]
            why[name] = "\n".join(said) or "바로 끝남"
            tmux("kill-session", "-t", "=" + name)
    return why


def start(store, path, names=(), dry=False, note=lambda text: None):
    """메모에 있는데 어느 노드에서도 돌지 않는 것을 이 컴퓨터에서 켠다 → (결과, 글, 모두 돌고 있는가)."""
    memo, items = _memo_or_fail(path, names)
    live, found, notes = scan(store, memo_nodes(memo))
    rows, todo = [], []
    for m in items:
        x = live.get(m["name"])
        state = ("running" if x["command"] else "idle") if x else "off" if os.path.isdir(m["cwd"]) else "nodir"
        rows.append(dict(m, state=state, node=x and x["node"]))
        todo += [rows[-1]] if state == "off" else []
    if todo and not dry:
        note("{} 에서 세션 {}개를 켜는 중…".format(here(), len(todo)))
        why = _launch(todo)
        for r in todo:
            r.update(state="failed" if why[r["name"]] else "started", node=here(), error=why[r["name"]])
    say = {"running": "그대로  {name:<12} {node} 에서 이미 실행 중", "off": "켤 것   {name:<12} {command}   [{cwd}]", "started": "켰음    {name:<12} {command}",
           "idle": "건너뜀  {name:<12} {node} 에 같은 이름의 빈 창이 있음 — 그 창에서 직접: {command}",
           "nodir": "건너뜀  {name:<12} 폴더가 없음 (디스크가 아직 연결되지 않았을 수 있음): {cwd}", "failed": "실패    {name:<12} {command}\n        {error}"}
    lines = [say[r["state"]].format(**dict(r, error=(r.get("error") or "").replace("\n", "\n        "))) for r in rows]
    n = {s: sum(r["state"] == s for r in rows) for s in say}
    if n["started"] or n["failed"]:
        lines.append("{} 에서 {}개를 켰습니다{}. 화면 보기: tmux attach -t 이름 (나오기: Ctrl+b 뒤 d)".format(
            here(), n["started"], " · {}개 실패".format(n["failed"]) if n["failed"] else ""))
    broken, said = _broken(store, found, _watching(live) | _watching({r["name"]: r for r in rows if r["state"] == "started"}))
    return {"sessions": rows, "runs": broken}, "\n".join(lines + notes + said), dry or n["running"] + n["started"] == len(rows)


def check(path):
    """devtrack doctor 의 항목 — 이 컴퓨터만 본다 (ssh 없이)."""
    if not os.path.isdir("/proc/self") or not shutil.which("tmux"):
        return []
    title = "tmux 세션 메모"
    try:
        memo = {m["name"]: m for m in memo_sessions(read_memo(path))}
    except (DevTrackError, OSError, UnicodeError) as e:
        return [("warn", title, str(e), "{} 를 고치기".format(path))]
    if not memo:
        return [("info", title, "없음 — 메모해 두면 컴퓨터가 다시 시작된 뒤 한 번에 다시 켤 수 있음", "devtrack tmux save")]
    new = sorted({x["name"] for x in sessions_here() if x["command"] and not x["more"] and
                  (x["name"] not in memo or memo[x["name"]]["command"] != x["command"])})
    if new:
        return [("warn", title, "지금 도는 것과 다름: {}".format(", ".join(new)), "devtrack tmux save")]
    return [("ok", title, "{}개 — 다시 켜기: devtrack tmux start".format(len(memo)), None)]
