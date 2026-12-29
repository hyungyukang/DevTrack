"""devtrack 명령행 도구 — AI 에이전트가 진행상황을 기록하고, 승인 결과를 받아 처리한다.

생성 명령(new / issue / artifact / review / request)은 표준출력에 새 ID 만 출력하므로
``TID=$(devtrack new "...")`` 처럼 셸에서 바로 받아 쓸 수 있다.
"""

import argparse
import contextlib
import collections
import datetime as _dt
import errno
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid

from . import DevTrackError, __version__, access, aicli, ask as _ask, cards, gitops, lang as _lang, mailbox, models, muse, record, routing, runner as _runner, runs, usage
from .aicli import SESSION_ENV, find_claude, find_codex, find_muse, terminate as _terminate
from .store import (
    APPROVAL_KINDS, DOC_KINDS, DOC_VERDICT_LABEL, LOG_KINDS, PRIORITIES, SEVERITIES, STATUSES, TASK_TYPES, TYPE_SKILLS, USER,
    REVIEW_ROUNDS_DEFAULT, REVIEW_ROUNDS_MAX, RUNNER_STARTS, Store, agent_key, is_unassigned, normalize_item_id,
    normalize_task_id, RunStopped, TaskMissing, before_done, run_stopped, same_dir, stop_mark, stop_state,
    NOTE_SOFT, NOTE_STALE, dedicated_launch, dedicated_runner, dedication, session_key,
    pid_alive,
    now as now_iso, _choice_labels,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_ROOT = os.path.join(REPO_ROOT, "web")


# ---------------------------------------------------------------------------- 기록 위치 · 설정 파일
# 기록 폴더 · 웹 공개 폴더는 --data > 환경 변수 > 설정 파일 > 기본값 순서로 정한다. 환경 변수는 그것을 정한 셸에서 켠
# 프로세스에만 있으므로, 먼저 켠 serve · watch, 다른 터미널 · tmux, VS Code 의 AI · 훅은 모를 수 있다 — 설정 파일은 모두에 적용된다
CONFIG_KEYS = {"data": ("DEVTRACK_DATA", "기록 폴더"), "publish": ("DEVTRACK_PUBLISH_DIR", "웹 공개 폴더")}
SRC_CONFIG = "설정 파일"
SRC_DEFAULT = "기본값"


def config_path():
    """설정 파일: $XDG_CONFIG_HOME/devtrack/config.json (기본 ~/.config/devtrack/config.json)."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "devtrack", "config.json")


def load_config():
    try:
        with open(config_path(), encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _save_config(cfg):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _repo_data():
    return os.path.join(REPO_ROOT, "data")


def _real(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def data_location(explicit=None):
    """기록 폴더와 그것을 정한 곳: (경로, '--data' · '$DEVTRACK_DATA' · '설정 파일' · '기본값')."""
    if explicit:
        return explicit, "--data"
    if os.environ.get("DEVTRACK_DATA"):
        return os.environ["DEVTRACK_DATA"], "$DEVTRACK_DATA"
    saved = load_config().get("data")
    if saved:
        return saved, SRC_CONFIG
    return _repo_data(), SRC_DEFAULT


def default_data_dir():
    return data_location()[0]


def publish_location(data_root):
    """웹 공개 폴더와 정한 곳 ((None, None) = 없음). 설정 파일의 값은 설정한 기록 폴더(없으면 기본 폴더)를 쓸 때만
    — --data 로 연 예시 · 시험 기록이 실제 공개 폴더로 나가지 않게."""
    if os.environ.get("DEVTRACK_PUBLISH_DIR"):
        return os.environ["DEVTRACK_PUBLISH_DIR"], "$DEVTRACK_PUBLISH_DIR"
    cfg = load_config()
    if cfg.get("publish") and _real(data_root) == _real(cfg.get("data") or _repo_data()):
        return cfg["publish"], SRC_CONFIG
    return None, None


def _store_summary(root):
    """기록 폴더의 작업 수 · 마지막 기록 시각. 작업이 없으면 None."""
    tasks = os.path.join(root, "tasks")
    try:
        names = [n for n in os.listdir(tasks) if re.match(r"^T-\d{4,}$", n)]
    except OSError:
        return None
    times = []
    for n in names:
        try:
            times.append(os.path.getmtime(os.path.join(tasks, n, "task.json")))
        except OSError:
            pass
    return {"tasks": len(times), "updated": max(times)} if times else None


def other_data_dirs(root):
    """지금 쓰는 곳 말고 작업이 있는 기록 폴더 — 환경 변수 · 설정 파일 · 기본값이 가리키는 곳 중에서.
    [{"path", "source", "tasks", "updated"}]"""
    seen = {_real(root)}
    out = []
    for path, src in ((os.environ.get("DEVTRACK_DATA"), "$DEVTRACK_DATA"), (load_config().get("data"), SRC_CONFIG),
                      (_repo_data(), SRC_DEFAULT)):
        if not path or _real(path) in seen:
            continue
        seen.add(_real(path))
        info = _store_summary(_real(path))
        if info:
            out.append(dict(info, path=_real(path), source=src))
    return out


def _clock(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _other_lines(others):
    return ["    {} ({}) — 작업 {}개, 마지막 기록 {}".format(o["path"], o["source"], o["tasks"], _clock(o["updated"]))
            for o in others]


def _warn_other_data(store, args):
    """다른 기록 폴더에도 작업이 있으면 알린다 — 기록 폴더를 모르는 프로세스가 따로 쓰고 있을 수 있다.
    --data 로 일부러 고른 폴더(예시 · 시험)에서는 알리지 않는다."""
    if getattr(args, "data_from", None) == "--data":
        return
    try:
        others = other_data_dirs(store.root)
    except OSError:
        return
    if not others:
        return
    _info("⚠ 다른 기록 폴더에도 작업이 있습니다 (지금 쓰는 곳: {} — {})".format(store.root, args.data_from))
    for line in _other_lines(others):
        _info(line)
    _info("  기록 폴더를 모르는 프로세스가 따로 쓰고 있을 수 있습니다 — devtrack config 로 확인하세요")


def _text(value, file_value):
    if file_value:
        if file_value == "-":
            return sys.stdin.read()
        with open(os.path.expanduser(file_value), encoding="utf-8") as fh:
            return fh.read()
    return value


def _out(args, obj, text=None):
    if args.json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    elif text is not None:
        print(text)


def _info(msg):
    sys.stderr.write(msg + "\n")


# ---------------------------------------------------------------------------- 명령 구현
def cmd_init(store, args):
    store.ensure()
    _out(args, {"data": store.root}, "데이터 디렉토리 준비 완료: {} ({})".format(store.root, args.data_from))
    sys.stdout.flush()
    _warn_other_data(store, args)


def _config_show(store, args):
    cfg = load_config()
    pub, pub_from = publish_location(store.root)
    others = other_data_dirs(store.root)
    obj = {"data": {"path": store.root, "source": args.data_from},
           "publish": {"path": pub and os.path.abspath(os.path.expanduser(pub)), "source": pub_from},
           "config": config_path(), "saved": cfg, "others": others}
    if args.json:
        return _out(args, obj)
    lines = ["기록 폴더:    {} ({})".format(store.root, args.data_from),
             "웹 공개 폴더: {}".format("{} ({})".format(obj["publish"]["path"], pub_from) if pub else "없음"),
             "설정 파일:    {}{}".format(config_path(), "" if os.path.exists(config_path()) else " (아직 없음)")]
    for key, (env, label) in sorted(CONFIG_KEYS.items()):
        if os.environ.get(env) and cfg.get(key) and _real(os.environ[env]) != _real(cfg[key]):
            lines.append("⚠ 이 셸의 ${} 가 설정 파일의 {}({})보다 먼저 쓰입니다 — 이 변수가 없는 프로세스는 설정 파일 쪽을 "
                         "씁니다. 셸 설정(~/.bashrc 등)에서 그 줄을 지우거나 같은 경로로 맞추세요".format(env, label, cfg[key]))
    if others:
        lines.append("⚠ 다른 기록 폴더에도 작업이 있습니다:")
        lines += _other_lines(others)
        lines.append("  기록 폴더를 모르는 프로세스(먼저 켠 serve · watch, 다른 터미널 · tmux, VS Code 의 AI · 훅 등)가 "
                     "따로 쓴 기록일 수 있습니다.")
        lines.append("  내용 보기: devtrack --data <그 폴더> list")
    if args.data_from not in (SRC_CONFIG, "--data") and not cfg.get("data") and (
            others or args.data_from == "$DEVTRACK_DATA"):
        lines.append("모든 프로세스가 같은 곳을 쓰게 하려면: devtrack config data {}".format(shlex.quote(store.root)))
    print("\n".join(lines))


def cmd_config(store, args):
    if not args.key:
        if args.value or args.unset:
            raise DevTrackError("정할 항목을 쓰세요: devtrack config data <폴더>   ·   devtrack config publish <폴더>")
        return _config_show(store, args)
    env, label = CONFIG_KEYS[args.key]
    cfg = load_config()
    if args.unset:
        if args.value:
            raise DevTrackError("--unset 과 값은 함께 쓸 수 없습니다")
        had = cfg.pop(args.key, None)
        _save_config(cfg)
        return _out(args, {"key": args.key, "value": None, "config": config_path()},
                    "{} 설정을 지웠습니다{}".format(label, "" if had else " (원래 없었음)"))
    if not args.value:
        return _out(args, {"key": args.key, "value": cfg.get(args.key), "config": config_path()},
                    cfg.get(args.key) or "(설정 없음)")
    path = os.path.abspath(os.path.expanduser(args.value))
    if args.key == "data":
        if os.path.exists(path) and not os.path.isdir(path):
            raise DevTrackError("폴더가 아닙니다: {}".format(path))
        Store(path).ensure()
    cfg[args.key] = path
    _save_config(cfg)
    _out(args, {"key": args.key, "value": path, "config": config_path()},
         "{} = {} (저장: {})".format(label, path, config_path()))
    sys.stdout.flush()
    if not args.json:
        if os.environ.get(env) and _real(os.environ[env]) != _real(path):
            _info("⚠ 이 셸의 ${}({}) 가 이 설정보다 먼저 쓰입니다 — 셸 설정(~/.bashrc 등)에서 그 줄을 지우거나 같은 경로로 "
                  "맞추세요".format(env, os.environ[env]))
        if args.key == "data":
            others = [o for o in other_data_dirs(path) if o["source"] != SRC_CONFIG]
            if others:
                _info("다른 기록 폴더에도 작업이 있습니다 — 필요하면 옮기세요:")
                for line in _other_lines(others):
                    _info(line)
        _info("이미 켜 둔 devtrack serve · watch · 대기 모드는 다시 켜야 새 위치를 씁니다")


def cmd_doctor(store, args):
    """설치 · 실행 상태 점검 (읽기만). 지금 문제(✗)가 있으면 종료 코드 1."""
    from . import doctor
    rows = doctor.check(store, args.data_from, [o for o in other_data_dirs(args.data) if o["source"] != SRC_CONFIG], REPO_ROOT, publish_location(args.data)[0], sessions_path())
    _out(args, [dict(zip(("state", "title", "text", "fix"), r)) for r in rows], doctor.text(rows))
    return int(any(r[0] == "bad" for r in rows))


def sessions_path():
    """tmux 세션 메모 — 기록 폴더가 아니라 설정 파일 옆 (웹에 공개되지 않고, 홈은 로그인 노드들이 함께 본다)."""
    return os.path.join(os.path.dirname(config_path()), "sessions.txt")


def cmd_tmux(store, args):
    """tmux 세션 메모 · 다시 켜기. start 는 하나라도 돌지 않으면 종료 코드 1."""
    from . import tmux
    if args.scan:  # 다른 노드가 ssh 로 부름
        print(tmux.scan_text())
        return 0
    if args.names and args.action != "start" or args.dry_run and args.action != "start" or (args.drop or args.nodes) and args.action != "save":
        raise DevTrackError("이름 · -n 은 devtrack tmux start 와, --drop · --nodes 는 devtrack tmux save 와 함께 씁니다")
    tmux.need_tmux()
    ok = True
    if args.action == "save":
        obj, text = tmux.save(store, sessions_path(), nodes=args.nodes, drop=args.drop)
    elif args.action == "start":
        obj, text, ok = tmux.start(store, sessions_path(), args.names, args.dry_run, _info)
    else:
        obj, text = tmux.status(store, sessions_path())
    _out(args, obj, text)
    return int(not ok)


def cmd_new(store, args):
    queued = args.queued
    bind = None
    if args.dedicated and not queued:  # AI 가 만들어 바로 진행 — 이 대화가 전용으로 맡는다
        bind = _session_key()
        other = store.session_dedication(bind)
        if other:
            raise DevTrackError("이 대화는 이미 {} ({}) 전용입니다 — 새 작업은 다른 대화에서 만드세요".format(other["id"], other["title"]))
    elif not queued and not os.environ.get("DEVTRACK_TASK"):
        mine = _my_dedication(store)
        if mine:  # 만들어도 이 대화는 그 작업에 기록할 수 없다 (_guard_dedicated)
            raise DevTrackError("이 대화는 {} ({}) 전용입니다 — 여기서 새 작업을 바로 시작할 수 없습니다. 다른 대화에 맡기려면 --queued 를 붙이세요".format(
                mine["id"], mine["title"]))
    t = store.create_task(
        args.title,
        instruction=_text(args.instruction, args.instruction_file) or "",
        type=args.type, agent=args.agent or args.author, repo=args.repo, branch=args.branch,
        repo_url=args.url, tags=args.tag, priority=args.priority,
        status="queued" if queued else "in_progress", created_by=USER if queued else None, plan=args.plan,
        related=args.related, model=args.model, effort=args.effort, lang=args.lang,
        review={"reviewer": args.review_by, "rounds": args.review_rounds, "model": args.review_model,
                "effort": args.review_effort, "doc": args.review_doc, "venue": args.review_venue}
        if args.review_by else None,
        dedicated=args.dedicated, orchestrate=args.orchestrate,
    )
    if not queued:  # AI 가 스스로 만들어 진행하는 작업 — 이 세션이 맡은 작업으로 적어 둔다
        _note_session(store, t["id"])
    if bind:
        t = store.set_dedicated(t["id"], key=bind, agent=args.author, author=args.author)
    _info("새 작업 생성: {} — {}".format(t["id"], t["title"]))
    if bind:
        _info(DEDICATED_HINT.format(t["id"]))
    elif args.dedicated:
        _info("→ 전용 대화로 진행: " + _dedicated_how(t["id"], t.get("agent")))
    if args.orchestrate and not queued:
        _info(_orchestrate_line(t["id"]))
    _out(args, t, t["id"])


def _orchestrate_line(tid):
    """감독 모드 작업의 AI 에게: 감독 규칙을 읽고 진행 (inbox · start · show)."""
    return "→ 감독 모드: /orchestrate {} 스킬로 진행 (스킬이 없으면 devtrack rules orchestrate 를 읽고 그대로)".format(tid)


def _check_model(store, tid, args):
    """모델 · 강도가 지정된 작업을 다른 모델의 세션이 시작하지 않게 한다 (세션 모델을 모르면 알리기만)."""
    t = store.load(tid)
    want = models.spec_label(*models.task_spec(t))
    if not want or getattr(args, "any_model", False):
        return
    have = models.session_model()
    ok = models.spec_matches(t, *have)
    if ok is False:
        raise DevTrackError(
            "{0} 은(는) {1} 로 지정된 작업입니다 — 이 세션({2})에서는 시작하지 않습니다. 지정한 모델의 세션이나 "
            "devtrack watch 가 처리합니다. 이 세션에서 하려면 사용자가 /model · /effort 로 맞추거나 지정을 바꿔야 합니다 "
            "(devtrack model {0} …). 사용자가 그래도 이 세션에서 하라고 하면 --any-model".format(
                t["id"], want, models.spec_label(*have) or "모델 알 수 없음"))
    if ok is None:
        _info("참고: {} 은(는) {} 로 지정된 작업입니다 — 이 세션의 모델 · 강도를 확인하지 못했습니다. "
              "지정과 다르면 진행하지 마세요".format(t["id"], want))


def _lang_line(t):
    """영어 작업이면 AI 에게: 기록 · 결과물을 영어로 (작업 지시의 언어)."""
    if _lang.task_lang(t) == "en":
        return "→ 작업 언어: 영어 — 단계 · 기록 · 문제 · 결과물 · 리포트 · 승인 요청 · 인계 메모를 영어로 씁니다 (작업 지시의 언어)"
    return None


def cmd_start(store, args):
    _check_model(store, args.task, args)
    key = _bind_key(store, args, store.load(args.task))
    t = store.update_task(args.task, status="in_progress", step=args.step, author=args.author,
                          claim=args.author, take=args.take)
    if key:
        t = store.set_dedicated(t["id"], key=key, agent=args.author, take=True, author=args.author)
    _out(args, t, "{} 진행 중{}".format(t["id"], " (전용 대화)" if key else ""))
    sys.stdout.flush()
    if not args.json:
        if key:
            _info(DEDICATED_HINT.format(t["id"]))
            others = _other_session_tasks(store, t["id"])
            if others:
                _info("  이 대화가 진행하던 다른 작업: {} — 다른 대화에서 이어 가도록 사용자에게 알려 주세요".format(
                    ", ".join("{} {}".format(o["id"], o["title"]) for o in others)))
        if _lang_line(t):
            _info(_lang_line(t))
        if t.get("orchestrate"):
            _info(_orchestrate_line(t["id"]))
        for line in _related_note_lines(store, t):
            _info(line)


def cmd_dedicate(store, args):
    """전용 대화: 보기 · 이 대화로 묶기 · 사용자가 전용으로 정하기 · 풀기."""
    if not args.task:
        mine = _my_dedication(store)
        rows = []
        for t in store.all_tasks():
            d = dedication(t)
            if not d:
                continue
            who = "{} 의 대화{}".format(d.get("agent") or "AI", " (이 대화)" if d.get("key") == _session_key() else "") \
                if d.get("key") else "맡을 대화 기다리는 중"
            rows.append({"id": t["id"], "title": t["title"], "status": t["status"], "agent": t.get("agent"),
                         "dedicated": "session" if d.get("key") else "wanted", "who": who})
        lines = ["이 대화: {}".format("{} ({}) 전용".format(mine["id"], mine["title"]) if mine else
                                     "전용 아님 (담당 AI 의 모든 작업을 받음)" if _session_id() else "대화를 알 수 없음")]
        lines += ["{}  {}  {} — {}".format(r["id"], STATUSES.get(r["status"], r["status"]), r["title"], r["who"]) for r in rows] \
            or ["전용 대화로 정한 작업이 없습니다"]
        _out(args, {"mine": mine["id"] if mine else None, "tasks": rows}, "\n".join(lines))
        return
    if args.off:
        t = store.set_dedicated(args.task, on=False, author=USER if args.by_user else args.author)
        _out(args, t, "{} 전용 대화 해제 — 담당 AI({}) 의 어느 대화 · 실행기든 받습니다".format(t["id"], t.get("agent") or "누구나"))
        return
    if args.by_user:
        t = store.set_dedicated(args.task, author=USER)
        _out(args, t, "{} 전용 대화로 진행 — {}".format(t["id"], _dedicated_how(t["id"], t.get("agent")))
             if not (dedication(t) or {}).get("key") else "{} 전용 대화 — 이미 {} 의 대화가 맡고 있습니다".format(
                 t["id"], dedication(t).get("agent") or "AI"))
        return
    key = _session_key()
    if not key:
        raise DevTrackError("이 대화를 알 수 없어 전용 대화로 묶을 수 없습니다 — Claude Code · Codex 대화 안에서 실행하세요 "
                            "(사용자가 터미널에서 전용으로 정하기만 하려면 --by-user)")
    t = store.set_dedicated(args.task, key=key, agent=args.author, take=args.take, author=args.author)
    _out(args, t, "{} 전용 대화: 이 대화가 맡았습니다".format(t["id"]))
    if not args.json:
        _info(DEDICATED_HINT.format(t["id"]))
        if t["status"] == "queued":
            _info("  아직 대기 상태입니다 — 시작: devtrack start {}".format(t["id"]))


def cmd_assign(store, args):
    """담당 AI · 전용 대화 정하기 (사용자 — 웹의 담당 AI 바꾸기와 같음)."""
    author = USER if args.by_user else args.author
    t = store.load(args.task)
    if args.agent:
        t = store.set_agent(args.task, args.agent, author=author)
    if args.dedicated:
        t = store.set_dedicated(args.task, author=author)
    elif args.shared:
        t = store.set_dedicated(args.task, on=False, author=author)
    d = dedication(t)
    _out(args, {"id": t["id"], "agent": t.get("agent"), "dedicated": t.get("dedicated")},
         "{} 담당: {}{}".format(t["id"], t.get("agent") or "누구나",
                               " · 전용 대화 ({})".format("{} 의 대화가 맡음".format(d.get("agent") or "AI") if d.get("key")
                                                       else "맡을 대화 기다리는 중") if d else ""))
    if d and not d.get("key") and not args.json:
        _info("→ " + _dedicated_how(t["id"], t.get("agent")))


def cmd_step(store, args):
    t = store.load(args.task)
    status = "in_progress" if t["status"] in ("queued", "changes_requested", "blocked") else None
    if t["status"] == "queued":
        _check_model(store, args.task, args)
    t = store.update_task(args.task, status=status, step=args.text, progress=args.progress, author=args.author,
                          claim=args.author if status else None, claim_queued_only=True)
    _out(args, t, "{} [{}%] {}".format(t["id"], t.get("progress", 0), args.text))
    if t["status"] == "done":
        _info("완료된 작업이라 기록만 남겼습니다 (진행률 · 현재 단계는 그대로)")


def cmd_status(store, args):
    if not (args.status or args.progress is not None or args.message or args.lang or args.repo):
        raise DevTrackError("변경할 상태, --progress, -m, --lang, --repo 중 하나 이상을 지정하세요")
    if args.repo:
        store.set_repo(args.task, args.repo, author=args.author)
    if args.lang:
        store.set_lang(args.task, args.lang, author=args.author)
    t = store.update_task(args.task, status=args.status, progress=args.progress, message=args.message,
                          author=args.author)
    _out(args, t, "{} {} {}%".format(t["id"], STATUSES[t["status"]], t.get("progress", 0)))


def cmd_model(store, args):
    """작업을 처리할 AI 모델 · 추론 강도 보기 / 정하기 / 해제."""
    if args.list:
        try:
            muse.list_models(find_muse())  # muse exec --list-models 가 Muse 의 목록 파일을 새로 받는다
        except DevTrackError:
            pass
        cat = models.catalog()
        try:
            if store.refresh_models():  # 웹의 모델 선택 목록도 지금 목록으로
                _info("웹의 모델 목록을 새로 고쳤습니다")
        except (OSError, DevTrackError):
            pass
        lines = []
        for title, key in (("Claude (claude --model) — {}".format(
                               models.claude_catalog_path() if cat["claude_source"] == "cache" else "기본 목록 (Claude Code 의 모델 목록 파일 없음)"),
                            "claude"),
                           ("Codex (codex -m) — {}".format(
                               models.codex_cache_path() if cat["codex_source"] == "cache" else "기본 목록 (Codex 의 모델 목록 파일 없음)"),
                            "codex"),
                           ("Muse (muse --model) — {}".format(
                               models.muse_catalog_path() if cat["muse_source"] == "cache" else "기본 목록 (Muse 의 모델 목록 파일 없음)"),
                            "muse")):
            lines.append(title)
            wid = max([len(m["id"]) for m in cat[key]] or [0])
            wlabel = max([len(m["label"]) for m in cat[key]] or [0])
            lines += ["  {}  {}  강도: {}".format(m["id"].ljust(wid), m["label"].ljust(wlabel), ", ".join(m["efforts"]) or "-")
                      for m in cat[key]]
        lines.append("목록에 없는 모델도 이름을 그대로 적으면 됩니다 (예: devtrack model T-0001 <모델> --effort high)")
        _out(args, cat, "\n".join(lines))
        return
    if not args.task:
        raise DevTrackError("작업 ID 를 적어 주세요 (예: devtrack model T-0001 opus-5.5 --effort xhigh), 목록은 --list")
    author = USER if args.by_user else args.author
    if args.clear:
        if args.model or args.effort:
            raise DevTrackError("--clear 와 모델 · 강도를 함께 지정할 수 없습니다")
        t = store.set_model(args.task, None, None, author=author)
    elif args.model is None and args.effort is None:
        t = store.load(args.task)
    else:
        t = store.load(args.task)
        t = store.set_model(args.task, t.get("model") if args.model is None else args.model,
                            t.get("effort") if args.effort is None else args.effort, author=author)
    label = models.spec_label(*models.task_spec(t))
    _out(args, {"id": t["id"], "model": t.get("model"), "effort": t.get("effort")},
         "{} 모델: {}".format(t["id"], label or "지정 안 함 (어떤 모델이든)"))


def cmd_link(store, args):
    rel = store.link_tasks(args.task, args.others, unlink=args.unlink, author=args.author)
    _out(args, rel, "{} 관련 작업: {}".format(normalize_task_id(args.task), ", ".join(rel) or "없음"))


def cmd_log(store, args):
    e = store.add_log(args.task, args.message, kind=args.kind, detail=_text(args.detail, args.detail_file),
                      author=args.author)
    _out(args, e, e["id"])


def cmd_plan(store, args):
    plan = store.set_plan(args.task, args.items, append=args.append, author=args.author)
    _out(args, plan, "\n".join("{:>2}. {}".format(i + 1, p["text"]) for i, p in enumerate(plan)))


def cmd_check(store, args):
    plan = store.check_plan(args.task, args.numbers, done=not args.undo, author=args.author)
    _out(args, plan, "\n".join("[{}] {:>2}. {}".format("x" if p["done"] else " ", i + 1, p["text"])
                               for i, p in enumerate(plan)))


def cmd_issue(store, args):
    i = store.add_issue(args.task, args.title, detail=_text(args.detail, args.detail_file),
                        severity=args.severity, author=args.author)
    _out(args, i, i["id"])


def cmd_resolve(store, args):
    i = store.resolve_issue(args.task, args.issue, note=args.message, author=args.author)
    _out(args, i, "{} 해결됨".format(i["id"]))


# ---------------------------------------------------------------------------- 오래 걸리는 실행 (runs.py)
def cmd_run(store, args):
    if args.runner:  # 떼어 낸 실행기 (devtrack run 이 띄움)
        runs.detach()
        return runs.monitor(store, args.task, args.runner)
    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    boxed = runs.sandboxed()
    if boxed and args.no_wait and not args.fg:
        raise DevTrackError("이 샌드박스(codex exec)에서 백그라운드로 띄운 실행은 이 명령이 끝나면 함께 꺼집니다 — 지금 끝날 일이면 --no-wait 없이 기다리고, "
                            "오래 걸리면 Slurm 에 제출해 다음 차례에 확인하거나 사용자에게 터미널에서 실행해 달라고 하세요",
                            en="A background run started inside this sandbox (codex exec) dies when this command ends — wait for it (no --no-wait) if it finishes now; "
                               "otherwise submit it to Slurm and check it next turn, or ask the user to run it in a terminal")
    info = runs.prepare(command=command, pid=args.pid, job=args.slurm, name=args.name, every=args.every,
                        stall=args.stall, progress=args.progress, log=args.log, watch=args.watch, cwd=args.cwd)
    run, lang = store.add_run(args.task, info, author=args.author)
    tid = store.load(args.task)["id"]
    store.run_update(tid, run["id"], log={"message": runs.start_message(run, lang == "en"), "kind": "run",
                                         "author": args.author,
                                         "detail": "cwd: {}{}".format(run["cwd"], "\nlog: {}".format(run["log_file"])
                                                                      if run.get("log_file") else "")})
    rid = run["id"]
    if args.fg:
        rc = runs.monitor(store, tid, rid)
        store.ack_run_events(tid, rid)
        for line in runs.summary_lines(tid, runs.find_run(store.load(tid), rid)):
            print(line)
        return rc
    run = runs.spawn(store, tid, rid)
    how = "{}분마다 확인 · {}분 동안 움직임이 없으면 멈춤 의심".format(_num(args.every or runs.EVERY_DEFAULT),
                                                       _num(args.stall or runs.STALL_DEFAULT))
    if args.no_wait or args.json:
        _info("{} {} 시작 — 백그라운드에서 실행 · {}. 끝나거나 멈추면 [실행 알림] 이 inbox 로 옵니다 "
              "(기다리기: devtrack runs {} {} --wait)".format(tid, runs.label(run), how, tid, rid))
        _out(args, run, rid)
        return 0
    _info("{} {} 시작 — 백그라운드에서 실행 · {}. 끝나거나 멈춤 의심이면 이 명령이 끝납니다 "
          "({} — 중지는 devtrack runs {} {} --stop)".format(tid, runs.label(run), how, "샌드박스 안이라 이 명령을 멈추면 실행도 꺼짐" if boxed
                                                        else "이 명령을 멈춰도 실행은 계속", tid, rid))
    return runs.wait(store, tid, rid, timeout=(args.timeout or 0) * 60 or None)


def _ask_question(store, args):
    """ask · council 공통: (작업, 언어, 질문, [(파일 이름, 발췌)]) — 부르기 전에 확인할 것은 모두 여기서 (토큰을 쓴 뒤 실패하지 않게)."""
    t = store.load(args.task)
    if t["status"] == "cancelled":
        raise DevTrackError("{} 은(는) 취소된 작업입니다".format(t["id"]), en="{} is cancelled".format(t["id"]))
    if not 10 <= args.timeout <= 3600:
        raise DevTrackError("--timeout 은 10 ~ 3600 초로 적으세요", en="--timeout must be 10 to 3600 seconds")
    if not 10 <= args.max_words <= 3000:
        raise DevTrackError("--max-words 는 10 ~ 3000 으로 적으세요", en="--max-words must be 10 to 3000")
    if args.question and args.prompt_file:
        raise DevTrackError("-q 와 --prompt-file 은 하나만 쓰세요", en="Use only one of -q and --prompt-file")
    try:
        question = _text(args.question, args.prompt_file) or ""
    except (OSError, ValueError) as e:
        raise DevTrackError("질문 파일을 읽을 수 없습니다: {} ({})".format(args.prompt_file, e),
                            en="Cannot read the question file: {} ({})".format(args.prompt_file, e))
    return t, _lang.task_lang(t), question.strip(), _ask.read_files(args.files)


def _ask_save(store, args, tid, info, question, answers, body=None, token=None):
    """기록하지 못해도 받은 답은 출력한다 → 기록 (못 남겼으면 None)."""
    try:
        return store.add_ask(tid, info, question, answers, body=body, author=args.author, token=token)
    except (OSError, DevTrackError) as e:
        _info("경고: 답은 받았지만 작업에 기록하지 못했습니다 — {}".format(e))
        return None


def _ask_exit(answers):
    """0 답 있음 · 3 모두 시간 초과 · 1 그 밖의 실패."""
    if any(a["ok"] for a in answers):
        return 0
    return 3 if all(a["error"] == "timeout" for a in answers) else 1


def cmd_ask(store, args):
    """다른 AI 에게 짧은 자문: 읽기 전용 · 새 대화로 한 번 부르고 답만 출력한다 (질문 · 답 · 사용량은 작업에 남음)."""
    ai = aicli.ai_name(args.to)
    model, effort = aicli.pick(routing.load(store.root), ai, args.tier, args.model, args.effort)
    t, lang, question, files = _ask_question(store, args)
    if not question:
        raise DevTrackError("질문을 -q \"…\" 또는 --prompt-file 로 적으세요", en="Give the question with -q or --prompt-file")
    prompt = _ask.ask_prompt(_ask.body(question, files, lang), args.max_words, lang)
    info = {"kind": "ask", "tier": args.tier or (None if args.model or args.effort else "small"),
            "files": [name for name, _ in files]}
    with store.hold_budget(t["id"], 1, args.timeout + 120):
        answers = aicli.call_many([{"ai": ai, "prompt": prompt, "model": model, "effort": effort}], timeout=args.timeout)
        rec = _ask_save(store, args, t["id"], info, question, answers)
    a = answers[0]
    if args.json:
        _out(args, dict(rec or info, answers=answers))
    elif a["ok"]:
        print(a["text"])
    if not a["ok"]:
        _info("오류: {} 의 답을 받지 못했습니다 — {}{}".format(_ask.who_text(a), _ask.why_text(a, _ask.texts("ko")),
                                                    " (--timeout {})".format(args.timeout) if a["error"] == "timeout" else ""))
    return _ask_exit(answers)


def cmd_council(store, args):
    """구조화 토론: 여러 AI 에게 같은 질문을 동시에 (서로의 답을 보지 않음) → 답을 번호마다 나란히. 2회전은 갈린 번호만 반박 1회."""
    t, lang, question, files = _ask_question(store, args)
    tid, points = t["id"], None
    if args.round == 1:
        if args.points or args.of:
            raise DevTrackError("--points · --of 는 --round 2 와 함께 씁니다", en="--points and --of go with --round 2")
        ais = _ask.council_ais(args.to)
        if not question:
            raise DevTrackError("질문을 --prompt-file 또는 -q 로 적으세요 — 물을 것을 1. 2. 3. 으로 번호 매기면 답이 그 번호로 옵니다",
                                en="Give the question with --prompt-file or -q — number the points 1. 2. 3. and the answers "
                                   "follow the numbers")
        content = _ask.body(question, files, lang)
        prompt = _ask.ask_prompt(content, args.max_words, lang, council=True)
        specs = []
        for ai in ais:
            model, effort = aicli.pick(routing.load(store.root), ai, args.tier, default="medium")
            specs.append({"ai": ai, "prompt": prompt, "model": model, "effort": effort})
        info = {"kind": "council", "round": 1, "tier": args.tier or "medium", "files": [name for name, _ in files]}
    else:
        if args.to or question or files:
            raise DevTrackError("2회전은 1회전의 질문 · 파일 · AI 를 그대로 씁니다 — --points 만 적으세요",
                                en="Round 2 reuses the question, files and AIs of round 1 — give only --points")
        if not args.points:
            raise DevTrackError("반박할 번호를 --points \"2,3\" 처럼 적으세요", en="Give the numbers to rebut, like --points \"2,3\"")
        points = _ask.parse_points(args.points)
        first = _ask.first_round(t, normalize_item_id(args.of, "Q") if args.of else None)
        full = store.ask_record(tid, first)
        question = full["question"]
        content = full.get("body") or question  # body: 질문 + 파일 발췌 (파일을 실은 토론만)
        good = [a for a in full["answers"] if a["ok"] and a.get("text")]
        if len(good) < 2:
            raise DevTrackError("{} 에 답한 AI 가 둘이 안 되어 반박할 수 없습니다".format(first["id"]),
                                en="Fewer than two AIs answered {}, so there is nothing to rebut".format(first["id"]))
        items = {a["ai"]: _ask.split_items(a["text"])[0] for a in good}
        unknown = [n for n in points if not any(n in v for v in items.values())]
        if unknown:
            raise DevTrackError("{} 의 답에 없는 번호입니다: {}".format(first["id"], _ask.points_text(unknown)),
                                en="No answer in {} has these numbers: {}".format(first["id"], _ask.points_text(unknown)))
        specs = []
        for a in good:
            model, effort = aicli.pick(routing.load(store.root), a["ai"], args.tier) if args.tier else (a["model"], a["effort"])
            specs.append({"ai": a["ai"], "model": model, "effort": effort,
                          "prompt": _ask.rebut_prompt(content, points, a["ai"], items, args.max_words, lang)})
        info = {"kind": "council", "round": 2, "of": first["id"], "points": points, "tier": args.tier or first.get("tier"),
                "files": first.get("files") or []}
    # 예약은 기록한 뒤에 풀린다 — 성공한 반박은 기록이, 실패 · 중단한 반박은 아무것도 다음 요청을 막지 않는다
    with store.rebut_lease(tid, info["of"]) if args.round == 2 else contextlib.nullcontext() as token, \
            store.hold_budget(tid, len(specs), args.timeout + 120):
        answers = aicli.call_many(specs, timeout=args.timeout)
        rec = _ask_save(store, args, tid, info, question, answers, body=content if args.round == 1 else None, token=token)
    if args.json:
        _out(args, dict(rec or info, answers=answers))
    elif rec:
        path = os.path.join(store.root, rec["private"]) if rec.get("private") else os.path.join(store.task_dir(tid), rec["file"])
        print(_ask.summary(rec, answers, path, tid, lang, points))
    else:
        for a in answers:  # 원문을 남기지 못했으므로 답 전체를
            print("## {}\n\n{}\n".format(_ask.who_text(a), a["text"] if a["ok"] else _ask.why_text(a, _ask.texts(lang))))
    bad = [a for a in answers if not a["ok"]]
    if bad:  # 일부만 실패하면 exit 0 이므로 따로 알린다
        _info("{}: 답하지 못한 AI — {}".format("오류" if len(bad) == len(answers) else "경고", " · ".join(
            "{} ({})".format(a["ai"], _ask.why_text(a, _ask.texts("ko"))) for a in bad)))
    return _ask_exit(answers)


def cmd_delegate(store, args):
    """카드 하나를 다른 AI 의 헤드리스 CLI 에 맡긴다 (cards.py). 백그라운드로 돌고, 묶음이 끝나면 [실행 알림] 이 온다."""
    if args.worker:  # 실행기(devtrack run)의 자식 — 사람 · AI 가 직접 부르지 않는다
        return cards.work(store, args.task, args.worker, args.lease)
    changes = {}
    if args.minutes is not None:
        if not 0 < args.minutes <= 1440:
            raise DevTrackError("--minutes 는 1440 이하의 양수로 적으세요 (분)", en="--minutes must be positive and at most 1440")
        changes["minutes"] = args.minutes
    if args.budget:
        changes["budget"] = cards.parse_budget(args.budget)
    if args.wave is not None and args.wave < 1:
        raise DevTrackError("--wave 는 1 이상의 번호입니다", en="--wave must be 1 or more")
    goal = (_text(args.goal, args.goal_file) or "").strip()
    cards.sweep(store, normalize_task_id(args.task))
    defer = runs.sandboxed()  # Codex 실행기의 샌드박스 안 — 여기서 띄우면 이 실행이 끝날 때 함께 죽는다
    t = store.load(args.task)
    base = (t.get("repo") or {}).get("path")
    table = routing.load(store.root)
    block, why = routing.enforced(table, t), None
    avoid = [aicli.ai_name(x) for x in args.avoid or []]
    if args.verify and not args.to:
        args.to = "auto"
    if avoid and (args.to or "").lower() != "auto":
        raise DevTrackError("--avoid 는 --to auto 와 함께 씁니다", en="--avoid goes with --to auto")
    own = [k for k in ("budget", "minutes") if k in changes]  # 직접 정한 값 — 등급이 바뀌어도 그대로
    if goal:
        changes["goal"] = goal
    if args.inputs is not None:
        changes["inputs"] = cards.check_inputs(args.inputs, base)
    if args.done_when is not None:
        changes["done_when"] = [d.strip() for d in args.done_when if d.strip()]
    if args.write:
        changes["write"] = args.write
    verify = args.verify
    if args.retry and verify:
        raise DevTrackError("검증 카드를 다시 돌리려면 --retry <검증 카드> 만 적으세요 (대상은 그대로, 대상의 지금 결과를 봅니다)",
                            en="To run a verification again use --retry <verification card> alone — it checks the target's current result")
    old = cards.find_card(t, args.retry) if args.retry else {}
    if verify or old.get("verify"):  # 완료 기준 · 입력은 대상 카드의 것이 기본이고, 여기 적은 것은 더해진다 (Store._aim_verify)
        if args.write or args.as_task:
            raise DevTrackError("검증 카드에는 --write · --as-task 를 쓰지 않습니다 (자기 폴더에만 씁니다)", en="A verification card takes no --write or --as-task (it writes only in its own folder)")
        if args.kind:
            raise DevTrackError("검증 카드의 종류는 늘 '검증' 입니다 — --kind 를 빼세요", en="A verification card is always of kind verify — leave out --kind")
        target = cards.find_card(t, verify or old["verify"])
        extra = dict(old.get("extra") or {}, **{k: changes.pop(k) for k in ("inputs", "done_when") if k in changes})
        if avoid:
            extra["avoid"] = sorted(set(extra.get("avoid") or []) | set(avoid))
        avoid = sorted(set(extra.get("avoid") or []) | {target["agent"]})  # 사용자가 뺀 AI + 지금 결과를 만든 AI (예전에 만든 AI 는 다시 후보)
        cards.check_blind(store, t, target, target["inputs"] + (extra.get("inputs") or []), deep=True)
        changes.update(extra=extra, same=bool(args.to) and args.to.lower() != "auto", seen=[len(target["attempts"]), target["agent"]])
        if changes.pop("goal", None):
            changes["note"] = goal
    if args.kind:
        changes["kind"] = args.kind
    kind, guessed = record.kind_of(t, dict(old, verify=verify or old.get("verify"), **{k: changes[k] for k in ("kind", "write") if k in changes}))
    plain, table = table, routing.for_kind(table, kind)  # 이 종류 · 등급의 카드에만 다르게 하기로 한 칸 — 모델 · 강도를 직접 정해 등급이 없는 카드는 plain 으로 채운다
    if (args.write or "") == "worktree" and not gitops.is_repo(base):
        raise DevTrackError("--write worktree 는 작업에 git 저장소가 있어야 합니다 ({} 의 저장소: {})".format(t["id"], base or "없음"),
                            en="--write worktree needs a git repository on the task ({}: {})".format(t["id"], base or "none"))
    if args.retry:
        if args.card or args.wave or args.as_task:
            raise DevTrackError("--retry 는 --card · --wave · --as-task 와 함께 쓸 수 없습니다",
                                en="--retry cannot be combined with --card, --wave or --as-task")
        if not old.get("verify"):
            avoid = sorted(set(avoid) | set(old.get("avoid") or []))  # 처음 뺀 AI(만든 AI)는 다시 돌려도 계속 뺀다
        if old.get("verify"):
            if old.get("of") != len(target["attempts"]):
                changes["raises"] = []  # 새 결과를 처음 보는 것 — 올림도 처음부터
                old = dict(old, raises=[])
            if not args.to and not args.up and old["agent"] == target["agent"] and not args.model:
                args.to = "auto"  # 만든 AI 가 지금의 검증자와 같아졌다. 같은 회사에 맡기는 것은 --to 로 직접 정했을 때만
        tier = args.tier or (None if args.model or args.effort else old.get("tier"))
        if args.up:
            if args.to or args.tier or args.model or args.effort:
                raise DevTrackError("--up 은 AI · 등급을 표의 올림 규칙이 정합니다 — --to · --tier · --model · --effort 와 함께 쓸 수 없습니다",
                                    en="--up lets the escalation rule pick the AI and tier — do not combine it with --to, --tier, --model or --effort")
            args.to, args.tier, step, why = routing.raise_card(table, store.all_tasks(), t, dict(old, avoid=avoid))
            tier = args.tier
            changes["raises"] = (old.get("raises") or []) + [step]
        elif (args.to or "").lower() == "auto":
            args.to, why = routing.choose(table if tier else plain, store.all_tasks(), t, args.tier or old.get("tier") or "medium", avoid)
        if avoid:
            changes["avoid"] = avoid
        if "own" in old:  # 없으면 예전 카드 — 직접 정한 값인지 알 수 없으므로 그대로 둔다
            own = changes["own"] = sorted(set(own) | set(old["own"]))
            if args.tier:
                fresh = {"budget": routing.budget_for(table, args.tier, bool(old.get("verify"))), "minutes": table["minutes"][args.tier]}
                changes.update({k: v for k, v in fresh.items() if k not in own})
        ai = aicli.ai_name(args.to or old["agent"])
        if args.to or args.tier or args.model or args.effort:
            keep = ai == old["agent"] and not args.tier  # 같은 AI 면 적지 않은 쪽은 그대로
            model, effort = aicli.pick(table if tier else plain, ai, tier, args.model or (old["model"] if keep and not tier else None),
                                       args.effort or (old["effort"] if keep and not tier else None), default="medium")
            changes.update(agent=ai, tier=tier, model=model, effort=effort)
        changes["caps"] = routing.caps(table, ai, changes.get("model", old["model"]), changes.get("budget", old["budget"])) if block else []
        card = store.retry_card(t["id"], old["id"], changes, author=args.author, defer=defer)
    else:
        if args.up:
            raise DevTrackError("--up 은 --retry 와 함께 씁니다", en="--up goes with --retry")
        if not verify and (not args.to or not goal):
            raise DevTrackError("--to <AI> 와 --goal \"…\" 이 필요합니다", en="--to <AI> and --goal \"…\" are required")
        if args.to.lower() == "auto":
            if args.model or args.effort:
                raise DevTrackError("--to auto 는 --tier 로만 고릅니다", en="--to auto works with --tier only")
            args.to, why = routing.choose(table, store.all_tasks(), t, args.tier or "medium", avoid)
        ai = aicli.ai_name(args.to)
        tier = args.tier or (None if args.model or args.effort else "medium")
        model, effort = aicli.pick(table if tier else plain, ai, tier, args.model, args.effort, default="medium")
        if args.as_task and (args.write or args.minutes is not None):
            raise DevTrackError("--as-task 는 그 AI 의 실행기가 처리하므로 --write · --minutes 를 쓰지 않습니다",
                                en="--as-task runs in that AI's own runner, so --write and --minutes do not apply")
        spec = dict({"id": args.card, "wave": args.wave, "agent": ai, "tier": tier, "model": model, "effort": effort, "inputs": [], "done_when": [],
                     "budget": routing.budget_for(table, tier or "medium", bool(verify)), "minutes": table["minutes"][tier or "medium"], "write": "none", "own": own, "avoid": avoid}, **changes)
        if verify:
            spec.update(verify=target["id"], write="folder")
        spec["caps"] = routing.caps(table, ai, model, spec["budget"]) if block else []
        if args.as_task:
            return _delegate_task(store, args, t, spec)
        card = store.start_card(t["id"], spec, author=args.author, defer=defer)
    if not defer:
        card = cards.launch(store, t["id"], card)
    if args.json:
        _out(args, card)
    else:
        print(card["id"])
        if card["status"] in ("queued", "running"):
            _info("{} {} {} (묶음 {}) → {} · {:g}분 · 예산 {} — 묶음이 끝나거나 문제가 생기면 [실행 알림] 이 옵니다. "
                  "더 맡길 카드가 없으면 여기서 턴을 마치세요 (보기: devtrack cards {})".format(
                      t["id"], card["id"], "대기 — devtrack watch 가 곧(30초 안) 띄움" if card["status"] == "queued" else "시작", card["wave"], cards.who(card), card["minutes"], usage.fmt_tokens(card["budget"]), t["id"]))
            if why:
                _info("고른 까닭: {}".format(why))
            if guessed:
                _info("일의 종류: {} (짐작 — 다르면 devtrack cards {} {} --kind {})".format(routing.KINDS[kind], t["id"], card["id"], "|".join(routing.KINDS)))
            if card.get("verify") and card["agent"] == target["agent"]:
                _info("주의: {} 을(를) 만든 AI 와 같은 회사({})가 검증합니다 — --to 를 빼면 다른 회사를 고릅니다".format(target["id"], card["agent"]))
            left = routing.balance(store.load(t["id"]))
            if left:
                _info(("주의: 작업 예산을 넘습니다 — " if left["left"] < 0 else "") + routing.balance_text(left, block))
            if card["write"] == "worktree" and gitops.changed_paths(base):
                _info("주의: 저장소에 커밋하지 않은 변경이 있습니다 — 카드의 worktree 는 마지막 커밋에서 시작하므로 그 변경이 없습니다")
        elif card["status"] == "failed":
            _info("오류: {} 을(를) 시작하지 못했습니다 — {}".format(card["id"], cards.why_text(card, cards.texts("ko"))))
    return 1 if card["status"] == "failed" else 0


def _delegate_task(store, args, t, spec):
    """--as-task: 여러 번 주고받을 큰 덩어리를 별도 작업으로 — 그 AI 의 실행기 · 대화가 처리하고, 끝나면 카드도 끝난다."""
    title = cards.flat(spec["goal"].splitlines()[0], 80)
    sub = store.create_task(title, type=args.type or t["type"], agent=spec["agent"],
                            repo=(t.get("repo") or {}).get("path"), status="queued", related=[t["id"]], lang=_lang.task_lang(t),
                            model=spec["model"], effort=spec["effort"], created_by=args.author,
                            card={"task": t["id"], "spec": spec})
    card = cards.find_card(store.load(t["id"]), sub["card_of"]["card"])
    _out(args, card, card["id"])
    if not args.json:
        _info("{} {} → 작업 {} ({}) 로 맡김 — {} 의 실행기(devtrack watch)나 대화가 처리하고, 끝나면 [실행 알림] 이 옵니다".format(
            t["id"], card["id"], sub["id"], cards.who(card), card["agent"]))
    return 0


def _card_lines(store, t, c, report=False):
    T = cards.texts("ko")
    out = ["{} [{}] {}{} — {}".format(c["id"], T["states"][c["status"]], cards.who(c), cards.bits(c, T), cards.flat(c["goal"], 100))]
    if c.get("task"):
        out.append("    작업 {} (devtrack show {} --brief)".format(c["task"], c["task"]))
    for v in cards.verdicts(t, c):
        out.append("    검증 {}: {} — {}".format(v["id"], T["verdicts"][v["verdict"]], cards.who(v)))
    for place in cards.places(c) if report else ():
        out.append("    worktree: {} (가지 {}) — 다 쓰면 git worktree remove".format(place["path"], place["branch"]))
    for a in c.get("attempts") or []:
        if any(x is c and n == a["n"] for x, n in cards.leftovers({"cards": [c]})):
            out.append("    임시 체크아웃을 아직 지우지 못함 (다음에 다시 함): {}".format(cards.flat(a["leftover"], 160)))
    if c.get("verdict") and c.get("unsure"):
        out.append("    만들 때와 같은 입력인지 확인하지 못함: {}".format(", ".join(c["unsure"])))
    if report:
        if c.get("files"):
            out.append("    결과 파일 {}개 ({}/): {}{}".format(len(c["files"]), cards.files_dir(store, t["id"], c["id"]), ", ".join(c["files"][:8]),
                                                       " …" if len(c["files"]) > 8 else ""))
        elif c["write"] != "none" and c["status"] in ("done", "over_budget") and not c.get("task"):
            out.append("    근거 파일 없음 — 판정의 근거를 직접 확인하세요" if c.get("verify") else "    만든 파일 없음 — 답에 만들었다고 적었어도 남은 것이 없습니다")
        if c["write"] == "worktree" and c.get("files") and c["status"] in ("done", "over_budget") and not cards.verdicts(t, c):
            out.append("    검증 안 함 — 코드 변경은 검증합니다: devtrack delegate {} --verify {}".format(t["id"], c["id"]))
        if c.get("skipped"):
            out.append("    옮기지 않은 파일 {}개 (링크 · 너무 큼 · 너무 많음)".format(c["skipped"]))
        if c.get("result"):
            with open(os.path.join(store.task_dir(t["id"]), c["result"]), encoding="utf-8") as fh:
                out.append(_indent(fh.read().rstrip(), 4))
    return out


def cmd_tiers(store, args):
    """지금 쓰는 모델 · 강도 선택표."""
    table, path = routing.load(store.root), routing.override_path(store.root)
    store.refresh_models()  # 고친 표의 '막기' 를 웹에도 바로
    if args.json:
        return _out(args, table)
    for tier in routing.NAMES:
        print("{:<7} 카드 예산 {} (검증 카드 {}) · {:g}분".format(
            tier, usage.fmt_tokens(routing.budget_for(table, tier)), usage.fmt_tokens(routing.budget_for(table, tier, True)), table["minutes"][tier]))
        for ai in aicli.AIS:
            cell = table["tiers"][tier][ai]
            print("        {:<7} {} · {}".format(ai, cell["model"], cell["effort"]))
    for kind, tiers in sorted(table["kinds"].items()):
        for tier, cells in tiers.items():
            print("{} · {} 카드만: {}".format(routing.KINDS[kind], tier, " · ".join("먼저 " + c if k == "first" else "{} {} · {}".format(k, c["model"], c["effort"]) for k, c in sorted(cells.items(), key=lambda x: x[0] != "first"))))
    held = routing.limited(store.all_tasks())
    print("--to auto 의 차례: {}{} · 예산을 넘으면: {}".format(" → ".join(table["order"]), " (한도로 미룸: {})".format(" · ".join(sorted(held))) if held else "",
                                                   "막음" if table["enforce"] else "기록만"))
    print("바꾸기: {} 에 바꿀 칸만 적기{}".format(path, "" if os.path.exists(path) else " (아직 없음 — 기본값)"))
    print('  예: {"tiers": {"small": {"Codex": {"model": "gpt-5.6-luna", "effort": "low"}}}, "budgets": {"small": 400000}}')
    return 0


def cmd_strengths(store, args):
    """AI 강점 참고 파일 + 견줄 만큼 쌓인 실적. 감독만 본다 (WORKER_CMDS 에 없음). 파일은 사람이 고치는 글이라 해석하지 않는다 — 고르는 것은 감독이고 --to auto 는 그대로."""
    mine, base = os.path.join(store.root, STRENGTHS_FILE), os.path.join(DOCS_DIR, STRENGTHS_FILE)
    text, path = "", None
    for path in (mine, base):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read().strip()
            break
        except OSError:
            path = None
    print(text or "강점 참고 파일이 없거나 비어 있습니다 — 까닭이 따로 없으면 --to auto")
    print("\n## 실적 (첫 시도 {}건 이상 쌓인 것만 — 이 종류 · 등급은 평판보다 이것을 먼저 봄)".format(routing.RECORD_MIN))
    table, tasks = routing.load(store.root), store.all_tasks()
    cells = []
    for c in record.stats(record.rows(tasks)):  # 지금 선택표가 쓰는 모델 · 강도의 것만 — 예전 모델의 실적으로 고르지 않게
        now = routing.for_kind(table, c["kind"])["tiers"].get(c["tier"], {}).get(c["ai"]) or {}
        if record.enough(c) and (now.get("model"), now.get("effort")) == (c["model"], c["effort"]):
            cells.append(c)
    for c in cells:
        print("- {} (`{}`) · {}: {} — 통과 {}/{} ({:.0f}%), 검증 확인 {}, 통과 1건당 {}".format(
            routing.KINDS[c["kind"]], c["kind"], c["tier"] or "-", record.who(c), c["passed"], c["n"], 100 * c["rate"], c["verified"], record.cost_text(c, record.TEXT["ko"])))
    firsts = [(k, tier, x["first"]) for k, tiers in sorted(table["kinds"].items()) for tier, x in tiers.items() if x.get("first")]
    for kind, tier, ai in firsts:
        print("- {} (`{}`) · {}: **{} 먼저 — 사용자가 승인한 선택표** (평판 · 실적보다 앞섬)".format(routing.KINDS[kind], kind, tier, ai))
    held = routing.limited(tasks)
    if held:
        print("- 지금 구독 한도에 걸린 AI: {} — 다음 순위에게".format(" · ".join(sorted(held))))
    if not cells and not firsts:
        print("- 아직 없음 — 평판을 참고 (쌓이는 중인 것: devtrack route --stats)")
    print("\n파일: {}{}".format(path or mine, " (사용자가 고친 판)" if path == mine else " (기본값) — 고치려면 {} 로 복사해 고침".format(mine) if path else " (없음)"))
    return 0


def _row_text(r):
    """실적 한 줄: 언제 · 카드 · 종류 · 회사 · 모델 · 강도 · 환산 토큰 · 시간 · 통과 · 검증."""
    T = cards.TEXT["ko"]
    state = "통과" if r["passed"] else "되돌려 보냄" if r["sent_back"] else "검증에서 틀림" if r["verdict"] == "mismatch" else T.get(r["error"], r["error"] or "실패")
    return " · ".join((r["ended_at"][:16].replace("T", " ") + "  {} {}  {}{}".format(r["task"], r["card"], routing.KINDS[r["kind"]], "?" if r["guessed"] else ""), r["tier"] or "직접 정함",
                       record.who(r), "사용량 모름" if r["tokens"] is None else usage.fmt_tokens(r["tokens"]), "?" if r["seconds"] is None else runs.fmt_dur(r["seconds"]),
                       ("첫 시도 " if r["first"] else "{}번째 시도 ".format(r["try"])) + state, {"pass": "검증 통과", "mismatch": "검증 불일치"}.get(r["verdict"], "검증 안 함")))


def cmd_route(store, args):
    """실적표: 일의 종류 × 모델마다 통과율과 통과 1건당 비용, 그리고 선택표 변경 제안."""
    table, tasks = routing.load(store.root), store.all_tasks()
    found = record.rows(tasks)
    cells = record.stats(found)
    changes = record.proposals(table, cells)
    if args.again and not args.task:
        raise DevTrackError("--again 은 --propose 와 함께 씁니다", en="--again goes with --propose")
    if args.task:
        if args.kind:
            changes = [p for p in changes if p["kind"] == args.kind]
        if not changes:
            raise DevTrackError("제안할 변경이 없습니다 — " + _no_change(table, cells), en="Nothing to propose")
        made, held = [], []
        for ps, patch in record.by_slot(changes):  # 종류 · 등급마다 하나씩 — 사용자가 따로 정할 수 있게
            try:
                made.append(store.request_routing(args.task, table, ps, patch, again=args.again, author=args.author))
            except DevTrackError as e:
                held.append(e)
        if not made:
            raise held[0]
        for e in held:
            _info("건너뜀: {}".format(e))
        tid = normalize_task_id(args.task)
        _info("승인 요청 등록: {} {} — 승인되면 devtrack apply {} <A> (그 전에는 선택표가 그대로입니다)".format(tid, " · ".join(a["id"] for a in made), tid))
        return _out(args, made, "\n".join(a["id"] for a in made))
    if args.kind:
        found, cells, changes = [[x for x in xs if x["kind"] == args.kind] for xs in (found, cells, changes)]
    if args.json:
        return _out(args, {"cells": [dict(c, cost=None if c["cost"] == record.INF else c["cost"]) for c in cells], "rows": found if args.rows else None,
                           "proposals": [{k: p[k] for k in ("kind", "tier", "what", "patch")} for p in changes]})
    if not found:
        print("끝난 카드가 없습니다")
        return 0
    if args.rows:
        print("\n".join(_row_text(r) for r in found))
        print()
    T = record.TEXT["ko"]
    print("실적표 — 끝난 카드 시도 {}개 (첫 시도 {} · 다시 맡긴 것 {})".format(len(found), sum(r["first"] for r in found), sum(not r["first"] for r in found)))
    lines = [("종류", "등급", "모델", "첫 시도 통과", "검증 확인", "통과 1건당", "평균 시간", "다시 맡김")]
    lines += [(routing.KINDS[c["kind"]], c["tier"] or "-", record.who(c), "{}/{} ({:.0f}%)".format(c["passed"], c["n"], 100 * c["rate"]) if c["n"] else "-",
               c["verified"] if c["n"] else "-", record.cost_text(c, T) if c["n"] else "-", runs.fmt_dur(c["seconds"]) if c["seconds"] is not None else "?" if c["n"] else "-", c["again"]) for c in cells]
    wide = [max(_width(str(x[i])) for x in lines) for i in range(8)]
    for x in lines:
        print("  " + _cols(x, wide[:3] + [-w for w in wide[3:7]]))
    print("비용은 환산 토큰. 통과는 일꾼의 '완료' 까지 세므로 '검증 확인' 과 함께 보세요{}".format(
        " · 종류를 적지 않은 {}건은 짐작 (맡길 때 --kind)".format(sum(r["guessed"] for r in found)) if any(r["guessed"] for r in found) else ""))
    fresh, asks = False, store.routing_tasks() if changes else []
    for ps, patch in record.by_slot(changes):
        old = record.asked(asks, patch)
        state = old[1]["status"] + ("_gone" if old[1]["status"] in ("pending", "approved") and record.stale(table, old[1]) else "") if old else None
        fresh = fresh or state in (None, "approved_gone")
        for p in ps:
            print("변경 제안: {}\n    {}".format(record.headline(p, T), record.reason(table, p, T)))
        if old:
            print("    " + {"pending": "이미 물었고 결정을 기다림", "approved": "승인됨 — devtrack apply 로 적용", "pending_gone": "물은 뒤 선택표가 바뀌어 승인돼도 적용할 수 없음 — devtrack withdraw 로 거두고 다시 제안",
                             "approved_gone": "승인됐지만 그 뒤 선택표가 바뀌어 적용할 수 없음 — 지금 표로 다시 물어야 함"}.get(state, "사용자가 전에 받아들이지 않음 — 다시 묻지 않음") + " ({})".format(record.ref(old)))
    if fresh:
        print("→ 사용자에게 묻기: devtrack route --propose <작업>")
    elif not changes:
        print("변경 제안 없음 — " + _no_change(table, cells))
    return 0


def _no_change(table, cells):
    full = [c for c in cells if record.enough(c) and c["tier"]]
    slots = collections.Counter((c["kind"], c["tier"]) for c in full)
    if any(n > 1 for n in slots.values()):
        odd = record.unpriced(table, cells)
        return "{}건 이상 쌓인 모델끼리 견줬지만, 지금 표보다 싸면서 통과율이 같거나 높은 모델이 없습니다{}".format(
            routing.RECORD_MIN, " (단가를 몰라 다른 Claude 모델과 견주지 않음: {} — routing.json 의 claude_input_usd 에 더하면 견줍니다)".format(", ".join(odd)) if odd else "")
    return "같은 종류 · 등급에서 두 모델이 첫 시도 {}건 이상이어야 견줍니다 (지금 채운 칸 {}개)".format(routing.RECORD_MIN, len(full))


def cmd_budget(store, args):
    """작업 예산 보기 · 정하기."""
    if args.off and (args.limit or args.enforce or args.record_only):
        raise DevTrackError("--off 는 혼자 씁니다", en="--off is used alone")
    if args.limit or args.enforce or args.record_only or args.off:
        store.set_budget(args.task, cards.parse_budget(args.limit) if args.limit else None,
                         True if args.enforce else False if args.record_only else None, args.off, author=args.author)
    t = store.load(args.task)
    b, on = routing.balance(t), routing.enforced(routing.load(store.root), t)
    if args.json:
        return _out(args, dict(b, enforce=on) if b else None)
    print("{} {}".format(t["id"], routing.balance_text(b, on) if b else "작업 예산 없음 · 카드 · 자문이 쓴 것 {}".format(
        usage.fmt_tokens(routing.spent(t)))))
    if b:
        print("카드 · 자문만 셉니다 (감독 자신의 대화와 --as-task 로 맡긴 작업은 빠짐 — 전체는 devtrack usage {})".format(t["id"]))
    return 0


def cmd_cards(store, args):
    """카드 게시판: 묶음마다 상태, --wave · 카드 ID 를 주면 결과 보고까지."""
    tid = normalize_task_id(args.task)
    if not os.environ.get(cards.WORKER_ENV) and not args.stop:  # 멈추려는 대기 카드를 먼저 띄우지 않게
        cards.sweep(store, tid)
    t = store.load(tid)
    have = t.get("cards") or []
    if args.card:
        c = cards.find_card(t, args.card)
        if args.stop:
            done = store.stop_card(tid, c["id"], author=args.author) == "stopped"
            print("{} {} {}".format(tid, c["id"], "중지됨 (시작 전)" if done else "중지를 요청했습니다 (몇 초 안에 멈춤)"))
            return 0
        if args.kind:
            store.set_card_kind(tid, c["id"], args.kind, author=args.author)
            print("{} {} 의 일의 종류: {}".format(tid, c["id"], routing.KINDS[args.kind]))
            return 0
        have = [c]
    elif args.kind:
        raise DevTrackError("--kind 는 카드를 정해서: devtrack cards {} C3 --kind review".format(tid), en="--kind needs a card: devtrack cards {} C3 --kind review".format(tid))
    elif args.stop:
        raise DevTrackError("--stop 은 카드를 정해서: devtrack cards {} C3 --stop".format(tid))
    elif args.wave:
        have = [c for c in have if c["wave"] == args.wave]
    if args.json:
        _out(args, have)
        return 0
    left = routing.balance(t)
    if left and not args.card:
        print(routing.balance_text(left, routing.enforced(routing.load(store.root), t)))
    if not have:
        print("{} 에 카드가 없습니다".format(tid))
        return 0
    for w in sorted({c["wave"] for c in have}):
        mates = [c for c in have if c["wave"] == w]
        print("묶음 {} — {}".format(w, cards.counts_text(mates, cards.texts("ko"))))
        for c in mates:
            for line in _card_lines(store, t, c, report=bool(args.card or args.wave)):
                print("  " + line.replace("\n", "\n  "))
    return 0


def _num(x):
    return int(x) if float(x) == int(x) else x


def cmd_runs(store, args):
    if args.run and not args.task:
        raise DevTrackError("실행 ID 는 작업 ID 와 함께: devtrack runs <작업> <실행>")
    runs.check_lost(store, args.task)
    if args.run:
        tid = store.load(args.task)["id"]
        rid = runs.normalize_run_id(args.run)
        if args.stop:
            return runs.stop(store, tid, rid, author=args.author)
        if args.wait:
            return runs.wait(store, tid, rid, timeout=(args.timeout or 0) * 60 or None)
        run = runs.find_run(store.load(tid), rid)
        if args.log is not None:
            if not run.get("log_file") or not os.path.exists(run["log_file"]):
                raise DevTrackError("{} 의 출력 파일이 없습니다{}".format(
                    rid, " ({})".format(run["log_file"]) if run.get("log_file") else ""))
            lines, _ = runs.read_tail(run["log_file"], n=max(1, args.log), max_bytes=max(65536, args.log * 400))
            print("{} — 마지막 {}줄:".format(run["log_file"], len(lines)))
            for line in lines:
                print(line)
            return 0
        if args.json:
            _out(args, run)
            return 0
        for line in runs.summary_lines(tid, run):
            print(line)
        return 0
    if args.stop or args.wait or args.log is not None:
        raise DevTrackError("--stop · --wait · --log 는 실행을 정해서: devtrack runs <작업> <실행> --stop")
    tasks = [store.load(args.task)] if args.task else store.all_tasks()
    rows = []
    for t in tasks:
        for r in t.get("runs") or []:
            if args.task or args.all or r.get("status") in runs.ACTIVE:
                rows.append((t["id"], r))
    rows.sort(key=lambda x: x[1].get("started_at") or "", reverse=True)
    if not args.task and args.all:
        rows = rows[:30]
    if args.json:
        _out(args, [dict(r, task_id=tid) for tid, r in rows])
        return 0
    if not rows:
        print("실행 중인 실행이 없습니다{}".format("" if args.task or args.all else " (끝난 것까지: devtrack runs --all)"))
        return 0
    for tid, r in rows:
        bits = [runs.RUN_STATES.get(r.get("status"), r.get("status"))]
        if r.get("status") in runs.ACTIVE:
            bits.append("{}째".format(runs.fmt_dur(runs.run_age(r))))
        elif r.get("duration") is not None:
            bits.append(runs.fmt_dur(r["duration"]))
        if r.get("exit_code") is not None:
            bits.append("종료 코드 {}".format(r["exit_code"]))
        if r.get("progress") is not None and r.get("status") in runs.ACTIVE:
            bits.append("진행 {}%".format(int(r["progress"])))
        print("{} {} — {}  ({})".format(tid, runs.label(r), " · ".join(bits), runs.short(r.get("command"), 60)))
    return 0


def cmd_artifact(store, args, category=None):
    if sum(bool(getattr(args, k, False)) for k in ("source", "review", "visual")) > 1:
        raise DevTrackError("--source · --review · --visual 은 하나만 쓸 수 있습니다")
    category = category or ("source" if getattr(args, "source", False) else
                            "review" if getattr(args, "review", False) else
                            "visual" if getattr(args, "visual", False) else "result")
    common = dict(title=args.title, description=_text(args.desc, args.desc_file), category=category,
                  author=args.author, parent=getattr(args, "parent", None), group=not getattr(args, "no_group", False))
    if getattr(args, "with_files", None) and common["parent"]:
        raise DevTrackError("--with 와 --parent 는 함께 쓸 수 없습니다 (--with 는 이 결과물 아래에 묶음)")
    lost = [p for p in ([args.path] if args.path else []) + list(getattr(args, "with_files", None) or []) if not os.path.exists(os.path.expanduser(p))]
    if lost:  # 하나라도 없으면 아무것도 올리지 않는다 — 고쳐서 다시 하면 앞의 것이 두 번 올라갔다
        raise DevTrackError("파일이 없습니다: {}".format(", ".join(lost)), en="No such file: {}".format(", ".join(lost)))
    if getattr(args, "git_diff", None):
        repo = gitops.require_repo(os.path.expanduser(args.git_diff))
        text = gitops.capture_diff(repo, args.files)
        if not text.strip():
            raise DevTrackError("변경 사항이 없습니다: {}".format(repo))
        common["title"] = common["title"] or "변경사항 ({})".format(os.path.basename(repo))
        art = store.add_artifact(args.task, text=text, filename="changes.diff", kind="diff", **common)
    elif getattr(args, "url", None):
        art = store.add_artifact(args.task, url=args.url, kind=args.kind or "link", **common)
    elif args.path:
        art = store.add_artifact(args.task, path=args.path, kind=args.kind,
                                 copy=not getattr(args, "no_copy", False),
                                 replace_same_name=getattr(args, "replace", False), **common)
    else:
        raise DevTrackError("파일 경로, --url, --git-diff 중 하나를 지정하세요")
    if art.get("unchanged"):
        _info("변경 없음: {} — {} (같은 내용이 이미 등록됨)".format(art["id"], art["title"]))
    elif art.get("version", 1) > 1 and getattr(args, "replace", False):
        _info("결과물 갱신: {} — {} (v{})".format(art["id"], art["title"], art["version"]))
    else:
        _info("{}: {} — {} ({})".format({"source": "검토할 문서 등록", "visual": "시각화 결과물 추가"}.get(
            category, "결과물 추가"), art["id"], art["title"], art["kind"]))
    if art.get("kind") == "docx" and not art.get("unchanged"):
        _info("  Word 미리보기: {}".format("만듦 (웹에서 글자 · 표를 볼 수 있음)" if art.get("preview")
                                        else "만들지 못함 — 웹에서는 내려받아 보세요"))
    _group_lines(art, store.load(args.task)["id"])
    kids = []
    for path in getattr(args, "with_files", None) or []:  # --with: 이 결과물(리포트) 아래에 묶을 그림 · 표 · 스크립트
        k = store.add_artifact(args.task, path=path, category=category, author=args.author, parent=art["id"],
                               copy=not getattr(args, "no_copy", False),
                               replace_same_name=getattr(args, "replace", False))
        _info("  └ 연관 결과물{}: {} — {} ({})".format(
            " (변경 없음)" if k.get("unchanged") else " v{}".format(k["version"]) if k.get("version", 1) > 1 else "",
            k["id"], k["title"], k["kind"]))
        kids.append(k)
    if kids:
        art = dict(art, children=[k["id"] for k in kids])
    for st in store.paper_status.values():  # 논문 원고 · 그림이면 원고 폴더를 다시 만들었다 (.tex 가 아직 없으면 조용히)
        has_tex = any(f.lower().endswith(".tex") for f in st["files"])
        for line in _paper_lines(st, brief=True) if has_tex else []:
            _info("  " + line)
    _out(args, art, art["id"])


def _group_lines(art, tid):
    """결과물을 올린 뒤 묶음 안내 — 다른 리포트 아래로 들어갔거나, 이 리포트가 연관 결과물을 데려왔을 때."""
    if art.get("parent"):
        _info("  → {} 의 연관 결과물 (웹에서는 {} 화면 아래에 나옴 · 따로 두려면 devtrack group {} --release {})".format(
            art["parent"], art["parent"], tid, art["id"]))
    if art.get("adopted"):
        _info("  └ 연관 결과물로 묶음: {} (이 결과물이 가리키는 파일 · 같은 이름의 PDF)".format(", ".join(art["adopted"])))


def _width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _cols(cells, widths):
    """칸 맞춤 (한글은 두 칸). 너비가 음수면 오른쪽 맞춤, 마지막 칸은 맞추지 않음."""
    out = []
    for i, cell in enumerate(cells):
        cell = str(cell)
        w = widths[i] if i < len(widths) else 0
        pad = " " * max(0, abs(w) - _width(cell))
        out.append(cell if i == len(cells) - 1 else (pad + cell if w < 0 else cell + pad))
    return "  ".join(out).rstrip()


def _clip_text(s, width):
    s = (s or "").replace("\n", " ")
    if _width(s) <= width:
        return s
    while s and _width(s) > width - 1:
        s = s[:-1]
    return s + "…"


def _usage_line(rec):
    tk = usage.fmt_tokens
    return "호출 {} · 환산 {} (입력 {} · 캐시 쓰기 {} · 캐시 읽기 {} · 출력 {})".format(
        rec["calls"], tk(rec["weighted"]), tk(rec["input"]), tk(rec["cache_write"]), tk(rec["cache_read"]),
        tk(rec["output"]))


def _usage_extra(rec):
    bits = ["최대 문맥 {}".format(usage.fmt_tokens(rec["max_ctx"]) if rec.get("max_ctx") else "모름")]
    if rec.get("rewrites"):
        bits.append("캐시 다시 쓰기 {}회 (환산 {})".format(rec["rewrites"], usage.fmt_tokens(rec.get("rewrite_weighted"))))
    else:
        bits.append("캐시 다시 쓰기 없음")
    if rec.get("compactions"):
        bits.append("압축 {}회".format(rec["compactions"]))
    if rec.get("side_calls"):
        bits.append("서브에이전트 호출 {}".format(rec["side_calls"]))
    return " · ".join(bits)


def _card_usage(t, since=None):
    """카드마다 (카드, 기간 안의 시도 수, 환산 토큰 — 모르면 None). 기간에 시도가 없는 카드는 뺀다."""
    out = []
    for c in t.get("cards") or []:
        tries = [a for a in c.get("attempts") or [] if usage.since_ok(a.get("started_at"), since)]
        if tries or not since:
            out.append((c, len(tries), cards.used({"attempts": tries})))
    return out


def _usage_detail(t, sessions, read, since=None):
    print("{} {} ({} · {})".format(t["id"], t.get("title", ""), TASK_TYPES.get(t.get("type"), t.get("type", "")),
                                   STATUSES.get(t.get("status"), t.get("status", ""))))
    if not sessions:
        print("  대화 기록을 찾지 못했습니다 — 다른 컴퓨터에서 한 작업이거나 기록이 지워짐 (Claude Code 는 기본 30일 뒤 지움)")
        return
    tot = usage.total(sessions)
    print("  합계  " + _usage_line(tot))
    print("        " + _usage_extra(tot))
    if t.get("cards"):
        print("  카드별")
        for c, tries, n in _card_usage(t, since):
            print("    {} (묶음 {})  {}  {} / 예산 {}{}{}".format(
                c["id"], c["wave"], cards.who(c), "사용량 모름" if n is None else usage.fmt_tokens(n), usage.fmt_tokens(c["budget"]),
                " ({:.0f}%)".format(100.0 * n / c["budget"]) if n is not None else "",
                " · 시도 {}번".format(tries) if tries > 1 else ""))
        if routing.balance(t):
            print("    " + routing.balance_text(routing.balance(t)) + (" — 전체 기간" if since else ""))
    print("  대화별")
    for r in sessions:
        name = r["mode"] if r.get("mode") in ("ask", "card") else (r.get("session") or r.get("key") or "")[:8]
        spec = " ".join(x for x in (r.get("model"), r.get("effort")) if x)
        span = "{} → {}".format(usage.local_time(r.get("first")), usage.local_time(r.get("last")))
        print("    {}  {}  {}  {}  {}{}".format(name, r.get("agent", ""), usage.way_label(r), spec, span,
                                               "" if r.get("key") in read or r.get("mode") in ("ask", "card") else
                                               "  (실행기가 적음)" if r.get("entry") == "muse" else
                                               "  (저장된 측정 — 이 컴퓨터에 대화 기록 없음)"))
        shared = " — 이 대화가 기록한 작업 {}개 중 하나".format(r["tasks"]) if (r.get("tasks") or 0) > 1 else ""
        print("              " + _usage_line(r) + shared)
        print("              " + _usage_extra(r))


def cmd_usage(store, args):
    """작업별 AI 토큰 사용량 (usage.py): Claude Code · Codex 대화 기록에서 재어 보여 주고, --save 면 작업에 남긴다."""
    tids = [normalize_task_id(x) for x in args.tasks]
    if args.save and args.since:
        raise DevTrackError("--save 는 --since 와 함께 쓸 수 없습니다 — 작업에는 전체 사용량을 남깁니다")
    if args.since and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", args.since):
        raise DevTrackError("--since 는 2026-12-01 처럼 적으세요")
    for tid in tids:
        store.load(tid)  # 없는 작업이면 오류
    tasks = {t["id"]: t for t in store.all_tasks()}
    pick = [tid for tid in (tids or tasks) if not args.type or tasks[tid].get("type") == args.type]
    res = usage.measure(store.root, TASK_WORK_CMDS, tasks=tids or None, since=args.since, scan=args.scan)
    read = set(res["read"])
    found = {}
    for tid in pick:
        old = usage.with_asks([] if args.since else (tasks[tid].get("usage") or {}).get("sessions"), tasks[tid], args.since)
        merged = usage.merge(old, res["tasks"].get(tid) or [], read)
        if merged or tids:
            found[tid] = merged
    saved = store.save_usage({tid: res["tasks"].get(tid) or [] for tid in pick}, res["read"], only=pick) \
        if args.save else None
    if args.json:
        return _out(args, {
            "tasks": {tid: {"title": tasks[tid].get("title"), "type": tasks[tid].get("type"),
                            "total": usage.total(recs), "sessions": recs,
                            "cards": [{"id": c["id"], "agent": c["agent"], "model": c["model"], "effort": c["effort"], "attempts": k, "weighted": n,
                                       "budget": c["budget"]} for c, k, n in _card_usage(tasks[tid], args.since)]} for tid, recs in found.items()},
            "unassigned": usage.total(res["unassigned"]), "transcripts": res["transcripts"],
            "missing": res["missing"], "weights": usage.WEIGHTS_TEXT, "saved": saved})
    if tids:
        for i, tid in enumerate(tids):
            if i:
                print()
            _usage_detail(tasks[tid], found.get(tid) or [], read, args.since)
    else:
        _usage_table(tasks, found, res)
    print()
    print("환산 = 입력 토큰으로 환산한 비용: " + usage.WEIGHTS_TEXT)
    print("캐시 다시 쓰기 = 쉬었다 깨어나 캐시가 식었거나 압축한 뒤 큰 문맥을 새로 읽은 호출 — 대화가 길수록 한 번이 비쌉니다")
    notes = []
    if res["unassigned"]:
        notes.append("작업을 알 수 없는 호출 {}개".format(sum(r["calls"] for r in res["unassigned"])))
    if res["missing"]:
        notes.append("대화 기록이 없는 대화 {}개 (다른 컴퓨터 · 지워진 기록)".format(res["missing"]))
    if notes:
        print(" · ".join(notes))
    if saved is not None:
        print("작업 {}개에 남겼습니다 — 웹 작업 화면의 'AI 토큰 사용량'".format(len(saved)))
    elif found:
        print("→ 작업 화면에 남기기: devtrack usage{} --save{}".format(
            "".join(" " + t for t in tids), "" if tids else "   · 대화별 자세히: devtrack usage <작업>"))
    return 0


def _usage_table(tasks, found, res):
    tk = usage.fmt_tokens
    rows = sorted(found.items(), key=lambda kv: max(r.get("last") or "" for r in kv[1]), reverse=True)
    print("AI 토큰 사용량 — 작업 {}개 · 읽은 대화 기록 {}개".format(len(rows), res["transcripts"]))
    if not rows:
        print("  잰 작업이 없습니다 (대화 기록이 다른 컴퓨터에 있거나, devtrack 기록 명령을 쓴 대화가 없음 — 예전 대화는 --scan)")
        return
    widths = (7, 30, -6, -8, -9, -9)
    print()
    print(_cols(("작업", "진행 방식", "호출", "환산", "최대 문맥", "다시 쓰기", "제목"), widths))
    for tid, recs in rows:
        tot = usage.total(recs)
        share = collections.Counter()
        for r in recs:
            share[usage.way_label(r)] += r["weighted"]
        ways = [w for w, _ in share.most_common()]
        way = ways[0] + (" 외 {}".format(len(ways) - 1) if len(ways) > 1 else "")
        print(_cols((tid, way, tot["calls"], tk(tot["weighted"]), tk(tot["max_ctx"]), tot["rewrites"],
                     _clip_text(tasks[tid].get("title"), 40)), widths))
    groups = collections.OrderedDict()
    for tid, recs in rows:
        for r in recs:
            g = groups.setdefault((r.get("agent"), usage.way_label(r)), {"tasks": set(), "sum": usage.empty_sum()})
            g["tasks"].add(tid)
            usage.add_sum(g["sum"], r)
    print()
    print("진행 방식별 — 작업마다 그 방식으로 쓴 몫을 더함 (같은 유형끼리 보려면 --type paper 처럼)")
    widths = (7, 30, -5, -6, -8, -9, -8, -9)
    print("  " + _cols(("AI", "진행 방식", "작업", "호출", "환산", "작업당", "호출당", "다시 쓰기"), widths))
    for (agent, way), g in sorted(groups.items(), key=lambda kv: -kv[1]["sum"]["weighted"]):
        sm, n = g["sum"], len(g["tasks"])
        print("  " + _cols((agent, way, n, sm["calls"], tk(sm["weighted"]), tk(sm["weighted"] / n),
                            tk(sm["weighted"] / max(sm["calls"], 1)), sm["rewrites"]), widths))


def cmd_group(store, args):
    """결과물 묶기: 연관 결과물(그림 · 표 · 스크립트 …)을 리포트 아래로. 보기 · 직접 묶기 · 빼기 · 자동."""
    if args.all:
        if not args.auto:
            raise DevTrackError("--all 은 --auto 와 함께 씁니다 (모든 작업의 예전 결과물을 리포트 아래로)")
        tids = [t["id"] for t in store.all_tasks()]
    elif not args.task:
        raise DevTrackError("작업 ID 를 적으세요 (모든 작업은 --all --auto)")
    else:
        tids = [args.task]
    if args.release:
        out = store.ungroup_artifacts(tids[0], args.release, author=args.author)
        return _out(args, {"task": tids[0], "released": out},
                    "묶음에서 뺌: {} (결과물 목록에 따로 보임)".format(", ".join(out)) if out else "묶여 있던 결과물이 없습니다")
    if args.redo and not args.auto:
        raise DevTrackError("--redo 는 --auto 와 함께 씁니다 (자동으로 묶은 것을 풀고 지금 규칙으로 다시 묶음)")
    if args.auto:
        if args.ids:
            raise DevTrackError("--auto 에는 결과물 ID 를 적지 않습니다")
        res = {}
        for tid in tids:
            got = store.auto_group(tid, author=args.author, redo=args.redo)
            if got["grouped"] or got["released"]:
                res[tid] = got
                moved = {i for ids in got["grouped"].values() for i in ids}
                out = [x for x in got["released"] if x not in moved]
                if out:
                    _info("{} 묶음에서 풀림: {}".format(tid, ", ".join(out)))
                for owner, ids in got["grouped"].items():
                    _info("{} {} ← {}".format(tid, owner, ", ".join(ids)))
        n = sum(len(ids) for g in res.values() for ids in g["grouped"].values())
        r = sum(1 for g in res.values() for x in g["released"]
                if not any(x in ids for ids in g["grouped"].values()))
        text = ("연관 결과물 {}개를 묶었습니다".format(n) if n else "새로 묶을 결과물이 없습니다") + \
            (" · 묶음에서 풀린 것 {}개".format(r) if r else "")
        return _out(args, res, text)
    if args.ids:
        if len(args.ids) < 2:
            raise DevTrackError("묶을 결과물과 그 아래에 둘 결과물을 적으세요: devtrack group {} F-3 F-4 F-5".format(tids[0]))
        moved = store.group_artifacts(tids[0], args.ids[0], args.ids[1:], author=args.author)
        return _out(args, {"task": tids[0], "parent": args.ids[0], "grouped": moved},
                    "{} 아래에 묶음: {}".format(args.ids[0].upper(), ", ".join(moved)) if moved else "이미 묶여 있습니다")
    t = store.load(tids[0])
    groups = [(a, [k for k in t.get("artifacts", []) if k.get("parent") == a["id"]]) for a in t.get("artifacts", [])
              if not a.get("parent")]
    if args.json:
        return _out(args, [{"id": a["id"], "title": a["title"], "children": [k["id"] for k in ks]} for a, ks in groups])
    for a, ks in groups:
        print("{} [{}] {}{}".format(a["id"], a.get("kind"), a["title"], "  (연관 {})".format(len(ks)) if ks else ""))
        for k in ks:
            print("  └ {} [{}] {}".format(k["id"], k.get("kind"), k["title"]))
    return 0


def _load_json(path):
    try:
        if path == "-":
            return json.load(sys.stdin)
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as e:
        raise DevTrackError("JSON 을 읽을 수 없습니다 ({}): {}".format(path, e))


def cmd_review(store, args):
    if not args.paths and not args.findings:
        raise DevTrackError("리포트 파일 또는 --findings 중 하나는 지정하세요")
    if args.findings:
        rv = store.set_review(args.task, _load_json(args.findings), author=args.author)
        f = rv.get("findings", [])
        _info("검토 결과 기록: 항목 {}개 (열림 {})".format(len(f), sum(1 for x in f if x["status"] == "open")))
        if not args.paths:
            _out(args, rv, " ".join(x["id"] for x in f))
            return 0
    desc = _text(args.desc, args.desc_file)
    is_md = lambda p: os.path.splitext(p)[1].lower() in (".md", ".markdown")  # noqa: E731
    stem = lambda p: os.path.splitext(os.path.abspath(os.path.expanduser(p)))[0]  # noqa: E731
    given_pdf = {stem(p) for p in args.paths if p.lower().endswith(".pdf")}
    arts = []

    def register(path, title, description):
        before = {a["id"] for a in store.load(args.task).get("artifacts", [])}
        art = store.add_artifact(args.task, path=path, kind=args.kind, title=title, description=description,
                                 category="review", author=args.author, replace_same_name=True)
        if art.get("unchanged"):
            _info("변경 없음: {} — {} (같은 내용이 이미 등록됨)".format(art["id"], art["title"]))
        elif art["id"] in before:
            _info("리뷰 리포트 갱신: {} — {} (v{})".format(art["id"], art["title"], art["version"]))
        else:
            _info("리뷰 리포트 등록: {} — {} ({})".format(art["id"], art["title"], art["kind"]))
        arts.append(art)
        return art

    for i, path in enumerate(args.paths):
        title = args.title
        if title and i:
            title = "{} ({})".format(title, os.path.splitext(path)[1].lstrip(".").upper() or i + 1)
        art = register(path, title, desc if i == 0 else None)
        # --pdf: Markdown 이 새로 올라오거나 바뀌었을 때만 PDF 를 만든다 (같은 내용이면 PDF 도 그대로)
        if args.pdf and is_md(path) and stem(path) not in given_pdf and not art.get("unchanged"):
            from . import pdf as pdfmod
            try:
                out = pdfmod.markdown_to_pdf(path)
                _info("PDF 변환: {}".format(out))
                register(out, "{} (PDF)".format(args.title) if args.title else None, None)
            except DevTrackError as e:
                _info("경고: {}".format(e))
                store.add_log(args.task, "리뷰 리포트 PDF 변환 실패", kind="warning", detail=str(e),
                              author=args.author)
    _out(args, arts, "\n".join(a["id"] for a in arts))
    return 0


def cmd_svgcheck(store, args):
    """SVG 도식 점검 (+ PNG 미리보기). 오류(안전 · 형식)가 있으면 1, 경고만 있으면 0."""
    from . import svgcheck
    results, bad = [], False
    for path in args.files:
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            raise DevTrackError("파일을 찾을 수 없습니다: {}".format(path))
        r = svgcheck.check(path)
        if args.png is not None and r["size"] and not r["errors"]:
            out_dir = os.path.abspath(os.path.expanduser(args.png)) if args.png else os.path.dirname(path)
            png = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + ".png")
            try:
                r["png"] = svgcheck.render_png(path, png, r["size"])
            except DevTrackError as e:
                r["png_error"] = str(e)
        bad = bad or bool(r["errors"])
        results.append(r)
    if args.json:
        _out(args, results)
        return 1 if bad else 0
    for r in results:
        n = len(r["errors"]) + len(r["warnings"])
        print("{} — 상자 {} · 글자 {}: {}".format(os.path.basename(r["file"]), r["shapes"], r["texts"],
                                              "문제 없음" if not n else "오류 {} · 경고 {}".format(
                                                  len(r["errors"]), len(r["warnings"]))))
        for e in r["errors"]:
            print("  ✗ " + e)
        for w in r["warnings"]:
            print("  ⚠ " + w)
        if r["skipped"]:
            print("  · 회전 · 기울인 도형 {}개는 모양 검사를 건너뜀".format(r["skipped"]))
        if r.get("png"):
            print("  미리보기: " + r["png"])
        elif r.get("png_error"):
            print("  미리보기 못 만듦: " + r["png_error"])
    sys.stdout.flush()
    if any(r["warnings"] for r in results):
        _info("글자 폭은 어림값입니다 — 미리보기(PNG)로 함께 확인하세요")
    return 1 if bad else 0


def cmd_pptx(store, args):
    """슬라이드 · 포스터 설명(JSON) → PowerPoint(.pptx) (+ 미리보기 PDF · PNG). 표준 라이브러리만."""
    from . import pptx
    if args.example:
        print(json.dumps(pptx.EXAMPLE_POSTER if args.example == "poster" else pptx.EXAMPLE_SLIDES, ensure_ascii=False,
                         indent=2))
        return 0
    if not args.spec:
        raise DevTrackError("슬라이드 설명 JSON 을 주세요 (형식: devtrack pptx --example slides · --example poster)")
    spec_path = os.path.abspath(os.path.expanduser(args.spec))
    spec = pptx.load_spec(spec_path)
    base = os.path.dirname(spec_path)
    stem = os.path.splitext(spec_path)[0]
    if args.check:
        deck, slides = pptx.layout(spec, base)
        out = None
    else:
        out = os.path.abspath(os.path.expanduser(args.output)) if args.output else stem + ".pptx"
        deck, slides = pptx.write_pptx(spec, out, base)
    result = {"pptx": out, "slides": len(slides), "warnings": deck.warnings}
    if args.pdf is not None:
        pdf = os.path.abspath(os.path.expanduser(args.pdf)) if args.pdf else (os.path.splitext(out or spec_path)[0] + ".pdf")
        try:
            result["pdf"] = pptx.preview_pdf(deck, slides, pdf)
        except DevTrackError as e:
            result["pdf_error"] = str(e)
    if args.png is not None:
        d = os.path.abspath(os.path.expanduser(args.png)) if args.png else stem + "-preview"
        try:
            result["png"] = pptx.preview_png(deck, slides, d)
        except DevTrackError as e:
            result["png_error"] = str(e)
    if args.json:
        _out(args, result)
        return 0
    print("{} — 슬라이드 {}장{}".format(os.path.basename(out) if out else "점검", len(slides),
                                    " · 경고 {}".format(len(deck.warnings)) if deck.warnings else " · 문제 없음"))
    for w in deck.warnings:
        print("  ⚠ " + w)
    if out:
        print("  pptx: " + out)
    if result.get("pdf"):
        print("  미리보기 PDF: {} (PowerPoint 와 줄바꿈이 조금 다를 수 있음)".format(result["pdf"]))
    if result.get("png"):
        print("  미리보기 PNG: {} … ({}장)".format(result["png"][0], len(result["png"])))
    for k in ("pdf_error", "png_error"):
        if result.get(k):
            print("  미리보기 못 만듦: " + result[k])
    return 0


def cmd_withdraw(store, args):
    ap = store.withdraw_approval(args.task, args.approval, reason=args.message or "", author=args.author)
    _out(args, ap, "{} {} 철회: {}".format(normalize_task_id(args.task), ap["id"], ap["title"]))


def cmd_doc(store, args):
    """작업이 다루는 문서 파일 경로 (시각화 · 요약할 때 읽을 것). --figures 는 그림 파일 (슬라이드 · 포스터용)."""
    if args.figures:
        figs = store.task_figures(args.task)
        if args.json:
            _out(args, figs)
            return 0
        if not figs:
            _info("그림 결과물이 없습니다 — {} 와 연결된 작업".format(normalize_task_id(args.task)))
        for f in figs:
            print("{}\n    {} {} {}{}".format(f["path"], f["task"], f["id"], f.get("title") or "",
                                            " (v{})".format(f["version"]) if f["version"] > 1 else ""))
        return 0
    docs = store.task_documents(args.task)
    if not docs:
        raise DevTrackError("{} 에서 문서를 찾지 못했습니다 — 문서 경로를 직접 주세요 (논문 작업이면 devtrack paper {} 로 "
                            "원고 폴더를 먼저 만들 수 있음)".format(normalize_task_id(args.task), normalize_task_id(args.task)))
    if args.json:
        _out(args, docs if args.all else docs[0])
        return 0
    for d in docs if args.all else docs[:1]:
        label = "{}{}".format(d["label"], " · {} {}{}".format(d["id"], d.get("title") or "", " (v{})".format(
            d["version"]) if d.get("version", 1) > 1 else "") if d.get("id") else "")
        if args.all:
            print("{}\n    {}".format(d["path"], label))
        else:
            print(d["path"])
            sys.stdout.flush()
            _info("  " + label)
    return 0


def cmd_text(store, args):
    """문서의 글자를 뽑는다 — Word(.docx)는 표준 라이브러리로, PDF 는 pdftotext 로 (문서 리뷰에서 AI 가 읽는 용도)."""
    path = os.path.expanduser(args.file)
    if not os.path.isfile(path):
        raise DevTrackError("파일을 찾을 수 없습니다: {}".format(args.file))
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        from .docx import docx_to_markdown
        text = docx_to_markdown(path)
    elif ext == ".pdf":
        exe = shutil.which("pdftotext")
        if not exe:
            raise DevTrackError("pdftotext 가 없습니다 (poppler-utils) — PDF 는 AI 가 직접 읽거나 pdftotext 를 설치하세요")
        try:
            text = subprocess.run([exe, "-layout", "-enc", "UTF-8", path, "-"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, check=True, timeout=args.timeout).stdout.decode("utf-8", "replace")
        except subprocess.CalledProcessError as e:
            raise DevTrackError("pdftotext 실패: {}".format(e.stderr.decode("utf-8", "replace").strip()))
        except subprocess.TimeoutExpired:
            raise DevTrackError("pdftotext 시간 초과 ({}초)".format(args.timeout))
    elif ext == ".doc":
        raise DevTrackError("옛 Word 형식(.doc)은 읽지 못합니다 — Word 에서 .docx 나 PDF 로 저장해 주세요")
    else:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    if args.output:
        with open(os.path.expanduser(args.output), "w", encoding="utf-8") as fh:
            fh.write(text)
        _info("저장: {} ({}자)".format(args.output, len(text)))
        _out(args, {"output": args.output, "chars": len(text)}, args.output)
    else:
        sys.stdout.write(text)
    return 0


def cmd_pdf(store, args):
    from . import pdf as pdfmod
    out = pdfmod.markdown_to_pdf(args.markdown, args.output, timeout=args.timeout)
    _out(args, {"pdf": out}, out)
    return 0


def cmd_latex(store, args):
    from . import latex
    task = store.load(args.task)
    tex_abs = os.path.abspath(os.path.expanduser(args.tex))
    repo = (task.get("repo") or {}).get("path")
    source = os.path.relpath(tex_abs, repo) if repo and tex_abs.startswith(repo.rstrip("/") + "/") else args.tex
    if args.pdf:
        result = latex.from_existing(args.tex, args.pdf)
    else:
        _info("LaTeX 컴파일 중: {}".format(args.tex))
        result = latex.compile_tex(args.tex, engine=args.engine, timeout=args.timeout)
    b = store.record_build(args.task, source, result, author=args.author)
    if b["status"] == "ok":
        wc = latex.warning_count(b["warnings"])
        _out(args, b, "{} 성공: {}쪽{} (PDF {})".format(b["id"], b.get("pages") or "?",
                                                       ", 경고 {}".format(wc) if wc else "", b.get("pdf")))
        return 0
    first = (b["errors"] or [{"message": "?"}])[0]
    _out(args, b, "{} 실패: {}{}".format(b["id"], first["message"],
                                         " (줄 {})".format(first["line"]) if first.get("line") else ""))
    return 1


_PAPER_MISSING = (
    ("ext", "확장자를 빼야 할 그림", "같은 이름의 다른 형식만 있습니다 — \\includegraphics{fig_name} 처럼 확장자 없이 부르세요"),
    ("format", "LaTeX 가 바로 쓰지 못하는 형식의 그림", "SVG · GIF 등은 \\includegraphics 로 부를 수 없습니다 — PDF 나 PNG 로 만들어 같은 이름으로 올리세요"),
    ("path", "LaTeX 가 찾지 못하는 그림", "\\graphicspath{{figures/}} 를 넣거나 그림 폴더 이름을 맞추세요"),
    ("none", "그림 결과물이 없는 그림", "같은 파일 이름(확장자 무관)으로 그림을 결과물로 올리세요 — devtrack artifact <TID> figures/<이름>.png"),
)


def _paper_lines(st, brief=False):
    """원고 폴더 상태 → 출력 줄. brief: 결과물을 올린 뒤 한 줄 요약."""
    rel = os.path.relpath(st["dir"], os.path.dirname(os.path.dirname(os.path.dirname(st["dir"]))))
    tex = [f for f in st["files"] if f.lower().endswith(".tex")]
    if brief:
        miss = len(st["missing"]) + len(st.get("missing_bib") or [])
        return ["원고 폴더 갱신: {} — 원고 {}개 · 그림 {}/{}개{}".format(
            rel, len(tex), len(st["figures"]), len(st["refs"]),
            " · 확인할 것 {}개 (devtrack paper {})".format(miss, st["task"]) if miss else "")]
    lines = ["원고 폴더: {}".format(st["dir"])]
    if not st["files"]:
        lines.append("  아직 원고(.tex · .bib) 결과물이 없습니다 — 원고를 결과물로 올리면 만들어집니다")
        return lines
    lines.append("  원고: " + " · ".join(st["files"]))
    folders = sorted({os.path.dirname(f) for f in st["figures"]})
    lines.append("  그림: {}개 (원고가 부르는 그림 {}개{})".format(
        len(st["figures"]), len(st["refs"]), " · 폴더 " + ", ".join(d + "/" for d in folders) if folders else ""))
    if st.get("missing_bib"):
        lines.append("  참고문헌 파일 없음: {} — 원고가 \\bibliography 로 부릅니다. 그 이름의 .bib 를 결과물로 올리세요".format(
            ", ".join(st["missing_bib"])))
    if tex and not st.get("graphicspath") and st["refs"]:
        lines.append("  참고: \\graphicspath{{figures/}} 가 없습니다 — 그림은 figures/ 에 두고 확장자 없이 부르는 것을 권합니다")
    for key, label, hint in _PAPER_MISSING:
        items = [m for m in st["missing"] if m["reason"] == key]
        if not items:
            continue
        shown = ", ".join("{}{}".format(m["ref"], " → " + ", ".join(m["found"]) if m["found"] else "") for m in items[:6])
        lines.append("  {} {}개: {}{}".format(label, len(items), shown, " 외 {}개".format(len(items) - 6) if len(items) > 6 else ""))
        lines.append("    " + hint)
    return lines


def cmd_paper(store, args):
    st = store.rebuild_paper(args.task)
    _out(args, st, "\n".join(_paper_lines(st)))
    return 0


def cmd_request(store, args):
    commit = None
    if args.commit:
        commit = {"repo": args.repo, "branch": args.branch, "message": _text(args.message, args.message_file),
                  "files": args.files, "push": not args.no_push, "remote": args.remote}
    ap = store.request_approval(args.task, args.title, description=_text(args.desc, args.desc_file) or "",
                                kind=args.kind, artifact_ids=args.artifact, commit=commit, author=args.author,
                                choices=args.choices, choices_label=args.choices_label,
                                skip_review=getattr(args, "skip_review", False))
    excluded = (ap.get("action") or {}).get("excluded")
    if excluded:
        _info("diff · 커밋에서 뺀 파일: {} (넣으려면 --files 에 이름을 그대로)".format(gitops.excluded_text(excluded)))
    act = ap.get("action") or {}
    if act.get("ahead"):
        _info("아직 올리지 않은 앞선 커밋 {}개도 함께 올라갑니다 (승인 요청에 표시): {}{}".format(
            act["ahead_count"], " · ".join("{} {}".format(c["commit"][:8], c["subject"]) for c in act["ahead"][:5]),
            " — 원격 저장소를 가져온 적이 없어 이미 올라간 것도 셌을 수 있습니다 (git fetch {} 뒤 다시 요청하면 정확함)".format(act["remote"]) if act.get("ahead_unknown") else ""))
    _info("승인 요청 등록: {} {} — 웹에 알림으로 표시됩니다".format(normalize_task_id(args.task), ap["id"]))
    _note_reminder(store, args.task)
    _out(args, ap, ap["id"])


def cmd_decide(store, args):
    ap = store.decide(args.task, args.approval, args.decision, comment=args.message or "", by=args.by or USER,
                      selected=args.select)
    _mark_told(store, args, {"type": "decision", "task_id": normalize_task_id(args.task), "id": ap["id"], "ts": ap.get("decided_at")})
    sel = " (선택: {})".format(", ".join(ap["selected"])) if ap.get("selected") else ""
    _out(args, ap, "{} {} → {}{}".format(normalize_task_id(args.task), ap["id"], ap["status"], sel))


def cmd_wait(store, args):
    tid = normalize_task_id(args.task)
    aid = normalize_item_id(args.approval, "A")
    deadline = time.time() + args.timeout if args.timeout else None
    while True:
        t = store.load(tid)
        ap = next((a for a in t.get("approvals", []) if a["id"] == aid), None)
        if ap is None:
            raise DevTrackError("승인 요청을 찾을 수 없습니다: {} {}".format(tid, aid))
        if ap["status"] != "pending":
            store.ack_decision(tid, aid)
            lines = [ap["status"]]
            if ap.get("selected") is not None:
                lines.append("선택: " + (", ".join(ap["selected"]) or "(없음)"))
                lines.extend(_choice_label_lines(_choice_labels(ap)))
            if ap.get("comment"):
                lines.append("코멘트: " + ap["comment"])
            _out(args, ap, "\n".join(lines))
            return 0 if ap["status"] == "approved" else 2
        if deadline and time.time() >= deadline:
            _out(args, ap, "pending")
            _info("시간 초과: 아직 결정되지 않았습니다")
            return 3
        time.sleep(max(1, args.interval))


def cmd_apply(store, args):
    r = store.apply_approval(args.task, args.approval, force=args.force, dry_run=args.dry_run, author=args.author,
                             message=_text(args.message, args.message_file))
    if r.get("routing"):
        _out(args, r, "{} {}\n{}\n{}".format("[dry-run] 이렇게 바뀔 예정:" if r["dry_run"] else "선택표를 바꿨습니다:", r["path"], json.dumps(r["table"], ensure_ascii=False, indent=2), r["undo"]))
        return 0
    if r.get("dry_run"):
        _out(args, r, "[dry-run] {repo} ({branch}) 에 커밋 예정: {message}".format(**r))
        return 0
    if r.get("push_error"):
        _out(args, r, "커밋 {} 완료, 푸시 실패 (원인을 고친 뒤 같은 apply 를 다시 실행하면 올리기만 합니다):\n{}".format(r["commit"][:8], r["push_error"]))
        return 1
    _out(args, r, "커밋 {}{} 완료".format(r["commit"][:8], " 및 푸시" if r["pushed"] else ""))
    return 0


def cmd_send(store, args):
    e = store.send_agent_message(args.task, _text(args.message, args.message_file), author=args.author)
    _info("{} 에 AI 메시지 {} 를 보냈습니다 — 그 작업의 AI 가 받은 편지함에서 받습니다".format(
        normalize_task_id(args.task), e["id"]))
    _out(args, e, e["id"])


def cmd_review_request(store, args):
    r = store.review_request(args.task, reviewer=args.reviewer, rounds=args.rounds, model=args.model,
                             effort=args.effort, note=_text(args.message, None) or "", files=args.files,
                             author=args.author, same_session=args.same_session, doc=args.doc, venue=args.venue,
                             response=args.response)
    if r.get("kind") == "doc":
        lines = ["{}차 심사 요청 → {} ({}{}) · 최대 {}번".format(r["round"], r["reviewer"], r["task"],
                                                         " 새 심사 작업" if r["created"] else "", r["rounds"]),
                 "  원고: {}{}".format(", ".join(x for x in (r.get("file"), r.get("manuscript")) if x),
                                     " · 지난 심사 이후 바뀐 부분 {} (+{} −{})".format(
                                         r["since"], r["stat"]["additions"], r["stat"]["deletions"]) if r.get("since") else ""),
                 ]
        if r.get("response"):
            lines.append("  답변서: {}{}".format(r["response"], " (답한 항목 {})".format(" · ".join(r["answered"]))
                                                 if r.get("answered") else ""))
        if r.get("record"):
            lines.append("  심사 · 답변 기록: {} (논문 작업 {} 의 결과물 — 차례마다 새 버전)".format(
                r["record"], normalize_task_id(args.task)))
        fg = r.get("figures") or {}
        if fg.get("count"):
            chg = ", ".join("{} {}".format(label, len(fg[k])) for k, label in (("changed", "바뀜"), ("new", "새 그림"),
                                                                             ("removed", "빠짐")) if fg.get(k))
            lines.append("  그림: {}개 붙임{}".format(fg["count"], " ({})".format(chg) if chg else ""))
        if fg.get("missing"):
            lines.append("  찾지 못한 그림 {}개 (심사에 빠짐): {}".format(len(fg["missing"]), ", ".join(fg["missing"][:8])))
        lines.append("  판정은 {} 에 [AI 메시지] 로 옵니다 (심사위원 AI 가 켜져 있어야 함)".format(normalize_task_id(args.task)))
        _out(args, r, "\n".join(lines))
        return
    lines = ["{}차 리뷰 요청 → {} ({}{}) · 최대 {}번".format(r["round"], r["reviewer"], r["task"],
                                                     " 새 리뷰 작업" if r["created"] else "", r["rounds"]),
             "  변경: 파일 {files}개 +{additions} −{deletions}".format(**r["stat"])]
    if r["excluded"]:
        lines.append("  diff 에서 뺀 파일: " + gitops.excluded_text(r["excluded"]))
    runner = "codex" if agent_key(r["reviewer"]) == "codex" else "claude"
    lines.append("  결과는 {} 에 [AI 메시지] 로 옵니다 (리뷰어가 켜져 있어야 함: devtrack watch --{} · 또는 그 AI 의 대기 모드)".format(
        normalize_task_id(args.task), runner))
    if agent_key(r["reviewer"]) == agent_key(store.load(args.task).get("agent")):
        lines.append("  같은 AI 라도 리뷰는 이 대화가 아닌 다른 대화가 합니다 — devtrack watch --{} 가 새 대화로 처리합니다".format(runner))
    _out(args, r, "\n".join(lines))


def cmd_review_done(store, args):
    r = store.review_done(args.task, verdict=args.verdict, summary=args.message or "", author=args.author)
    t = store.load(args.task)
    from .store import JOURNAL_VERDICT_LABEL
    label = {"approve": "통과", "request_changes": "수정 필요"}.get(r["verdict"]) or JOURNAL_VERDICT_LABEL.get(r["verdict"], r["verdict"])
    _out(args, r, "{}차 결과 → {}: {}{}".format(
        r["round"], (t.get("review_of") or {}).get("task"), label,
        " (열린 항목 {})".format(", ".join(r["open"])) if r["open"] else ""))


def cmd_comment(store, args):
    e = store.add_user_comment(args.task, args.message, artifact=args.artifact)
    _mark_told(store, args, {"type": "comment", "task_id": normalize_task_id(args.task), "id": e["id"]})
    _out(args, e, e["id"])


def _comment_artifact_lines(it):
    """결과물 화면에서 보낸 메시지: 어느 결과물(버전)에 대한 것인지와, 고친 결과물을 같은 결과물의 새 버전으로 올리는 방법."""
    fid, tid = it["artifact"], it["task_id"]
    if it.get("artifact_missing"):
        return [_indent("→ 결과물 {} 은(는) 지워졌습니다".format(fid))]
    out = []
    if it.get("artifact_file"):
        out.append(_indent("→ 결과물 파일 (지금 v{}): {}".format(it.get("artifact_latest") or 1, it["artifact_file"])))
    elif it.get("artifact_url"):
        out.append(_indent("→ 결과물 주소: " + it["artifact_url"]))
    name = it.get("artifact_filename")
    if name and it.get("artifact_file"):
        how = ("devtrack review {} <고친 {}>".format(tid, name) if it.get("artifact_category") == "review" else
               "devtrack artifact {} <고친 {}> --replace".format(tid, name))
        out.append(_indent("  고친 결과물은 같은 파일 이름으로 올리면 {} 의 새 버전이 됩니다: {}".format(fid, how)))
    return out


def _sent_lines(it):
    """함께 보낸 파일 (GitHub 우편함) — AI 가 바로 열 수 있게 파일 경로와, Word · PDF 는 글자 뽑는 명령."""
    out = []
    for a in it.get("attachments") or []:
        name = a.get("filename") or ""
        how = ""
        if os.path.splitext(name)[1].lower() in (".docx", ".pdf"):
            how = " — 글자: devtrack text {}".format(shlex.quote(a["file"]))
        out.append(_indent("→ 보낸 파일 {} {}: {}{}".format(a["id"], name, a.get("file") or "(파일 없음)", how)))
    return out


def _format_inbox(items):
    out, led = [], set()
    for it in items:
        if it["type"] == "new_task":
            who = "담당 미정 — 먼저 시작한 AI 가 맡음" if is_unassigned(it.get("agent")) else "담당 " + it["agent"]
            spec = models.spec_label(it.get("model"), it.get("effort"))
            if spec:
                who += " · 모델 " + spec
            rv = it.get("review")
            doc = bool(rv and rv.get("kind") == "doc")
            if rv:
                rspec = models.spec_label(rv.get("model"), rv.get("effort"))
                who += " · 끝나면 {}{} {} (최대 {}번)".format(rv["reviewer"], " " + rspec if rspec else "",
                                                        "심사" if doc else "리뷰", rv["rounds"])
            rs = it.get("resumed")
            out.append("[{}] {} {} ({} · {})".format("재개" if rs else "새 작업", it["task_id"], it["title"],
                                                   it["task_type"], who))
            if rs:
                out.append(_indent("↻ 사용자가 취소했던 작업을 다시 시작했습니다{} — 처음부터 하지 말고 지난 기록 · 결과물 · 인계 메모"
                                   "(devtrack show {} --brief)를 보고 이어서 하세요. 원래 지시:".format(
                                       " (메모: {})".format(rs["note"]) if rs.get("note") else "", it["task_id"])))
            if it.get("instruction"):
                out.append(_indent(it["instruction"]))
            out.extend(_sent_lines(it))
            out.append(_indent("→ devtrack start {task_id}".format(**it)))
            if it.get("lang") == "en":
                out.append(_indent(_lang_line({"lang": "en"})))
            out.extend(_skill_hints(it))
            if it.get("related"):
                out.append(_indent("→ 관련 작업 {}: 먼저 devtrack show <작업> --brief (인계 메모) 를 읽고, 리포트 · 파일은 필요한 것만"
                                   .format(", ".join(it["related"]))))
            if rv and doc:
                out.append(_indent("→ 원고를 다 쓰면 devtrack review-request {}{} 로 {} 에게 {}심사위원 관점의 심사를 받습니다. "
                                   "판정은 [AI 메시지] 로 오고, 고친 뒤에는 답변서와 함께 다시 요청 (--response)".format(
                                       it["task_id"], "" if rv.get("doc") else " --doc <원고 파일>", rv["reviewer"],
                                       rv["venue"] + " " if rv.get("venue") else "저널 ")))
            elif rv:
                out.append(_indent("→ 개발이 끝나면 커밋 승인 요청 전에 devtrack review-request {} 로 {} 의 리뷰를 받습니다 "
                                   "(결과는 [AI 메시지] 로 옴)".format(it["task_id"], rv["reviewer"])))
        elif it["type"] == "comment" and it.get("artifact"):
            ver = it.get("artifact_version")
            out.append("[메시지] {} {} — 결과물 {} '{}'{} 에 대해: {}".format(
                it["task_id"], it["id"], it["artifact"], it.get("artifact_title") or "",
                " (v{})".format(ver) if ver and ver > 1 else "", it["message"]))
            out.extend(_comment_artifact_lines(it))
            out.extend(_sent_lines(it))
            out.extend(_skill_hints(it))
        elif it["type"] == "comment":
            out.append("[메시지] {task_id} {id}: {message}".format(**it))
            out.extend(_sent_lines(it))
            out.extend(_skill_hints(it))
        elif it["type"] == "agent_message":
            lines = it["message"].splitlines() or [""]
            out.append("[AI 메시지] {} {} ({} 이(가) 보냄): {}".format(it["task_id"], it["id"], it.get("sender") or "AI",
                                                                    lines[0]))
            out.extend(_indent(x) for x in lines[1:])
        elif it["type"] == "run":
            lines = it["message"].splitlines() or [""]
            out.append("[실행 알림] {} {}".format(it["task_id"], lines[0]))
            rid = it.get("run") or "<실행>"
            if it.get("wave"):  # 카드 묶음 (devtrack delegate)
                out.append(_indent("→ 결과 보고: devtrack cards {t} --wave {w} · 다시 돌리기: devtrack delegate {t} --retry <카드> "
                                   "[--tier …]".format(t=it["task_id"], w=it["wave"])))
            elif it.get("event") == "stalled":
                out.append(_indent("→ 실행은 계속되고 있습니다. 로그에서 막힌 곳을 찾으세요: devtrack runs {t} {r} --log 80 · "
                                   "멈추기: devtrack runs {t} {r} --stop · 계속 기다리기: devtrack runs {t} {r} --wait"
                                   .format(t=it["task_id"], r=rid)))
            else:
                out.append(_indent("→ 결과 · 마지막 출력: devtrack runs {} {}".format(it["task_id"], rid)))
        elif it["type"] == "cancelled":
            out.append("[취소] {task_id} {title} — 사용자가 작업을 취소했습니다. 이 작업은 중단하세요.".format(**it))
            if it.get("reason"):
                out.append(_indent("사유: " + it["reason"]))
        elif it["type"] == "deleted":
            out.append("[삭제] {task_id} {title} — 사용자가 작업을 삭제했습니다. 이 작업은 중단하고 더 기록하지 마세요.".format(**it))
        elif it["type"] == "completed":
            out.append("[완료 처리] {task_id} {title} — 사용자가 작업을 완료로 처리했습니다. 이 작업은 여기서 멈추세요.".format(**it))
            if it.get("reason"):
                out.append(_indent("메모: " + it["reason"]))
        else:
            out.append("[결정] {task_id} {id} '{approval_title}' → {decision}".format(**it))
            if it.get("selected"):
                out.append(_indent("선택: " + ", ".join(it["selected"])))
                out.extend(_indent(x) for x in _choice_label_lines(it.get("selected_labels")))
            if it.get("comment"):
                out.append(_indent("코멘트: " + it["comment"]))
            if it["decision"] == "approved" and it.get("has_action"):
                out.append(_indent("→ devtrack apply {task_id} {id}".format(**it)))
        # 어떤 입력으로 깨어나도(카드 묶음 알림 · 메시지 · 결정) 새 대화가 감독 규칙부터 읽게 — 작업마다 한 번
        if it.get("orchestrate") and it["type"] not in NOTICE_TYPES and it["task_id"] not in led:
            led.add(it["task_id"])
            out.append(_indent(_orchestrate_line(it["task_id"])))
    return out


# 논문 · 문서 작업에서 시각화(요약 + 도식)를 부탁하는 말 — inbox 가 /visualize-doc 스킬을 가리킨다
VISUAL_RE = re.compile(r"시각화|도식|모식도|도해|개념도|구조도|흐름도|다이어그램|마인드\s*맵|그림으로\s*(정리|보여|설명|요약)|"
                       r"visuali[sz]|diagram|schematic|infographic|mind\s*map", re.I)
VISUAL_TYPES = ("paper", "docreview", "visualization", "visual")
# 결과물을 만드는 유형: 메시지가 오면 그 스킬의 후속 요청 절차로 (같은 이름으로 새 버전)
FOLLOWUP_TYPES = ("slides", "poster", "visual")
_DOC_FILE_RE = re.compile(r"\.(pdf|docx|tex|md)\b", re.I)
SKILLS_DIR = os.path.join(REPO_ROOT, "integrations", "claude-skills")
VISUAL_SKILL = os.path.join(SKILLS_DIR, "visualize-doc", "SKILL.md")
# 그 밖의 과학 글쓰기 스킬: (스킬, 알아볼 말, 작업 유형 — None 이면 모두, 안내)
SKILL_HINTS = (
    ("make-slides", re.compile(r"발표\s*자료|슬라이드|\bppt|pptx|presentation|\bslides?\b|\btalk\b", re.I), None,
     "발표 자료 요청: /make-slides {tid} 스킬로 진행 (devtrack pptx)"),
    ("make-poster", re.compile(r"포스터|\bposter", re.I), None, "포스터 요청: /make-poster {tid} 스킬로 진행 (devtrack pptx)"),
    ("write-paper", re.compile(r"(초안|원고|본문|초록|[0-9]+\s*장|절|답변서|수정본).{0,12}(써|쓰|작성|고쳐|다듬|보강)|"
                               r"response to (the )?reviewers|\bdraft|\bwrite\b|\brevise\b", re.I), ("paper",),
     "논문 작성 요청: /write-paper {tid} 스킬로 진행 (근거 장부 · [[MISSING]] · devtrack latex)"),
)


DUAL_RE = re.compile(r"교차\s*리뷰|두\s*AI.{0,20}리뷰|(Claude|Codex)\s*(와|과|랑|하고|,|·|and|&)\s*(Claude|Codex).{0,25}(리뷰|review)|/review-pr[^\n]*\bdual\b|\bdual[- ]review|"
                     r"\bcross[- ]review", re.I)  # "PR 두 개 둘 다 리뷰" 같은 말은 아님
_ASK_RE = re.compile(r"만들|작성|준비|써\s*주|써줘|해\s*주|해줘|부탁|그려|정리해|고쳐|\bmake\b|\bcreate\b|\bprepare\b|"
                     r"\bbuild\b|\bdraft\b|\bwrite\b|\brevise\b|please", re.I)


def _skill_hints(it):
    """시각화 · 발표 자료 · 포스터 · 논문 작성 요청이면 스킬 안내 (스킬 도구가 없는 AI 는 SKILL.md 를 읽음).
    메시지는 메시지 글만, 새 작업은 제목 · 지시를 본다. 발표 자료 · 포스터 · 논문 작성은 요청하는 말(만들어 · 작성 …)이 있을 때만.
    시각화 작업 유형은 문서 파일을 말했을 때만 시각화 스킬로 (데이터 가시화와 구분)."""
    keys = ("message",) if it.get("type") == "comment" else ("title", "instruction")
    text = " ".join(str(it.get(k) or "") for k in keys)
    kind = it.get("task_type")
    out, used = [], set()
    own = TYPE_SKILLS.get(kind)
    # 유형에 맞는 스킬: 새 작업은 늘, 결과물을 만드는 유형의 메시지는 그 스킬의 후속 요청으로
    if own and (it.get("type") == "new_task" or (it.get("type") == "comment" and kind in FOLLOWUP_TYPES)):
        used.add(own)
        out.append(_indent("→ 유형 {}: /{} {} 스킬로 진행{}. 스킬이 설치되지 않았으면 {} 를 읽고 따름".format(
            TASK_TYPES.get(kind, kind), own, it["task_id"], " (후속 요청 — 같은 파일 이름으로 새 버전)" if it.get("type") == "comment"
            else "", os.path.join(SKILLS_DIR, own, "SKILL.md"))))
    if kind == "review" and DUAL_RE.search(text):
        out.append(_indent("→ 교차 리뷰 요청: 두 AI 가 따로 리뷰하고 서로 확인 — devtrack rules dual-review 를 읽고 그대로 (리포트 형식은 /review-pr)"))
    if ("visualize-doc" not in used and kind in VISUAL_TYPES and VISUAL_RE.search(text)
            and (kind != "visualization" or _DOC_FILE_RE.search(text))):
        used.add("visualize-doc")
        out.append(_indent("→ 문서 시각화 요청: /visualize-doc {} 스킬로 진행 (요약 + 도식 → devtrack artifact --visual). 스킬이 "
                           "설치되지 않았으면 {} 를 읽고 따름".format(it["task_id"], VISUAL_SKILL)))
    for name, rx, types, label in SKILL_HINTS:
        if name in used:
            continue
        if (types is None or kind in types) and rx.search(text) and _ASK_RE.search(text):
            out.append(_indent("→ {}. 스킬이 설치되지 않았으면 {} 를 읽고 따름".format(
                label.format(tid=it["task_id"]), os.path.join(SKILLS_DIR, name, "SKILL.md"))))
    return out


def _print_inbox(items, hint=True):
    for line in _format_inbox(items):
        print(line)
    # 웹에서 온 새 작업 · 메시지는 그 자체가 사용자의 지시 — 다른 일을 하던 AI 가 다시 묻지 않고 진행하도록 알려 준다
    # (--ack 로 처리 표시할 때는 이미 처리한 것이므로 생략)
    if hint and any(it["type"] in ("new_task", "comment") for it in items):
        tids = sorted(set(it["task_id"] for it in items if it["type"] == "comment"))
        print("→ 새 작업 · 메시지는 사용자에게 다시 묻지 말고 진행하세요. 다른 작업 중이면 메시지는 지금 단계를 마친 뒤, "
              "새 작업은 지금 작업이 끝나거나 승인 대기가 되면 온 순서대로.")
        if tids:
            print(_indent("메시지의 답은 그 작업에 기록하고 처리 표시: " + " · ".join(
                "devtrack inbox --task {} --ack".format(t) for t in tids)))


def _session_me(args):
    """이 세션의 (모델, 강도) — 모델 지정이 다른 작업을 거르는 데 쓴다. --any-model 이거나 둘 다 모르면 None."""
    if getattr(args, "any_model", False):
        return None
    me = models.session_model()
    return me if (me[0] or me[1]) else None


def _split_by_model(items, me):
    """모델 · 강도 지정이 이 세션(me)과 다른 작업의 새 작업 · 메시지 · 결정을 따로 뺀다 → (처리할 것, 뺀 것).
    취소 · 삭제 · 완료 처리 알림은 늘 처리할 것에 둔다."""
    if not me:
        return items, []
    ok, held = [], []
    for it in items:
        if it["type"] not in NOTICE_TYPES and models.spec_matches(it, *me) is False:
            held.append(it)
        else:
            ok.append(it)
    return ok, held


def _held_lines(held, me):
    out, seen = [], []
    for it in held:
        if it["task_id"] in seen:
            continue
        seen.append(it["task_id"])
        n = sum(1 for x in held if x["task_id"] == it["task_id"])
        out.append("[다른 모델 지정] {} {} — {} 로 지정된 작업이라 이 세션({})에서는 처리하지 않습니다 (입력 {}건)".format(
            it["task_id"], it["title"], models.spec_label(it.get("model"), it.get("effort")),
            models.spec_label(*me) or "모델 알 수 없음", n))
    if out:
        out.append(_indent("지정한 모델의 세션이나 devtrack watch 가 처리합니다. 이 세션에서 하려면 사용자가 /model · /effort 로 "
                           "맞추거나 지정을 바꿔야 합니다 (devtrack model <작업> …)."))
    return out


def _inbox_scope(store, args):
    """받은 편지함 범위: 기본은 나($DEVTRACK_AGENT / --as)에게 배정된 작업과 담당이 정해지지 않은 작업.
    devtrack watch 가 실행한 세션은 DEVTRACK_TASK 의 작업만, 전용 대화(devtrack start --dedicated)는 그 작업만 본다.
    --task 로 작업을 직접 고르면 담당 AI 와 상관없이 그 작업의 입력을 본다 (devtrack hook 이 안내하는 확인 명령)."""
    explicit = getattr(args, "task", None)
    agent = None if (getattr(args, "all_agents", False) or explicit) else args.author
    task = explicit or os.environ.get("DEVTRACK_TASK") or None
    if not task:
        mine = _my_dedication(store)
        task = mine["id"] if mine else None
    return agent, task


def _session_key():
    return session_key(_session_id())


def _my_dedication(store):
    """이 대화가 전용으로 맡은 작업 (없으면 None). 작업 전부를 읽어야 알 수 있으므로 한 명령 안에서는 한 번만 읽는다 (main 이 store.memo 를 준다)."""
    memo = getattr(store, "memo", None)
    if memo is not None and "mine" in memo:
        return memo["mine"]
    try:
        mine = store.session_dedication(_session_key())
    except (OSError, ValueError, DevTrackError):
        return None
    if memo is not None:
        memo["mine"] = mine
    return mine


def _dedicated_elsewhere(item_or_task, task_id=None):
    """다른 대화가 전용으로 맡았거나 전용 대화를 기다리는 작업이면 그 설정, 이 대화가 맡은 것 · 전용이 아닌 것이면 None.
    devtrack watch 가 그 작업으로 실행한 AI(DEVTRACK_TASK)는 그 작업의 전용 실행기로 본다."""
    d = item_or_task.get("dedicated")
    if not isinstance(d, dict) or not (d.get("key") or d.get("wanted")):
        return None
    tid = task_id or item_or_task.get("task_id") or item_or_task.get("id")
    if os.environ.get("DEVTRACK_TASK") and normalize_task_id(os.environ["DEVTRACK_TASK"]) == tid:
        return None
    if d.get("key") and d["key"] == _session_key():
        return None
    return d


class _Listening(object):
    """웹 입력을 기다리는 동안 '기다리는 중' 기록(.agent/listeners/)을 남겨 웹 화면이 보여 주게 한다.
    기록은 보조 기능이라 실패해도 기다리기는 계속한다. 이 프로세스를 띄운 쪽(예: Claude 대화)이 끝나 부모가
    바뀌면 깨울 대상이 없으므로 기록만 지운다 (기다리기 자체는 그대로). 실행기(watch)는 스스로 일하므로 지우지 않는다 (nohup)."""
    EVERY = 30  # 초: 기록 갱신 간격 (다른 컴퓨터에서 볼 때 끝났는지 판단하는 기준)

    def __init__(self, store, kind, agent, task=None, seen=None, model=None, effort=None):
        self.store, self.kind, self.agent, self.task, self.seen = store, kind, agent or "", task, seen
        self.model, self.effort = model, effort
        self.started = None
        self.last = 0.0
        self.state, self.running = "waiting", None
        self.state_at = self.paused_until = None
        self.parent = os.getppid()
        self.orphan = False

    def _write(self):
        try:
            self.store.touch_listener(self.kind, self.agent, task=self.task, started_at=self.started,
                                      state=self.state, running=self.running, seen=self.seen,
                                      model=self.model, effort=self.effort,
                                      state_at=self.state_at, paused_until=self.paused_until)
            self.started = self.started or now_iso()
        except (OSError, DevTrackError):
            pass
        self.last = time.time()

    def _live(self, force=True):  # 정적 웹이 읽는 live.json
        try:
            self.store.write_live(force=force)
        except (OSError, ValueError, DevTrackError):
            pass

    def tick(self):
        if self.orphan:
            return
        if self.kind == "wait" and os.getppid() != self.parent:
            self.orphan = True
            self.store.drop_listener(self.kind, self.agent)
            self._live()
            return
        if time.time() - self.last >= self.EVERY:
            self._write()
            self._live(force=False)

    def set(self, state, running=None):
        self.state, self.running = state, running
        self.state_at, self.paused_until = now_iso(), None
        if not self.orphan:
            self._write()
            self._live()

    def pause(self, until=None):
        """AI 를 띄워 둔 채 토큰 한도로 쉬는 중 (until: 다시 시작할 epoch 초), None 이면 다시 일함."""
        self.paused_until = _dt.datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds") if until else None
        self.state_at = now_iso()
        if not self.orphan:
            self._write()
            self._live()

    def __enter__(self):
        self.started = now_iso()
        self._write()
        self._live()
        return self

    def __exit__(self, *exc):
        self.store.drop_listener(self.kind, self.agent)
        self._live()
        return False


def _session_seen(args):
    """이 대화의 '본 것' 기록 이름 ('Claude@<대화 ID>') — 대화를 모르면 None. 같은 AI 의 여러 대화가 서로의 알림을 먹지 않게."""
    sid = _session_id()
    return "{}@{}".format(args.author, sid[:36]) if sid else None


def _given():
    """실행기(devtrack watch)가 지시문에 넣어 준 입력의 열쇠들 — inbox 로 읽지 않았어도 이 대화가 아는 것."""
    return set((os.environ.get(GIVEN_ENV) or "").split())


def _known_keys(store, args):
    """이 대화가 읽은 입력의 열쇠들. 대화를 모르면(사람이 터미널에서 · 세션 ID 를 주지 않는 AI) None.
    넘긴 입력을 알려 주지 않는 예전 실행기(다시 켜기 전)의 대화도 None — 지시문으로 받은 것을 '읽지 않음' 으로 보지 않게."""
    if os.environ.get("DEVTRACK_WATCH") and GIVEN_ENV not in os.environ:
        return None
    name = _session_seen(args)
    return store.inbox_seen(name) | _given() if name else None


def _mark_told(store, args, item):
    """사용자가 채팅으로 준 말 · 결정을 이 대화가 대신 기록했다 — 이미 아는 것이므로 읽은 것으로 적는다.
    실행기의 대화는 사용자와 채팅하지 않는다 (다음 대화에 넘기려고 남긴 메시지일 수 있다)."""
    name = _session_seen(args)
    if name and not os.environ.get("DEVTRACK_WATCH"):
        try:
            store.mark_inbox_seen(name, [item], merge=True)
        except OSError:
            pass


def _mark_seen(store, args, items, merge):
    store.mark_inbox_seen(args.author, items, merge=merge)
    name = _session_seen(args)
    if name:
        try:
            store.mark_inbox_seen(name, items, merge=True)
            store.prune_seen()
        except (OSError, DevTrackError):
            pass


def _wait_for_new(store, agent, seen_name, task=None, timeout=0, interval=3, on_tick=None, keep=None, also=None, wake=None):
    """seen_name 기준으로 아직 보지 않은 입력이 생길 때까지 기다려 그 항목들을 돌려준다 (시간 초과면 None).
    keep: 받은 편지함 항목 중 기다릴 것만 남기는 함수 (예: 모델 지정이 다른 작업 빼기). wake: 새 입력이 없어도 깨어날 때(epoch 초)를 주는 함수 → []."""
    deadline = time.time() + timeout if timeout else None
    last = object()
    while True:
        if on_tick:
            on_tick()
        token = store.change_token()
        if token != last:
            last = token
            items = store.inbox(agent=agent, task=task)
            if keep:
                items = keep(items)
            seen = store.inbox_seen(seen_name)
            new = [it for it in items if store.inbox_key(it) not in seen]
            if new:
                store.mark_inbox_seen(seen_name, items, merge=bool(task))
                if also:
                    store.mark_inbox_seen(also, items, merge=True)
                return new
        at = wake() if wake else None
        if at is not None and time.time() >= at:
            return []
        if deadline and time.time() >= deadline:
            return None
        time.sleep(max(1, interval))


class _ModelsWatch(object):
    """Claude Code · Codex 가 모델 목록 파일을 새로 받거나 routing.json 을 고치면 웹이 읽는 index.json 을 맞춘다 (EVERY 초마다 파일 시각만 봄)."""
    EVERY = 60

    def __init__(self, store):
        self.store, self.next, self.key = store, 0, None

    def maybe(self):
        if time.time() < self.next:
            return
        self.next = time.time() + self.EVERY
        try:
            key = (models.catalog_sources(), routing.stamp(self.store.root))
        except OSError:
            key = None
        if key == self.key:
            return
        self.key = key
        try:
            self.store.refresh_models()
        except Exception:  # 대기는 계속되어야 한다
            pass


class _CardsWatch(object):
    """도는 카드의 실행권이 만료됐는지 본다 (cards.sweep — index.json 에 도는 카드가 있는 작업만 읽음)."""

    def __init__(self, store):
        self.store, self.next, self.next_runs = store, 0, 0

    def maybe(self):
        if time.time() < self.next:
            return
        self.next = time.time() + cards.beat_seconds()
        try:
            cards.sweep(self.store)
            if time.time() >= self.next_runs:  # 실행기가 죽은 실행 (devtrack run) — 담당 AI 를 깨운다
                self.next_runs = time.time() + 60
                runs.watch_lost(self.store)
        except Exception:  # noqa — 대기는 계속되어야 한다
            pass


def _with_mailbox(store, tick, out):
    """기다리는 동안 GitHub 우편함도 확인한다 (설정이 없으면 하는 일 없음, 오류가 나도 대기는 계속).
    Claude Code · Codex 의 모델 목록이 바뀌면 웹의 모델 선택 목록도 맞춘다."""
    box = mailbox.Poller(store, user=USER, out=out)
    model_list = _ModelsWatch(store)
    card_watch = _CardsWatch(store)

    def run():
        if tick:
            tick()
        box.maybe()
        model_list.maybe()
        card_watch.maybe()
    return run


def _inbox_wait(store, args):
    """아직 보지 않은 사용자 입력이 생길 때까지 기다린다 (백그라운드 실행용)."""
    if args.ack:
        raise DevTrackError("--wait 와 --ack 는 함께 쓸 수 없습니다 (처리한 뒤 devtrack inbox --ack)")
    agent, task = _inbox_scope(store, args)
    me = _session_me(args)
    scope = task or ("{} 에게 배정된 작업".format(agent) if agent else "모든 AI 의 작업")
    _info("새 사용자 입력을 기다리는 중 ({} — 웹의 새 작업 지시 · 메시지 · 승인 결정) — 중단: Ctrl+C".format(scope))
    _warn_other_data(store, args)
    if me:
        _info("이 세션: {} — 다른 모델 · 강도로 지정된 작업은 받지 않습니다".format(models.spec_label(*me)))
    def keep(items):  # 다른 모델의 작업 · 이 대화가 개발한 작업의 리뷰 · 다른 대화의 전용 작업으로는 깨어나지 않는다
        return _split_by_session(store, _split_by_model(items, me)[0], explicit=bool(args.task))[0]
    with _Listening(store, "wait", agent, task=task, seen=args.author, model=me and me[0],
                    effort=me and me[1]) as listening:
        new = _wait_for_new(store, agent, args.author, task=task, timeout=args.timeout, interval=args.interval,
                            on_tick=_with_mailbox(store, listening.tick, _info), keep=keep, also=_session_seen(args))
    if new is None:
        _out(args, [])
        _info("시간 초과: 새 입력이 없습니다")
        return 3
    if args.json:
        _out(args, new)
        return 0
    print("새 사용자 입력 {}건:".format(len(new)))
    _print_inbox(new)
    print("\n처리한 뒤 다시 `devtrack inbox --wait` 를 백그라운드로 실행해 다음 입력을 기다리세요.")
    return 0


def cmd_inbox(store, args):
    if args.wait:
        return _inbox_wait(store, args)
    agent, task = _inbox_scope(store, args)
    me = _session_me(args)
    items, held = _split_by_model(store.inbox(agent=agent, task=task), me)
    items, own = _split_by_session(store, items, explicit=bool(args.task))
    held = held + own
    unread = []
    if args.ack:
        known = _known_keys(store, args)
        if known is not None:  # 이 대화가 아직 읽지 않은 입력까지 '처리함' 으로 표시하면 아무도 하지 않는다 (일하는 사이에 온 메시지)
            unread = [it for it in items if it["type"] not in NOTICE_TYPES + ("new_task",) and store.inbox_key(it) not in known]
            items = [it for it in items if it not in unread]
        store.ack_inbox(items)
    _mark_seen(store, args, items, merge=bool(task) or bool(unread))
    if unread:
        _info("📬 그 사이 온 새 입력 {}건은 아직 읽지 않아 처리 표시하지 않았습니다 ({}) → devtrack inbox{} 로 읽고 처리한 뒤 다시 --ack".format(
            len(unread), ", ".join(sorted({it["task_id"] for it in unread})), " --task " + normalize_task_id(args.task) if args.task else ""))
    if args.json:
        _out(args, items)
        return 0
    if not items:
        if not unread:
            print("처리할 사용자 입력이 없습니다.")
        if agent:
            others = len(store.inbox(task=task)) - len(held)
            if others > 0:
                print("(다른 AI 에게 배정된 입력 {}건은 그 AI 가 처리합니다 — 모두 보기: devtrack inbox --all-agents)".format(
                    others))
    else:
        _print_inbox(items, hint=not args.ack)
    for line in _held_lines([x for x in held if x not in own], me) + _session_held_lines(own):
        print(line)
    mine = None if args.task else _my_dedication(store)
    if mine:
        print("(이 대화는 {} 전용입니다 — 이 작업의 입력만 봅니다. 다른 작업은 다른 대화가 처리합니다)".format(mine["id"]))
    return 0


# ---------------------------------------------------------------------------- 새 입력 알림 줄 (토큰 절약)
# 단계마다 devtrack inbox 를 따로 부르면 그때마다 AI 가 대화 전체를 다시 읽는다 (T-0085 측정: 작업 대화 비용의 12–18%).
# 대신 작업 중에 쓰는 명령의 끝에, 이 대화가 아직 보지 않은 입력이 있을 때만 한 줄을 붙인다 → 그 줄이 보이면 inbox.
NOTICE_CMDS = ("new", "show", "note", "list", "send", "withdraw", "paper", "doc", "rules", "runs", "cards")
INBOX_TYPE_WORDS = (("new_task", "새 작업"), ("comment", "메시지"), ("agent_message", "AI 메시지"), ("run", "실행 알림"),
                    ("decision", "결정"),
                    ("cancelled", "취소"), ("completed", "완료 처리"), ("deleted", "삭제"))


def _inbox_notice(store, args):
    """아직 보지 않은 새 입력이 있으면 '📬 …' 한 줄 (표준 오류 — AID=$(devtrack request …) 같은 출력 받기를 깨지 않게).
    보조 기능이라 어떤 오류도 조용히 넘긴다. DEVTRACK_NO_NOTICE=1 이면 끈다."""
    if os.environ.get("DEVTRACK_NO_NOTICE"):
        return
    try:
        me = _session_me(args)
        args_scope = argparse.Namespace(author=args.author)  # --task · --all-agents 없이 이 대화의 기본 범위
        agent, task = _inbox_scope(store, args_scope)
        items = store.inbox(agent=agent, task=task)
        items = _split_by_session(store, _split_by_model(items, me)[0])[0]
        if not items:
            return
        seen = store.inbox_seen(_session_seen(args) or args.author) | _given()
        new = [it for it in items if store.inbox_key(it) not in seen]
        if not new:
            return
        counts = ["{} {}".format(word, n) for word, n in
                  ((w, sum(1 for it in new if it["type"] == k)) for k, w in INBOX_TYPE_WORDS) if n]
        ids = []
        for it in new:
            if it["task_id"] not in ids:
                ids.append(it["task_id"])
        sys.stdout.flush()
        sys.stderr.write("📬 DevTrack 새 입력 {}건 ({} — {}{}) → devtrack inbox 로 확인하세요\n".format(
            len(new), " · ".join(counts), ", ".join(ids[:4]), " 외" if len(ids) > 4 else ""))
    except Exception:  # noqa — 알림 줄 때문에 본래 명령이 실패하면 안 된다
        pass


# ---------------------------------------------------------------------------- 짧은 규칙 · 절별로 읽기 (devtrack rules)
DOCS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")
STRENGTHS_FILE = "ai_strengths.md"  # 기본값은 docs/, 사용자가 고친 판은 기록 폴더 (devtrack strengths)
# 주제 이름 → AGENT_PROTOCOL.md 의 절 제목에 든 말 (짧은 규칙의 '더 읽을 때' 표와 맞출 것)
RULE_TOPICS = [
    ("principles", "원칙", "원칙 전체"),
    ("flow", "작업 흐름", "기본 명령 순서 (시작 → 기록 → 커밋 승인 → 완료)"),
    ("note", "인계 메모", "인계 메모 쓰는 법 · 다른 작업 메모 읽기"),
    ("types", "작업 유형별 요령", "분석 · 시뮬레이션 · 논문 등 유형별 요령"),
    ("code-review", "코드 리뷰", "PR 리뷰 리포트 · 검토 항목 · 코멘트 게시"),
    ("dual-review", "교차 리뷰", "두 AI 가 같은 PR 을 따로 리뷰하고 서로의 지적을 확인"),
    ("brainstorm", "브레인스토밍", "아이디어 노트 · 고르게 하기"),
    ("doc-review", "문서 리뷰", "문서(PDF · Word · LaTeX) 리뷰"),
    ("visual", "문서 시각화", "요약 + 도식"),
    ("paper", "논문 작성 · 발표 자료 · 포스터", "논문 · 발표 자료 · 포스터 · 원고 폴더"),
    ("approvals", "승인 요청을 올려야 하는 때", "승인이 필요한 일"),
    ("wait", "웹 지시를 바로 받기", "대기 모드 (inbox --wait)"),
    ("inputs", "다른 작업 중에 온 입력", "작업 중에 온 새 작업 · 메시지 · 결정 처리"),
    ("agents", "여러 AI 함께 쓰기", "담당 AI · 모델 지정 · devtrack watch"),
    ("review-loop", "AI 끼리 리뷰 반복", "코드 리뷰 반복 · 논문 심사 반복 · AI 메시지"),
    ("decisions", "사용자 결정이 도착하는 방법", "결정 받기 · 작업 도중 취소 · 삭제 (hook)"),
    ("ask", "다른 AI 에게 짧게 묻기", "devtrack ask · council — 자문 · 구조화 토론을 언제 · 어떻게"),
    ("cards", "카드로 나눠 맡기기", "devtrack delegate · cards — 일을 카드로 나눠 다른 AI 에게 맡기기"),
    ("orchestrate", "감독 모드", "감독 모드 — 나눌지 판단 · 카드 계획 · 배분 · 통합 · 검증 · 새 대화로 이어 가기 (/orchestrate)"),
    ("runs", "오래 걸리는 실행", "devtrack run — 백그라운드 실행 · 중간 확인 · 멈춤 의심 · Slurm"),
    ("claude-md", "에 넣을 내용", "CLAUDE.md · AGENTS.md 에 넣을 문구"),
]


def _md_sections(text):
    """Markdown 의 ## · ### 절 → [(수준, 제목, 시작 줄, 끝 줄)] (코드 블록 안의 # 은 제목이 아님)."""
    lines = text.splitlines()
    heads, fence = [], False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fence = not fence
        elif not fence and re.match(r"^#{2,3} ", line):
            heads.append((len(line.split(" ")[0]), line.lstrip("#").strip(), i))
    out = []
    for k, (lv, title, i) in enumerate(heads):
        end = next((j for lv2, _, j in heads[k + 1:] if lv2 <= lv), len(lines))
        out.append((lv, title, i, end))
    return lines, out


def cmd_rules(store, args):
    """에이전트 규칙: 기본은 짧은 규칙(AGENT_QUICK.md), 주제를 주면 상세 규칙(AGENT_PROTOCOL.md)의 그 절만."""
    full = os.path.join(DOCS_DIR, "AGENT_PROTOCOL.md")
    if args.list or (args.topic and args.topic in ("list", "목록")):
        text = open(full, encoding="utf-8").read()
        lines, secs = _md_sections(text)
        print("devtrack rules <주제> — 상세 규칙(docs/AGENT_PROTOCOL.md)에서 그 절만 출력:")
        for name, key, desc in RULE_TOPICS:
            sec = next((s for s in secs if key in s[1]), None)
            size = len("\n".join(lines[sec[2]:sec[3]])) if sec else 0
            print("  {:<12} {} (약 {:,}자)".format(name, desc, size))
        print("주제 대신 절 제목의 일부를 써도 됩니다 (예: devtrack rules 심사). 전체: {}".format(full))
        return 0
    if not args.topic:
        print(open(os.path.join(DOCS_DIR, "AGENT_QUICK.md"), encoding="utf-8").read().rstrip())
        return 0
    text = open(full, encoding="utf-8").read()
    lines, secs = _md_sections(text)
    key = next((k for n, k, _ in RULE_TOPICS if n == args.topic.lower()), args.topic)
    hits = [s for s in secs if key.lower() in s[1].lower()]
    if not hits:
        raise DevTrackError("'{}' 에 맞는 절이 없습니다 — 주제 목록: devtrack rules --list".format(args.topic))
    first = hits[0]
    hits = [first] + [s for s in hits[1:] if not (first[2] <= s[2] < first[3])]  # 앞 절에 들어 있는 하위 절은 빼기
    for lv, title, a, b in hits[:3]:
        print("\n".join(lines[a:b]).rstrip())
        print()
    if len(hits) > 3:
        _info("맞는 절이 {}개 더 있습니다 — 더 구체적인 말로 찾으세요 (devtrack rules --list)".format(len(hits) - 3))
    return 0


# ---------------------------------------------------------------------------- 취소 · 삭제를 일하는 중인 AI 에 알리기
# 작업에 기록하는 명령 — 실행한 AI 세션을 그 작업에 적어 두고, 사용자가 취소 · 삭제한 작업이면 거절한다
TASK_WORK_CMDS = ("start", "step", "status", "link", "log", "plan", "check", "issue", "resolve", "artifact", "group",
                  "review", "latex", "request", "apply", "done", "review-request", "review-done", "run", "dedicate",
                  "ask", "council", "delegate", "budget", "route")
# 카드의 일꾼(cards.WORKER_ENV)이 쓸 수 있는 명령 — 기록 · 위임은 감독만 한다
WORKER_CMDS = ("show", "list", "cards", "tiers", "runs", "text", "doc", "svgcheck", "pptx", "pdf")
# 훅이 막지 않는 명령: devtrack 과 출력을 다듬는 정도만 (확인 기록 · 상태 보기는 할 수 있게)
HOOK_SAFE_CMDS = ("devtrack", "echo", "printf", "true", "cd", "head", "tail", "grep", "cat")
_SHELL_SEPARATORS = (";", "&&", "||", "|", "|&", "&", ";;")
_SHELL_REDIRECTS = (">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|")


GIVEN_ENV = "DEVTRACK_GIVEN"  # 실행기가 지시문에 넣어 준 입력 (inbox_key 들)


def _session_id():
    """지금 이 명령을 실행한 AI 세션 (Claude Code · Codex 가 명령 환경에 넣어 준다)."""
    for name in SESSION_ENV:
        if os.environ.get(name):
            return os.environ[name]
    return None


def _note_session(store, tid):
    sid = _session_id()
    if not sid:
        return
    try:
        if store.note_session_task(sid, tid, watch=bool(os.environ.get("DEVTRACK_WATCH"))):
            store.write_live()  # 이 대화가 이 작업으로 넘어옴 — 웹의 '지금 일하는 중' 에 바로 보이게
    except (OSError, DevTrackError):
        pass  # 세션 기록은 보조 기능 — 실패해도 본래 명령은 진행


# 사용자가 작업을 멈추게 한 방식: 알림 종류 → (한 일, 사유를 부르는 말)
STOP_WORDS = {"cancelled": ("취소", "사유"), "deleted": ("삭제", "사유"), "completed": ("완료로 처리", "메모")}


def _stop_why(n):
    what, label = STOP_WORDS.get(n["type"], ("멈추게", "사유"))
    return what, " ({}: {})".format(label, n["reason"]) if n.get("reason") else ""


def _stop_text(n):
    what, why = _stop_why(n)
    return "{} ({}) 은(는) 사용자가 {}한 작업입니다{} — 이 작업은 지금 멈추고 더 진행하지 마세요. " \
           "확인 기록: devtrack inbox --task {} --ack".format(n["task_id"], n["title"], what, why, n["task_id"])


LONG_CMDS = ("run", "ask", "council", "delegate")  # 오래 걸리는 명령 — 끝나기 전에도 이 대화가 하는 일로 보이게 먼저 적는다


def _guard_task(store, args):
    """작업에 기록하기 전: 사용자가 취소 · 삭제한 작업이면 거절, 이 대화가 개발한 작업의 리뷰면 거절, 전용 대화가 아닌 쪽이면 거절.
    이 세션의 작업으로 적는 것은 명령이 된 뒤 (main) — 거절된 명령으로 남의 작업이 '이 대화가 하던 작업' 이 되지 않게."""
    if not getattr(args, "task", None):
        return  # devtrack dedicate (보기)
    n = store.stop_notice(args.task)
    if n:
        raise DevTrackError(_stop_text(n))
    try:
        t = store.load(args.task)
    except DevTrackError:
        t = None
    if t and t["status"] == "cancelled" and args.cmd != "dedicate":  # 다른 대화가 이미 확인(--ack)했어도 이 대화는 모를 수 있다
        raise DevTrackError("{0} ({1}) 은(는) 취소된 작업입니다 — 진행하지 마세요. 사용자가 다시 하라고 했으면 devtrack resume {0} 뒤에 devtrack start {0}".format(
            t["id"], t["title"]), en="{0} ({1}) is cancelled — do not work on it. If the user asked to continue: devtrack resume {0}, then devtrack start {0}".format(
                t["id"], t["title"]))
    if t:
        _guard_dedicated(store, args, t)
    if t and t.get("review_of"):
        if getattr(args, "same_session", False) and args.cmd == "start":
            store.allow_same_session_review(t["id"], author=args.author)
        else:
            dev = _own_review(store, t)
            if dev:
                raise DevTrackError(
                    "{} 은(는) 이 대화가 개발한 {} 의 리뷰입니다 — 리뷰는 개발한 대화와 다른 대화가 합니다. "
                    "실행기(devtrack watch --claude · --codex · --muse)가 새 대화로 처리하거나, 다른 대화에서 진행하세요 "
                    "(사용자가 이 대화에서 리뷰하라고 했으면 devtrack start {} --same-session)".format(t["id"], dev, t["id"]))


def _guard_dedicated(store, args, t):
    """전용 대화: 다른 대화가 맡았거나 전용 대화를 기다리는 작업에는 기록하지 않고, 전용 대화는 다른 작업에 기록하지 않는다.
    대화를 알 수 없는 실행(사람이 터미널에서)은 막지 않는다. 해제(dedicate --off)는 사용자 요청이므로 어디서든 된다."""
    if not _session_id() or (args.cmd == "dedicate" and (getattr(args, "off", False) or getattr(args, "by_user", False))):
        return
    take = getattr(args, "take", False)
    d = _dedicated_elsewhere(t) if dedication(t) else None
    if d and d.get("key"):
        if not (args.cmd in ("start", "dedicate") and take):
            raise DevTrackError(
                "{0} 은(는) {1} 의 다른 대화가 전용으로 맡은 작업입니다 — 다른 작업과 섞이지 않게 그 대화에서만 진행합니다. "
                "이 대화에서는 진행하지 마세요. 사용자가 이 대화로 옮기라고 했으면 devtrack dedicate {0} --take "
                "(이 대화가 그 작업 전용이 됨), 전용을 풀라고 했으면 devtrack dedicate {0} --off".format(
                    t["id"], d.get("agent") or "AI"))
    elif d:
        if not (args.cmd == "dedicate" or (args.cmd == "start" and (getattr(args, "dedicated", False) or take))):
            raise DevTrackError(
                "{0} 은(는) 사용자가 전용 대화로 하기로 한 작업입니다 — 시작한 대화는 이 작업 전용이 되어 다른 작업을 받지 않습니다. "
                "사용자가 이 대화에서 하라고 했으면 devtrack start {0} --dedicated, 아니면 손대지 말고 사용자에게 새 대화를 열어 "
                "\"{0} 전용으로 진행해줘\" 라고 보내라고 알려 주세요".format(t["id"]))
    if os.environ.get("DEVTRACK_TASK"):
        return
    mine = _my_dedication(store)
    if mine and mine["id"] != t["id"]:
        raise DevTrackError(
            "이 대화는 {0} ({1}) 전용입니다 — {2} 은(는) 다른 대화에서 진행합니다. 사용자가 이 대화에서 하라고 하면 "
            "먼저 devtrack dedicate {0} --off 로 전용을 풀어야 합니다".format(mine["id"], mine["title"], t["id"]))


def _bind_key(store, args, t):
    """devtrack start: 이 대화를 이 작업 전용으로 묶어야 하면 대화 키 (아니면 None). 묶을 수 없으면 오류 — 상태를 바꾸기 전에 확인."""
    if os.environ.get("DEVTRACK_TASK") and normalize_task_id(os.environ["DEVTRACK_TASK"]) == t["id"]:
        return None  # devtrack watch --task 가 실행한 AI — 실행기가 이미 이 작업 전용
    d = dedication(t)
    if not (getattr(args, "dedicated", False) or d):
        return None
    key = _session_key()
    if d and d.get("key") and d["key"] == key:
        return None  # 이미 이 대화가 맡음 (대화를 모를 때 None == None 으로 잘못 맞지 않게)
    if not key:
        if not getattr(args, "dedicated", False):
            return None  # 사람이 터미널에서 시작 — 묶지 않는다
        raise DevTrackError("이 대화를 알 수 없어 전용 대화로 묶을 수 없습니다 — Claude Code · Codex 대화 안에서 실행하세요 "
                            "(다른 AI 는 DEVTRACK_SESSION=<대화 이름> 을 함께 주거나, 실행기 {})".format(
                                dedicated_runner(t.get("agent"), t["id"])))
    other = store.session_dedication(key)
    if other and other["id"] != t["id"]:
        raise DevTrackError("이 대화는 이미 {} ({}) 전용입니다 — 한 대화는 한 작업만 맡습니다. 새 대화에서 시작하세요".format(
            other["id"], other["title"]))
    return key


DEDICATED_HINT = ("→ 이 대화는 이제 {0} 전용입니다: inbox · inbox --wait · 새 입력 알림이 이 작업만 보여 주고, 다른 대화 · 실행기는 "
                  "이 작업을 받지 않습니다. 이 대화에서는 다른 작업을 하지 마세요 (사용자가 다른 일을 맡기면 다른 대화에서 하도록 안내). "
                  "작업이 완료되면 묶임이 끝납니다. 풀기: devtrack dedicate {0} --off")


def _other_session_tasks(store, keep):
    """이 대화가 기록해 온 다른 작업 중 아직 끝나지 않은 것."""
    sid = _session_id()
    out = []
    for tid in (store.session_tasks(sid) if sid else []):
        if tid == keep:
            continue
        try:
            o = store.load(tid)
        except DevTrackError:
            continue
        if o.get("status") in ("in_progress", "blocked", "awaiting_approval", "changes_requested"):
            out.append(o)
    return out


def _own_review(store, task):
    """task(작업 또는 inbox 항목)가 이 대화가 개발한 작업의 리뷰면 그 개발 작업 ID, 아니면 None.
    같은 AI · 같은 모델끼리도 리뷰할 수 있게 하되, 자기가 짠 코드를 같은 대화에서 리뷰하지는 않게 한다."""
    of = task.get("review_of")
    if isinstance(of, dict):
        dev, same = of.get("task"), of.get("same_session")
    else:
        dev, same = of, task.get("review_same_session")
    if not dev or same:
        return None
    sid = _session_id()
    if not sid:
        return None
    return dev if normalize_task_id(dev) in store.session_tasks(sid) else None


def _split_by_session(store, items, explicit=False):
    """이 대화가 처리하지 않을 입력을 따로 뺀다 → (처리할 것, 뺀 것 — 항목의 held_for 에 이유).
    - 다른 대화가 전용으로 맡았거나 전용 대화를 기다리는 작업 (알림까지 뺀다 — 그 대화가 확인해야 훅이 그 대화를 멈춘다.
      explicit: --task 로 그 작업을 직접 고르면 취소 · 삭제 · 완료 처리 알림은 보여 준다)
    - 이 대화가 개발한 작업의 리뷰 작업 (알림은 늘 처리할 것에 둔다)"""
    has_session = bool(_session_id())
    ok, held = [], []
    for it in items:
        notice = it["type"] in NOTICE_TYPES
        if _dedicated_elsewhere(it) and not (explicit and notice):
            held.append(dict(it, held_for="dedicated"))
        elif has_session and not notice and _own_review(store, it):
            held.append(dict(it, held_for="review"))
        else:
            ok.append(it)
    return ok, held


def _session_held_lines(held):
    out, seen = [], []
    for it in held:
        if it["task_id"] in seen:
            continue
        seen.append(it["task_id"])
        if it.get("held_for") == "dedicated":
            out.append(_dedicated_line(it["task_id"], it["title"], it.get("dedicated") or {}, it.get("agent")))
        else:
            out.append("[다른 대화가 리뷰] {} {} — 이 대화가 개발한 {} 의 리뷰라 다른 대화(실행기 devtrack watch 등)가 처리합니다".format(
                it["task_id"], it["title"], it.get("review_of")))
    return out


def _dedicated_line(tid, title, d, agent=None):
    if d.get("key"):
        return "[전용 대화] {} {} — {} 의 다른 대화가 이 작업만 맡아 진행합니다. 이 대화에서는 손대지 마세요".format(
            tid, title, d.get("agent") or "AI")
    return "[전용 대화 대기] {} {} — 사용자가 전용 대화로 하기로 한 작업입니다. 이 대화에서는 시작하지 말고 사용자에게 알려 주세요: {}".format(
        tid, title, _dedicated_how(tid, agent))


def _dedicated_how(tid, agent):
    """전용 대화 대기 작업을 맡기는 법 — 담당 AI 에 맞게 (대화를 여는 명령 · 실행기 명령, 웹 · 우편함 답글과 같은 명령)."""
    launch = dedicated_launch(agent)
    runner = dedicated_runner(agent, tid)
    if not launch:
        return "이 작업 하나만 맡는 실행기를 켜 두면 맡습니다: {}".format(runner)
    return ("새 대화{0}를 열어 \"{1} 전용으로 진행해줘\" 라고 보내면 그 대화가 맡습니다 (devtrack start {1} --dedicated). "
            "사람 없이 돌리려면 이 작업 하나만 맡는 실행기: {2}").format(
                "" if launch == "claude" else "(담당이 {} 이므로 {} 로 연 대화)".format(agent, launch), tid, runner)


def _shell_command(tool_input):
    """훅 입력에서 셸 명령 문자열 (Claude: tool_input.command, Codex: command 문자열 또는 [셸, -lc, 명령])."""
    if not isinstance(tool_input, dict):
        return None
    cmd = tool_input.get("command", tool_input.get("cmd"))
    if isinstance(cmd, list):
        cmd = cmd[-1] if len(cmd) >= 3 and cmd[-2] in ("-c", "-lc") else " ".join(str(x) for x in cmd)
    return cmd if isinstance(cmd, str) else None


def _devtrack_only(command):
    """devtrack (과 출력을 다듬는 명령) 만 실행하는 셸 명령인가 — 멈춘 뒤 확인을 기록할 수 있게 훅이 통과시킨다."""
    if not command or "devtrack" not in command:
        return False
    try:
        lines = [x for x in command.split("\n") if not x.lstrip().startswith("#")]
        lex = shlex.shlex(" ; ".join(lines), posix=True, punctuation_chars=True)
        lex.whitespace_split, lex.commenters = True, ""  # '#' 뒤를 버리면 줄을 이은 다음 명령까지 안 보인다
        tokens = list(lex)
    except ValueError:
        return False
    expect_cmd, skip, seen = True, False, False
    for tok in tokens:
        if skip:
            skip = False
        elif tok in _SHELL_SEPARATORS:
            expect_cmd = True
        elif tok in _SHELL_REDIRECTS:
            skip = True
        elif expect_cmd:
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
                continue  # 앞에 붙인 환경변수 (DEVTRACK_AGENT=Codex devtrack ...)
            name = os.path.basename(tok)
            if name not in HOOK_SAFE_CMDS:
                return False
            seen = seen or name == "devtrack"
            expect_cmd = False
    return seen


def _hook_reason(notices):
    lines = ["⛔ DevTrack: 사용자가 이 세션이 맡은 작업을 멈추게 했습니다."]
    for n in notices:
        what, why = _stop_why(n)
        lines.append("- {} 「{}」 — 사용자가 {}했습니다{}".format(n["task_id"], n["title"], what, why))
    acks = " ; ".join("devtrack inbox --task {} --ack".format(n["task_id"]) for n in notices)
    lines += [
        "이 작업을 하던 중이면 지금 바로 멈추세요. 파일을 고치거나 다른 명령을 더 실행하지 마세요.",
        "1) 다른 명령을 붙이지 말고 `{}` 만 실행해 확인을 기록하세요. 확인을 기록하기 전에는 devtrack 명령만 실행됩니다.".format(acks),
        "2) 사용자에게 멈췄다고 짧게 알리세요. 웹 지시 대기 모드였다면 다시 `devtrack inbox --wait` 를 백그라운드로 실행합니다.",
        "다른 작업을 하던 중이었다면 확인만 기록하고 그 작업을 계속하세요.",
    ]
    return "\n".join(lines)


def cmd_hook(store, args):
    """Claude Code · Codex 의 PreToolUse 훅. 이 세션이 맡은 작업을 사용자가 취소 · 삭제했으면 도구 실행을 막고 멈추라고
    알린다 (devtrack 명령만 통과). 훅 오류로 AI 작업이 막히면 안 되므로 문제가 생기면 그냥 통과시킨다."""
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict) or data.get("hook_event_name", "PreToolUse") != "PreToolUse":
            return 0
        sid = data.get("session_id") or _session_id()
        tids = store.session_tasks(sid) if sid else []
        if not tids:
            return 0
        notices = [n for n in (store.stop_notice(t) for t in tids) if n]
        if not notices or _devtrack_only(_shell_command(data.get("tool_input"))):
            return 0
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": _hook_reason(notices)}}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 — 어떤 오류든 AI 를 막지 않는다
        return 0
    return 0


# ---------------------------------------------------------------------------- watch (AI 실행기)
# 앱에 들어 있는 Codex CLI 위치 (macOS). 여러 개면 가장 새 버전을 쓴다 — 오래된 CLI 는 새 모델을 못 쓴다
NOTICE_TYPES = ("cancelled", "deleted", "completed")


def _watch_prompt(agent, tid, items, fresh=False, gaps=None, again=None, lang=None):
    lines = [
        "DevTrack 에 {} 에게 온 새 입력이 있습니다. (devtrack watch 가 이 세션을 실행했습니다)".format(agent),
        "이번 실행에서는 {} 작업만 처리하세요. 기록 규칙은 AGENTS.md · CLAUDE.md 의 DevTrack 규칙을 따르고, "
        "더 필요하면 devtrack rules (짧은 규칙 — 상세는 devtrack rules <주제> 로 그 절만) 를 봅니다.".format(tid),
        "",
    ]
    if again:
        lines += [
            "앞선 실행이 도중에 끊겨 이어서 실행합니다 ({}). 아래 입력은 그때 받은 것일 수 있습니다. 먼저 devtrack show {} 의 기록과 "
            "작업 폴더에서 어디까지 했는지 확인하고 남은 것만 하세요. 이미 한 일(기록 · 커밋 · 작업 제출)은 되풀이하지 않습니다. "
            "남은 일이 없으면 그대로 끝냅니다.".format(" ".join(again.split())[:300], tid),
            "",
        ]
    if fresh:
        lines += [
            "이 작업의 이전 대화는 이어 가지 않고 새 대화로 시작했습니다 (devtrack watch --fresh). "
            "먼저 devtrack show {0} --brief 로 인계 메모 · 상태 · 주요 결과물을 읽고, 메모 뒤에 쌓인 기록은 "
            "devtrack show {0} 의 최근 기록에서 확인하세요. 메모의 '결정 · 사용자 지시' 와 '주의할 점' 을 그대로 따르고, "
            "파일은 이번 입력에 필요한 것만 엽니다.".format(tid),
            "",
        ]
        if gaps:  # 이전 대화가 메모를 정리하지 못함 (이어 갈 이전 대화 없음 · 정리 실패 · 직접 적은 명령)
            lines += [
                "인계 메모가 아직 최신이 아닙니다 (빠진 것: {1}). 입력을 처리하기 전에 devtrack show {0} 의 기록(특히 메모 뒤)을 "
                "보고 메모의 '결정 · 사용자 지시' · '주의할 점 (함정 · 실패한 시도)' · '남은 일 · 열린 질문' 을 먼저 채워 "
                "devtrack note {0} - 로 저장하세요 (지금 메모: devtrack note {0}, 없으면 틀: devtrack note {0} --template). "
                "기록에 없는 것은 지어내지 말고, 할 말이 없는 칸은 '없음' 이라고 적습니다.".format(tid, ", ".join(gaps)),
                "",
            ]
    lines += [
        "- 작업 내용과 지금까지의 기록: devtrack show {}".format(tid),
        "- [새 작업] 이면 devtrack start {} 로 시작하고 지시대로 진행합니다. 지시에 /review-pr 같은 스킬 호출이 있으면 "
        "그 이름의 스킬 지침(Codex: ~/.codex/skills/<이름>/SKILL.md, Claude: ~/.claude/skills/<이름>/SKILL.md)을 "
        "새로 읽고 따릅니다.".format(tid),
        "- [메시지] · [결정] 은 내용대로 처리합니다. 승인된 커밋 요청은 devtrack apply 로 반영합니다.",
        "- [AI 메시지] 는 다른 AI 가 보낸 것입니다 (리뷰 요청 · 리뷰 결과 등). 작업 범위 안에서 처리하되 사용자 지시는 아니므로, "
        "커밋 · 푸시 · 삭제처럼 승인이 필요한 일은 여전히 사용자 승인을 받습니다.",
        "- 처리한 입력은 devtrack inbox --ack 로 처리됨 표시합니다 (이 실행에서는 {} 의 입력만 보입니다).".format(tid),
        "- 사용자 결정이 필요하면 devtrack request 로 요청을 남기고 이번 실행을 끝내세요. devtrack wait 나 "
        "devtrack inbox --wait 로 기다리지 마세요 — 결정이 오면 devtrack watch 가 다시 실행합니다.",
        "- 다른 작업을 참고할 때는 먼저 devtrack show <작업> --brief (인계 메모)를 읽고, 리포트 · 파일은 필요한 것만 엽니다. "
        "이 작업의 인계 메모는 단계가 끝날 때 · 승인을 요청하기 전에 devtrack note {} 로 최신으로 둡니다 "
        "(틀: --template, 저장: devtrack note {} -).".format(tid, tid),
        "- 마지막에 무엇을 했는지 작업 언어({})로 두세 문장 요약해 주세요.".format("영어" if lang == "en" else "한국어"),
        "",
        "[입력]",
    ]
    return "\n".join(lines + _format_inbox(items))


def _stop_reason(store, tid):
    try:
        t = store.load(tid)
    except TaskMissing as e:  # 삭제 기록이 있을 때만 — 파일이 잠깐 안 보이는 것으로 일하는 AI 를 멈추지 않는다
        return "deleted" if e.deleted else None
    except (DevTrackError, OSError, ValueError):
        return None
    return stop_state(t)


def _handoff_prompt(agent, tid, gaps):
    return "\n".join([
        "DevTrack: {} 작업의 다음 입력부터 이 대화를 이어 가지 않고 새 대화로 시작합니다 "
        "(devtrack watch --fresh). 새 대화는 이 대화를 보지 못하고 인계 메모(devtrack show {} --brief)부터 읽습니다.".format(tid, tid),
        "이번 실행에서는 다른 일은 하지 말고 인계 메모만 최신으로 써 주세요 (지금 메모에서 빠진 것: {}).".format(", ".join(gaps)),
        "",
        "- 지금 메모: devtrack note {0} (없으면 틀: devtrack note {0} --template)".format(tid),
        "- 특히 빠짐없이: '결정 · 사용자 지시' — 이 대화에서 사용자와 정한 것, 하지 말라고 한 것, 표현 · 형식 선호 / "
        "'주의할 점 (함정 · 실패한 시도)' — 해 보고 버린 방법과 그 이유 / '남은 일 · 열린 질문' — 새 대화가 바로 할 일. "
        "할 말이 없는 칸은 '없음' 이라고 적습니다.",
        "- 저장: devtrack note {} - (표준입력)".format(tid),
        "- 받은 입력이 있어도 처리하지 말고 devtrack inbox --ack 도 하지 마세요 — 새 대화가 처리합니다.",
        "- 마지막에 메모에 무엇을 더했는지 한 문장으로 알려 주세요.",
    ])


def _watch_log(store, tid, message, kind="info", detail=None, author=None):
    try:  # meta runner: 실행기가 남긴 기록 — 인계 메모가 최신인지 볼 때(note_handoff_gaps) 빼고 센다
        store.add_log(tid, message, kind=kind, detail=detail, author=author, meta={"runner": True})
    except (DevTrackError, OSError):
        pass  # 그사이 삭제된 작업 · 잠깐 쓸 수 없음


def _watch_handoff(store, agent, tid, run):
    """새 대화로 넘기기 전 (watch --fresh): 인계 메모가 최신이 아니면 이전 대화에서 메모만 먼저 정리하게 한다.
    run(글): 이전 대화를 그 글로 이어 실행한다 → (종료 코드, 멈춘 이유). → 사용자가 작업을 멈추게 했으면 그 이유, 아니면 None."""
    t = store.load(tid)
    gaps = store.note_handoff_gaps(t)
    if not gaps:
        _watch_log(store, tid, "인계 메모가 최신이라 바로 새 {} 대화로 시작합니다".format(agent), author=agent)
        return None
    before = (t.get("note") or {}).get("version") or 0
    _stamp("{} — 새 대화로 넘기기 전에 이전 대화에서 인계 메모 정리 ({})".format(tid, ", ".join(gaps)))
    rc, stopped = run(_handoff_prompt(agent, tid, gaps))
    if stopped:
        return stopped
    after = (store.load(tid).get("note") or {}).get("version") or 0
    if after > before:
        _watch_log(store, tid, "새 대화로 넘기기 전에 이전 대화가 인계 메모를 정리했습니다", author=agent)
    else:
        _watch_log(store, tid, "이전 대화가 인계 메모를 고치지 못했습니다 — 새 대화가 기록을 보고 먼저 채웁니다", kind="warning",
                   detail="메모에서 빠진 것: {} (종료 코드 {})".format(", ".join(gaps), rc), author=agent)
    return None


def _fresh_prompt(store, agent, tid, items, handed, **more):
    """새 대화(watch --fresh)의 프롬프트. 이전 대화의 정리 차례 뒤에도 메모가 최신이 아니거나 정리할 이전 대화가 없었으면
    (handed=False — VS Code 에서 하던 작업 · 대화 기록이 지워짐 · 직접 적은 명령) 새 대화가 기록을 보고 메모부터 채우게 한다."""
    try:
        gaps = store.note_handoff_gaps(store.load(tid))
    except DevTrackError:
        gaps = []
    if gaps and not handed:
        _watch_log(store, tid, "새 대화가 기록을 보고 인계 메모부터 채웁니다", author=agent,
                   detail="메모에서 빠진 것: {}".format(", ".join(gaps)))
    return _watch_prompt(agent, tid, items, fresh=True, gaps=gaps, **more)


def _stamp(msg):
    print("[{}] {}".format(time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def _pump(stream, path, echo):
    """AI 의 출력을 한 줄씩 파일에 적으면서 echo 로 터미널에 보여 준다."""
    with open(path, "wb") as out:
        for raw in iter(stream.readline, b""):
            out.write(raw)
            out.flush()
            try:
                echo(raw)
            except Exception:  # 보여 주기만 하는 부분 — 형식이 달라도 실행은 그대로
                pass
    stream.close()


def _run_ai(store, args, tid, cmd, cwd, env, stdout_path=None, tick=None, echo=None, stderr_path=None,
            stop=None, stdin_path=None, on_start=None):
    """AI 를 실행하고 끝나기를 기다린다. 사용자가 그사이 작업을 취소 · 삭제 · 완료 처리하면 멈춘다 → (종료 코드, 멈춘 이유).
    stdout_path: AI 의 표준 출력을 적을 파일. echo 를 주면 출력을 한 줄씩 echo 에도 넘긴다.
    stderr_path: 표준 오류를 적을 파일 (없으면 터미널로). stop: 멈출 이유를 알려 주는 함수 (없으면 _stop_reason).
    stdin_path: 표준 입력으로 줄 파일. on_start: 띄운 뒤 PID 를 받는 함수."""
    out = open(stdout_path, "wb") if stdout_path and not echo else None
    err = open(stderr_path, "wb") if stderr_path else None
    given = open(stdin_path or os.devnull, "rb")
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=given,
                                stdout=subprocess.PIPE if echo and stdout_path else out, stderr=err,
                                start_new_session=True)
    finally:
        for fh in (given, err, out):
            if fh:
                fh.close()
    reader = None
    if echo and stdout_path:
        reader = threading.Thread(target=_pump, args=(proc.stdout, stdout_path, echo))
        reader.daemon = True
        reader.start()
    try:
        if on_start:
            on_start(proc.pid)
        while True:
            try:
                return proc.wait(timeout=max(1, args.interval)), None
            except subprocess.TimeoutExpired:
                pass
            if tick:
                tick()
            stopped = stop() if stop else _stop_reason(store, tid)
            if stopped:
                _terminate(proc)
                return None, stopped
    except BaseException:  # Ctrl+C · 실행기의 오류 — 어느 쪽이든 AI 만 남기지 않는다
        _terminate(proc)
        raise
    finally:
        if reader:
            reader.join(10)


# 토큰(사용량) 한도: watch 가 띄운 claude -p · codex exec 가 한도로 끝나면 리셋 시각까지 기다렸다가 같은 대화로 이어 간다.
# Codex: "You've hit your usage limit. … try again at 3:40 PM." (다른 날이면 "Dec 28th, 2026 3:40 PM")
# Claude Code 2.1 의 문구: "You've hit your 5-hour limit · resets 3am (America/New_York)" (24시간 넘게 남으면
# "resets Dec 8, 3am (…)", 해가 다르면 "Dec 8, 2027, 3am"), "Usage limit reached · resets …", 예전 형식 "Claude AI usage limit reached|<epoch 초>"
_LIMIT_HEAD_RE = re.compile(r"(?:API Error:?\s*)?(?:you've hit your\b|you've reached your \S+(?: \S+)? limit\b|you're out of (?:extra )?usage\b|claude ai usage limit reached"
                            r"|(?:usage|5-hour|weekly|session|opus|sonnet) limit reached)", re.I)
_LIMIT_ANY_RE = re.compile(r"usage limit|\b(?:5-hour|weekly|session|opus|sonnet) limit\b", re.I)
_LIMIT_WHEN_RE = re.compile(r"\breset|try again", re.I)
_RESET_EPOCH_RE = re.compile(r"limit reached\|(\d{9,11})", re.I)
_RESET_IN_RE = re.compile(r"(?:resets|try again)\s+in\s+(?:(?P<d>\d+)\s*d\w*)?\s*(?:(?P<h>\d+)\s*h\w*)?\s*(?:(?P<m>\d+)\s*m\w*)?", re.I)
_RESET_AT_RE = re.compile(
    r"(?:resets|try again)\s+(?:at\s+)?(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{4}),?\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ap>[ap])\.?m\b\.?(?:\s*\((?P<tz>[A-Za-z][A-Za-z0-9_+\-/]*)\))?", re.I)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
LIMIT_MARGIN = 120            # 리셋 시각 뒤 여유 (초)
LIMIT_RECHECK = 30 * 60       # 리셋 시각을 모를 때 다시 해 보는 간격 (초)
LIMIT_MIN_WAIT = 5 * 60       # 연달아 한도에 걸려도 이보다 짧게는 다시 하지 않는다 (초)
LIMIT_GIVE_UP = 8 * 86400     # 이만큼 기다려도 안 풀리면 (주간 한도 7일 + 여유) 예전처럼 실패로 남긴다 (초)


def _usage_limit(text, failed=True):
    """claude -p 의 결과 글이 토큰(사용량) 한도로 끝난 것인지 → 한도 문구 한 줄, 아니면 None.
    failed=False (성공으로 끝남) 면 결과 글 자체가 짧은 한도 문구일 때만 — AI 가 쓴 요약에 한도 이야기가 나온 것은 아니다."""
    text = (text or "").strip()
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not failed:
        return lines[0][:300] if len(text) < 400 and _LIMIT_HEAD_RE.match(lines[0]) else None
    if len(text) > 2000:  # 오류 문구가 아니라 AI 가 쓴 긴 글 — 한도로 보지 않는다
        return None
    for line in lines[:3]:
        if _LIMIT_HEAD_RE.match(line) or (_LIMIT_ANY_RE.search(line) and _LIMIT_WHEN_RE.search(line)):
            return line[:300]
    return None


def _limit_reset_at(line, now=None):
    """한도 문구의 리셋 시각 → epoch 초 (모르면 None). 괄호 속 시간대가 있으면 그 시간대로, 없으면 이 컴퓨터의 시간대로 읽는다."""
    import datetime
    now = time.time() if now is None else now
    m = _RESET_EPOCH_RE.search(line)
    if m:
        return float(m.group(1))
    m = _RESET_IN_RE.search(line)
    if m and any(m.group(k) for k in ("d", "h", "m")):
        return now + int(m.group("d") or 0) * 86400 + int(m.group("h") or 0) * 3600 + int(m.group("m") or 0) * 60
    m = _RESET_AT_RE.search(line)
    if not m:
        return None
    tz = None
    if m.group("tz"):
        try:
            from zoneinfo import ZoneInfo  # Python 3.9+ — 없거나 모르는 이름이면 이 컴퓨터의 시간대로
            tz = ZoneInfo(m.group("tz"))
        except Exception:
            tz = None
    hour, minute = int(m.group("hour")), int(m.group("min") or 0)
    if not 1 <= hour <= 12 or minute > 59:
        return None
    hour = hour % 12 + (12 if m.group("ap").lower() == "p" else 0)
    base = datetime.datetime.fromtimestamp(now, tz)
    try:
        if m.group("mon"):
            mon = m.group("mon").lower()[:3]
            if mon not in _MONTHS:
                return None
            year = int(m.group("year") or base.year)
            cand = base.replace(year=year, month=_MONTHS.index(mon) + 1, day=int(m.group("day")),
                                hour=hour, minute=minute, second=0, microsecond=0)
            if not m.group("year") and cand.timestamp() < now - 86400:  # 12월에 본 "resets Jan 2" — 다음 해
                cand = cand.replace(year=year + 1)
        else:
            cand = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if cand.timestamp() < now - 600:  # 오늘 그 시각이 지났으면 내일
                cand += datetime.timedelta(days=1)
    except (ValueError, OverflowError):
        return None
    return cand.timestamp()


def _limit_until(line, now=None):
    """한도 문구 → (다시 실행할 epoch 초, 읽어 낸 리셋 시각 또는 None)."""
    now = time.time() if now is None else now
    reset = _limit_reset_at(line, now)
    if reset is None or reset > now + LIMIT_GIVE_UP:
        return now + LIMIT_RECHECK, reset
    return max(reset + LIMIT_MARGIN, now + LIMIT_MIN_WAIT), reset


def _limit_wait(store, args, tid, until, tick=None):
    """토큰 한도가 리셋될 때까지 기다린다 — 그동안에도 우편함을 보고 사용자의 취소 · 삭제 · 완료 처리를 확인한다.
    → 사용자가 작업을 멈추게 했으면 그 이유, 아니면 None."""
    while True:
        left = until - time.time()
        if left <= 0:
            return None
        time.sleep(min(left, max(1, args.interval)))
        if tick:
            tick()
        stopped = _stop_reason(store, tid)
        if stopped:
            return stopped


def _limit_resume_prompt(tid, line):
    return "\n".join([
        "[devtrack watch 자동 재개] 앞선 실행이 토큰 한도로 중단됐습니다 ({}).".format(line),
        "한도가 리셋되어 devtrack watch 가 같은 대화를 이어 실행합니다. 이번 실행에서도 {} 작업만 처리하세요.".format(tid),
        "중단 직전에 하던 일부터 이어서 진행하세요. 한도 때문에 끝나지 못한 서브에이전트 · 백그라운드 작업이 있었다면 "
        "남은 결과 파일과 기록을 확인하고 필요한 것만 다시 실행합니다. 이번 실행에 온 입력은 이 대화의 앞선 프롬프트에 있습니다.",
    ])


def _codex_echo(raw):
    """codex exec --json 의 이벤트를 사람이 읽는 줄로: AI 의 말과 실행한 명령, 오류만 보여 준다."""
    line = raw.decode("utf-8", "replace").rstrip("\n")
    try:
        ev = json.loads(line)
    except ValueError:
        ev = None
    if not isinstance(ev, dict):
        if line.strip():
            print(_indent(line))
        return
    kind = ev.get("type")
    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
    text = None
    if kind == "item.completed" and item.get("type") == "agent_message":
        text = (item.get("text") or "").strip()
    elif kind == "item.started" and item.get("type") == "command_execution":
        cmd = re.sub(r"^\S*/(?:ba|z)?sh -lc ", "", str(item.get("command") or ""))
        if len(cmd) > 1 and cmd[0] == cmd[-1] and cmd[0] in "'\"":
            cmd = cmd[1:-1].replace('\\"', '"') if cmd[0] == '"' else cmd[1:-1]
        text = "$ " + (cmd if len(cmd) <= 200 else cmd[:200] + "…")
    elif kind in ("error", "turn.failed"):
        err = ev.get("error") if isinstance(ev.get("error"), dict) else ev
        text = "오류: {}".format(err.get("message") or line)
    if text:
        print(_indent(text))
        sys.stdout.flush()


# codex exec 에만 있고 exec resume 에는 없는 옵션 — -- 뒤에 이런 옵션을 적었으면 대화를 이어 가지 않는다
CODEX_EXEC_ONLY = ("-s", "--sandbox", "-C", "--cd", "--add-dir", "--oss", "--local-provider", "-p", "--profile",
                   "--profile-v2", "--color", "--full-auto")


def _has_flag(extra, *names):
    return any(a in names or any(a.startswith(n + "=") for n in names) for a in extra)


def _within(path, folder):
    """path 가 folder 이거나 그 아래인지 — 심볼릭 링크 · 다른 이름(/ccs/home ↔ /autofs)으로 가리켜도."""
    path = os.path.realpath(path)
    while True:
        if same_dir(path, folder):
            return True
        up = os.path.dirname(path)
        if up == path:
            return False
        path = up


def _muse_workspace(store, t, default_cwd):
    """Muse 의 작업 폴더 — 쓸 수 있는 곳이 이 폴더뿐이므로 가장 좁게: 저장소, 없으면 이 작업만의 새 폴더.
    DevTrack 의 기록 · 공개 · 설정 폴더와 겹치면 거절한다 — Muse 가 기록 · 승인이나 실행기의 폴더를 고칠 수 있게 된다."""
    repo = (t.get("repo") or {}).get("path")
    own = not (repo and os.path.isdir(repo))
    path = os.path.join(os.path.realpath(default_cwd), "devtrack-muse", t["id"]) if own else os.path.realpath(repo)
    task = store.task_dir(t["id"])
    records = [store.root, store.tasks_dir, task, os.path.join(task, "artifacts"), os.path.join(store.root, ".agent")]
    for name, folder in ([("기록 폴더", p) for p in records + store.runner_paths(t["id"])] +
                         [("웹 공개 폴더", store.publish_dir), ("설정 폴더", os.path.dirname(config_path()))]):
        if folder and (_within(folder, path) or _within(path, folder)):
            raise DevTrackError("Muse 의 작업 폴더({})가 DevTrack 의 {}({})와 겹쳐 실행하지 않았습니다 — {}".format(
                path, name, folder, "실행기를 다른 폴더에서 켜세요 (devtrack watch --muse --cwd <폴더>)" if own else
                "작업의 저장소 경로를 겹치지 않는 폴더(예: git worktree)로 바꾸거나, 기록 폴더를 저장소 밖으로 옮기세요"))
    os.makedirs(path, exist_ok=True)
    return path


def _muse_background(store, t, items):
    """새 Muse 대화에 줄 지난 내용 (Muse 는 devtrack 명령을 쓰지 않으므로 프롬프트에 담는다)."""
    logs = []
    for e in t.get("log", []):
        if e.get("kind") in ("user", "agent", "warning", "error") or (e.get("meta") or {}).get("runner"):
            text = " ".join(x for x in (e.get("message"), e.get("detail")) if x)
            logs.append("- {} {}: {}".format((e.get("ts") or "")[:16], "사용자" if e.get("author") == USER else e.get("author") or "AI",
                                             text if len(text) <= 1500 else text[:1500] + "…"))
    related = [(r, store.note_path(r)) for r in t.get("related") or [] if os.path.exists(store.note_path(r))]
    new = any(it["type"] == "new_task" for it in items)
    return {"instruction": None if new else t.get("instruction"), "note": store.read_note(t["id"]),
            "logs": logs[-12:], "related": related}


def _repo_state(path):
    """저장소에서 바뀐 파일 {경로: [시각, 크기, 상태 변경 시각]} — 실행 앞뒤를 비교해 Muse 가 고친 파일을 찾는다. 저장소가 아니면 None."""
    if not gitops.is_repo(path):
        return None
    top = gitops.toplevel(path)[0]
    state = {}
    for name, _ in gitops.changed_paths(top):
        try:
            st = os.lstat(os.path.join(top, name))
            state[name] = [st.st_mtime_ns, st.st_size, st.st_ctime_ns]
        except OSError:
            state[name] = None
    return state


def _muse_gather(store, tid, pend):
    """실행 전 상태(pend["base"])와 지금을 비교해 이번 실행이 남긴 파일을 pend 에 더한다. 실패 · 취소한 실행이 남긴 것도 모아 두었다가
    다음에 성공한 실행이 함께 올리고 확인을 요청한다."""
    base = pend.get("base")
    if not base:
        return
    cwd = pend["cwd"]
    files = muse.out_files(cwd, tid)
    pend["out"] = sorted(set(pend["out"]) | {rel for rel, st in files.items() if base["files"].get(rel) != st})
    if base.get("repo") is not None:
        before, after = base["repo"], _repo_state(cwd) or {}
        pend["touched"] = sorted(set(pend["touched"]) | {p for p in set(before) | set(after)
                                                         if before.get(p, 0) != after.get(p, 0)})
    pend["base"] = None
    store.set_runner_pending(tid, pend)


def _muse_collect(store, tid, agent, pend):
    """Muse 가 결과물 폴더에 남긴 파일을 올린다 (notes.md 는 인계 메모로). → 올린 결과물 ID 들. 사용자가 멈췄으면 RunStopped.
    실행기만 쓰는 폴더로 복사한 것(muse.copy_out)만 읽는다. 같은 파일을 다시 올려도 결과물이 늘지 않는다."""
    cwd, rels = pend["cwd"], pend["out"]
    rels = sorted(rels, key=lambda rel: (not rel.lower().endswith((".md", ".pdf", ".html")), rel))  # 리포트 먼저
    done, skipped = [], []
    tmp = os.path.join(store.runner_dir(tid), "copy")
    os.makedirs(tmp, exist_ok=True)
    for rel in rels:
        path = os.path.join(tmp, "file" + os.path.splitext(rel)[1])
        try:
            if rel != muse.NOTE_NAME and len(done) >= muse.MAX_FILES:
                skipped.append("{} (너무 많음)".format(rel))
                continue
            muse.copy_out(cwd, tid, rel, path)
            if rel == muse.NOTE_NAME:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                if text.strip() != (store.read_note(tid) or "").strip():
                    store.set_note(tid, text, author=agent, run=pend)
                continue
            art = store.add_artifact(tid, path=path, filename=muse.artifact_name(rel), title=rel, source=rel,
                                     run=pend, author=agent)
            done.append(art["id"])
        except RunStopped:
            raise
        except (DevTrackError, OSError) as e:
            skipped.append("{} ({})".format(rel, e))
    if skipped:
        _watch_log(store, tid, "결과물로 올리지 못한 파일 {}개".format(len(skipped)), kind="warning",
                   detail="\n".join("- " + s for s in skipped[:50]), author=agent)
    return done


def _muse_diff(store, tid, agent, pend):
    """Muse 가 고친 저장소 파일의 diff 를 결과물로. 실행 묶음마다 하나 — 다시 마무리해도 늘지 않는다. → [결과물 ID]."""
    cwd = pend["cwd"]
    top = gitops.toplevel(cwd)[0]
    diff = gitops.capture_diff(cwd, [os.path.join(top, p) for p in pend["touched"]])
    if not diff.strip():
        return []
    path = os.path.join(store.runner_dir(tid), "changes.diff")
    with open(path, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(diff)
    art = store.add_artifact(tid, path=path, filename="muse_changes_{}.diff".format(pend["batch"][:8]), kind="diff",
                             source="/diff/" + pend["batch"], run=pend, author=agent,
                             title="{} 이(가) 고친 파일 {}개".format(agent, len(pend["touched"])))
    return [art["id"]]


def _muse_model_ok(exe, want):
    """지정한 모델을 지금 이 Muse 계정으로 고를 수 있는지 — 없는 이름도 Muse 는 오류 없이 다른 모델로 답한다.
    → (맞는지, 고를 수 있는 모델들). 목록을 받지 못하면 막지 않는다 — 실행 뒤 Muse 가 알린 모델로 확인한다."""
    if not want:
        return True, ()
    ids = muse.list_models(exe)
    return not ids or want in ids, ids


def _muse_kill(run):
    """꺼진 실행기가 남긴 Muse 를 멈춘다 (이 컴퓨터의 것만)."""
    if not run or run.get("host") != socket.gethostname():
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        for pid in muse.running(run["session"]) or ():
            try:
                os.killpg(pid, sig) if os.getpgid(pid) == pid else os.kill(pid, sig)
            except OSError:
                pass
        until = time.time() + wait
        while muse.running(run["session"]):
            if time.time() > until:
                break
            time.sleep(0.2)
        else:
            return


def _muse_recover(store, agent, only=None):
    """실행기가 갑자기 꺼져(kill · 재부팅) '진행 중' 으로 남은 작업을 시작 전 상태로 되돌린다 — 다시 켠 실행기가 이어서 처리하게.
    그사이 사용자가 멈춘 작업이면 남아 있는 Muse 도 멈춘다."""
    running = {x.get("running") for x in store.listeners()}
    for tid in store.runner_pendings():
        pend = store.runner_pending(tid)
        if (only and tid != only) or pend.get("agent") != agent or tid in running:
            continue
        try:
            t = store.load(tid)
        except DevTrackError:  # 삭제된 작업
            _muse_kill(pend.get("run"))
            store.set_runner_pending(tid, None)
            continue
        if run_stopped(t, pend.get("mark")):
            _muse_kill(pend.get("run"))
        elif pend.get("was") and not _muse_recorded(t, pend):
            store.runner_restore(tid, pend["was"], agent, pend.get("mark"))


def _muse_recorded(t, pend):
    """이 실행 묶음의 마무리가 이미 저장되었는지 (저장한 뒤 pend 를 지우기 전에 끊긴 경우)."""
    return bool(pend.get("batch")) and any((e.get("meta") or {}).get("batch") == pend["batch"] for e in t.get("log", []))


class _MuseEcho(object):
    """Muse 의 출력 파일(--json)에 새로 적힌 줄을 터미널에 보여 준다. 파이프로 받지 않으므로 실행기가 꺼져도 Muse 의 답은 파일에 남는다."""

    def __init__(self, path):
        self.path, self.pos = path, 0

    def __call__(self):
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.pos)
                data = fh.read()
        except OSError:
            return
        data = data[:data.rfind(b"\n") + 1]
        self.pos += len(data)
        for raw in data.splitlines():
            try:
                line = muse.echo_line(raw)
            except Exception:  # 보여 주기만 하는 부분
                line = None
            if line:
                print(_indent(line))
        sys.stdout.flush()


def _muse_rejoin(store, args, run, stop, tick, echo):
    """꺼진 실행기가 띄운 Muse 가 아직 돌고 있으면 끝나기를 기다린다 (같은 입력을 두 번 맡기지 않게). → 멈춘 이유 (없으면 None).
    돌고 있는지 알 수 없으면 DevTrackError."""
    seen = False
    while not muse.read_events(run["events"])["terminal"]:
        if run.get("host") != socket.gethostname():
            raise DevTrackError(  # 출력이 조용하다고 끝난 것은 아니다 — 추정하지 않고 사용자에게 알린다
                "지난 실행이 다른 컴퓨터({0})에서 시작되어 끝났는지 알 수 없습니다 — 같은 지시를 두 번 실행하지 않도록 기다립니다. "
                "그 컴퓨터에서 실행기를 켜면 이어서 처리합니다. 그 컴퓨터가 꺼졌거나 Muse 가 끝난 것을 확인했으면 "
                "devtrack watch --forget-run {1} 뒤에 실행기를 다시 켜세요".format(run.get("host"), run["task"]))
        alive = muse.running(run["session"])
        if alive is None:
            raise DevTrackError("지난 실행의 Muse 가 아직 도는지 확인하지 못했습니다 (ps 실행 실패)")
        if not alive:
            return stop()
        if not seen:
            _stamp("지난 실행의 Muse 가 아직 돌고 있어 끝나기를 기다립니다 (PID {})".format(", ".join(map(str, alive))))
            seen = True
        why = stop()
        if why:
            _muse_kill(run)
            return why
        try:
            time.sleep(max(1, args.interval))
        except KeyboardInterrupt:
            _muse_kill(run)
            raise
        if tick:
            tick()
        echo()
    return stop()


def _watch_forget_run(store, args):
    """devtrack watch --forget-run T: 다른 컴퓨터에서 시작해 끝났는지 알 수 없는 Muse 실행을, 사용자가 끝난 것을 확인하고 놓아 준다."""
    tid = normalize_task_id(args.forget_run)
    store.load(tid)
    pend = store.runner_pending(tid)
    run = pend.get("run")
    if not run:
        raise DevTrackError("{} 에는 끝났는지 모르는 Muse 실행이 없습니다".format(tid))
    if tid in {x.get("running") for x in store.listeners()}:
        raise DevTrackError("{} 은(는) 지금 실행기가 처리하는 중입니다".format(tid))
    if muse.read_events(run["events"])["terminal"]:
        return _out(args, {"task": tid, "forgot": False}, "{} 의 지난 실행은 이미 답을 남겼습니다 — 실행기를 켜면 그 답부터 처리합니다".format(tid))
    if run.get("host") == socket.gethostname() and muse.running(run["session"]) != []:
        raise DevTrackError("{} 의 Muse 가 이 컴퓨터에서 아직 돌고 있습니다 — 실행기를 켜면 기다렸다 그 답을 씁니다".format(tid))
    _muse_absorb(store, tid, pend)
    _watch_log(store, tid, "끝났는지 모르던 Muse 실행({})을 놓아 줌 — 다음에 실행기를 켜면 새로 실행합니다".format(run.get("host")),
               kind="warning", author=args.author)
    return _out(args, {"task": tid, "forgot": True}, "{} 의 지난 실행을 놓아 주었습니다 — 실행기를 켜면 새로 실행합니다".format(tid))


def _muse_absorb(store, tid, pend, rc=None):
    """끝난 실행(pend["run"])의 출력을 읽어 pend 에 옮긴다: 끝까지 답했으면 pend["reply"] 로 — 파일을 살펴보기 전에 저장해, 여기서 끊겨도
    Muse 를 다시 부르지 않는다. rc: 종료 코드 (모르면 None). → 읽은 출력."""
    run = pend["run"]
    result = muse.read_events(run["events"])
    rec = muse.usage_record(result, run["session"], run["effort"], run["began"], time.time())
    if not rc and result["terminal"] == "completed":
        summary, state = muse.split_status(result["text"])
        pend["reply"] = {"keys": run["keys"], "text": summary, "state": state, "usage": rec, "want": run["want"],
                         "effort": run["effort"], "used": muse.used_models(result),
                         "limits": muse.allowance_text(result["allowance"]), "session": run["session"], "fresh": run["fresh"]}
    pend["run"] = None
    store.set_runner_pending(tid, pend)
    if rec and not pend.get("reply"):
        _muse_usage(store, tid, rec)
    return result


def _muse_drop(store, tid, pend):
    """받은 답을 버린다 (사용자가 멈췄거나 입력이 이미 처리됨) — 쓴 토큰만 남긴다."""
    reply, pend["reply"] = pend.get("reply"), None
    store.set_runner_pending(tid, pend)
    if reply and reply.get("usage"):
        _muse_usage(store, tid, reply["usage"])


def _muse_session(store, agent, tid, pend, info):
    """이 대화를 작업에 적어 다음 입력을 이어 가게 한다."""
    store.set_runner_session(agent, tid, {"id": info["session"], "cwd": pend["cwd"], "model": info["want"],
                                          "effort": info["effort"], "kind": "muse"})
    _fresh_done(store, agent, tid, info["fresh"])


def _watch_run_muse(store, args, agent, tid, items, exe, extra, default_cwd, tick=None, after=None):
    """watch --muse 가 작업 하나의 입력을 처리한다. 지난 실행에서 받은 답을 마무리했으면 그 뒤에 온 입력을 이어서 실행한다."""
    while True:
        rest = []
        rc = _muse_run(store, args, agent, tid, items, exe, extra, default_cwd, tick, rest, after or (lambda retry=True: "이번 입력은 남아 있습니다"))
        if not rest:
            return rc
        items = rest


def _muse_run(store, args, agent, tid, items, exe, extra, default_cwd, tick, rest, after):
    """실행 하나. Muse 는 기록 폴더에 쓰지 못하므로 시작 · 요약 · 사용량 · 결과물 · 완료를 여기서 대신 기록한다.
    마무리할 때까지 필요한 것은 Store.runner_pending 에 남긴다: batch(이 묶음의 ID) · mark(시작할 때의 마지막 취소 · 완료 처리 — 그 뒤에
    또 있으면 이 실행은 무효) · base(실행 전 파일 상태) · out · touched(지금까지 남긴 파일) · was(시작 전 작업 상태) ·
    run(띄운 Muse — 대화 ID · 출력 파일) · reply(받은 답). rest: 지난 답만 마무리했을 때 아직 처리하지 않은 입력을 여기에 담는다."""
    t = store.load(tid)
    items = [it for it in items if not before_done(t, it)]  # 완료로 끝낸 입력은 그 뒤의 질문과 함께 실행하지 않고 남겨 둔다
    if stop_state(t) or not items:
        _stamp("{} — 사용자가 멈춘 작업이라 실행하지 않습니다 (입력은 남겨 둠)".format(tid))
        return None
    want_model, want_effort = models.task_spec(t)
    spec = models.spec_label(want_model, want_effort)
    fresh = t.get("fresh")
    mark = stop_mark(t)

    def stop():
        try:
            return run_stopped(store.load(tid), mark)
        except TaskMissing as e:
            return "deleted" if e.deleted else None
        except (DevTrackError, OSError, ValueError):
            return None

    def failed(why, detail=None, rc=1):
        _watch_log(store, tid, "{} 실행이 실패했습니다 ({}) — {}".format(agent, why, after(retry=rc != _runner.NO_RETRY)),
                   kind="warning", detail=detail or None, author=agent)
        _stamp("{} 실행 실패 ({}) — {}".format(agent, why, tid))
        return rc

    def begin():
        """작업을 '진행 중' 으로 → 사용자가 멈춘 작업이면 True."""
        pend["was"] = t["status"] if t["status"] in RUNNER_STARTS else None
        store.set_runner_pending(tid, pend)
        if not store.runner_begin(tid, agent, "{} 가 처리하는 중".format(agent), mark):
            return False
        _stamp("{} — 사용자가 멈춘 작업이라 실행하지 않습니다 (입력은 남겨 둠)".format(tid))
        return True

    if t.get("review_of"):
        return failed("Muse 는 리뷰 판정을 기록할 수 없습니다. 담당을 Claude · Codex 로 바꾸세요", rc=_runner.NO_RETRY)
    try:
        cwd = _muse_workspace(store, t, default_cwd)
    except (OSError, DevTrackError) as e:
        return failed("작업 폴더를 쓸 수 없음", str(e), rc=_runner.NO_RETRY)
    pend = store.runner_pending(tid)
    if not pend or _muse_recorded(t, pend):
        pend = {}
    elif pend["cwd"] != cwd and not pend.get("run") and not pend.get("reply"):  # 돌던 실행 · 받은 답은 그때의 폴더로 마저 처리한다
        try:
            _muse_gather(store, tid, pend)
        except (OSError, DevTrackError):
            pass
        if pend["out"] or pend["touched"]:
            _watch_log(store, tid, "작업 폴더가 바뀌어 지난 실행이 남긴 파일은 올리지 않습니다", kind="warning", author=agent,
                       detail="예전 폴더: {}\n".format(pend["cwd"]) + "\n".join("- `{}`".format(p) for p in (
                           pend["touched"] + [muse.OUT_DIR + "/" + tid + "/" + rel for rel in pend["out"]])[:50]))
        pend = {}
    if not pend:
        pend = {"batch": uuid.uuid4().hex, "agent": agent, "cwd": cwd, "base": None, "out": [], "touched": [],
                "reply": None, "run": None}
    try:
        # pend["mark"] 는 돌던 실행 · 받은 답의 것이므로 그것을 버릴 때까지 바꾸지 않는다 (끝났는지 몰라 미룬 뒤 다시 켜도 무효로 남게)
        stale = pend.get("mark") != mark
        if pend.get("run") and stale:  # 그사이 취소 · 완료 처리했다가 다시 온 입력 — 예전 실행은 버린다
            _muse_kill(pend["run"])
            _muse_rejoin(store, args, pend["run"], lambda: None, tick, lambda: None)  # 다른 컴퓨터의 것이면 끝났는지 확인
            _muse_absorb(store, tid, pend)
        if pend.get("run"):
            if begin():
                _muse_kill(pend["run"])
                return None
            echo = _MuseEcho(pend["run"]["events"])
            stopped = _muse_rejoin(store, args, pend["run"], stop, tick, echo)
            _muse_absorb(store, tid, pend)
            if stopped:
                _muse_drop(store, tid, pend)
                return _watch_stopped(store, agent, tid, stopped)
        reply = pend.get("reply")
        if reply:
            mine = [it for it in items if store.inbox_key(it) in reply["keys"]]
            if not stale and len(mine) == len(reply["keys"]):
                _stamp("{} — 지난 실행에서 받은 답의 기록부터 마칩니다".format(tid))
                rc = _muse_finish(store, tid, agent, pend, mine)
                if rc == 0:
                    rest.extend(it for it in items if it not in mine)
                return rc
            _muse_drop(store, tid, pend)
        if pend["cwd"] != cwd:  # 예전 폴더의 실행을 버렸음 — 새 폴더에서 새 묶음으로
            store.set_runner_pending(tid, pend)
            rest.extend(items)
            return None
        pend["mark"] = mark
        ok, ids = _muse_model_ok(exe, want_model)
        if not ok:
            return failed("모델 {} 이(가) Muse 의 목록에 없습니다".format(want_model), "고를 수 있는 모델: " + ", ".join(ids), rc=_runner.NO_RETRY)
        folder = muse.out_dir(cwd, tid)
        sess = store.runner_session(agent, tid)
        resume = bool(sess and not fresh and sess.get("cwd") == cwd and muse.session_exists(sess["id"]))
        session = sess["id"] if resume else str(uuid.uuid4())
        text = muse.prompt(t, items, folder, english=_lang.task_lang(t) == "en",
                           background=None if resume else _muse_background(store, t, items))
        rundir = store.runner_dir(tid)
        events, errors, prompt_file = (os.path.join(rundir, uuid.uuid4().hex[:8] + x) for x in (".jsonl", ".err", ".md"))
        with open(prompt_file, "w", encoding="utf-8") as fh:
            fh.write(text)
        cmd = muse.command(exe, session, cwd, prompt_file, want_model, want_effort, web=not args.no_network, extra=extra)
        env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV and not k.startswith("DEVTRACK_")}
        if not pend.get("base"):  # 있으면 갑자기 꺼진 실행의 것 — 그때부터 바뀐 것을 모두 본다
            pend["base"] = {"files": muse.out_files(cwd, tid),
                            "repo": _repo_state(cwd) if (t.get("repo") or {}).get("path") else None}
        if begin():
            return None
        _stamp("{} 실행 — {} {} (폴더: {}{}{})".format(agent, tid, t["title"], cwd, " · 모델 " + spec if spec else "",
                                                   " · 이전 대화 이어 감" if resume else " · 새 대화" if fresh else ""))
        print(_indent("\n".join(_format_inbox(items))))
        sys.stdout.flush()
        pend["run"] = {"task": tid, "session": session, "host": socket.gethostname(), "events": events, "began": time.time(),
                       "want": want_model, "effort": want_effort, "fresh": fresh,
                       "keys": [store.inbox_key(it) for it in items]}
        store.set_runner_pending(tid, pend)  # Muse 를 띄우기 전에 — 언제 꺼져도 출력을 찾을 수 있게
        info, echo = pend["run"], _MuseEcho(events)

        def each():
            echo()
            if tick:
                tick()
        rc, stopped = _run_ai(store, args, tid, cmd, cwd, env, stdout_path=events, tick=each, stderr_path=errors, stop=stop)
        echo()
        result = _muse_absorb(store, tid, pend, rc)
        stopped = stopped or stop()  # Muse 가 끝나는 순간의 취소
        if stopped:
            _muse_drop(store, tid, pend)
            return _watch_stopped(store, agent, tid, stopped)
        if not pend["reply"]:
            _muse_gather(store, tid, pend)
            if result["terminal"]:  # 대화가 만들어짐 — 실패했어도 다음에 이어 간다
                _muse_session(store, agent, tid, pend, info)
            with open(errors, encoding="utf-8", errors="replace") as fh:
                tail = fh.read().strip()[-2000:]
            why = "종료 코드 {}".format(rc) if rc else "끝까지 답하지 못함: {}".format(result["terminal"] or "출력 없음")
            limits = muse.allowance_text(result["allowance"])
            left = pend["touched"] + [muse.OUT_DIR + "/" + tid + "/" + rel for rel in pend["out"]]
            return failed(why, "\n\n".join(x for x in (
                result["text"][:4000], str(result["reason"] or ""), tail, "구독 한도: " + limits if limits else "",
                "남긴 파일 (다음에 성공한 실행이 함께 올리고 확인을 요청합니다):\n" + "\n".join("- `{}`".format(p) for p in left[:50])
                if left else "") if x), rc or 1)
        limits = pend["reply"]["limits"]
        rc = _muse_finish(store, tid, agent, pend, items)
        if rc == 0:
            _stamp("{} 실행 끝 — {}{}".format(agent, tid, " · 구독 한도 " + limits if limits else ""))
        return rc
    except (OSError, DevTrackError) as e:
        if stop() == "deleted":
            return _watch_stopped(store, agent, tid, "deleted")
        return failed("실행기 오류", str(e))
    finally:
        _muse_settle(store, tid, agent, pend)


def _muse_settle(store, tid, agent, pend):
    """실행 하나를 끝낼 때 (성공 · 실패 · 취소 · Ctrl+C): 마무리되지 않았으면 남긴 파일을 적어 두고 상태를 되돌려 입력이 다시 보이게 한다."""
    try:
        t = store.load(tid)
    except DevTrackError:
        store.set_runner_pending(tid, None)  # 삭제된 작업
        return
    if _muse_recorded(t, pend):
        store.set_runner_pending(tid, None)
        return
    run = pend.get("run")
    # 이 컴퓨터에서 이미 끝난 실행이면 출력을 옮긴다. 아직 돌거나 알 수 없으면 run 을 남겨 다음에 _muse_rejoin 이 본다
    if run and run.get("host") == socket.gethostname() and muse.running(run["session"]) == []:
        _muse_absorb(store, tid, pend)
    if not pend.get("run"):
        try:
            _muse_gather(store, tid, pend)
        except (OSError, DevTrackError):
            pass  # base 가 남아 있으므로 다음 실행이 그때부터 비교한다
    try:
        store.runner_restore(tid, pend.get("was"), agent, pend.get("mark"))
    except DevTrackError:
        pass
    pend["was"] = None
    keep = pend["run"] or pend["base"] or pend["out"] or pend["touched"] or pend["reply"]
    store.set_runner_pending(tid, pend if keep else None)


def _muse_usage(store, tid, rec):
    try:
        store.add_usage(tid, rec)
    except DevTrackError:
        pass  # 그사이 삭제된 작업


def _muse_finish(store, tid, agent, pend, items):
    """받은 답(pend["reply"])을 기록하고 마무리한다. 완료라고 답했고 저장소 파일을 고치지 않았고 지정한 모델이 맞으면 작업을 끝내고,
    아니면 사용자에게 확인을 요청한다 (이미 완료된 작업의 추가 질문도). 도중에 끊기면 다시 불러도 된다.
    저장할 때마다(결과물 · 인계 메모 · 마무리) 작업 잠금 안에서 pend["mark"] 뒤에 취소 · 완료 처리가 있었는지 다시 본다."""
    r = pend["reply"]
    if os.path.isdir(pend["cwd"]):
        _muse_gather(store, tid, pend)
    try:
        if not muse.out_ok(pend["cwd"], tid):
            _watch_log(store, tid, "결과물 폴더가 없어졌거나 링크로 바뀌어 결과물을 올리지 않았습니다", kind="warning",
                       detail=os.path.join(pend["cwd"], muse.OUT_DIR, tid), author=agent)
        arts = _muse_collect(store, tid, agent, pend)
        if pend["touched"] and gitops.is_repo(pend["cwd"]):
            arts += _muse_diff(store, tid, agent, pend)
        rec, summary, state, touched, used = r["usage"], r["text"], r["state"], pend["touched"], r["used"]
        # 어느 모델이 마지막 답을 썼는지 알 수 없으므로, 쓰인 모델이 모두 지정한 모델일 때만 맞다고 본다
        wrong = bool(r["want"]) and not (used and all(models.model_matches(r["want"], m) is True for m in used))
        foot = ["모델: {}".format(models.spec_label(", ".join(used), r["effort"]) if used else "알 수 없음")]
        if rec:
            foot.append("사용량: " + _usage_line(rec))
        if r["limits"]:
            foot.append("구독 한도: " + r["limits"])
        approval = None
        if state != "done" or touched or wrong:
            title = ("{} 의 질문에 답해 주세요".format(agent) if state == "ask" else
                     "지정한 모델 {} 이(가) 답했는지 확인해 주세요".format(r["want"]) if wrong else
                     "{} 이(가) 파일 {}개를 고쳤습니다 — 확인해 주세요".format(agent, len(touched)) if touched else
                     "{} 의 결과를 확인해 주세요".format(agent))
            desc = summary[:6000]
            if wrong:
                desc += "\n\n지정한 모델은 {} 인데 Muse 가 알린 모델은 {} 입니다. 이 답을 그대로 쓸지 정해 주세요.".format(
                    r["want"], ", ".join(used) or "없음 (확인할 수 없음)")
            if touched:
                desc += ("\n\n고친 파일 (커밋하지 않음 — 반영하려면 Claude · Codex 에게 맡기거나 직접 커밋하세요):\n"
                         + "\n".join("- `{}`".format(p) for p in touched[:50]))
            approval = {"title": title, "description": desc, "artifacts": list(dict.fromkeys(arts))}
        stopped = store.runner_finish(tid, agent, items, pend["batch"], pend["mark"], "{} 실행 요약".format(agent),
                                      "{}\n\n{}".format(summary[:6000], " / ".join(foot)), approval=approval,
                                      message=summary[:300], usage=rec)
    except RunStopped as e:
        stopped = e.reason
    if stopped:  # 사용자가 멈춘 작업 — 답은 버린다 (남긴 파일은 재개하면 함께 확인)
        _muse_drop(store, tid, pend)
        return _watch_stopped(store, agent, tid, stopped)
    _muse_session(store, agent, tid, pend, r)
    store.set_runner_pending(tid, None)
    return 0


def _watch_run(store, args, agent, tid, items, runner, extra, default_cwd, tick=None, pause=None, undone=None, again=None, after=None, ack=None):
    """작업 하나의 입력을 AI 에게 준다 → 0 끝냄 · None 사용자가 멈춤 · 그 밖 실패 (_runner.NO_RETRY: 다시 해도 같음).
    runner: ("codex", 경로) · ("claude", 경로) · None(-- 뒤에 적은 명령). 작업에 모델 · 강도가 지정되어 있으면
    codex · claude 는 그 모델로 실행하고, 직접 적은 명령에는 DEVTRACK_TASK_MODEL · DEVTRACK_TASK_EFFORT 로 알려 준다.
    undone: 끝내지 못한 실행의 기록 (_runner.Unfinished). again: 앞선 실행이 끊긴 까닭. after(retry=): 실패하면 어떻게 되는지 적을 말.
    ack: 처리한 입력을 표시하는 함수."""
    after, ack = after or (lambda retry=True: "이번 입력은 남아 있습니다"), ack or store.ack_inbox
    if runner and runner[0] == "muse":
        return _watch_run_muse(store, args, agent, tid, items, runner[1], extra, default_cwd, tick=tick, after=after)
    t = store.load(tid)
    repo = (t.get("repo") or {}).get("path")
    cwd = repo if repo and os.path.isdir(repo) else default_cwd
    want_model, want_effort = models.task_spec(t)
    spec = models.spec_label(want_model, want_effort)
    kind, exe = runner or (None, None)
    fresh = t.get("fresh")  # watch --fresh: 이전 대화를 이어 가지 않고 인계 메모부터 읽는 새 대화로
    more = {"again": again, "lang": _lang.task_lang(t)}
    prompt = _watch_prompt(agent, tid, items, fresh=bool(fresh), **more)
    # watch 를 실행한 쪽(예: Claude 대화)의 세션 ID 가 넘어가면 실행한 AI 의 작업이 그 세션 것으로 적힌다
    env = {k: v for k, v in os.environ.items()
           if k not in SESSION_ENV + ("DEVTRACK_MODEL", "DEVTRACK_EFFORT", "CLAUDE_EFFORT")}
    env.update({"DEVTRACK_AGENT": agent, "DEVTRACK_DATA": store.root, "DEVTRACK_TASK": tid, "DEVTRACK_WATCH": "1",
                GIVEN_ENV: " ".join(store.inbox_key(it) for it in items)})  # 지시문에 넣은 입력 — 새 입력 알림 · ack 가 '본 것' 으로 친다
    if runs.pid_space():  # 샌드박스 안인지 알 수 있게 (runs.sandboxed)
        env[runs.PIDNS_ENV] = runs.pid_space()
    env["PATH"] = os.path.join(REPO_ROOT, "bin") + os.pathsep + env.get("PATH", "")
    if kind:  # 지정 모델로 실행한다 — 실행된 AI 의 devtrack 명령이 모델 확인에 쓴다
        if want_model:
            env["DEVTRACK_MODEL"] = want_model
        if want_effort:
            env["DEVTRACK_EFFORT"] = want_effort
    else:
        env["DEVTRACK_TASK_MODEL"] = want_model or ""
        env["DEVTRACK_TASK_EFFORT"] = want_effort or ""
    on_start = (lambda pid: undone.child(tid, pid)) if undone else None
    tmpdir = tempfile.mkdtemp(prefix="devtrack-watch-")  # 나만 볼 수 있는 폴더 (0700)
    ask_file = os.path.join(tmpdir, "prompt.txt")
    talk = _runner.Talk(kind, exe, [store.root] + ([store.publish_dir] if store.publish_dir else []), cwd, extra, want_model, want_effort,
                        tmpdir, network=not args.no_network, has_flag=_has_flag) if kind else None

    def say(line):
        _stamp("{} 실행 — {} {} (폴더: {}{}{})".format(agent, tid, t["title"], cwd, " · 모델 " + spec if spec else "", line))
        print(_indent("\n".join(_format_inbox(items))))
        sys.stdout.flush()

    def remember(session):
        store.set_runner_session(agent, tid, {"id": session, "cwd": cwd, "model": want_model, "effort": want_effort})

    def once(session, cont, text):
        """AI 를 한 번 띄운다 → (결과, 멈춘 이유). 대화 ID 는 띄우기 전(Claude) · 알게 되는 대로(Codex) 적어 둔다 — 도중에 꺼져도 이어 간다."""
        talk.clear()
        before, known = talk.size(session) if cont else 0, [session]
        if session:
            remember(session)

        def find():
            if not known[0]:
                known[0] = talk.thread()
                if known[0]:
                    remember(known[0])

        def each():
            find()
            if tick:
                tick()
        with open(ask_file, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            rc, stopped = _run_ai(store, args, tid, talk.command(session, cont), cwd, env, stdout_path=talk.out, tick=each,
                                  echo=_codex_echo if kind == "codex" else None, stderr_path=talk.errors, stdin_path=ask_file, on_start=on_start)
        finally:
            find()
        got = talk.result(rc)
        # 대화가 열렸는지: 결과에 ID 가 있거나 대화 기록이 늘었으면 — 한참 일하다 죽은 것(메모리 부족 등)을 '열지 못함' 으로 보지 않게
        got["opened"] = bool(got["session"]) or talk.size(session) > before
        got["session"] = got["session"] or (session if talk.history(session) else None)
        if rc and got["error"] and kind == "claude":
            print(_indent(got["error"][-1000:]))
        return got, stopped

    def drive(session, cont, text):
        """띄우고, 토큰 한도로 끝나면 리셋 시각까지 기다렸다가 같은 대화로 이어 간다 (--no-limit-wait 이면 실패로 남김)."""
        got, stopped = once(session, cont, text)
        waited = 0.0
        while not stopped and not args.no_limit_wait:
            line = _usage_limit(got["error"] if got["rc"] else got["text"], failed=got["rc"] not in (0, None))
            if not line:
                break
            same = bool(got["session"])
            until, _reset = _limit_until(line)
            if waited >= LIMIT_GIVE_UP:
                _watch_log(store, tid, "토큰 한도가 {}일 넘게 풀리지 않아 자동 재개를 멈춥니다".format(
                    int(LIMIT_GIVE_UP // 86400)), kind="warning", detail=line, author=agent)
                got["rc"] = got["rc"] or 1
                break
            when = time.strftime("%m-%d %H:%M", time.localtime(until))
            _watch_log(store, tid, "{} 이(가) 토큰 한도에 걸렸습니다 — {} 쯤 {} 자동으로 이어 갑니다".format(
                agent, when, "같은 대화로" if same else "다시 실행해"), kind="warning", detail=line, author=agent)
            _stamp("토큰 한도 — {} 까지 기다렸다가 {} 를 이어 갑니다 ({}) · 멈추기: Ctrl+C".format(when, tid, line))
            start = time.time()
            if pause:
                pause(until)
            stopped = _limit_wait(store, args, tid, until, tick)
            waited += time.time() - start
            if pause and not stopped:
                pause(None)
            if stopped:
                break
            _watch_log(store, tid, "토큰 한도 리셋 시각이 지나 {} 실행을 {} 이어 갑니다".format(
                agent, "같은 대화로" if same else "다시"), author=agent)
            _stamp("{} 다시 실행 — {} ({})".format(agent, tid, "이전 대화 이어 감" if same else "처음 입력 그대로"))
            if same:
                session, cont = got["session"], True
            got, stopped = once(session, cont, _limit_resume_prompt(tid, line) if same else text)
        return got, stopped

    got = {"text": "", "rc": 0, "error": ""}
    try:
        if not kind:
            if fresh:
                env["DEVTRACK_FRESH"] = "1"  # 직접 적은 명령: 이전 대화를 이어 가지 말라는 뜻 (프롬프트에도 적음)
                prompt = _fresh_prompt(store, agent, tid, items, False, **more)
            say(" · 새 대화" if fresh else "")
            got["rc"], stopped = _run_ai(store, args, tid, extra + [prompt], cwd, env, tick=tick, on_start=on_start)
            if not stopped:
                _fresh_done(store, agent, tid, fresh)
        else:
            # 같은 작업의 다음 입력은 같은 대화로 이어 간다 (대화 기록이 그대로 있고 실행 폴더가 같을 때)
            sess = store.runner_session(agent, tid)
            resume = (sess["id"] if sess and sess.get("cwd") == cwd and talk.history(sess["id"])
                      and not (kind == "codex" and _has_flag(extra, *CODEX_EXEC_ONLY)) else None)
            handed = bool(fresh and resume)
            if handed:
                def last_word(text):
                    end, why = drive(resume, True, text)
                    return end["rc"], why
                stopped = _watch_handoff(store, agent, tid, last_word)
                if stopped:
                    return _watch_stopped(store, agent, tid, stopped)
                resume = None
            if fresh:
                prompt = _fresh_prompt(store, agent, tid, items, handed, **more)
            say(" · 이전 대화 이어 감" if resume else " · 새 대화" if fresh else "")
            new_id = lambda: str(uuid.uuid4()) if kind == "claude" else None
            got, stopped = drive(resume or new_id(), bool(resume), prompt)
            if resume and not stopped and (got["rc"] or 0) > 0 and not got["opened"]:
                # 이전 대화를 열지 못함 (기록이 지워졌거나 옮겨짐, resume 이 없는 옛 Codex) — 새 대화로 한 번 더
                _watch_log(store, tid, "이전 {} 대화를 이어 가지 못해 새 대화로 실행합니다".format(agent),
                           kind="warning", detail=got["error"][:2000] or None, author=agent)
                _stamp("이전 대화를 이어 가지 못해 새 대화로 실행합니다 — {}".format(tid))
                store.set_runner_session(agent, tid, None)
                got, stopped = drive(new_id(), False, prompt)
            if got["session"]:
                remember(got["session"])
                _fresh_done(store, agent, tid, fresh)
            if got["text"] and kind == "claude" and not got["rc"]:
                print(_indent(got["text"]))
    except OSError as e:
        _watch_log(store, tid, "{} 실행이 실패했습니다 ({}) — {}".format(agent, "띄우지 못함", after()), kind="error", detail=str(e), author=agent)
        _stamp("실행 실패: {}".format(e))
        return 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if stopped:
        return _watch_stopped(store, agent, tid, stopped)
    rc, summary = got["rc"], got["text"]
    if rc != 0:
        _watch_log(store, tid, "{} 실행이 실패했습니다 ({}) — {}".format(agent, "종료 코드 {}".format(rc), after()),
                   kind="warning", detail=(got["error"] or summary)[:6000] or None, author=agent)
        _stamp("{} 실행 실패 (종료 코드 {}) — {} · {}".format(agent, rc, tid, after()))
        return rc
    ack(items)
    if summary:
        _watch_log(store, tid, "{} 실행 요약".format(agent), detail=summary[:6000], author=agent)
    try:
        still_queued = store.load(tid).get("status") == "queued"
    except DevTrackError:
        still_queued = False
    if still_queued and any(it["type"] == "new_task" for it in items):
        _watch_log(store, tid, "{} 실행이 끝났지만 작업이 아직 '대기' 상태입니다 — 시작하지 못한 것 같습니다".format(agent),
                   kind="warning", author=agent)
    _stamp("{} 실행 끝 — {}".format(agent, tid))
    return 0


def _watch_stopped(store, agent, tid, stopped):
    """사용자가 실행 중에 작업을 취소 · 삭제 · 완료 처리함 — 그 알림은 실행을 멈춘 것으로 처리된다."""
    store.ack_inbox([it for it in store.inbox(agent=agent, task=tid) if it["type"] in NOTICE_TYPES])
    if stopped in ("cancelled", "completed"):
        _watch_log(store, tid, "작업이 {} {} 실행을 중단했습니다".format(
            "취소되어" if stopped == "cancelled" else "완료로 처리되어", agent), kind="warning", author=agent)
    _stamp("{} — 사용자가 작업을 {} {} 실행을 중단했습니다".format(
        tid, {"cancelled": "취소해", "completed": "완료로 처리해"}.get(stopped, "삭제해"), agent))
    return None


def _fresh_done(store, agent, tid, fresh):
    """watch --fresh 로 예약한 새 대화를 열었음 — 그 예약(fresh)만 풀고 기록한다. 새 대화가 도는 동안 다시 예약했으면(감독이 다음 묶음을
    맡긴 뒤) 그 예약은 남아 다음 입력도 새 대화로 간다."""
    if not fresh:
        return
    try:
        store.set_fresh(tid, on=False, log=False, only=fresh)
    except DevTrackError:
        return
    _watch_log(store, tid, "새 {} 대화로 시작했습니다 — 이전 대화는 이어 가지 않고 인계 메모부터 읽습니다".format(agent),
               author=agent)


def _watch_fresh(store, args):
    """devtrack watch --fresh T: 실행기가 이 작업의 다음 입력을 새 대화로 시작하게 표시만 하고 끝낸다 (--off 는 취소)."""
    tid = normalize_task_id(args.fresh)
    t = store.load(tid)
    if args.off:
        store.set_fresh(tid, on=False, author=args.author)
        return _out(args, {"task": tid, "fresh": False},
                    "{} 새 대화 예약을 취소했습니다 — 다음 입력도 이전 대화로 이어 갑니다".format(tid))
    if t.get("status") in ("done", "cancelled"):
        raise DevTrackError("{} 은(는) {} 작업입니다 — 새 대화는 진행 중인 작업에만 정합니다".format(
            tid, STATUSES.get(t["status"], t["status"])))
    t = store.set_fresh(tid, on=True, author=args.author)
    agents = store.runner_agents(tid)
    gaps = store.note_handoff_gaps(t)
    lines = ["{} 의 다음 입력은 새 대화로 시작합니다 — 실행기(devtrack watch)가 이전 대화 대신 인계 메모부터 읽는 대화를 엽니다".format(tid)]
    if not agents:
        lines.append("  이 작업을 이어 가던 실행기 대화는 아직 없습니다 (다음 실행도 새 대화)")
    elif gaps:
        lines.append("  인계 메모가 최신이 아니어서({}) 새 대화를 열기 전에 이전 {} 대화가 메모부터 정리합니다 (호출 한 번)".format(
            ", ".join(gaps), " · ".join(agents)))
        lines.append("  지금 메모의 그 칸을 채우면 이 호출은 하지 않습니다 (devtrack note {} - 로 저장, 할 말이 없으면 '없음')".format(tid))
    else:
        lines.append("  인계 메모가 최신이라 이전 대화를 거치지 않고 바로 새 대화를 엽니다")
    d = dedication(t)
    if d and d.get("key"):
        lines.append("  이 작업은 {} 의 대화가 전용으로 맡고 있습니다 — 그 대화를 바꾸려면 새 채팅에서 devtrack dedicate {} --take".format(
            d.get("agent") or "AI", tid))
    lines.append("  대기 모드 · VS Code 대화에는 상관없습니다 (새 채팅을 열면 새 대화) · 취소: devtrack watch --fresh {} --off".format(tid))
    return _out(args, {"task": tid, "fresh": True, "runner_agents": agents, "note_gaps": gaps}, "\n".join(lines))


_pid_alive = pid_alive


def cmd_watch(store, args):
    if args.off and not args.fresh:
        raise DevTrackError("--off 는 --fresh 와 함께 씁니다 (새 대화 예약 취소: devtrack watch --fresh T-0001 --off)")
    if args.fresh:
        return _watch_fresh(store, args)
    if args.forget_run:
        return _watch_forget_run(store, args)
    if sum(map(bool, (args.codex, args.claude, args.muse))) > 1:
        raise DevTrackError("--claude · --codex · --muse 는 함께 쓸 수 없습니다 — AI 마다 devtrack watch 를 하나씩 켜세요")
    agent = (args.agent or ("Codex" if args.codex else "Claude" if args.claude else "Muse" if args.muse else args.author)
             or "").strip()
    only = normalize_task_id(args.task) if args.task else None
    if only:  # 이 작업 하나만 맡는 실행기 (전용) — 담당 AI 이름은 작업의 것을 쓴다
        t = store.load(only)
        if t.get("status") == "done" and not (args.muse and t.get("dedicated")):  # 전용 Muse 실행기는 완료 뒤의 추가 메시지도 받는다
            raise DevTrackError("{} 은(는) 완료된 작업입니다".format(only))
        ta = t.get("agent")
        if not is_unassigned(ta):
            if args.agent and agent_key(args.agent) != agent_key(ta):
                raise DevTrackError("{} 의 담당은 {} 입니다 — --agent 를 빼거나 담당을 바꾸세요 (devtrack assign {} <AI>)".format(
                    only, ta, only))
            agent = ta
        d = dedication(dict(t, status=""))
        if d and d.get("key"):
            raise DevTrackError("{0} 은(는) {1} 의 대화가 전용으로 맡고 있습니다 — 실행기로 옮기려면 사용자가 먼저 "
                                "devtrack dedicate {0} --off".format(only, d.get("agent") or "AI"))
    if is_unassigned(agent):
        raise DevTrackError("--agent 에 AI 이름을 지정하세요 (예: --agent Codex)")
    extra = list(args.command or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    runner = None
    if args.codex:
        codex, ver = find_codex()
        runner = ("codex", codex)
        _info("Codex CLI: {} ({}) · 인터넷 {}".format(codex, ".".join(map(str, ver)) if ver else "버전 확인 안 됨",
                                                    "차단 (--no-network)" if args.no_network else "허용"))
    elif args.claude:
        claude = find_claude()
        runner = ("claude", claude)
        _info("Claude Code CLI: {} · 권한 모드 {}".format(
            claude, "-- 뒤에 지정한 대로" if _has_flag(extra, "--permission-mode", "--dangerously-skip-permissions")
            else "auto (바꾸려면 -- --permission-mode <모드>)"))
    elif args.muse:
        bad = muse.forbidden_flags(extra)
        if bad:
            raise DevTrackError("watch --muse 에는 {} 를 줄 수 없습니다 — 작업 폴더 · 보호 장치는 실행기가 정합니다".format(", ".join(bad)))
        exe = find_muse()
        runner = ("muse", exe)
        muse.list_models(exe)  # Muse 의 모델 목록 파일을 새로 받게 함 (웹의 모델 선택)
        _info("Muse Code CLI: {} · 작업 폴더 안에만 쓰기 · 웹 도구 {}".format(exe, "차단 (--no-network)" if args.no_network else "허용"))
    if not runner and not extra:
        raise DevTrackError("실행할 AI 를 지정하세요: devtrack watch --claude   ·   --codex   ·   --muse   또는   "
                            "devtrack watch --agent 이름 -- 명령 [인자…]")
    default_cwd = os.path.abspath(os.path.expanduser(args.cwd)) if args.cwd else os.getcwd()
    if not os.path.isdir(default_cwd):
        raise DevTrackError("폴더를 찾을 수 없습니다: {}".format(default_cwd))
    store.ensure()
    pidfile = _runner.PidFile(store, agent, only)
    other = pidfile.other()
    if other:
        raise DevTrackError("{} 의 devtrack watch{} 가 이미 실행 중입니다 ({}) — 하나만 실행하세요".format(
            agent, " --task " + only if only else "", other))
    if only and not dedication(dict(store.load(only), status="")):
        store.set_dedicated(only, author=args.author)  # 다른 대화 · 실행기가 이 작업을 받지 않게
    pidfile.write()
    _runner.stop_on_signals()
    reloaded = os.environ.pop("DEVTRACK_WATCH_RELOADED", None)

    seen_name = agent + "@watch" + (":" + only if only else "")
    undone = _runner.Unfinished(store, agent, only)
    if not reloaded:  # 켤 때마다 처음부터: 꺼져 있던 동안 쌓인 입력과, 지난번에 끝내지 못한 실행을 다시 처리한다
        store.mark_inbox_seen(seen_name, [])
        undone.restart()
    _info("devtrack watch — {} 에게 온 입력(새 작업 지시 · 메시지 · 결정)을 기다렸다가 {} 로 처리합니다".format(
        "{} 의 입력만 (전용 실행기 — 다른 대화 · 실행기는 이 작업을 받지 않음)".format(only) if only else agent,
        {"codex": "codex exec", "claude": "claude -p", "muse": "muse exec"}.get(runner and runner[0]) or extra[0]))
    if not only:
        _info("전용 대화 · 전용 실행기(watch --task)로 정한 작업은 받지 않습니다")

    late = []  # 끝냈는데 처리됨으로 표시하지 못한 입력 (기록 폴더에 잠깐 쓸 수 없음) — 다시 실행하지 않고 표시만 다시 한다

    def keep(items):  # 전용으로 정한 작업은 그 대화 · 전용 실행기가 처리한다
        skip = {store.inbox_key(it) for it in late}
        return [it for it in items if (only or not it.get("dedicated")) and store.inbox_key(it) not in skip]

    def ack(items):
        try:
            store.ack_inbox(items)
        except (OSError, ValueError, DevTrackError) as e:
            late.extend(items)
            _stamp("처리됨으로 표시하지 못했습니다 — 조금 뒤 다시 합니다: {}".format(e))
    _info("데이터: {} · 저장소 경로가 없는 작업의 실행 폴더: {} · 멈추기: Ctrl+C".format(store.root, default_cwd))
    _warn_other_data(store, args)
    if runner:
        _info("모델 · 추론 강도가 지정된 작업은 그 모델로 실행합니다{}".format(
            "" if runner[0] == "codex" and _has_flag(extra, *CODEX_EXEC_ONLY)
            else " · 같은 작업의 다음 입력은 같은 대화로 이어 갑니다"))
        if runner[0] != "muse" and not args.no_limit_wait:
            _info("토큰 한도로 실행이 끝나면 리셋 시각까지 기다렸다가 같은 대화로 이어 갑니다 (끄기: --no-limit-wait)")
    else:
        _info("작업에 지정된 모델 · 강도는 DEVTRACK_TASK_MODEL · DEVTRACK_TASK_EFFORT 로 명령에 전달합니다 "
              "(명령이 그 값을 써야 지정 모델로 실행됩니다)")
    # 실행기가 작업마다 지정 모델로 띄우면 어떤 지정이든 받는다 ('*')
    listening = _Listening(store, "watch", agent, task=only, seen=seen_name, model="*" if runner else None).__enter__()
    box_tick = _with_mailbox(store, listening.tick, _stamp)
    if mailbox.load_config(store.root):
        _info("GitHub 우편함: {} — 기다리는 동안과 AI 가 일하는 동안 확인합니다 (devtrack mailbox)".format(
            mailbox.load_config(store.root)["github"]))
    if runner and runner[0] == "muse":
        _muse_recover(store, agent, only)
    reload = None if args.no_reload else _runner.Reload()

    def idle():  # 입력을 기다리는 동안만 — 일하는 중에는 다시 켜지 않는다
        box_tick()
        if late:
            store.ack_inbox(late)
            del late[:]
        if reload:
            reload.maybe()

    def handle(tid, came):
        """작업 하나. came: 새 입력이 와서 (아니면 실패한 실행을 다시 할 때가 되어서)."""
        # 다시 확인: 앞선 실행이 이미 처리했을 수 있고, 같은 작업의 남은 입력도 함께 넘긴다
        pending = [it for it in keep(store.inbox(agent=agent, task=tid)) if it["type"] not in NOTICE_TYPES]
        last = undone.get(tid)
        items = undone.items(tid, pending)
        if not items:
            return undone.clear(tid)
        n = 0 if came else last.get("n") or 0
        undone.begin(tid, items, n)
        listening.set("running", tid)
        try:
            # AI 가 일하는 동안에도 우편함을 본다 — 안 보면 이 watch 하나만 켠 때 실행이 끝날 때까지 이슈가 쌓인다
            rc = _watch_run(store, args, agent, tid, items, runner, extra, default_cwd, tick=box_tick, pause=listening.pause, undone=undone,
                            again=last.get("why"), after=lambda retry=True: undone.after(n, args.once, retry), ack=ack)
        except KeyboardInterrupt:
            _watch_log(store, tid, "실행기가 꺼져 {} 실행을 멈췄습니다 — 다시 켜면 이어서 합니다".format(agent), kind="warning", author=agent)
            raise
        finally:
            listening.set("waiting")
        if rc:
            undone.failed(tid, "종료 코드 {}".format(rc) if rc > 0 else "실패", retry=rc != _runner.NO_RETRY)
        else:
            undone.clear(tid)
        try:  # 샌드박스 안의 감독이 '대기' 로 둔 카드를 바로 띄운다 — --once 는 여기서 끝난다
            cards.sweep(store, tid)
        except (DevTrackError, OSError, ValueError):  # 작업이 지워짐 등 — 대기는 계속
            pass

    todo, trouble, again = [], {}, False  # 할 작업 [(ID, 새 입력이 와서인지)] · 실행기 오류가 난 수
    try:
        while True:
            try:
                if not todo:
                    new = _wait_for_new(store, agent, seen_name, task=only, timeout=args.timeout, interval=args.interval,
                                        on_tick=idle, keep=keep, wake=undone.next_at)
                    if new is None:
                        _info("시간 초과: 새 입력이 없습니다")
                        return 3
                    notices = [it for it in new if it["type"] in NOTICE_TYPES]
                    for line in _format_inbox(notices):
                        _stamp(line)
                    for it in new:
                        if it["type"] not in NOTICE_TYPES and (it["task_id"], True) not in todo:
                            todo.append((it["task_id"], True))
                    todo += [(tid, False) for tid in undone.due() if (tid, True) not in todo]
                    if notices:
                        ack(notices)
                while todo:
                    handle(*todo[0])
                    trouble.pop(todo.pop(0)[0], None)
            except (OSError, ValueError, DevTrackError) as e:  # 기록 폴더의 잠깐 오류 · 가득 찬 공간 — 실행기는 끝내지 않는다
                if args.once:
                    raise
                who = todo[0][0] if todo else ""
                trouble[who] = trouble.get(who, 0) + 1
                _stamp("오류 — {}초 뒤 계속합니다{}: {}".format(WATCH_PAUSE, " ({})".format(who) if who else "", e))
                if todo and trouble[who] >= 5:  # 이 작업만 계속 오류 — 다른 작업을 막지 않게 뒤로 (끝내지 못한 실행으로 남아 다시 켜면 이어서 한다)
                    todo.pop(0)
                time.sleep(WATCH_PAUSE)
                continue
            if args.once:
                return 0
            _info("다음 입력을 기다리는 중…")
    except _runner.NewCode:
        _stamp("DevTrack 이 새로 고쳐져 실행기를 다시 켭니다 (끄기: --no-reload)")
        again = True
    except KeyboardInterrupt:
        _info("\ndevtrack watch 를 멈췄습니다")
        return 130
    finally:
        listening.__exit__()
        if not again:
            pidfile.remove()
    _runner.Reload.go()


WATCH_PAUSE = float(os.environ.get("DEVTRACK_WATCH_PAUSE") or 30)  # 초: 실행기 오류 뒤 쉬는 시간


def cmd_cancel(store, args):
    t = store.cancel_task(args.task, reason=args.message or "", author=args.author)
    n = len((t["log"][-1].get("meta") or {}).get("withdrawn") or [])
    _out(args, t, "{} 취소됨{}".format(t["id"], " (승인 요청 {}건 철회)".format(n) if n else ""))


def cmd_resume(store, args):
    t = store.resume_task(args.task, note=args.message or "", author=args.author)
    _out(args, t, "{} 재개 — 대기 상태로 돌아갔습니다".format(t["id"]))
    if not args.json:
        _info("→ 담당 AI({}) 가 inbox 에서 [재개] 로 받습니다. 이 대화에서 이어서 하려면: devtrack start {}".format(
            t.get("agent") or "누구나", t["id"]))


def cmd_delete(store, args):
    t = store.load(args.task)
    if not args.yes:
        if not sys.stdin.isatty():
            raise DevTrackError("삭제는 확인이 필요합니다. 터미널에서 직접 실행하거나, "
                                "사용자가 삭제를 확인한 경우에만 --yes 를 붙이세요")
        pend = sum(1 for a in t.get("approvals", []) if a["status"] == "pending")
        _info("삭제할 작업: {} {} ({}, {})".format(t["id"], t["title"], TASK_TYPES.get(t["type"]),
                                                STATUSES.get(t["status"])))
        _info("  기록 {}건 · 결과물 {}개 · 승인 요청 {}건 (대기 {}) — 결과물 파일까지 모두 지워지며 되돌릴 수 없습니다".format(
            len(t.get("log", [])), len(t.get("artifacts", [])), len(t.get("approvals", [])), pend))
        _info("  기록을 남기려면 삭제 대신 `devtrack cancel {}` 을 쓰세요.".format(t["id"]))
        sys.stderr.write("정말 삭제하려면 작업 ID({})를 그대로 입력하세요: ".format(t["id"]))
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().upper()
        if answer != t["id"]:
            _info("삭제하지 않았습니다 (입력한 ID 가 다름)")
            return 1
    r = store.delete_task(t["id"], author=args.author)
    _out(args, r, "{} 삭제됨{}".format(r["id"], " (연결 해제: {})".format(", ".join(r["unlinked"])) if r["unlinked"] else ""))
    left = [p for c in t.get("cards") or [] for p in cards.places(c)]
    if left:
        _info("카드가 만든 git worktree {}개는 지우지 않았습니다 (합치지 않은 변경이 있을 수 있음) — 확인한 뒤 git worktree remove:".format(len(left)))
        for p in left:
            _info("  {} (가지 {})".format(p["path"], p["branch"]))
    return 0


def cmd_done(store, args):
    if args.by_user:
        t = store.complete_task(args.task, note=args.message or "", author=args.author, by_user=True)
        n = len((t["log"][-1].get("meta") or {}).get("withdrawn") or [])
        _out(args, t, "{} 완료 (사용자 요청){}".format(t["id"], " — 승인 요청 {}건 철회".format(n) if n else ""))
        return
    t = store.update_task(args.task, status="done", message=args.message, author=args.author)
    _out(args, t, "{} 완료".format(t["id"]))
    _note_reminder(store, t["id"])


def _loop_state_label(loop):
    from .store import REVIEW_STATES
    label = REVIEW_STATES.get(loop.get("state"), loop.get("state") or "")
    return label.replace("리뷰", "심사") if loop.get("kind") == "doc" else label


NOTE_SKIP_TYPES = ("review", "docreview")  # 리뷰 작업은 검토 항목 · 리포트가 인계 역할을 한다
BRIEF_KINDS = ("markdown", "pdf", "html", "notebook", "latex", "docx")


def _note_meta(t, stale=None):
    n = t.get("note") or {}
    return "{} · {} · {:,}자{}".format((n.get("updated_at") or "")[:16].replace("T", " "),
                                     "사용자" if n.get("by") == USER else n.get("by") or "?", n.get("chars") or 0,
                                     " · 그 뒤 기록 {}건".format(stale) if stale else "")


SHOW_ARTIFACTS = 15  # devtrack show 에 줄마다 보이는 결과물 수 (더 많으면 최근 것만)


def _print_note(store, t, indent="  ", limit=None):
    text = (store.read_note(t["id"]) or "").strip()
    if not text:
        return False
    print("{}인계 메모 ({}):".format(indent, _note_meta(t, store.note_stale(t))))
    cut = limit and len(text) > limit * 1.2
    print(_indent(text[:text.rfind("\n", 0, limit) if "\n" in text[:limit] else limit].rstrip() if cut else text, len(indent) + 2))
    if cut:
        print("{}  … 메모가 길어 앞부분만 보였습니다 (전체 {:,}자: devtrack note {})".format(indent, len(text), t["id"]))
    return True


def _note_reminder(store, tid):
    """인계 메모가 없거나 오래됐으면 한 줄 알린다 (AI 가 다음 대화 · 다른 작업을 위해 남기게)."""
    try:
        t = store.load(tid)
    except DevTrackError:
        return
    if t.get("type") in NOTE_SKIP_TYPES:
        return
    stale = store.note_stale(t)
    if stale is None:
        _info("💡 인계 메모가 없습니다 — 남겨 두면 다음 대화 · 이 작업을 참고하는 다른 작업이 기록 · 리포트 · 파일을 다시 뒤지지 "
              "않습니다: devtrack note {0} --template 로 틀을 보고, 채운 글을 devtrack note {0} - (표준입력)로 저장".format(t["id"]))
    elif stale >= NOTE_STALE:
        _info("💡 인계 메모를 쓴 뒤 기록이 {}건 쌓였습니다 — 바뀐 결론 · 숫자 · 위치가 있으면 고쳐 두세요 "
              "(devtrack note {} 로 보고 고친 글을 devtrack note {} -)".format(stale, t["id"], t["id"]))


def _related_note_lines(store, t):
    """작업을 시작할 때: 관련 작업마다 인계 메모가 있는지와 읽는 명령."""
    out = []
    for rid in t.get("related") or []:
        try:
            r = store.load(rid)
        except DevTrackError:
            continue
        has = bool((r.get("note") or {}).get("updated_at"))
        out.append("관련 작업 {} {} — {}: devtrack show {} --brief".format(
            r["id"], r["title"], "인계 메모 있음 ({})".format(_note_meta(r)) if has else "인계 메모 없음 (요약 · 최근 기록)",
            r["id"]))
    if out:
        out.append("→ 관련 작업은 먼저 --brief 로 보고, 리포트 · 파일은 필요한 것만 여세요")
    return out


def _dedicated_text(t):
    d = dedication(t)
    if not d:
        return None
    if d.get("key"):
        return "{} 의 대화가 맡음{} — 다른 대화 · 실행기는 이 작업을 받지 않음".format(
            d.get("agent") or "AI", " (이 대화)" if d["key"] == _session_key() else "")
    return "맡을 대화 기다리는 중 — " + _dedicated_how(t["id"], t.get("agent"))


def _show_supervision(t):
    """감독 모드 · 카드 줄 (show · show --brief — 새 대화가 된 감독이 게시판부터 보게)."""
    if t.get("orchestrate"):
        print("  감독 모드: 켬 — 규칙: /orchestrate {} 또는 devtrack rules orchestrate".format(t["id"]))
    if t.get("cards"):  # 다른 AI 에게 맡긴 카드 (devtrack delegate)
        print("  카드: {}개 — {} (devtrack cards {})".format(len(t["cards"]), cards.counts_text(t["cards"], cards.texts("ko")), t["id"]))


def _show_brief(store, t):
    """다른 작업 · 다음 대화가 이 작업을 참고할 때 먼저 읽는 짧은 보기: 상태 · 주요 결과물 · 인계 메모."""
    print("{}  {}".format(t["id"], t["title"]))
    print("  {} · {} · {}% · 에이전트 {} · 언어 {}".format(TASK_TYPES.get(t["type"]), STATUSES.get(t["status"]),
                                                     t.get("progress", 0), t.get("agent"),
                                                     _lang.LANGS[_lang.task_lang(t)]))
    if _dedicated_text(t):
        print("  전용 대화: {}".format(_dedicated_text(t)))
    repo = t.get("repo") or {}
    if repo:
        print("  저장소: {}{}".format(repo.get("path") or repo.get("url"),
                                    " ({})".format(repo["branch"]) if repo.get("branch") else ""))
    if t.get("related"):
        print("  관련 작업: " + ", ".join(t["related"]))
    if t.get("current_step"):
        print("  현재 단계: " + t["current_step"])
    for a in t.get("approvals", []):
        if a["status"] == "pending":
            print("  승인 대기: {} {}".format(a["id"], a["title"]))
    opened = [i for i in t.get("issues", []) if i["status"] == "open"]
    if opened:
        print("  열린 문제: " + " · ".join("{} {}".format(i["id"], i["title"]) for i in opened[:5]))
    arts = t.get("artifacts", [])
    docs = [a for a in arts if a.get("kind") in BRIEF_KINDS and a.get("category") != "source" and not a.get("parent")]
    _show_supervision(t)
    if docs:
        print("  주요 결과물 (리포트 · 문서):")
        for a in docs[-5:]:
            n = sum(1 for k in arts if k.get("parent") == a["id"])
            print("    {} [{}] {}{}".format(a["id"], a["kind"], a["title"], "  (연관 결과물 {}개)".format(n) if n else ""))
    print("  결과물 {}개 · 기록 {}건 — 전체: devtrack show {}".format(len(t.get("artifacts", [])), len(t.get("log", [])),
                                                                 t["id"]))
    if _print_note(store, t):
        return 0
    print("  인계 메모 없음")
    done = (t.get("completed") or {}).get("note")
    if done:
        print("  완료 메모: " + done)
    for e in t.get("log", [])[-3:]:
        first = (e.get("message") or "").strip().split("\n")[0]
        print("    {} [{}] {}".format(e["ts"][5:16].replace("T", " "), e["kind"], first[:160]))
    return 0


def cmd_note(store, args):
    """인계 메모 보기 · 쓰기 (파일 또는 - = 표준입력) · 틀 · 지우기."""
    t = store.load(args.task)
    if args.template:
        print(store.note_template(t["id"]))
        return 0
    if args.clear or args.file is not None:
        _guard_dedicated(store, args, t)
    if args.clear:
        store.set_note(t["id"], "", author=args.author)
        return _out(args, {"task": t["id"], "note": None}, "{} 인계 메모를 지웠습니다".format(t["id"]))
    if args.file is None:
        text = store.read_note(t["id"])
        if args.json:
            return _out(args, {"task": t["id"], "note": t.get("note"), "text": text})
        if not text:
            print("{} 인계 메모 없음 — 틀: devtrack note {} --template".format(t["id"], t["id"]))
            return 0
        _info("{} 인계 메모 ({})".format(t["id"], _note_meta(t, store.note_stale(t))))
        print(text.rstrip())
        return 0
    if args.file == "-":
        text = sys.stdin.read()
    else:
        with open(os.path.expanduser(args.file), encoding="utf-8") as fh:
            text = fh.read()
    if not text.strip():
        raise DevTrackError("메모가 비어 있습니다 — 지우려면 --clear")
    t2, prev_by = store.set_note(t["id"], text, author=args.author)
    n = t2["note"]
    _out(args, n, "{} 인계 메모 저장 ({:,}자, {}판)".format(t["id"], n["chars"], n["version"]))
    sys.stdout.flush()
    if prev_by == USER and args.author != USER:
        _info("⚠ 바로 전 메모는 사용자가 웹에서 고친 것이었습니다 — 그 내용을 살렸는지 확인하세요 (전 판: {})".format(
            store.note_path(t["id"], prev=True)))
    if n["chars"] > NOTE_SOFT:
        _info("메모가 깁니다 ({:,}자) — 결론 · 숫자 · 위치 · 명령만 남기고, 긴 설명은 리포트 결과물로 올린 뒤 그 ID 를 적으세요".format(
            n["chars"]))
    return 0


def cmd_show(store, args):
    t = store.load(args.task)
    if args.json:
        _out(args, t)
        return 0
    if args.brief:
        return _show_brief(store, t)
    repo = t.get("repo") or {}
    print("{}  {}".format(t["id"], t["title"]))
    print("  {} · {} · {}% · 에이전트 {} · 언어 {}".format(TASK_TYPES.get(t["type"]), STATUSES.get(t["status"]),
                                                     t.get("progress", 0), t.get("agent"),
                                                     _lang.LANGS[_lang.task_lang(t)]))
    spec = models.spec_label(*models.task_spec(t))
    if spec:
        print("  모델: {} (이 모델의 세션 · devtrack watch 만 처리)".format(spec))
    if _dedicated_text(t):
        print("  전용 대화: {}".format(_dedicated_text(t)))
    if t.get("fresh"):
        print("  새 대화 예약: 실행기(devtrack watch)의 다음 입력부터 인계 메모로 시작 — 취소: devtrack watch --fresh {} --off".format(t["id"]))
    loop = t.get("review_loop") or {}
    if loop.get("reviewer"):
        from .store import REVIEW_STATES
        rspec = models.spec_label(loop.get("model"), loop.get("effort"))
        doc = loop.get("kind") == "doc"
        print("  {}: {}{} · 최대 {}번 · {}{}".format("심사" if doc else "리뷰", loop["reviewer"],
                                                " (" + rspec + ")" if rspec else "", loop["rounds"],
                                                _loop_state_label(loop),
                                                (" · 심사 작업 " if doc else " · 리뷰 작업 ") + loop["task"]
                                                if loop.get("task") else ""))
        from .store import JOURNAL_VERDICT_LABEL
        if doc:
            print("    원고: {}{}".format(loop.get("doc") or "원고 파일 아직 안 정함 (--doc)",
                                       " · 투고처 " + loop["venue"] if loop.get("venue") else ""))
        for h in loop.get("history") or []:
            v = h.get("verdict")
            label = {"approve": "통과", "request_changes": "수정 필요"}.get(v) or JOURNAL_VERDICT_LABEL.get(v) or (
                "심사 중" if doc else "리뷰 중")
            print("    {}차 {} — {}{}".format(h["round"], (h.get("requested_at") or "")[5:16].replace("T", " "), label,
                                          " (열린 항목 {})".format(", ".join(h["open"])) if h.get("open") else ""))
    if t.get("review_of"):
        print("  리뷰 대상: {} {} ({}차)".format(t["review_of"]["task"], t["review_of"].get("title", ""),
                                            t.get("review_round", 1)))
    if repo:
        print("  저장소: {}{}".format(repo.get("path") or repo.get("url"),
                                    " ({})".format(repo["branch"]) if repo.get("branch") else ""))
    if t.get("related"):
        print("  관련 작업: {} (각 작업의 인계 메모: devtrack show <작업> --brief)".format(", ".join(t["related"])))
    if t.get("current_step"):
        print("  현재 단계: " + t["current_step"])
    _print_note(store, t, limit=None if args.full else NOTE_SOFT)
    act = [r for r in t.get("runs") or [] if r.get("status") in runs.ACTIVE]
    if act:  # 오래 걸리는 실행 (devtrack run)
        print("  실행 중: " + " · ".join("{} {} {}째".format(runs.label(r), runs.RUN_STATES.get(r["status"]),
                                                          runs.fmt_dur(runs.run_age(r))) for r in act)
              + " (devtrack runs {})".format(t["id"]))
    if t.get("card_of"):
        print("  카드: {} 에서 나눈 {} — 끝나면 그 작업의 AI 에게 알려집니다".format(t["card_of"]["task"], t["card_of"]["card"]))
    _show_supervision(t)
    asks = t.get("asks") or []
    if asks:  # 다른 AI 에게 물은 것 (devtrack ask · council)
        tot = usage.total(usage.ask_sessions(t))
        print("  자문: {}번 · 환산 {} — 마지막 {} → {} ({})".format(
            len(asks), usage.fmt_tokens(tot["weighted"]), asks[-1]["id"], " · ".join(a["ai"] for a in asks[-1]["answers"]),
            os.path.join(store.task_dir(t["id"]), asks[-1]["file"])))
    if t.get("plan"):
        print("  계획:")
        for i, p in enumerate(t["plan"]):
            print("    [{}] {}. {}".format("x" if p["done"] else " ", i + 1, p["text"]))
    rv = t.get("review") or {}
    doc = rv.get("doc") or {}
    if doc:
        print("  리뷰한 문서: {}{}{}".format(doc.get("title") or "(제목 없음)",
                                       " ({})".format(DOC_KINDS.get(doc.get("kind"), doc.get("kind"))) if doc.get("kind") else "",
                                       " · 목적: " + doc["purpose"] if doc.get("purpose") else ""))
    if rv.get("checks"):
        print("  점검 영역: " + ", ".join("{} {}".format(c["area"], c["rating"]) for c in rv["checks"]))
    if rv.get("findings"):
        pr = rv.get("pr") or {}
        verdict = DOC_VERDICT_LABEL.get(rv.get("verdict"), rv.get("verdict"))
        print("  리뷰 결과{}{}:".format(" — PR #{}".format(pr["number"]) if pr.get("number") else "",
                                    " · 의견 {}".format(verdict) if verdict else ""))
        for f in rv["findings"]:
            loc = f.get("location") or "{}{}".format(f.get("file", ""), ":{}".format(f["line"]) if f.get("line") else "")
            print("    {} [{}{}] {}{}".format(f["id"], f["severity"], "" if f["status"] == "open" else ", " + f["status"],
                                           f["title"], "  ({})".format(loc) if loc else ""))
    issues = [i for i in t.get("issues", []) if i["status"] == "open"]
    if issues:
        print("  열린 문제:")
        for i in issues:
            print("    {} [{}] {}".format(i["id"], i["severity"], i["title"]))
    if t.get("approvals"):
        print("  승인 요청:")
        for a in t["approvals"]:
            print("    {} [{}] {}".format(a["id"], a["status"], a["title"]))
    if t.get("artifacts"):
        print("  결과물:")
        arts = t["artifacts"]
        ids = {a["id"] for a in arts}

        def line(a, pre, more=""):
            cat = ", 보낸 파일" if a.get("sent") else {"review": ", 리뷰", "source": ", 검토할 문서",
                                                     "visual": ", 시각화"}.get(a.get("category"), "")
            print("{}{} [{}{}] {}{}".format(pre, a["id"], a["kind"], cat, a["title"], more))
        tops = [a for a in arts if a.get("parent") not in ids]
        few = args.full or len(arts) <= SHOW_ARTIFACTS
        if not few:
            print("    … 앞의 {}개는 생략 (모두 보기: devtrack show {} --full)".format(max(0, len(tops) - SHOW_ARTIFACTS), t["id"]))
        for a in tops if few else tops[-SHOW_ARTIFACTS:]:
            kids = [k for k in arts if k.get("parent") == a["id"]]
            line(a, "    ", "" if few or not kids else "  (+ 연관 {}개)".format(len(kids)))
            for k in kids if few else ():
                line(k, "      └ ")
    if args.lines > 0:
        print("  최근 기록:")
    for e in t.get("log", [])[-args.lines:] if args.lines > 0 else ():
        print("    {} [{}] {}: {}".format(e["ts"][5:16].replace("T", " "), e["kind"], e["author"], e["message"]))
    return 0


def cmd_list(store, args):
    tasks = store.all_tasks()
    if not args.all:
        tasks = [t for t in tasks if t["status"] not in ("done", "cancelled")] if not args.status else tasks
    if args.status:
        tasks = [t for t in tasks if t["status"] == args.status]
    if args.json:
        _out(args, [{k: t.get(k) for k in ("id", "title", "type", "status", "progress", "agent", "updated_at")}
                    for t in tasks])
        return 0
    if not tasks:
        print("작업이 없습니다.")
    for t in tasks:
        pend = sum(1 for a in t.get("approvals", []) if a["status"] == "pending")
        print("{}  {:<6} {:>3}%  {}{}".format(t["id"], STATUSES[t["status"]], t.get("progress", 0), t["title"],
                                             "  (승인 대기 {})".format(pend) if pend else ""))
    return 0


def cmd_serve(store, args):
    from .server import serve
    _warn_other_data(store, args)
    serve(store, WEB_ROOT, host=args.host, port=args.port, open_browser=args.open, verbose=args.verbose)


def cmd_publish(store, args):
    dest = args.to or publish_location(store.root)[0]
    if not dest:
        raise DevTrackError("배포할 디렉토리를 --to 로 지정하거나 devtrack config publish <폴더> 로 정해 두세요 "
                            "($DEVTRACK_PUBLISH_DIR 도 됨)")
    had = bool(store.auth())
    path = store.publish(WEB_ROOT, dest)
    auth = store.auth()
    adopted = bool(auth) and not had
    _out(args, {"published": path, "password": bool(auth), "adopted": adopted},
         "배포 완료: {}{}".format(path, " (비밀번호 보호)" if auth else ""))
    if args.json:
        return
    sys.stdout.flush()
    if adopted:
        _info("  공개 폴더에 걸려 있던 웹 비밀번호를 이 기록 폴더({})에도 적었습니다 — publish 로는 풀리지 않습니다 "
              "(풀기: devtrack password --off)".format(store.root))
    elif not auth:
        _info("⚠ 웹 비밀번호 없음 — 주소를 아는 누구나 이 사이트와 기록(data/)을 볼 수 있습니다 (정하기: devtrack password)")


def _read_password(args):
    if args.stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            raise DevTrackError("비밀번호는 터미널에서 직접 입력하세요 (스크립트에서는 --stdin 으로 표준입력의 첫 줄을 씀)")
        import getpass
        pw = getpass.getpass("웹 비밀번호 ({}자 이상): ".format(access.MIN_LENGTH))
        if pw and getpass.getpass("한 번 더: ") != pw:
            raise DevTrackError("두 입력이 다릅니다 — 바꾸지 않았습니다")
    if not pw:
        raise DevTrackError("비밀번호를 입력하지 않았습니다 — 바꾸지 않았습니다")
    return pw


def cmd_password(store, args):
    dest = publish_location(store.root)[0]
    if args.off and args.status:
        raise DevTrackError("--off 와 --status 는 함께 쓸 수 없습니다")
    if args.status:
        a = store.auth()
        info = {"password": bool(a), "set_at": (a or {}).get("set_at"), "publish": dest}
        if not a:
            site = None
            try:
                site = access.site_auth(dest) if dest else None
            except DevTrackError as e:
                site = e
            info["publish_password"] = bool(site)
            if isinstance(site, dict):
                return _out(args, info, "이 기록 폴더에는 웹 비밀번호 설정이 없지만 공개 폴더({})에는 걸려 있습니다 — 다음 "
                                        "devtrack publish 때 이 기록 폴더로 옮겨 적고 그대로 둡니다".format(dest))
            if site:
                return _out(args, info, "⚠ {}".format(site))
            return _out(args, info, "웹 비밀번호 없음 — 공개 폴더의 웹은 주소를 아는 누구나 볼 수 있습니다 (정하기: devtrack password)")
        return _out(args, info, "웹 비밀번호 켜짐 (정한 때: {}){}".format(
            a.get("set_at") or "?", "" if dest else "\n  공개 폴더가 정해지지 않았습니다 — devtrack publish --to <폴더> 할 때 반영됩니다"))
    if args.off:
        had = store.clear_password()
        files = store.sync_access(dest)
        _out(args, {"password": False, "removed": files},
             "웹 비밀번호를 풀었습니다{}".format("" if had else " (원래 없었음)"))
        sys.stdout.flush()
        if had and not args.json:
            _info("⚠ 이제 공개 폴더의 웹은 주소를 아는 누구나 볼 수 있습니다")
        return
    try:
        had = bool(store.auth())
    except DevTrackError:
        had = True  # 망가진 설정 — 새로 정해서 고친다
    store.set_password(_read_password(args))
    files = store.sync_access(dest)
    _out(args, {"password": True, "files": files, "publish": dest},
         "웹 비밀번호를 {}습니다 (비밀번호 자체는 저장하지 않음)".format("바꾸었" if had else "정했"))
    sys.stdout.flush()
    if args.json:
        return
    if dest:
        _info("  공개 폴더 반영: {}".format(dest))
    else:
        _info("  공개 폴더가 정해지지 않았습니다 — devtrack publish --to <폴더> 할 때 반영됩니다")
    _info("  사이트를 열면 비밀번호를 묻습니다. 한 번 넣은 브라우저는 쿠키 · 사이트 데이터를 지울 때까지 다시 묻지 않습니다.")
    if had:
        _info("  전에 비밀번호를 넣은 브라우저도 새 비밀번호를 다시 넣어야 합니다.")
    _info("  기록(data/)을 막는 것은 웹 서버입니다: Apache(.htaccess) 와 devtrack serve. 다른 웹 서버에서는 화면에 경고가 나옵니다.")


def _repo_name(value):
    v = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", (value or "").strip()).strip("/")
    v = re.sub(r"\.git$", "", v)
    if not mailbox.REPO_RE.match(v):
        raise DevTrackError("저장소는 <계정>/<저장소> 로 적어 주세요 (예: hyungyukang/devtrack-inbox)")
    return v


def _read_token(args):
    if args.stdin:
        return sys.stdin.readline().strip(), "stdin"
    env = os.environ.get(mailbox.TOKEN_ENV, "").strip()
    if env:
        return env, "$" + mailbox.TOKEN_ENV
    saved, _ = mailbox.load_token()
    if not sys.stdin.isatty():
        if saved:
            return saved, "saved"
        raise DevTrackError("토큰은 터미널에서 직접 입력하세요 (스크립트에서는 --stdin 으로 표준입력의 첫 줄을 씀)")
    import getpass
    tok = getpass.getpass("GitHub 토큰 (Fine-grained, 이 저장소의 Issues 읽기 · 쓰기 — 파일 보내기는 Contents 읽기도){}: ".format(
        " — Enter 만 누르면 저장된 토큰" if saved else "")).strip()
    if not tok and saved:
        return saved, "saved"
    if not tok:
        raise DevTrackError("토큰을 입력하지 않았습니다 — 바꾸지 않았습니다")
    return tok, "typed"


def _mailbox_status(store, args):
    cfg = mailbox.load_config(store.root)
    if not cfg:
        return _out(args, {"mailbox": None}, "GitHub 우편함 꺼짐 — 켜기: devtrack mailbox <계정>/<저장소>")
    tok, src = mailbox.load_token()
    st = mailbox.load_state(store.root)
    threads = [(n, v["task"]) for n, v in st["issues"].items() if v.get("kind") == "thread" and not v.get("closed")]
    last = st.get("last_poll")
    info = {"mailbox": cfg, "token": src, "last_poll": last, "last_error": st.get("last_error"),
            "open_threads": [{"issue": int(n), "task": t} for n, t in threads]}
    lines = ["GitHub 우편함: {} (받는 계정: {})".format(cfg["github"], cfg.get("login") or "?"),
             "  토큰: {}".format(src or "없음 — devtrack mailbox {} 로 다시 넣으세요".format(cfg["github"])),
             "  확인 간격: {}초 · 마지막 확인: {}".format(
                 cfg.get("interval") or mailbox.DEFAULT_INTERVAL,
                 time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "아직 없음"),
             "  새 작업의 기본 담당 AI: {}".format(cfg.get("default_agent") or "Claude")]
    if cfg.get("site") or st.get("site"):
        lines.append("  웹 주소 (답글의 링크): {}".format(cfg.get("site") or st.get("site")))
    if "files" in cfg:
        lines.append("  파일 보내기: {}".format("됨 (저장소에 올린 파일 링크를 받음)" if cfg["files"] else
                                            "토큰에 Contents: Read 가 없음 (설정할 때 확인 — 권한을 더한 뒤 다시 확인: devtrack mailbox {})".format(cfg["github"])))
    if st.get("last_error"):
        lines.append("  ⚠ 마지막 오류: {}".format(st["last_error"]))
    if threads:
        lines.append("  열린 작업 이슈: " + ", ".join("#{} → {}".format(n, t) for n, t in threads))
    lines.append("  확인은 devtrack watch · inbox --wait 가 기다리는 동안 합니다 (지금 바로: devtrack mailbox --check)")
    return _out(args, info, "\n".join(lines))


def cmd_mailbox(store, args):
    if sum(1 for x in (args.repo, args.off, args.check) if x) > 1:
        raise DevTrackError("저장소 · --off · --check 는 하나만 쓰세요")
    if args.off:
        had = bool(mailbox.load_config(store.root))
        mailbox.remove_config(store.root)
        forgot = mailbox.forget_token() if args.forget_token else False
        store.rebuild_index()
        store._sync_publish()
        return _out(args, {"mailbox": None, "token_removed": forgot},
                    "GitHub 우편함을 껐습니다{}{}".format("" if had else " (원래 꺼져 있었음)",
                                                    " · 저장한 토큰도 지웠습니다" if forgot else ""))
    if args.check:
        cfg = mailbox.load_config(store.root)
        if not cfg:
            raise DevTrackError("GitHub 우편함이 설정되지 않았습니다 — devtrack mailbox <계정>/<저장소>")
        r = mailbox.poll(store, cfg=cfg, user=USER, force=True)
        if r is None:
            print("다른 프로세스(devtrack watch · 대기 모드)가 확인하는 중이거나, 예전 코드로 도는 실행기가 우편함을 맡고 있습니다 (devtrack doctor) — 잠시 뒤 결과가 기록됩니다")
            return 0
        for line in r.get("done", []):
            print(line)
        if r.get("error"):
            raise DevTrackError(r["error"])
        if not r.get("done"):
            print("새로 받은 것 없음 ({})".format(cfg["github"]))
        return 0
    if not args.repo:
        return _mailbox_status(store, args)
    repo = _repo_name(args.repo)
    token, src = _read_token(args)
    gh = mailbox.GitHub(token, repo)
    login = (gh.user() or {}).get("login")
    if not login:
        raise DevTrackError("토큰으로 GitHub 계정을 확인하지 못했습니다")
    try:
        info = gh.repo_info() or {}
    except mailbox.GitHubError as e:
        if e.status == 404:
            raise DevTrackError("{} 저장소가 없거나 이 토큰에 그 저장소 권한이 없습니다 — 토큰의 Repository access 에 이 저장소를 "
                                "넣었는지 확인하세요".format(repo))
        raise
    if not info.get("private") and not args.allow_public:
        raise DevTrackError("{} 은(는) 공개 저장소입니다 — 지시 내용이 누구에게나 보이므로 비공개 저장소를 쓰세요 "
                            "(그래도 쓰려면 --allow-public)".format(repo))
    if info.get("has_issues") is False:
        raise DevTrackError("{} 의 Issues 가 꺼져 있습니다 — 저장소 Settings → Features → Issues 를 켜세요".format(repo))
    gh.issues_since(mailbox.iso_now())  # 읽기 권한
    try:  # 쓰기 권한 (답글 · 닫기에 필요) — 라벨을 만들어 확인한다
        for name, color, desc in (("claude", "d97757", "DevTrack: 담당 AI Claude"),
                                  ("codex", "10a37f", "DevTrack: 담당 AI Codex"),
                                  ("muse", "0866ff", "DevTrack: 담당 AI Muse")):
            gh.ensure_label(name, color, desc)
    except mailbox.GitHubError as e:
        if e.status in (401, 403):
            raise DevTrackError("토큰에 Issues 쓰기 권한이 없습니다 — Repository permissions 의 Issues 를 'Read and write' 로 "
                                "만든 토큰을 쓰세요")
        raise
    files = gh.can_read_files()  # 보낸 파일(저장소에 올린 파일 링크)을 받으려면 Contents: Read
    old = mailbox.load_config(store.root) or {}
    if src in ("typed", "stdin"):
        mailbox.save_token(token)
    cfg = {"version": 1, "github": repo, "login": login, "since": mailbox.iso_now(), "branch": info.get("default_branch") or "main",
           "interval": args.interval or old.get("interval") or mailbox.DEFAULT_INTERVAL,
           "default_agent": args.agent or old.get("default_agent") or "Claude"}
    site = args.site or old.get("site")
    if site:
        cfg["site"] = site
    if files is not None:
        cfg["files"] = files
    if old.get("github") != repo:
        mailbox.remove_config(store.root)  # 다른 저장소의 처리 기록은 버린다
    mailbox.save_config(store.root, cfg)
    store.rebuild_index()
    store._sync_publish()
    _out(args, {"mailbox": cfg, "token": "saved" if src in ("typed", "stdin") else src},
         "GitHub 우편함을 켰습니다: {} (받는 계정: {})".format(repo, login))
    sys.stdout.flush()
    if args.json:
        return 0
    if src in ("typed", "stdin"):
        _info("  토큰 저장: {} (나만 읽기)".format(mailbox.token_path()))
    _info("  지금부터 {} 이(가) 쓴 이슈 · 댓글만 받습니다 (이전 이슈는 받지 않음).".format(login))
    _info("  확인은 devtrack watch · inbox --wait 가 기다리는 동안 {}초마다 합니다 — 켜 두세요.".format(cfg["interval"]))
    if files is False:
        _info("  파일 보내기: 이 토큰은 저장소 파일을 읽지 못합니다 — 저장소에 올린 파일을 이슈로 보내려면 토큰의 Repository permissions 에 "
              "Contents: Read 를 더하세요 (토큰 값은 그대로라 다시 설정할 필요 없음)")
    _info("  정적 웹의 보내기 창에 'GitHub 이슈로 보내기' 가 나타납니다 (공개 폴더가 정해져 있으면 바로, 아니면 devtrack publish 뒤 —\n"
          "  DevTrack 을 업데이트한 뒤 처음이면 devtrack publish 를 한 번 실행해 웹 화면 파일도 새로 복사하세요).")
    return 0


def cmd_demo(store, args):
    from .demo import build_demo
    build_demo(store, force=args.force)
    _out(args, {"data": store.root}, "데모 데이터 생성 완료: {}\n  devtrack --data {} serve".format(store.root, store.root))


def _choice_label_lines(labels):
    """고른 항목의 이름: ['  I1 — 격자 민감도 실험', ...]"""
    return ["  {} — {}".format(i, name) for i, name in labels or []]


def _indent(text, n=4):
    pad = " " * n
    return "\n".join(pad + line for line in str(text).splitlines())


# ---------------------------------------------------------------------------- 파서
def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data", default=argparse.SUPPRESS, metavar="DIR",
                        help="데이터 디렉토리 (기본: $DEVTRACK_DATA > devtrack config data > <저장소>/data)")
    common.add_argument("--as", dest="author", default=argparse.SUPPRESS, metavar="NAME",
                        help="기록 작성자 이름 (기본: $DEVTRACK_AGENT 또는 Claude)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="결과를 JSON 으로 출력")

    p = argparse.ArgumentParser(prog="devtrack", parents=[common],
                                description="AI 에이전트 개발 진행상황 기록 · 승인 도구")
    p.add_argument("--version", action="version", version="devtrack " + __version__)
    sub = p.add_subparsers(dest="cmd", metavar="<명령>")

    def add(name, func, help_, **kw):
        sp = sub.add_parser(name, parents=[common], help=help_, description=help_, **kw)
        sp.set_defaults(func=func)
        return sp

    add("init", cmd_init, "데이터 디렉토리 초기화")

    sp = add("config", cmd_config, "기록 폴더 · 웹 공개 폴더 확인 · 설정 (환경 변수와 달리 모든 프로세스에 적용)",
             epilog="예: devtrack config   ·   devtrack config data ~/devtrack-data   ·   "
                    "devtrack config publish ~/www/devtrack   ·   devtrack config data --unset")
    sp.add_argument("key", nargs="?", choices=sorted(CONFIG_KEYS), help="data (기록 폴더) · publish (웹 공개 폴더)")
    sp.add_argument("value", nargs="?", metavar="PATH", help="정할 폴더 (없으면 지금 값 출력)")
    sp.add_argument("--unset", action="store_true", help="설정 지우기")

    add("doctor", cmd_doctor, "설치 · 실행 상태 점검: 저장 공간 · 폴더 권한 · 웹 화면 · 실행기 · 우편함 · AI 설정 (읽기만)")

    sp = add("tmux", cmd_tmux, "로그인 노드가 다시 시작된 뒤 tmux 세션(devtrack watch 등)을 한 번에 다시 켜기 — 인자 없으면 지금 상태",
             epilog="예: devtrack tmux save (돌고 있을 때 메모)   ·   devtrack tmux start (꺼진 것 모두 켜기)   ·   devtrack tmux start -n (보기만)   ·   "
                    "devtrack tmux start T-0034   ·   메모: ~/.config/devtrack/sessions.txt")
    sp.add_argument("action", nargs="?", choices=("save", "start"), help="save: 지금 도는 세션을 메모 · start: 메모에 있는데 안 도는 것 켜기")
    sp.add_argument("names", nargs="*", metavar="이름", help="start: 이 세션만")
    sp.add_argument("-n", "--dry-run", action="store_true", help="start: 켜지 않고 무엇을 켤지만 보기")
    sp.add_argument("--drop", action="store_true", help="save: 지금 안 돌고 있는 것은 메모에서 지움")
    sp.add_argument("--nodes", metavar="NODES", help="save: 세션이 있을 수 있는 컴퓨터 (예: login01-login16) — 이미 도는지 ssh 로 봄")
    sp.add_argument("--scan", action="store_true", help=argparse.SUPPRESS)

    sp = add("new", cmd_new, "새 작업 생성 (작업 ID 출력)")
    sp.add_argument("title", help="작업 제목")
    sp.add_argument("-t", "--type", default="code", choices=list(TASK_TYPES), help="작업 유형")
    sp.add_argument("-i", "--instruction", help="사용자 지시 내용 (markdown)")
    sp.add_argument("--lang", choices=sorted(_lang.LANGS), help="작업 언어 — 기록 · 결과물을 쓸 언어 (기본: 제목 · 지시의 언어)")
    sp.add_argument("--instruction-file", metavar="FILE", help="지시 내용을 파일에서 읽기 (- 는 stdin)")
    sp.add_argument("--repo", help="대상 저장소 경로 (git 이면 브랜치/원격 자동 감지)")
    sp.add_argument("--branch")
    sp.add_argument("--url", help="저장소 원격 URL")
    sp.add_argument("--agent", help="담당 AI 이름 (기본: 나 = $DEVTRACK_AGENT 또는 Claude, '누구나' = 먼저 시작한 AI)")
    sp.add_argument("--tag", action="append", help="태그 (여러 번 지정 가능)")
    sp.add_argument("--priority", default="normal", choices=PRIORITIES)
    sp.add_argument("--plan", nargs="+", metavar="STEP", help="초기 작업 계획 단계들")
    sp.add_argument("--related", nargs="+", metavar="T-ID", help="관련 작업 (예: 이 분석을 사용할 논문 작업)")
    sp.add_argument("--model", help="이 작업을 처리할 AI 모델 (예: claude-opus-5-5, opus-5.5, gpt-6-sol) — "
                                    "devtrack watch 는 이 모델로 실행하고, 다른 모델의 대화는 받지 않음")
    sp.add_argument("--effort", help="추론 강도: " + ", ".join(models.EFFORTS) + " (xhigh = Extra high)")
    sp.add_argument("--queued", action="store_true", help="사용자 지시로 '대기' 상태 생성")
    sp.add_argument("--dedicated", action="store_true",
                    help="전용 대화로 진행 — 한 대화가 이 작업만 맡고 다른 대화 · 실행기는 받지 않음 (오래 걸리는 작업). "
                         "--queued 가 아니면 이 대화가 맡는다")
    sp.add_argument("--orchestrate", action="store_true",
                    help="감독 모드 — 담당 AI 가 감독이 되어 일을 나눌지 정하고, 나누면 카드로 다른 AI 에게 맡긴 뒤 합친다 "
                         "(규칙: devtrack rules orchestrate)")
    sp.add_argument("--review-by", metavar="AI", help="개발이 끝나면 이 AI 에게 리뷰받기 (예: Codex) — 커밋 승인 요청 전에 "
                                                      "devtrack review-request 로 리뷰를 통과해야 함")
    sp.add_argument("--review-rounds", type=int, help="리뷰 최대 횟수 (기본 {})".format(REVIEW_ROUNDS_DEFAULT))
    sp.add_argument("--review-model", help="리뷰어 모델")
    sp.add_argument("--review-effort", help="리뷰어 추론 강도")
    sp.add_argument("--review-doc", metavar="FILE", help="심사할 원고 (논문 작업: main.tex · .docx · .pdf · .md — 저장소 기준 상대 경로 가능)")
    sp.add_argument("--review-venue", metavar="JOURNAL", help="투고처 (예: Journal of Fluid Mechanics) — 그 저널의 심사위원 관점으로 심사")

    sp = add("start", cmd_start, "대기 중인 작업을 진행 중으로 전환 (다른 AI 에게 배정된 작업은 --take 로만)")
    sp.add_argument("task")
    sp.add_argument("step", nargs="?", help="시작하며 기록할 현재 단계")
    sp.add_argument("--take", action="store_true",
                    help="다른 AI · 다른 전용 대화가 맡은 작업이라도 내가(이 대화가) 맡기 (사용자가 그렇게 하라고 한 경우만)")
    sp.add_argument("--dedicated", action="store_true",
                    help="이 대화를 이 작업 전용으로 — 이 대화는 이 작업만 받고, 다른 대화 · 실행기는 이 작업을 받지 않음. "
                         "사용자가 \"T-… 전용으로 진행해줘\" 라고 하거나 전용 대화로 정한 작업을 시작할 때")
    sp.add_argument("--any-model", action="store_true",
                    help="작업에 지정된 모델 · 강도와 이 세션이 달라도 시작 (사용자가 그렇게 하라고 한 경우만)")
    sp.add_argument("--same-session", action="store_true",
                    help="이 대화가 개발한 작업의 리뷰라도 이 대화에서 시작 (사용자가 그렇게 하라고 한 경우만)")

    sp = add("dedicate", cmd_dedicate, "전용 대화 — 오래 걸리는 작업을 한 대화에 묶어 다른 작업과 섞이지 않게 (인자 없으면 보기)",
             epilog="예: devtrack dedicate   ·   devtrack dedicate T-0090 (이 대화가 맡음)   ·   "
                    "devtrack dedicate T-0090 --off   ·   devtrack dedicate T-0090 --by-user (사용자가 전용으로 정함)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--take", action="store_true", help="다른 대화가 맡고 있어도 이 대화로 옮기기 (사용자가 그렇게 하라고 한 경우만)")
    sp.add_argument("--off", action="store_true", help="전용 해제 — 담당 AI 의 어느 대화 · 실행기든 받음")
    sp.add_argument("--by-user", action="store_true",
                    help="사용자가 전용 대화로 하기로 정함 (대화는 정하지 않음 — 맡을 대화가 start --dedicated 로 시작). "
                         "--off 와 함께 쓰면 사용자가 푼 것으로 기록")

    sp = add("assign", cmd_assign, "담당 AI · 전용 대화 정하기 (예: devtrack assign T-0090 Claude-long --dedicated --by-user)")
    sp.add_argument("task")
    sp.add_argument("agent", nargs="?", help="담당 AI 이름 (예: Claude · Codex · Claude-long, '누구나' = 먼저 시작한 AI)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--dedicated", action="store_true", help="전용 대화로 진행")
    g.add_argument("--shared", action="store_true", help="전용 대화 해제")
    sp.add_argument("--by-user", action="store_true", help="사용자가 정한 것으로 기록 (웹에서 보낸 지정을 대신 기록할 때)")

    sp = add("model", cmd_model, "작업을 처리할 AI 모델 · 추론 강도 보기 / 정하기 (예: devtrack model T-0003 opus-5.5 --effort xhigh), "
                                 "고를 수 있는 모델은 --list")
    sp.add_argument("task", nargs="?")
    sp.add_argument("model", nargs="?", help="모델 (예: claude-opus-5-5, opus-5.5, sonnet, gpt-6-sol). 생략하면 강도만 바꾸거나 지금 지정을 보여 줌")
    sp.add_argument("--effort", help="추론 강도: " + ", ".join(models.EFFORTS) + " (모델마다 받는 값이 다름 — --list)")
    sp.add_argument("--list", action="store_true", help="고를 수 있는 모델 · 강도 목록 (Claude + 이 컴퓨터의 Codex 가 받아 둔 목록)")
    sp.add_argument("--clear", action="store_true", help="지정 해제 — 어떤 모델이든 처리")
    sp.add_argument("--by-user", action="store_true", help="사용자가 정한 것으로 기록 (웹에서 보낸 지정을 대신 기록할 때)")

    sp = add("step", cmd_step, "현재 진행 단계 기록 (지금 무엇을 하는지)")
    sp.add_argument("task")
    sp.add_argument("text")
    sp.add_argument("-p", "--progress", type=int, help="진행률 0-100")

    sp = add("status", cmd_status, "상태/진행률 변경")
    sp.add_argument("task")
    sp.add_argument("status", nargs="?", choices=list(STATUSES))
    sp.add_argument("--lang", choices=("ko", "en"), help="작업 언어(기록 · 리포트를 쓰는 말)를 바꾼다")
    sp.add_argument("--repo", help="대상 저장소 경로를 정한다 (경로 없이 지시받은 작업 — 리뷰 · 커밋 요청에 필요)")
    sp.add_argument("-p", "--progress", type=int)
    sp.add_argument("-m", "--message", help="변경 사유")

    sp = add("link", cmd_link, "작업 연결 (예: 데이터 분석 → 논문 작업)")
    sp.add_argument("task")
    sp.add_argument("others", nargs="+", metavar="T-ID")
    sp.add_argument("--unlink", action="store_true", help="연결 해제")

    sp = add("log", cmd_log, "진행 기록 남기기")
    sp.add_argument("task")
    sp.add_argument("message")
    sp.add_argument("-k", "--kind", default="info", choices=[k for k in LOG_KINDS if k != "user"])
    sp.add_argument("-d", "--detail", help="상세 내용 (markdown)")
    sp.add_argument("--detail-file", metavar="FILE")

    sp = add("plan", cmd_plan, "작업 계획 설정")
    sp.add_argument("task")
    sp.add_argument("items", nargs="+", metavar="STEP")
    sp.add_argument("--append", action="store_true", help="기존 계획 뒤에 추가")

    sp = add("check", cmd_check, "계획 단계 완료 표시 (1부터 시작하는 번호)")
    sp.add_argument("task")
    sp.add_argument("numbers", nargs="+", type=int)
    sp.add_argument("--undo", action="store_true")

    sp = add("issue", cmd_issue, "문제점 기록 (문제 ID 출력)")
    sp.add_argument("task")
    sp.add_argument("title")
    sp.add_argument("-s", "--severity", default="medium", choices=SEVERITIES)
    sp.add_argument("-d", "--detail")
    sp.add_argument("--detail-file", metavar="FILE")

    sp = add("resolve", cmd_resolve, "문제 해결 표시")
    sp.add_argument("task")
    sp.add_argument("issue", help="문제 ID (예: I-1)")
    sp.add_argument("-m", "--message", help="해결 방법")

    sp = add("run", cmd_run, "오래 걸리는 명령을 백그라운드로 실행하며 진행을 확인해 기록 — 끝나거나 멈춘 듯하면 알림",
             epilog="예: devtrack run T-0012 -n \"빌드\" -- make -j8   ·   devtrack run T-0012 --every 20 -- "
                    "\"python train.py --epochs 50\"   ·   devtrack run T-0012 --slurm 123456   ·   "
                    "devtrack run T-0012 --pid 4321 --log run.log")
    sp.add_argument("task")
    sp.add_argument("-n", "--name", help="실행 이름 (기본: 명령)")
    sp.add_argument("--every", type=float, metavar="MIN",
                    help="진행 확인 간격 (분, 기본 {:g}) — 그때마다 진행 기록에 한 줄".format(runs.EVERY_DEFAULT))
    sp.add_argument("--stall", type=float, metavar="MIN",
                    help="이 시간(분, 기본 {:g}) 동안 새 출력도 CPU 사용도 파일 변화도 없으면 '멈춤 의심' 문제를 열고 알림"
                    .format(runs.STALL_DEFAULT))
    sp.add_argument("--progress", metavar="REGEX",
                    help="출력에서 진행률 찾기 — 묶음 하나면 %% (예: '(\\d+)%%'), 둘이면 앞/뒤 (예: 'step (\\d+)/(\\d+)') → 남은 시간 어림")
    sp.add_argument("--watch", action="append", metavar="PATH",
                    help="이 파일 · 폴더의 변화도 진행으로 봄 (결과를 파일로 쓰는 시뮬레이션 등, 여러 번 가능)")
    sp.add_argument("--log", metavar="FILE",
                    help="출력 파일 — 명령: 출력을 여기에 씀 (기본: 기록 폴더의 .agent/runs/<작업>/<실행>.log), "
                         "--pid · --slurm: 따라갈 출력 파일")
    sp.add_argument("--pid", type=int, help="이미 실행 중인 프로세스를 따라감 (이 컴퓨터)")
    sp.add_argument("--slurm", metavar="JOBID", help="Slurm 작업을 따라감 (squeue · sacct, 출력 파일은 scontrol 의 StdOut)")
    sp.add_argument("--cwd", metavar="DIR", help="명령을 실행할 폴더 (기본: 현재 폴더)")
    sp.add_argument("--no-wait", action="store_true",
                    help="시작만 하고 바로 끝냄 (실행 ID 출력) — 대기 모드 · 실행기(watch)는 [실행 알림] 으로 깨어남")
    sp.add_argument("--fg", action="store_true",
                    help="떼어 내지 않고 이 프로세스에서 실행 · 감시 (Slurm 배치 스크립트 안 등)")
    sp.add_argument("--timeout", type=float, metavar="MIN", help="기다리는 시간 상한 (분) — 넘으면 기다리기만 그만 (실행은 계속, exit 3)")
    sp.add_argument("--runner", metavar="RID", help=argparse.SUPPRESS)
    sp.add_argument("command", nargs="*", metavar="-- 명령",
                    help="실행할 명령 (옵션 뒤에 -- 를 두고) — 한 덩어리로 주면 셸로 실행 (파이프 · && · 리다이렉트)")

    def ask_options(sp, tier_help):
        sp.add_argument("--tier", choices=list(routing.NAMES), help=tier_help)
        sp.add_argument("-q", "--question", help="질문")
        sp.add_argument("--prompt-file", metavar="FILE", help="질문을 파일에서 읽기 (- 는 stdin)")
        sp.add_argument("--files", nargs="+", metavar="PATH[:줄-줄]",
                        help="함께 보낼 파일 발췌 (예: src/a.cpp:120-180) — 부른 AI 는 파일을 직접 읽지 못함")
        sp.add_argument("--max-words", type=int, default=_ask.MAX_WORDS, metavar="N",
                        help="답 길이 상한 (낱말, 기본 {})".format(_ask.MAX_WORDS))
        sp.add_argument("--timeout", type=int, default=aicli.TIMEOUT, metavar="SEC",
                        help="제한 시간 (초, 다시 부르기 포함, 기본 {}) — 넘으면 exit 3".format(aicli.TIMEOUT))

    sp = add("ask", cmd_ask, "다른 AI(Claude · Codex · Muse)에게 짧은 자문 — 읽기 전용 · 새 대화, 답만 출력",
             epilog="예: devtrack ask T-0012 --to Codex -q \"이 오차가 CFL 조건 때문일 수 있나?\" --files src/a.cpp:120-180   ·   "
                    "devtrack ask T-0012 --to Muse --tier large --prompt-file q.md   (언제 쓰나: devtrack rules ask)")
    sp.add_argument("task")
    sp.add_argument("--to", required=True, metavar="AI", help="부를 AI: " + " · ".join(aicli.AIS))
    ask_options(sp, "모델 등급 (기본 small) — --model · --effort 와 함께 쓰지 않음")
    sp.add_argument("--model", metavar="M", help="모델을 직접 지정")
    sp.add_argument("--effort", metavar="E", help="추론 강도를 직접 지정 (안 적으면 small 등급의 강도)")

    sp = add("council", cmd_council, "구조화 토론 — 여러 AI 에게 같은 질문을 동시에 묻고 답을 번호마다 나란히 (2회전: 갈린 번호만 반박 1회)",
             epilog="예: devtrack council T-0012 --to Codex Muse --prompt-file plan_check.md   ·   "
                    "devtrack council T-0012 --round 2 --points \"2,3\"   (언제 쓰나: devtrack rules ask)")
    sp.add_argument("task")
    sp.add_argument("--to", nargs="+", metavar="AI", help="부를 AI 2 ~ {}개".format(_ask.COUNCIL_MAX))
    ask_options(sp, "모델 등급 (기본 medium, 2회전은 1회전과 같게)")
    sp.add_argument("--round", type=int, choices=(1, 2), default=1, help="2 는 반박 (한 번만)")
    sp.add_argument("--points", metavar="N,N", help="2회전: 다시 물을 번호 (1회전 요약의 번호)")
    sp.add_argument("--of", metavar="Q-ID", help="2회전: 반박할 1회전 토론 (기본: 마지막 것)")

    sp = add("delegate", cmd_delegate, "카드 하나를 다른 AI(Claude · Codex · Muse)의 헤드리스 CLI 에 맡기기 — 백그라운드, 묶음이 끝나면 [실행 알림]",
             epilog="예: devtrack delegate T-0012 --card C3 --wave 2 --to Codex --tier medium --goal \"halo 교환 줄이기\" "
                    "--inputs src/Halo.cpp --done-when \"ctest -R halo 통과\" --budget 1.5M --minutes 40 --write worktree   ·   "
                    "devtrack delegate T-0012 --retry C3 --tier large   ·   devtrack delegate T-0012 --verify C3   (언제 · 어떻게: devtrack rules cards)")
    sp.add_argument("task")
    sp.add_argument("--card", metavar="C", help="카드 ID (기본: 다음 번호)")
    sp.add_argument("--wave", type=int, metavar="N", help="묶음 번호 — 같은 묶음의 카드가 모두 끝나면 한 번 알림 (기본: 마지막 묶음)")
    sp.add_argument("--to", metavar="AI", help="맡길 AI: " + " · ".join(aicli.AIS) + " · auto (한도 · 실적 · 맡은 카드 수를 보고 고름)")
    sp.add_argument("--avoid", nargs="+", metavar="AI", help="--to auto 에서 뺄 AI — 검증 카드면 만든 AI")
    sp.add_argument("--tier", choices=list(routing.NAMES), help="모델 등급 (기본 medium) — --model · --effort 와 함께 쓰지 않음")
    sp.add_argument("--model", metavar="M", help="모델을 직접 지정")
    sp.add_argument("--effort", metavar="E", help="추론 강도를 직접 지정")
    sp.add_argument("--goal", help="목표 — 일꾼은 이 대화를 모르므로 그것만 읽고 일할 수 있게")
    sp.add_argument("--goal-file", metavar="FILE", help="목표를 파일에서 읽기 (- 는 stdin)")
    sp.add_argument("--inputs", nargs="*", metavar="PATH", help="읽을 파일 · 폴더 (파일은 :줄-줄 을 붙일 수 있음)")
    sp.add_argument("--done-when", nargs="*", metavar="기준", help="완료 기준 (여러 개)")
    sp.add_argument("--budget", metavar="N", help="예산 (환산 토큰, 예: 1.5M · 300k, 기본: 등급에 따라, 검증 카드는 따로 — devtrack tiers) — 넘으면 '예산 초과' 로 알림, 막기를 켰으면 도중에 멈춤")
    sp.add_argument("--minutes", type=float, metavar="MIN", help="시간 제한 (기본: 등급에 따라 — devtrack tiers)")
    sp.add_argument("--write", choices=cards.WRITES, help="쓰기 범위: none 읽기만 (기본) · folder 카드 폴더 · worktree 저장소의 새 git worktree")
    sp.add_argument("--kind", choices=list(routing.KINDS), help="일의 종류 — 실적표(devtrack route)와 종류별 선택표가 씀: " + " · ".join(
        "{} {}".format(k, v) for k, v in routing.KINDS.items()) + " (빼면 작업 유형 · 쓰기 범위로 짐작, --verify 카드는 늘 verify)")
    sp.add_argument("--retry", metavar="C", help="끝난 카드를 다시 돌리기 (함께 적은 값만 바꿈)")
    sp.add_argument("--verify", metavar="C", help="검증 카드: 끝난 카드 C 의 결과를 다른 회사의 AI 가 완료 기준대로 재현해 확인 (--to 를 빼면 자동, 만든 쪽의 보고는 주지 않음. "
                                                   "--done-when · --inputs 는 더해지고 --goal 은 메모)")
    sp.add_argument("--up", action="store_true", help="--retry 와 함께: 올림 규칙대로 — 같은 AI 한 등급 위로 한 번, 다음은 다른 AI 같은 등급으로 한 번")
    sp.add_argument("--as-task", action="store_true", help="여러 번 주고받을 큰 덩어리: 카드 대신 별도 작업으로 맡김 (그 AI 의 실행기가 처리)")
    sp.add_argument("-t", "--type", choices=list(TASK_TYPES), help="--as-task 로 만들 작업의 유형 (기본: 이 작업과 같게)")
    sp.add_argument("--worker", metavar="C", help=argparse.SUPPRESS)
    sp.add_argument("--lease", metavar="ID", help=argparse.SUPPRESS)

    sp = add("tiers", cmd_tiers, "모델 · 강도 선택표 보기 — ask · council · delegate 의 --tier 가 쓰는 것과 바꾸는 방법")

    sp = add("strengths", cmd_strengths, "AI 강점 참고 — 일의 종류마다 어느 AI 에게 먼저 맡길지 (감독용 · 평판과 실적)")

    sp = add("route", cmd_route, "실적표 — 일의 종류 × 모델마다 첫 시도 통과율과 통과 1건당 비용, 선택표 변경 제안",
             epilog="예: devtrack route --stats   ·   devtrack route --stats --rows --kind review   ·   devtrack route --propose T-0012 (승인되면 devtrack apply)")
    sp.add_argument("--stats", action="store_true", help="실적표와 변경 제안 보기 (기본)")
    sp.add_argument("--rows", action="store_true", help="끝난 카드 시도를 한 줄씩도")
    sp.add_argument("--kind", choices=list(routing.KINDS), help="이 종류만")
    sp.add_argument("--propose", dest="task", metavar="T", help="변경 제안이 있으면 이 작업에 승인 요청으로 올림 — 종류 · 등급마다 하나씩 (조건을 못 채우면 올리지 않음)")
    sp.add_argument("--again", action="store_true", help="--propose 와 함께: 사용자가 전에 받아들이지 않은 변경도 다시 묻기")

    sp = add("budget", cmd_budget, "작업 예산(카드 · 자문의 환산 토큰) 보기 · 정하기",
             epilog="예: devtrack budget T-0012 10M   ·   devtrack budget T-0012 --enforce   ·   devtrack budget T-0012 --off")
    sp.add_argument("task")
    sp.add_argument("limit", nargs="?", metavar="N", help="환산 토큰 (예: 10M · 800k)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--enforce", action="store_true", help="넘으면 막기: 남은 예산보다 큰 카드를 거절하고, Claude · Muse 카드는 카드 예산에서 멈춤")
    g.add_argument("--record-only", action="store_true", help="막지 않고 기록 · 표시만 (기본)")
    sp.add_argument("--off", action="store_true", help="작업 예산 없애기")

    sp = add("cards", cmd_cards, "카드 게시판 — 상태 · 사용량, --wave 나 카드 ID 를 주면 결과 보고",
             epilog="예: devtrack cards T-0012   ·   devtrack cards T-0012 --wave 2   ·   devtrack cards T-0012 C3 --stop")
    sp.add_argument("task")
    sp.add_argument("card", nargs="?", help="카드 ID (예: C3)")
    sp.add_argument("--wave", type=int, metavar="N", help="이 묶음의 카드와 결과 보고")
    sp.add_argument("--stop", action="store_true", help="도는 카드 멈추기")
    sp.add_argument("--kind", choices=list(routing.KINDS), help="카드의 일의 종류를 고쳐 적기 (실적표 devtrack route 가 셈 — 짐작이 틀렸을 때)")

    sp = add("runs", cmd_runs, "실행(devtrack run) 목록 · 상태 · 마지막 출력 · 기다리기 · 중지",
             epilog="예: devtrack runs   ·   devtrack runs T-0012   ·   devtrack runs T-0012 R-1 --log 80   ·   "
                    "devtrack runs T-0012 R-1 --wait   ·   devtrack runs T-0012 R-1 --stop")
    sp.add_argument("task", nargs="?", help="작업 ID (없으면 모든 작업의 실행 중인 것)")
    sp.add_argument("run", nargs="?", help="실행 ID (예: R-1)")
    sp.add_argument("--wait", action="store_true",
                    help="끝나거나 새로 멈춤 의심이 될 때까지 기다림 (exit 0 끝남 · 1 실패/중지 · 4 멈춤 의심 · 3 시간 초과)")
    sp.add_argument("--stop", action="store_true", help="멈추기 (명령은 종료, --pid 는 SIGTERM, --slurm 은 scancel)")
    sp.add_argument("--log", nargs="?", const=40, type=int, metavar="N", help="출력 파일의 마지막 N줄 (기본 40)")
    sp.add_argument("--all", action="store_true", help="끝난 실행도 (최근 30개)")
    sp.add_argument("--timeout", type=float, metavar="MIN", help="--wait 의 시간 상한 (분)")

    sp = add("usage", cmd_usage, "작업별 AI 토큰 사용량 — Claude Code · Codex 대화 기록에서 재기 (진행 방식별 비교 · 작업에 남기기)",
             epilog="예: devtrack usage   ·   devtrack usage T-0012   ·   devtrack usage --type paper   ·   "
                    "devtrack usage --save (웹 작업 화면에 표시)")
    sp.add_argument("tasks", nargs="*", metavar="T-ID", help="이 작업들만 자세히 (대화별)")
    sp.add_argument("--type", choices=list(TASK_TYPES), help="이 유형의 작업만 (같은 유형끼리 비교)")
    sp.add_argument("--since", metavar="YYYY-MM-DD", help="이 날짜부터의 호출만")
    sp.add_argument("--scan", action="store_true",
                    help="대화 ↔ 작업 기록이 없는 예전 대화도 찾기 (모든 대화 기록에서 이 기록 폴더의 작업 명령을 찾음)")
    sp.add_argument("--save", action="store_true",
                    help="작업에 남기기 — 웹 작업 화면에 보이고, 대화 기록이 지워진 뒤에도 남음 (Claude Code 는 기본 30일 뒤 지움)")

    sp = add("artifact", cmd_artifact, "결과물 추가 (결과물 ID 출력)")
    sp.add_argument("task")
    sp.add_argument("path", nargs="?", help="결과물 파일")
    sp.add_argument("--url", help="외부 링크 결과물 (PR, 문서 등)")
    sp.add_argument("--git-diff", metavar="REPO", help="저장소의 현재 변경사항을 diff 로 저장")
    sp.add_argument("--files", nargs="+", help="--git-diff 대상 경로 제한")
    sp.add_argument("-n", "--title")
    sp.add_argument("-k", "--kind", help="표시 형식 강제 (markdown, pdf, image, diff, code, latex, csv, ...)")
    sp.add_argument("-d", "--desc", help="설명 (markdown)")
    sp.add_argument("--desc-file", metavar="FILE")
    sp.add_argument("--review", action="store_true", help="리뷰 섹션에 표시")
    sp.add_argument("--visual", action="store_true",
                    help="시각화 결과물 (문서 요약 · 도식) — 작업 화면의 시각화 칸에 표시")
    sp.add_argument("--source", action="store_true",
                    help="문서 리뷰의 검토할 원본 문서로 등록 (PDF · Word .docx · LaTeX — Word 는 웹 미리보기를 함께 만듦)")
    sp.add_argument("--no-copy", action="store_true", help="복사하지 않고 경로만 기록 (웹에서는 볼 수 없음)")
    sp.add_argument("--replace", action="store_true",
                    help="같은 이름의 결과물이 있으면 새로 추가하지 않고 새 버전으로 교체 (이전 버전 보관)")
    sp.add_argument("--with", dest="with_files", nargs="+", metavar="FILE",
                    help="이 결과물(리포트) 아래에 묶을 연관 결과물 — 그림 · 표 · 스크립트 · PDF 판. "
                         "결과물 목록에는 리포트만 보이고, 리포트 화면 아래에 나열됨")
    sp.add_argument("--parent", metavar="F-ID", help="이미 올린 결과물(리포트)의 연관 결과물로 올림")
    sp.add_argument("--no-group", action="store_true",
                    help="자동으로 묶지 않음 (기본: 리포트가 가리키는 파일 · 같은 이름의 PDF 는 그 리포트 아래로 묶음)")

    sp = add("group", cmd_group, "결과물 묶기 — 연관 결과물(그림 · 표 · 스크립트)을 리포트 아래로: 보기 · 묶기 · 빼기 · 자동")
    sp.add_argument("task", nargs="?", help="작업 ID")
    sp.add_argument("ids", nargs="*", metavar="F-ID", help="묶을 결과물(리포트) 다음에 그 아래에 둘 결과물들: F-3 F-4 F-5")
    sp.add_argument("--release", nargs="+", metavar="F-ID", help="묶음에서 빼기 (결과물 목록에 따로 보이고, 다시 자동으로 묶지 않음)")
    sp.add_argument("--auto", action="store_true",
                    help="예전에 올린 결과물도 리포트가 가리키는 파일 · 같은 이름의 PDF 로 묶기")
    sp.add_argument("--all", action="store_true", help="--auto 를 모든 작업에")
    sp.add_argument("--redo", action="store_true",
                    help="--auto 와 함께: 자동으로 묶었던 것을 풀고 지금 규칙으로 다시 묶기 (직접 묶은 것 · 뺀 것은 그대로)")

    sp = add("review", cmd_review, "코드 · 문서 리뷰 리포트(markdown/pdf) 등록 · 검토 항목(R1, R2…) 기록 "
                                   "(같은 이름의 리포트를 다시 등록하면 새 버전으로 교체)")
    sp.add_argument("task")
    sp.add_argument("paths", nargs="*", metavar="FILE", help="리뷰 리포트 파일 (md, pdf — 여러 개 가능)")
    sp.add_argument("--pdf", action="store_true",
                    help="Markdown 리포트를 PDF 로도 만들어 함께 등록 (같은 폴더에 .pdf 생성, 헤드리스 Chrome 필요)")
    sp.add_argument("--findings", metavar="JSON",
                    help="검토 결과 JSON: {pr, verdict, summary, findings:[{id, severity, title, plain, file, line, "
                         "category, confidence, status}]} (- 는 stdin). 다시 실행하면 상태만 갱신. "
                         "문서 리뷰는 pr 대신 doc{title, kind, purpose, synopsis, ...}, checks[{area, rating, note}], "
                         "strengths[], 항목의 location · quote · suggestion")
    sp.add_argument("-n", "--title")
    sp.add_argument("-k", "--kind")
    sp.add_argument("-d", "--desc")
    sp.add_argument("--desc-file", metavar="FILE")

    sp = add("text", cmd_text, "문서의 글자 뽑기 — Word(.docx) → Markdown (표준 라이브러리), PDF → 글자 (pdftotext)")
    sp.add_argument("file", help=".docx · .pdf · .tex · .md 등")
    sp.add_argument("-o", "--output", help="저장할 파일 (없으면 표준출력)")
    sp.add_argument("--timeout", type=int, default=120, help="pdftotext 제한 시간 (초)")

    sp = add("withdraw", cmd_withdraw, "결정 전인 내 승인 요청 거두기 (예: 변경을 더해 커밋 요청을 다시 올릴 때)")
    sp.add_argument("task")
    sp.add_argument("approval", metavar="A-ID")
    sp.add_argument("-m", "--message", help="사유")

    sp = add("doc", cmd_doc, "작업이 다루는 문서 파일 경로 — 심사 원고 · 논문 원고 폴더의 본문 · 검토할 문서 · 문서 결과물 순")
    sp.add_argument("task")
    sp.add_argument("--all", action="store_true", help="후보를 모두 (먼저 쓸 것부터)")
    sp.add_argument("--figures", action="store_true", help="문서 대신 그림 파일 — 이 작업과 연결된 작업의 그림 결과물 (슬라이드 · 포스터용)")

    sp = add("pptx", cmd_pptx, "슬라이드 · 포스터 PowerPoint(.pptx) 만들기 — 설명 JSON 에서, 표준 라이브러리만 "
                               "(글자 넘침 점검 + --pdf · --png 미리보기)")
    sp.add_argument("spec", nargs="?", help="슬라이드 설명 JSON (형식: --example)")
    sp.add_argument("-o", "--output", help=".pptx 경로 (기본: JSON 과 같은 이름)")
    sp.add_argument("--pdf", nargs="?", const="", metavar="FILE", help="미리보기 PDF (헤드리스 Chrome, 기본: 같은 이름 .pdf)")
    sp.add_argument("--png", nargs="?", const="", metavar="DIR", help="슬라이드마다 PNG 미리보기 (기본: <이름>-preview/)")
    sp.add_argument("--check", action="store_true", help="점검만 (pptx 를 만들지 않음)")
    sp.add_argument("--example", choices=["slides", "poster"], help="설명 JSON 예시 출력")

    sp = add("svgcheck", cmd_svgcheck, "SVG 도식 점검 — 실행 코드 · 외부 주소, 상자를 넘거나 겹친 글자, 캔버스 밖 · 너무 작은 "
                                       "글자 (+ --png 미리보기)")
    sp.add_argument("files", nargs="+", metavar="SVG")
    sp.add_argument("--png", nargs="?", const="", metavar="DIR",
                    help="헤드리스 Chrome 으로 PNG 미리보기 (기본: SVG 옆, 같은 이름 .png)")

    sp = add("pdf", cmd_pdf, "Markdown 문서를 PDF 로 변환 (헤드리스 Chrome/Chromium, 한글 글꼴 포함)")
    sp.add_argument("markdown", help="변환할 .md 파일")
    sp.add_argument("-o", "--output", help="PDF 경로 (기본: 같은 폴더, 같은 이름 .pdf)")
    sp.add_argument("--timeout", type=int, default=120)

    sp = add("latex", cmd_latex, "LaTeX 컴파일 → PDF 를 결과물로 기록 (실패하면 오류·로그 기록, exit 1)")
    sp.add_argument("task")
    sp.add_argument("tex", help="메인 .tex 파일")
    sp.add_argument("--engine", choices=["pdf", "xe", "lua"], default="pdf", help="pdflatex / xelatex / lualatex")
    sp.add_argument("--timeout", type=int, default=600, help="최대 컴파일 시간(초)")
    sp.add_argument("--pdf", metavar="FILE", help="컴파일하지 않고 이미 만든 PDF 를 기록 (같은 이름 .log 가 있으면 분석)")

    sp = add("paper", cmd_paper, "논문 작업의 원고 폴더(tasks/<T>/paper — 최신 .tex · .bib 와 원고가 부르는 그림) "
                                 "다시 만들기 · 빠진 그림 확인")
    sp.add_argument("task")

    sp = add("request", cmd_request, "승인 요청 (웹 알림으로 표시, 승인 ID 출력)")
    sp.add_argument("task")
    sp.add_argument("title")
    sp.add_argument("-d", "--desc", help="요청 설명 (markdown)")
    sp.add_argument("--desc-file", metavar="FILE")
    sp.add_argument("-k", "--kind", choices=APPROVAL_KINDS)
    sp.add_argument("-a", "--artifact", nargs="+", metavar="F-ID", help="함께 검토할 결과물 ID")
    sp.add_argument("--choices", nargs="*", metavar="ID",
                    help="사용자가 웹에서 체크해 고를 항목. 값 없이 쓰면 검토 항목(findings) 중 열린 것 전체 "
                         "(예: PR 코멘트를 작성할 리뷰 항목). 'ID=설명' 으로 이름을 붙일 수 있음 "
                         "(예: 브레인스토밍 아이디어 \"I1=격자 민감도 실험\")")
    sp.add_argument("--choices-label", metavar="TEXT", help="선택 목록 제목 (기본: 진행할 항목 선택)")
    sp.add_argument("--commit", action="store_true", help="승인되면 commit/push 할 변경사항 (diff 자동 첨부)")
    sp.add_argument("--repo", help="커밋할 저장소 (기본: 작업의 저장소)")
    sp.add_argument("--branch", help="커밋할 브랜치 (기본: 현재 브랜치)")
    sp.add_argument("-m", "--message", help="커밋 메시지")
    sp.add_argument("--message-file", metavar="FILE")
    sp.add_argument("--files", nargs="+", help="커밋할 파일 제한 (기본: 바뀐 코드 전체 — 빌드 결과물은 늘 뺌, 이름을 그대로 적으면 넣음)")
    sp.add_argument("--no-push", action="store_true", help="커밋만 하고 푸시하지 않음")
    sp.add_argument("--remote", default="origin")
    sp.add_argument("--skip-review", action="store_true",
                    help="리뷰받기로 한 작업이라도 리뷰 없이 커밋 승인 요청 (사용자가 그렇게 하라고 한 경우만)")

    sp = add("review-request", cmd_review_request,
             "개발 작업의 지금 변경(빌드 결과물 제외)을 다른 AI 에게 리뷰받기, 논문 작업은 원고를 저널 심사위원 관점으로 심사받기 — "
             "결과는 [AI 메시지] 로 옴")
    sp.add_argument("task", help="개발 작업 (저장소가 있는 작업)")
    sp.add_argument("--reviewer", help="리뷰할 AI (예: Codex, Claude). 작업에 정해 두었으면 생략")
    sp.add_argument("--model", help="리뷰어 모델 (예: gpt-6-astra, opus-5.5)")
    sp.add_argument("--effort", help="리뷰어 추론 강도")
    sp.add_argument("--rounds", type=int, help="리뷰 최대 횟수 (기본 {}, 최대 {}) — 늘리는 것은 사용자가 그렇게 하라고 한 경우만".format(
        REVIEW_ROUNDS_DEFAULT, REVIEW_ROUNDS_MAX))
    sp.add_argument("-m", "--message", help="리뷰어에게 남길 메모 (봐 줄 부분 · 고친 내용)")
    sp.add_argument("--files", nargs="+", help="리뷰할 파일 제한 (기본: 바뀐 코드 전체, 빌드 결과물 제외)")
    sp.add_argument("--doc", metavar="FILE", help="(논문 · 문서) 심사할 원고 — main.tex · .docx · .pdf · .md")
    sp.add_argument("--venue", metavar="JOURNAL", help="(논문 · 문서) 투고처 — 그 저널의 심사위원 관점으로 심사")
    sp.add_argument("--response", metavar="FILE", help="(논문 · 문서, 2차부터 필수) 답변서 — 지적마다 어떻게 고쳤는지 (response to reviewers)")
    sp.add_argument("--same-session", action="store_true",
                    help="개발한 대화가 리뷰해도 됨 (기본: 리뷰는 다른 대화가 함 — 사용자가 그렇게 하라고 한 경우만)")

    sp = add("review-done", cmd_review_done, "리뷰 작업의 이번 차례 결과(통과 / 수정 필요)를 개발 AI 에게 보내기")
    sp.add_argument("task", help="리뷰 작업 (review-request 로 만든 작업)")
    sp.add_argument("--verdict", help="코드: approve (통과) · changes (수정 필요). 논문 · 문서: accept · minor · major · reject. "
                                      "생략하면 devtrack review 로 남긴 verdict")
    sp.add_argument("-m", "--message", help="한두 줄 요약")

    sp = add("send", cmd_send, "다른 AI 가 맡은 작업에 메시지 보내기 (AI → AI, [AI 메시지])")
    sp.add_argument("task")
    sp.add_argument("message", nargs="?")
    sp.add_argument("--message-file", metavar="FILE")

    sp = add("decide", cmd_decide, "승인 요청에 대한 사용자 결정 기록")
    sp.add_argument("task")
    sp.add_argument("approval", help="승인 ID (예: A-1)")
    sp.add_argument("decision", choices=["approve", "changes", "reject"])
    sp.add_argument("-m", "--message", help="코멘트")
    sp.add_argument("--select", nargs="+", metavar="ID", help="선택 항목이 있는 요청에서 고른 항목 (예: R1 R3)")
    sp.add_argument("--by", help="결정자 (기본: user)")

    sp = add("wait", cmd_wait, "승인 결정을 기다림 (승인 0, 수정/거절 2, 시간초과 3)")
    sp.add_argument("task")
    sp.add_argument("approval")
    sp.add_argument("--timeout", type=int, default=0, help="최대 대기 초 (0 = 무제한)")
    sp.add_argument("--interval", type=int, default=15, help="확인 간격 초")

    sp = add("apply", cmd_apply, "승인된 커밋 요청(commit + push) · 선택표 변경(route --propose) 실행")
    sp.add_argument("task")
    sp.add_argument("approval")
    sp.add_argument("-m", "--message", help="커밋 메시지 — 사용자가 승인하며 코멘트에 고쳐 적은 것만 (기본: 승인받은 메시지)")
    sp.add_argument("--message-file", help="커밋 메시지 파일 (- = 표준 입력)")
    sp.add_argument("--force", action="store_true", help="승인 이후 변경사항이 달라져도 실행 (기록에 남음)")
    sp.add_argument("--dry-run", action="store_true")

    sp = add("comment", cmd_comment, "사용자 메시지 기록 (사용자 → 에이전트)")
    sp.add_argument("task")
    sp.add_argument("message")
    sp.add_argument("--artifact", metavar="F-ID",
                    help="이 메시지가 가리키는 결과물 (결과물 화면에서 보낸 수정 요청 · 추가 지시)")

    sp = add("inbox", cmd_inbox, "에이전트가 처리할 사용자 입력 확인 (새 지시, 메시지, 결정)")
    sp.add_argument("--ack", action="store_true", help="확인한 메시지/결정을 처리됨으로 표시")
    sp.add_argument("--wait", action="store_true",
                    help="아직 보지 않은 입력이 생길 때까지 기다렸다가 출력 (에이전트가 백그라운드로 실행해 두면 웹 지시에 바로 반응)")
    sp.add_argument("--timeout", type=int, default=0, help="--wait 최대 대기 초 (0 = 무제한, 시간 초과 시 exit 3)")
    sp.add_argument("--interval", type=int, default=3, help="--wait 확인 간격 초")
    sp.add_argument("--task", metavar="T-ID", help="이 작업의 입력만, 담당 AI 와 상관없이 (기본: $DEVTRACK_TASK)")
    sp.add_argument("--all-agents", action="store_true", help="다른 AI 에게 배정된 작업의 입력까지 모두 보기")
    sp.add_argument("--any-model", action="store_true",
                    help="모델 · 강도 지정이 이 세션과 다른 작업의 입력도 보기 (기본은 따로 알리고 처리하지 않음)")

    sp = add("rules", cmd_rules, "에이전트 규칙 — 짧은 규칙(처음 DevTrack 작업을 할 때 읽음), 주제를 주면 상세 규칙의 그 절만",
             epilog="예: devtrack rules   ·   devtrack rules --list   ·   devtrack rules review-loop")
    sp.add_argument("topic", nargs="?", help="주제 (devtrack rules --list) 또는 절 제목의 일부")
    sp.add_argument("--list", action="store_true", help="주제 목록과 크기")

    add("hook", cmd_hook, "AI 도구 실행 전 확인 (Claude Code · Codex 의 PreToolUse 훅) — 하던 작업을 사용자가 "
                          "취소 · 삭제했으면 멈추게 한다. 훅 입력(JSON)을 표준입력으로 받는다")

    sp = add("watch", cmd_watch, "AI 실행기 — 웹에서 온 입력(새 작업 · 메시지 · 결정)마다 AI 를 실행해 처리 (예: Claude · Codex)")
    sp.add_argument("--claude", action="store_true",
                    help="Claude Code 로 처리 (claude -p 실행, 담당 AI 이름 Claude) — 작업에 지정된 모델 · 강도로 실행하고, "
                         "같은 작업의 다음 입력은 같은 대화로 이어 감")
    sp.add_argument("--codex", action="store_true",
                    help="Codex 로 처리 (codex exec 실행, 담당 AI 이름 Codex) — 작업에 지정된 모델 · 강도로 실행하고, "
                         "같은 작업의 다음 입력은 같은 대화로 이어 감 (codex exec resume)")
    sp.add_argument("--muse", action="store_true",
                    help="Muse 로 처리 (muse exec 실행, 담당 AI 이름 Muse) — 저장소(없으면 작업마다 새 폴더) 안에만 쓸 수 있고, "
                         "시작 · 요약 · 사용량 · 결과물은 실행기가 대신 기록함. 자문 · 검증용")
    sp.add_argument("--agent", help="담당 AI 이름 — 이 AI 에게 배정된 작업만 처리 (기본: --codex 면 Codex, --muse 면 Muse, 아니면 $DEVTRACK_AGENT)")
    sp.add_argument("--cwd", metavar="DIR", help="저장소 경로가 없는 작업을 실행할 폴더 (기본: 현재 폴더)")
    sp.add_argument("--no-network", action="store_true",
                    help="--codex: 실행하는 명령의 인터넷 사용을 막음 (기본은 gh · git push 를 위해 허용) · --muse: 웹 도구를 끔")
    sp.add_argument("--task", metavar="T-ID",
                    help="이 작업 하나만 맡는 전용 실행기 (오래 걸리는 작업) — 작업을 전용으로 정해 다른 대화 · 실행기가 받지 않게 하고, "
                         "담당 AI 이름은 작업의 것을 씀. 기본 실행기와 함께 켤 수 있음")
    sp.add_argument("--fresh", metavar="T-ID",
                    help="이 작업의 다음 입력은 이전 대화를 이어 가지 않고 인계 메모부터 읽는 새 대화로 (긴 작업의 토큰 절약) — "
                         "표시만 하고 끝남. 메모가 최신이 아니면 실행기가 새 대화를 열기 전에 이전 대화에서 메모부터 정리함")
    sp.add_argument("--off", action="store_true", help="--fresh 와 함께: 새 대화 예약 취소")
    sp.add_argument("--forget-run", metavar="T-ID",
                    help="--muse 가 다른 컴퓨터에서 시작해 끝났는지 모르는 실행을 놓아 줌 — 그 Muse 가 끝난 것을 사용자가 확인했을 때만. 표시만 하고 끝남")
    sp.add_argument("--once", action="store_true", help="들어온 입력을 한 번 처리하고 끝내기")
    sp.add_argument("--no-limit-wait", action="store_true",
                    help="--claude · --codex: 토큰 한도로 실행이 끝나도 리셋까지 기다려 같은 대화로 이어 가지 않고 실패로 남김 "
                         "(기본은 한도 문구의 리셋 시각까지 기다렸다가 자동으로 이어 감)")
    sp.add_argument("--no-reload", action="store_true", help="DevTrack 을 새로 고쳐도 스스로 다시 켜지 않음 (기본: 쉬는 동안 새 코드로 다시 켬)")
    sp.add_argument("--timeout", type=int, default=0, help="새 입력을 기다리는 최대 초 (0 = 무제한, 시간 초과 시 exit 3)")
    sp.add_argument("--interval", type=int, default=3, help="확인 간격 초")
    sp.add_argument("command", nargs=argparse.REMAINDER, metavar="-- 명령",
                    help="실행할 AI 명령 (프롬프트를 마지막 인자로 붙여 실행). --claude · --codex 와 함께 쓰면 "
                         "claude -p · codex exec 에 더할 옵션")

    sp = add("cancel", cmd_cancel, "작업 취소 (기록은 남김, 대기 중인 승인 요청은 철회)")
    sp.add_argument("task")
    sp.add_argument("-m", "--message", help="취소 사유")

    sp = add("resume", cmd_resume, "취소한 작업 재개 — '대기' 로 돌아가 담당 AI 가 [재개] 로 받아 지난 기록에 이어서 함")
    sp.add_argument("task")
    sp.add_argument("-m", "--message", help="재개 메모 (예: 범위를 줄여서 다시)")

    sp = add("delete", cmd_delete, "작업 삭제 — 기록과 결과물 파일을 완전히 지움 (되돌릴 수 없음, 작업 ID 를 다시 입력해 확인)")
    sp.add_argument("task")
    sp.add_argument("--yes", action="store_true", help="확인 질문 없이 삭제 (사용자가 이미 확인한 경우에만)")

    sp = add("done", cmd_done, "작업 완료")
    sp.add_argument("task")
    sp.add_argument("-m", "--message", help="완료 요약 (--by-user 이면 사용자의 메모)")
    sp.add_argument("--by-user", action="store_true",
                    help="사용자가 끝나지 않은 작업을 완료로 처리한 것을 기록 ('[DevTrack 작업 완료]' 메시지) — "
                         "결정을 기다리던 승인 요청은 철회")

    sp = add("show", cmd_show, "작업 상세 보기")
    sp.add_argument("task")
    sp.add_argument("-n", "--lines", type=int, default=10, help="최근 기록 줄 수 (0 = 빼기)")
    sp.add_argument("--full", action="store_true", help="긴 인계 메모 · 결과물 목록도 생략하지 않고 모두")
    sp.add_argument("--brief", action="store_true",
                    help="짧게: 상태 · 주요 결과물 · 인계 메모 (다른 작업이 이 작업을 참고할 때 먼저 읽는 것)")

    sp = add("note", cmd_note, "인계 메모 보기 · 쓰기 — 이 작업에서 알아낸 것 (결론 · 숫자 · 위치 · 명령 · 결정 · 주의점)",
             epilog="예: devtrack note T-0040 (보기)   ·   devtrack note T-0040 --template   ·   "
                    "devtrack note T-0040 - <<'EOF' … EOF   ·   devtrack note T-0040 notes.md")
    sp.add_argument("task")
    sp.add_argument("file", nargs="?", help="메모 파일 (- = 표준입력). 없으면 지금 메모를 보여 줌")
    sp.add_argument("--template", action="store_true", help="채울 틀 보기 (목적 · 결론 · 숫자 · 위치 · 명령 · 결정 · 주의점 · 남은 일)")
    sp.add_argument("--clear", action="store_true", help="메모 지우기")

    sp = add("list", cmd_list, "작업 목록")
    sp.add_argument("--status", choices=list(STATUSES))
    sp.add_argument("--all", action="store_true", help="완료/취소 작업 포함")

    sp = add("serve", cmd_serve, "로컬 웹 서버 실행 (웹에서 승인/피드백/작업 지시 가능)")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--open", action="store_true", help="브라우저 열기")
    sp.add_argument("-v", "--verbose", action="store_true", help="요청 로그 출력")

    sp = add("publish", cmd_publish, "정적 웹사이트 배포 (예: 웹 서버의 공개 폴더)")
    sp.add_argument("--to", metavar="DIR", help="배포 디렉토리 (기본: $DEVTRACK_PUBLISH_DIR > devtrack config publish)")

    sp = add("password", cmd_password,
             "웹 비밀번호 정하기 · 바꾸기 — 비밀번호를 넣은 브라우저만 기록을 봄 (정적 웹: Apache .htaccess, devtrack serve)",
             epilog="예: devtrack password   ·   devtrack password --status   ·   devtrack password --off")
    sp.add_argument("--off", action="store_true", help="비밀번호 풀기 (공개 폴더의 웹을 다시 누구나 볼 수 있게)")
    sp.add_argument("--status", action="store_true", help="비밀번호가 걸려 있는지 보기")
    sp.add_argument("--stdin", action="store_true", help="비밀번호를 표준입력의 첫 줄에서 읽기 (묻지 않음)")

    sp = add("mailbox", cmd_mailbox,
             "GitHub 이슈 우편함 — 정적 웹(공개 폴더)에서 'GitHub 이슈로 보내기' 한 지시 · 메시지 · 결정을 받아 기록",
             epilog="예: devtrack mailbox hyungyukang/devtrack-inbox   ·   devtrack mailbox (상태)   ·   "
                    "devtrack mailbox --check   ·   devtrack mailbox --off")
    sp.add_argument("repo", nargs="?", help="우편함으로 쓸 비공개 저장소 (<계정>/<저장소>) — 토큰을 묻고 확인한 뒤 켬")
    sp.add_argument("--stdin", action="store_true", help="토큰을 표준입력의 첫 줄에서 읽기 (묻지 않음)")
    sp.add_argument("--interval", type=int, help="확인 간격 (초, 기본 {})".format(mailbox.DEFAULT_INTERVAL))
    sp.add_argument("--agent", help="담당 AI 를 적지 않은 이슈의 담당 (기본 Claude)")
    sp.add_argument("--site", help="정적 웹 주소 — 이슈 답글에 작업 링크를 붙임 (웹에서 보낸 이슈에서 저절로 알아냄)")
    sp.add_argument("--allow-public", action="store_true", help="공개 저장소도 허용 (지시 내용이 누구에게나 보임)")
    sp.add_argument("--check", action="store_true", help="지금 바로 한 번 확인")
    sp.add_argument("--off", action="store_true", help="우편함 끄기")
    sp.add_argument("--forget-token", action="store_true", help="--off 와 함께: 저장한 토큰도 지우기")

    sp = add("demo", cmd_demo, "예시 데이터 생성")
    sp.add_argument("--force", action="store_true", help="기존 데이터 디렉토리를 비우고 생성")

    return p


def _parse(parser, argv):
    """devtrack run 은 '--' 뒤를 그대로 실행할 명령으로 (argparse 는 앞의 -n 같은 옵션까지 명령으로 가져가거나 거절한다)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv and "run" in argv[:argv.index("--")]:
        i = argv.index("--")
        try:
            head = parser.parse_args(argv[:i])
        except SystemExit:
            head = None
        if head is not None and getattr(head, "cmd", None) == "run":
            head.command = list(head.command or []) + argv[i + 1:]
            return head
    return parser.parse_args(argv)


def main(argv=None):
    parser = build_parser()
    args = _parse(parser, argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    args.data, args.data_from = data_location(getattr(args, "data", None))
    args.author = getattr(args, "author", None) or os.environ.get("DEVTRACK_AGENT") or "Claude"
    args.json = getattr(args, "json", False)
    publish_dir = publish_location(args.data)[0] if args.cmd not in ("publish", "demo") else None
    store = Store(args.data, publish_dir=publish_dir)
    try:
        if os.environ.get(cards.WORKER_ENV) and (args.cmd not in WORKER_CMDS or getattr(args, "stop", False) or args.cmd == "cards" and args.kind):
            raise DevTrackError("카드({})를 맡은 AI 는 DevTrack 에 기록하거나 카드를 만들 수 없습니다 — 답으로만 보고하세요".format(
                os.environ[cards.WORKER_ENV]), en="An AI working on a card ({}) cannot record in DevTrack or create cards — report in "
                                                  "your answer".format(os.environ[cards.WORKER_ENV]))
        if os.environ.get(cards.VERIFY_ENV) and args.cmd in ("show", "list", "cards", "runs"):
            raise DevTrackError("검증 카드를 맡은 AI 에게는 다른 카드의 기록을 보여 주지 않습니다 — 지시서와 작업 폴더만으로 확인하세요",
                                en="A verifier does not get to see other cards' records — work from the card and your working folder")
        runner = getattr(args, "runner", None) or getattr(args, "worker", None)  # 떼어 낸 실행기 (devtrack run) — AI 의 명령이 아니다
        work = args.cmd in TASK_WORK_CMDS and not runner
        if args.cmd not in ("watch", "serve", "inbox"):  # 오래 떠 있지 않는 명령만
            store.memo = {}
        if work:
            _guard_task(store, args)
            if args.cmd in LONG_CMDS and getattr(args, "task", None):
                _note_session(store, args.task)
        rc = args.func(store, args)
        if work and args.cmd not in LONG_CMDS and getattr(args, "task", None):
            _note_session(store, args.task)
        if args.cmd not in ("step", "log", "check", "issue", "resolve", "artifact", "review", "note", "show", "list"):
            store.memo = {}  # 전용 대화가 바뀌었을 수 있다
        if (args.cmd in TASK_WORK_CMDS or args.cmd in NOTICE_CMDS) and not runner:
            _inbox_notice(store, args)
        sys.stdout.flush()
        return rc or 0
    except DevTrackError as e:
        _info("오류: {}".format(e))
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # devtrack show T | head — 읽는 쪽이 먼저 닫음
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (OSError, UnicodeError) as e:  # 없는 파일 · 폴더 · UTF-8 이 아닌 파일 · 기록 폴더의 용량 초과
        if os.environ.get("DEVTRACK_DEBUG"):
            raise
        why = "기록 폴더의 용량이 찼습니다 — " if getattr(e, "errno", None) in (errno.ENOSPC, errno.EDQUOT) else ""
        _info("오류: {}{}".format(why, "UTF-8 글이 아닙니다: {}".format(e) if isinstance(e, UnicodeError) else e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
