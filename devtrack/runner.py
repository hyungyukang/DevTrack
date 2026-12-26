"""devtrack watch 의 부품 (cli.cmd_watch · _watch_run 이 쓴다).

- Talk: 띄우는 CLI(claude · codex)의 다른 점 — 명령, 결과 읽기, 대화 기록이 늘었는지. 지시문은 늘 표준 입력으로 준다:
  명령줄 인자는 같은 컴퓨터의 다른 사용자가 볼 수 있고(ps · /proc), 128 KB 를 넘으면 실행되지 않는다.
- Unfinished: 끝내지 못한 실행의 기록. AI 를 띄우기 **전에** 적고 끝나면 지운다 — AI 가 실패하면 조금 뒤 이어서 다시 하고,
  실행기가 통째로 죽어도 다시 켜면 그 작업부터 이어 간다 (시작한 새 작업은 받은 편지함에서 빠지므로 이것이 없으면 사라진다).
- Reload: DevTrack 을 새로 고치면 쉬는 동안 스스로 다시 켠다.
"""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time

from . import models
from .store import TaskMissing, agent_key, dedication, normalize_task_id, pid_alive, _pid_started, _safe_name

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RETRY_AFTER = (60, 300, 900)  # 초: 실패한 실행을 다시 하기까지 (차례로). 다 써도 안 되면 멈추고 알린다
NO_RETRY = -2                 # _watch_run 의 결과: 다시 해도 같은 실패 (모델이 없음 등)


def _tail(path, size=2000):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            return fh.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


class Talk(object):
    def __init__(self, kind, exe, roots, cwd, extra, model, effort, tmpdir, network=True, has_flag=None):
        self.kind, self.exe, self.roots, self.cwd, self.extra = kind, exe, roots, cwd, list(extra)
        self.model, self.effort, self.network, self.has_flag = model, effort, network, has_flag
        self.last = os.path.join(tmpdir, "last-message.txt")   # codex -o · claude 의 표준 출력
        self.events = os.path.join(tmpdir, "events.jsonl")
        self.errors = os.path.join(tmpdir, "stderr.txt")
        self.out = self.last if kind == "claude" else self.events

    def history(self, session):
        """이 대화의 기록 파일 (없으면 None)."""
        return (models.claude_transcript if self.kind == "claude" else models.codex_transcript)(session) if session else None

    def size(self, session):
        try:
            return os.path.getsize(self.history(session) or "")
        except OSError:
            return 0

    def command(self, session, cont):
        """session: 대화 ID (codex 의 새 대화는 None). cont: 있던 대화를 이어 가는지."""
        return self._claude(session, cont) if self.kind == "claude" else self._codex(session if cont else None)

    def _claude(self, session, cont):
        c = [self.exe, "-p", "--output-format", "json"] + (["--resume", session] if cont else ["--session-id", session])
        if not self.has_flag(self.extra, "--permission-mode", "--dangerously-skip-permissions"):
            c += ["--permission-mode", "auto"]  # 대화창이 없어 허락을 물을 수 없다
        c += self.extra
        if self.model:
            c += ["--model", self.model]
        if self.effort:
            c += ["--effort", self.effort]
        return c + ["--add-dir"] + self.roots

    def _codex(self, session):
        # exec resume 은 --sandbox · -C · --add-dir 를 받지 않으므로 같은 설정을 -c 로 넘기고, 실행 폴더는 프로세스의 폴더(cwd)로 정한다
        if session:
            # -c 의 writable_roots 는 config.toml 의 목록을 덮어쓰므로, 앞 차례에 쓰던 목록(config 의 폴더 + --add-dir)을 함께 넘긴다
            sandbox = models.codex_turn_context(session).get("sandbox_policy")
            prev = sandbox.get("writable_roots") if isinstance(sandbox, dict) else None
            keep = list(self.roots) + [r for r in prev or [] if isinstance(r, str) and r and r not in self.roots]
            c = [self.exe, "exec", "resume", "--json", "--skip-git-repo-check", "-c", 'sandbox_mode="workspace-write"',
                 "-c", "sandbox_workspace_write.writable_roots=[{}]".format(", ".join(json.dumps(r) for r in keep))]
        else:
            c = [self.exe, "exec", "--json", "--sandbox", "workspace-write", "--skip-git-repo-check", "-C", self.cwd]
            for r in self.roots:
                c += ["--add-dir", r]
        if self.network:  # 대화창이 없어 허락을 물을 수 없으므로 gh · git push 에 필요한 인터넷을 미리 허용
            c += ["-c", "sandbox_workspace_write.network_access=true"]
        c += ["-o", self.last] + self.extra
        if self.model:
            c += ["-m", self.model]
        if self.effort:
            c += ["-c", 'model_reasoning_effort="{}"'.format(self.effort)]
        return c + ([session] if session else []) + ["-"]

    def clear(self):
        """앞 실행의 출력을 지운다 — 다음 실행이 출력을 남기지 못하고 죽으면 앞의 것을 그 결과로 읽는다."""
        for p in (self.last, self.events, self.errors):
            try:
                os.unlink(p)
            except OSError:
                pass

    def thread(self):
        """codex 이벤트에서 대화 ID (thread.started 의 thread_id). 아직 없으면 None."""
        for ev in self._read_events(b"thread_id", b"session_id"):
            tid = ev.get("thread_id") or ev.get("session_id")
            if isinstance(tid, str) and tid:
                return tid
        return None

    def _read_events(self, *words):
        try:
            with open(self.events, "rb") as fh:
                for raw in fh:
                    if any(w in raw for w in words):
                        try:
                            ev = json.loads(raw.decode("utf-8", "replace"))
                        except ValueError:
                            continue
                        if isinstance(ev, dict):
                            yield ev
        except OSError:
            return

    def result(self, rc):
        """끝난 실행 → {"text": AI 의 마지막 말, "session": 대화 ID, "rc", "error": 실패했으면 까닭 (모르면 "")}."""
        text, session, bad = "", None, False
        try:
            with open(self.last, encoding="utf-8", errors="replace") as fh:
                text = fh.read().strip()
        except OSError:
            pass
        if self.kind == "claude":
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict):
                text, session, bad = (data.get("result") or "").strip(), data.get("session_id"), bool(data.get("is_error"))
        else:
            session = self.thread()
        if rc == 0 and bad:
            rc = 1
        error = ""
        if rc:
            if self.kind == "codex":
                for ev in self._read_events(b'"error"', b"turn.failed"):
                    if ev.get("type") in ("error", "turn.failed"):
                        e = ev.get("error") if isinstance(ev.get("error"), dict) else ev
                        error = str(e.get("message") or error)
            else:
                error = text
            error = "\n\n".join(x for x in (error, _tail(self.errors)) if x)
        return {"text": text, "session": session, "rc": rc, "error": error}


def _absent(path):
    """파일이 정말 없는가 — 폴더 목록에도 없어야 한다. NFS 가 잠깐 답하지 않아 열리지 않는 것을 '없음' 으로 보면 다음 저장이 있던 기록을 덮는다."""
    d = os.path.dirname(path)
    try:
        return os.path.basename(path) not in os.listdir(d)
    except FileNotFoundError:
        return _absent(d)


class Unfinished(object):
    """이 실행기가 맡은 작업 가운데 끝내지 못한 실행: {작업: {items, n(이어서 실패한 수), at(다시 할 때 — None 이면 지금 도는 중), why, pid …}}.
    시작한 지시는 받은 편지함에서 빠지므로 이 기록이 사라지면 그 작업은 다시 깨어나지 않는다. 그래서 기록 · 작업을 잠깐 읽지 못한 것은 오류로 올리거나
    다음 차례로 미루고, 지우는 것은 끝냈을 때 · 작업이 삭제된 것이 확실할 때 · 담당이 바뀌었을 때뿐이다."""

    def __init__(self, store, agent, only=None):
        self.store, self.agent, self.only = store, agent, only
        self.path = os.path.join(store.root, ".agent", "watch-unfinished-{}.json".format(_safe_name(agent)))
        self.waits = RETRY_AFTER
        self._over = set()     # 끝냈는데 아직 지우지 못한 것 (기록 폴더에 잠깐 쓸 수 없음)
        self._revive = set()   # 지난 실행기가 남긴 것 — 처음부터 다시 셀 것 (True: 아직 읽지 못해 모름)
        if os.environ.get("DEVTRACK_RETRY_AFTER"):  # 시험용: 쉼표로 나눈 초
            self.waits = tuple(float(x) for x in os.environ["DEVTRACK_RETRY_AFTER"].split(","))

    def _all(self, held=False):
        """기록 전부. 읽지 못하면 OSError — 빈 것으로 보고 덮어쓰지 않게. 내용이 깨졌으면 .bad 로 옮겨 두고 새로 시작한다. held: 기록 잠금을 이미 쥐고 있음."""
        def read():
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except FileNotFoundError:
                if _absent(self.path):
                    return {}
                raise
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            return data
        try:
            return read()
        except ValueError:
            pass
        with contextlib.nullcontext() if held else self.store.locked():
            try:
                return read()
            except ValueError as e:
                os.replace(self.path, self.path + ".bad")
                sys.stderr.write("[devtrack] 끝내지 못한 실행의 기록이 깨져 {}.bad 로 옮겼습니다: {}\n".format(self.path, e))
                return {}

    def _set(self, tid, info):
        with self.store.locked():
            data = self._all(held=True)
            if info is None and tid not in data:
                return
            data.pop(tid, None)
            if info is not None:
                data[tid] = info
            self.store._write_json(self.path, data, mode=0o600)

    def _read(self):
        """남은 기록 (끝낸 것은 빼고). 다시 켠 뒤 처음 읽으면, 그때 있던 것이 지난 실행기가 남긴 것이다."""
        data = self._all()
        if self._revive is True:
            self._revive = set(data)
        return {tid: i for tid, i in data.items() if tid not in self._over}

    def _current(self, tid, info):
        """지난 실행기가 남긴 것이면 바로 다시 할 것으로 바꿔서. 실행기만 죽고 남은 AI 는 멈춘다 — 그대로 두면 한 작업을 둘이 한다."""
        if tid not in self._revive:
            return info
        pid = info.get("pid")
        if pid and info.get("host") == socket.gethostname() and pid_alive(pid) and info.get("started") == _pid_started(pid):
            end_group(pid)
        info = dict(info, n=0, at=0, stopped=False, pid=None, why=info.get("why") or "실행기가 꺼짐")
        self._set(tid, info)
        self._revive.discard(tid)
        return info

    def mine(self):
        """내가 맡을 것만 — 전용 실행기는 그 작업, 보통 실행기는 전용이 아닌 작업. 담당이 바뀌었거나 삭제된 것은 지운다."""
        out = {}
        for tid, info in self._read().items():
            try:
                t = self.store.load(tid)
            except TaskMissing as e:
                if e.deleted:
                    self._set(tid, None)
                continue
            except (OSError, ValueError):  # 잠깐 읽지 못함 — 다음 확인 때
                continue
            if agent_key(t.get("agent")) != agent_key(self.agent):
                self._set(tid, None)
            elif tid == self.only if self.only else not dedication(t):
                out[tid] = self._current(tid, info)
        return out

    def get(self, tid):
        tid = normalize_task_id(tid)
        info = self._read().get(tid)
        return self._current(tid, info) if info else {}

    def begin(self, tid, items, n):
        self._set(tid, {"items": items, "n": n, "at": None, "why": "", "host": socket.gethostname()})
        self._over.discard(tid)

    def child(self, tid, pid):
        try:
            info = self.get(tid)
            if info:
                self._set(tid, dict(info, pid=pid, started=_pid_started(pid)))
        except (OSError, ValueError) as e:  # 띄운 AI 를 이것 때문에 멈추지 않는다 (실행기가 갑자기 죽었을 때 남은 AI 를 찾지 못할 뿐)
            sys.stderr.write("[devtrack] 띄운 AI 의 번호를 적지 못했습니다: {}\n".format(e))

    def failed(self, tid, why, retry=True):
        info = self.get(tid)
        n = info.get("n") or 0
        wait = self.waits[n] if retry and n < len(self.waits) else None
        info.update(n=n + 1, at=time.time() + wait if wait is not None else 0, why=why, stopped=wait is None)
        info.pop("pid", None)
        self._set(tid, info)

    def after(self, n, once=False, retry=True):
        """n 번 이어서 실패한 실행이 또 실패하면 어떻게 되는지 (기록에 남길 말)."""
        if not retry:
            return "다시 해도 같으므로 멈춥니다. 고친 뒤 메시지를 보내거나 실행기를 다시 켜면 이어서 합니다"
        if once:
            return "실행기를 다시 켜면 이어서 합니다"
        if n < len(self.waits):
            w = self.waits[n]
            return "{} 뒤 이어서 다시 합니다 ({}/{})".format("{}분".format(int(w // 60)) if w >= 60 else "{:g}초".format(w), n + 1, len(self.waits))
        return "{}번 다시 해도 안 되어 멈춥니다. 메시지를 보내거나 실행기를 다시 켜면 이어서 합니다".format(len(self.waits))

    def clear(self, tid):
        """끝냄. 지금 지우지 못하면 지울 것으로 기억해 두고 다시 한다 — 오류로 올리면 끝낸 일을 또 한다."""
        self._over.add(tid)
        self._forget()

    def _forget(self):
        for tid in sorted(self._over):
            try:
                self._set(tid, None)
            except (OSError, ValueError):
                return
            self._over.discard(tid)

    def next_at(self):
        """가장 먼저 다시 할 때 (없으면 None)."""
        self._forget()
        at = [i.get("at") or 0 for i in self.mine().values() if not i.get("stopped")] if os.path.exists(self.path) else []
        return min(at) if at else None

    def due(self):
        return [tid for tid, i in self.mine().items() if not i.get("stopped") and (i.get("at") or 0) <= time.time()]

    def restart(self):
        """실행기를 켤 때: 지난번에 끝내지 못한 것을 모두 바로 다시 할 것으로 (지금 읽지 못한 것은 읽히는 대로 — _current)."""
        self._revive = True
        try:
            self.mine()
        except (OSError, ValueError):
            pass

    def items(self, tid, pending):
        """이번에 줄 입력: 받은 편지함의 것 + 앞선 실행이 받았지만 끝내지 못한 것 (시작한 새 작업 · 처리됨으로 표시한 메시지는 편지함에서 빠져 있다)."""
        info = self.get(tid)
        if not info:
            return pending
        try:
            t = self.store.load(tid)
        except TaskMissing as e:
            if e.deleted:
                return []
            raise  # 잠깐 보이지 않는 것일 수 있다 — 빈 것으로 답하면 부른 쪽이 기록을 지운다
        if t.get("status") not in ("queued", "in_progress", "changes_requested"):
            return pending  # 끝냈거나 사용자의 결정을 기다림 — 이어서 할 것이 없다
        have = {self.store.inbox_key(it) for it in pending}
        return [it for it in info.get("items") or [] if self.store.inbox_key(it) not in have] + pending


def end_group(pid, grace=10):
    """실행기가 띄웠던 AI(프로세스 묶음의 대표)를 멈춘다."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        try:
            os.killpg(pid, sig)
        except OSError:
            return
        end = time.time() + wait
        while time.time() < end and pid_alive(pid):
            time.sleep(0.1)


class NewCode(Exception):
    """DevTrack 코드가 바뀜 — cmd_watch 가 정리한 뒤 같은 명령으로 다시 켠다."""


class Reload(object):
    EVERY, SETTLE = 60, 120  # 초: 확인 간격 · 마지막으로 고친 뒤 이만큼 조용해야 (고치는 도중의 코드로 켜지 않게)

    def __init__(self):
        quick = os.environ.get("DEVTRACK_RELOAD_AFTER")  # 시험용
        if quick:
            self.EVERY = self.SETTLE = float(quick)
        self.first = self.bad = self.stamp()
        self.next = time.time() + self.EVERY

    @staticmethod
    def stamp():
        d = os.path.join(REPO_ROOT, "devtrack")
        try:
            names = [os.path.join(d, n) for n in os.listdir(d) if n.endswith(".py")] + [os.path.join(REPO_ROOT, "bin", "devtrack")]
            return max(os.path.getmtime(p) for p in names)
        except (OSError, ValueError):
            return None

    def maybe(self):
        """쉬는 동안 부른다. 코드가 바뀌었고 실행되면 NewCode."""
        if time.time() < self.next:
            return
        self.next = time.time() + self.EVERY
        now = self.stamp()
        if now is None or now == self.first or now == self.bad or time.time() - now < self.SETTLE:
            return
        try:
            ok = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "bin", "devtrack"), "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            raise NewCode()
        self.bad = now  # 이 코드는 켜지지 않는다 — 다시 바뀔 때까지 지금 것으로 계속

    @staticmethod
    def go():
        os.environ["DEVTRACK_WATCH_RELOADED"] = "1"
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, os.path.join(REPO_ROOT, "bin", "devtrack")] + sys.argv[1:])


def stop_on_signals():
    """SIGTERM · SIGHUP(터미널 · tmux 닫힘)도 Ctrl+C 처럼 정리하고 끝낸다 — 안 그러면 띄운 AI 가 혼자 남는다. nohup 은 그대로 둔다."""
    def stop(sig, frame):
        if sig == signal.SIGHUP:  # 닫힌 터미널에 쓰면 오류로 정리가 끊긴다
            null = os.open(os.devnull, os.O_WRONLY)
            for fd in (1, 2):
                if os.isatty(fd):
                    os.dup2(null, fd)
        raise KeyboardInterrupt
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            if signal.getsignal(sig) != signal.SIG_IGN:
                signal.signal(sig, stop)
        except ValueError:  # 주 스레드가 아님 (시험)
            return


class PidFile(object):
    """같은 AI 의 실행기가 둘 켜지지 않게. 내용: PID · 컴퓨터 · 시작한 때 (예전 것은 PID 만)."""

    def __init__(self, store, agent, only):
        self.store, self.agent, self.only = store, agent, only
        self.path = os.path.join(store.root, ".agent", "watch-{}{}.pid".format(_safe_name(agent), "-" + only if only else ""))

    def other(self):
        """이미 켜진 실행기 → 'PID 123' 처럼, 없으면 None."""
        try:
            with open(self.path) as fh:
                pid, host, started = (fh.read().split("\n") + ["", ""])[:3]
            pid = int(pid or 0)
        except (OSError, ValueError):
            pid, host, started = 0, "", ""
        here = socket.gethostname()
        if pid and pid != os.getpid() and host in ("", here) and pid_alive(pid):
            # 번호를 다른 프로그램이 다시 쓰는 경우(재부팅 뒤)를 가린다
            if str(_pid_started(pid)) == started if started else self._is_watch(pid):
                return "PID {}".format(pid)
        for x in self.store.listeners(seen=False, with_host=True):  # 다른 로그인 노드 — 최근까지 살아 있다고 적은 것
            if (x.get("kind") == "watch" and agent_key(x.get("agent")) == agent_key(self.agent) and (x.get("task") or None) == self.only
                    and x.get("host") not in (None, here)):
                return "{} 에서".format(x["host"])
        return None

    @staticmethod
    def _is_watch(pid):
        try:
            with open("/proc/{}/cmdline".format(pid), "rb") as fh:
                return b"watch" in fh.read()
        except OSError:
            return True

    def write(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as fh:
            fh.write("{}\n{}\n{}".format(os.getpid(), socket.gethostname(), _pid_started(os.getpid())))

    def remove(self):
        try:
            with open(self.path) as fh:
                if fh.read().split("\n")[0].strip() == str(os.getpid()):
                    os.remove(self.path)
        except OSError:
            pass
