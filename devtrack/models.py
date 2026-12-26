# -*- coding: utf-8 -*-
"""작업별 AI 모델 · 추론 강도(effort) 지정.

작업에 model(예: claude-opus-5-5) · effort(예: xhigh)를 적어 두면
- devtrack watch 가 그 작업을 실행할 때마다 그 모델 · 강도로 AI 를 띄우고,
- 이미 켜 둔 대화(대기 모드)는 자기 모델 · 강도와 맞지 않는 작업을 받지 않는다.

대화의 모델 · 강도는 Claude Code · Codex 가 남기는 세션 기록에서 읽는다. 읽지 못하면 '알 수 없음'으로 보고
막지 않는다 (작업 지정은 inbox 에 함께 보여 주므로 AI 가 스스로 확인한다).
"""

import glob
import json
import os
import re
import shutil
import tempfile
import time

from . import DevTrackError

# 웹 화면의 선택 목록 (목록에 없는 모델은 이름을 직접 적는다). Claude 는 평소에는 Claude Code 가 받아 두는
# ~/.claude/cache/model-catalog/*-cc.json 에서 읽고 (claude_models), 읽지 못할 때만 이 목록을 쓴다
CLAUDE_MODELS = (
    ("claude-fable-5-2", "Fable 5.2"),
    ("claude-opus-5-6", "Opus 5.6"),
    ("claude-sonnet-5-6", "Sonnet 5.6"),
    ("claude-haiku-5-5", "Haiku 5.5"),
)
CLAUDE_FAMILIES = ("fable", "opus", "sonnet", "haiku")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude --effort
# Codex 모델 — 평소에는 Codex 가 받아 두는 ~/.codex/models_cache.json 에서 읽고 (codex_models), 읽지 못할 때만 이 목록을 쓴다
_CODEX_ALL = ("low", "medium", "high", "xhigh", "max", "ultra")
_CODEX_NO_ULTRA = ("low", "medium", "high", "xhigh", "max")
CODEX_MODELS = (  # Codex 0.177.4 의 목록 (2026-12-14)
    ("gpt-6.3-astra", "GPT-6.3-Astra", _CODEX_ALL + ("persistent",)),
    ("gpt-6.2-sol", "GPT-6.2-Sol", _CODEX_ALL),
    ("gpt-6.2-astra", "GPT-6.2-Astra", _CODEX_ALL),
    ("gpt-6.1-terra", "GPT-6.1 Terra", _CODEX_ALL),
    ("gpt-6.1-sol", "GPT-6.1-Sol", _CODEX_ALL),
    ("gpt-6-astra", "GPT-6-Astra", _CODEX_ALL),
    ("gpt-6-sol", "GPT-6-Sol", _CODEX_ALL),
    ("gpt-6-luna", "GPT-6-Luna", _CODEX_NO_ULTRA),
    ("gpt-5.6-luna", "GPT-5.6-Luna", _CODEX_NO_ULTRA),
)
# Muse 모델 — 평소에는 Muse 가 받아 두는 목록 파일에서 읽고 (muse_models), 읽지 못할 때만 이 목록을 쓴다
_MUSE_ALL = ("minimal", "low", "medium", "high", "xhigh", "max")
MUSE_MODELS = (  # Muse Code 1.5.1 의 목록 (2026-12-22, muse exec --list-models)
    ("muse-wonder-1.0", "muse-wonder-1.0", _MUSE_ALL),
    ("muse-ember-1.1", "muse-ember-1.1", _MUSE_ALL),
    ("muse-ember-1.0", "muse-ember-1.0", _MUSE_ALL),
    ("muse-spark-1.3", "muse-spark-1.3", _MUSE_ALL),
    ("muse-spark-1.2", "muse-spark-1.2", _MUSE_ALL[:-1]),
)
# Claude Code: low – max,  Codex: low – ultra (예전 Codex 모델은 minimal 도 받는다),  Muse: minimal – max
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
EFFORT_LABEL = {"minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high",
                "max": "Max", "ultra": "Ultra", "persistent": "Persistent"}
_EFFORT_ALIASES = {"extrahigh": "xhigh", "veryhigh": "xhigh", "maximum": "max", "med": "medium", "min": "minimal"}
_NONE = ("", "-", "none", "default", "any", "*")


def normalize_model(name):
    """모델 이름을 비교할 수 있는 모양으로: 'Opus 5.5' · 'opus-5.5' → claude-opus-5-5, 'opus' 는 그대로 (최신 Opus 별칭).
    Codex 목록에 있는 모델은 표시 이름(GPT-6.1 Terra)으로 적어도 모델 ID(gpt-6.1-terra)로 바꾼다.
    그 밖의 이름은 앞뒤 공백만 다듬어 그대로 둔다. 지정 안 함이면 None."""
    s = (name or "").strip()
    if s.lower() in _NONE:
        return None
    low = s.lower()
    m = re.match(r"^(?:claude[\s_-]*)?(" + "|".join(re.escape(f) for f in claude_families())
                 + r")(?:[\s_-]*(\d+)(?:[\s._-]+(\d+))?)?(.*)$", low)
    if m and (m.group(2) or not m.group(4)):
        fam, major, minor, rest = m.groups()
        if not major:
            return fam
        return "claude-{}-{}{}{}".format(fam, major, "-" + minor if minor else "", rest)
    key = _squash(s)
    for mid, label, _ in codex_models()[0] + muse_models()[0]:  # 'GPT-6.1 Terra' · 'GPT-6-Sol' → Codex · Muse 의 모델 ID
        if key in (_squash(mid), _squash(label)):
            return mid
    if re.search(r"\s", s):
        raise DevTrackError("모델 이름에 공백을 넣을 수 없습니다: {}".format(s), en="A model name cannot contain spaces: {}".format(s))
    return s


def normalize_effort(value):
    s = re.sub(r"[\s_-]+", "", (value or "").strip().lower())
    if s in _NONE:
        return None
    s = _EFFORT_ALIASES.get(s, s)
    if s not in EFFORTS and s not in known_efforts():
        raise DevTrackError("추론 강도는 {} 중 하나여야 합니다: {}".format(", ".join(known_efforts()), value),
                            en="Effort must be one of {}: {}".format(", ".join(known_efforts()), value))
    return s


def _squash(value):
    return re.sub(r"[\s_-]+", "", (value or "").lower())


def known_efforts():
    """받을 수 있는 강도 이름: EFFORTS + Claude · Codex · Muse 목록에만 있는 새 이름."""
    extra = []
    for levels in [m[2] for m in claude_models()[0] + codex_models()[0] + muse_models()[0]]:
        extra.extend(e for e in levels if e not in EFFORTS and e not in extra)
    return EFFORTS + tuple(extra)


def _claude_union():
    """목록에 없는 Claude 모델 · 모델을 정하지 않은 Claude 담당이 받는 강도: claude --effort 의 값 + Claude 목록의 값."""
    have = set(CLAUDE_EFFORTS)
    for m in claude_models()[0]:
        have.update(m[2])
    return tuple(e for e in known_efforts() if e in have)


def effort_label(effort):
    return EFFORT_LABEL.get(effort) or (effort or "").capitalize()


def claude_families():
    """Claude 모델 계열 (별칭으로 쓰는 이름): CLAUDE_FAMILIES + Claude Code 목록의 새 계열."""
    fams = list(CLAUDE_FAMILIES)
    for m in claude_models()[0]:
        if m[3] and m[3] not in fams:
            fams.append(m[3])
    return tuple(fams)


def _is_claude_model(model):
    m = (model or "").lower()
    return m in claude_families() or m.startswith("claude-")


def allowed_efforts(agent=None, model=None):
    """이 모델 · 담당 AI 가 받는 추론 강도 (web/js/util.js 의 effortsFor 와 같은 규칙).
    목록에 있는 모델은 그 모델이 받는 값, 목록에 없는 Claude 모델 · Claude 담당은 claude --effort 의 값 + Claude 목록의 값,
    모델을 모르는 Codex 담당은 Codex 목록의 값 + minimal, Muse 담당은 Muse 목록의 값, 그 밖에는 모든 값."""
    m = (model or "").lower()
    if m:
        if _is_claude_model(m):
            for mid, _, levels, _ in claude_models()[0]:
                if m == mid.lower() and levels:
                    return levels
            return _claude_union()
        for mid, _, levels in codex_models()[0] + muse_models()[0]:
            if m == mid.lower() and levels:
                return levels
    a = (agent or "").strip().lower()
    if a == "claude":
        return _claude_union()
    if a == "codex":
        union = ["minimal"]
        for _, _, levels in codex_models()[0]:
            union.extend(e for e in levels if e not in union)
        return tuple(e for e in known_efforts() if e in union)
    if a == "muse":
        have = {e for m in muse_models()[0] for e in m[2]}
        return tuple(e for e in known_efforts() if e in have)
    return known_efforts()


def maker(model):
    """모델 이름으로 아는 담당 AI ('claude' · 'codex' · 'muse'). 모르는 이름이면 None."""
    m = (model or "").lower()
    if _is_claude_model(m):
        return "claude"
    return "muse" if m.startswith("muse") else "codex" if re.match(r"gpt-|codex|o\d", m) else None


def fits(agent, model):
    """이 AI 가 쓸 수 있는 모델인지 — 다른 AI 의 모델이라고 분명히 아는 것만 False."""
    a, m = (agent or "").strip().lower(), maker(model)
    return a not in ("claude", "codex", "muse") or m is None or a == m


def check_effort(agent, model, effort):
    """고른 모델이 다른 AI 의 것이거나 강도를 그 모델 · 담당 AI 가 받지 않으면 오류 (실행기가 AI 를 띄우다 실패하지 않게)."""
    if model and not fits(agent, model):
        raise DevTrackError("{} 은(는) {} 의 모델이 아닙니다 — 담당 AI 에 맞는 모델을 고르세요".format(model_label(model), agent),
                            en="{} is not one of {}'s models — choose a model that fits the AI".format(model_label(model), agent))
    if not effort:
        return
    allowed = allowed_efforts(agent, model)
    if effort not in allowed:
        who = model_label(model) if model else (agent or "")
        raise DevTrackError("{} 은(는) 추론 강도 {} 를 받지 않습니다 — 고를 수 있는 강도: {}".format(
            who, effort_label(effort), ", ".join(allowed)),
            en="{} does not take effort {} — it takes: {}".format(who, effort_label(effort), ", ".join(allowed)))


def model_label(model):
    for mid, label in [m[:2] for m in claude_models()[0]] + list(CLAUDE_MODELS):
        if model == mid:
            return label
    low = (model or "").lower()
    if low and not _is_claude_model(low):
        for mid, label, _ in codex_models()[0] + muse_models()[0]:
            if low == mid.lower():
                return label
    return model or ""


def spec_label(model, effort):
    """'Opus 5.5 · Extra high' 처럼 사람이 읽는 표시 (둘 다 없으면 빈 문자열)."""
    parts = [model_label(model)] if model else []
    if effort:
        parts.append(effort_label(effort))
    return " · ".join(parts)


def task_spec(task):
    return (task.get("model") or None, task.get("effort") or None)


def model_matches(want, have):
    """지정한 모델(want)과 세션 모델(have)이 맞는지 — True / False, 세션 모델을 모르면 None.
    'claude-opus-5-5' 는 'claude-opus-5-5[1m]' · 날짜가 붙은 이름도 맞고, 별칭 'opus' 는 Opus 의 어느 버전이든 맞다."""
    if not want:
        return True
    if not have:
        return None
    try:
        want, have = normalize_model(want), normalize_model(have)
    except DevTrackError:
        return False
    if not have:
        return None
    want, have = want.lower(), have.lower()
    if want == have:
        return True
    if have.startswith(want) and have[len(want):len(want) + 1] in ("-", "["):
        return True
    if want in claude_families():
        return re.match(r"^claude-{}(-|\[|$)".format(want), have) is not None
    return False


def spec_matches(task, have_model, have_effort):
    """작업의 지정과 이 세션이 맞는지: True(맞음 · 지정 없음) · False(다름) · None(지정은 있는데 세션 값을 모름)."""
    want_m, want_e = task_spec(task)
    results = []
    if want_m:
        results.append(model_matches(want_m, have_model))
    if want_e:
        try:
            have = normalize_effort(have_effort) if have_effort else None
        except DevTrackError:
            have = None
        results.append(None if not have else have == want_e)
    if False in results:
        return False
    if None in results:
        return None
    return True


# ---------------------------------------------------------------------------- 고를 수 있는 모델 목록
_codex_memo = {}


_claude_memo = {}
_CLAUDE_BUILTIN = tuple((mid, label, CLAUDE_EFFORTS, mid.split("-")[1]) for mid, label in CLAUDE_MODELS)


def claude_catalog_path():
    """Claude Code 가 받아 두는 모델 목록 파일 (~/.claude/cache/model-catalog/<계정>-cc.json) 중 가장 최근 것. 없으면 None."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    hits = glob.glob(os.path.join(base, "cache", "model-catalog", "*-cc.json"))
    try:
        return max(hits, key=os.path.getmtime) if hits else None
    except OSError:
        return None


def claude_cli_version():
    """설치된 Claude Code 의 버전 — claude 명령이 가리키는 파일 이름(…/versions/2.1.322)에서 (1분 동안 기억). 모르면 None."""
    if time.time() < _claude_memo.get("ver_until", 0):
        return _claude_memo.get("ver")
    ver = None
    for c in (os.environ.get("DEVTRACK_CLAUDE"), shutil.which("claude"), os.path.expanduser("~/.local/bin/claude")):
        if c and os.path.exists(c):
            name = os.path.basename(os.path.realpath(c))
            ver = name if re.match(r"^\d+(\.\d+)+$", name) else None
            break
    _claude_memo.update(ver=ver, ver_until=time.time() + 60)
    return ver


def _parse_claude_catalog(data, cli_version=None):
    """Claude Code 의 모델 목록 → 주 목록(section main)의 ((ID, 표시 이름, (강도, …), 계열), …), Claude Code 의 순서대로.
    설치된 Claude Code 보다 새 버전이 필요한 모델(min_claude_code_version)은 뺀다 (버전을 모르면 빼지 않음)."""
    cat = data.get("catalog") if isinstance(data.get("catalog"), dict) else {}
    if cat.get("surface") not in (None, "cc"):
        return ()
    config = cat.get("config") if isinstance(cat.get("config"), dict) else {}
    have = _version_key(cli_version) if cli_version else None
    found = []
    for m in config.get("models") or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not _safe_id(mid) or not mid.lower().startswith("claude-"):
            continue
        if m.get("section", "main") != "main" or m.get("hidden"):
            continue
        need = m.get("min_claude_code_version")
        if have and isinstance(need, str) and _version_key(need) > have:
            continue
        rt = m.get("runtime") if isinstance(m.get("runtime"), dict) else {}
        raw = rt.get("effort_levels")
        if not isinstance(raw, list):
            th = m.get("thinking") if isinstance(m.get("thinking"), dict) else {}
            raw = [o.get("id") for o in th.get("effort_options") or [] if isinstance(o, dict)]
        levels = []
        for e in raw:
            if isinstance(e, str) and re.match(r"^[a-z]{1,16}$", e) and e not in levels:
                levels.append(e)
        label = m.get("name")
        fam = rt.get("family")
        fam = fam.lower() if isinstance(fam, str) and re.match(r"^[A-Za-z]{2,20}$", fam) else None
        found.append((mid, label.strip() if isinstance(label, str) and label.strip() else mid, tuple(levels), fam))
    return tuple(found)


def claude_models():
    """Claude 로 고를 수 있는 모델 ((ID, 표시 이름, (강도, …), 계열), …) 과 출처 'cache' · 'builtin'.
    Claude Code 가 받아 두는 모델 목록 파일의 주 목록을 읽는다 (파일이 바뀔 때만 다시 읽음). 그 파일은 Claude Code 의
    내부 형식이라 바뀔 수 있다 — 없거나 읽지 못하면 CLAUDE_MODELS."""
    path = claude_catalog_path()
    try:
        st = os.stat(path) if path else None
    except OSError:
        st = None
    if not st:
        return _CLAUDE_BUILTIN, "builtin"
    ver = claude_cli_version()
    key = (path, st.st_mtime, st.st_size, ver)
    if _claude_memo.get("key") != key:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            found = _parse_claude_catalog(data, ver) if isinstance(data, dict) else ()
        except (OSError, ValueError, AttributeError, TypeError):
            found = ()
        _claude_memo.update(key=key, models=found)
    models = _claude_memo["models"]
    return (models, "cache") if models else (_CLAUDE_BUILTIN, "builtin")


def catalog_sources():
    """웹의 모델 목록이 기대는 파일들의 (경로, 시각, 크기) — 바뀌면 index.json 을 맞춘다 (cli._ModelsWatch)."""
    out = []
    for path in (claude_catalog_path(), codex_cache_path(), muse_catalog_path()):
        try:
            st = os.stat(path) if path else None
        except OSError:
            st = None
        out.append((path, st.st_mtime, st.st_size) if st else (path, None, None))
    return tuple(out)


def codex_cache_path():
    base = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(base, "models_cache.json")


# 받아 둔 버전별 목록을 이만큼 지나면 버린다 (그 버전의 Codex 를 더는 쓰지 않는 것으로 본다)
CODEX_SNAPSHOT_DAYS = 30
CODEX_SNAPSHOT_MAX = 5


def codex_snapshot_path():
    """Codex 버전별로 마지막에 받은 모델 목록 (DevTrack 이 적어 둠 — 설정 파일과 같은 폴더)."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "devtrack", "codex-models.json")


def _version_key(v):
    return tuple(int(x) if x.isdigit() else 0 for x in re.findall(r"[0-9]+|[A-Za-z]+", v or ""))


def _parse_codex_cache(data):
    """models_cache.json 의 내용 → 목록에 보이는 모델 ((ID, 표시 이름, (강도, …)), …), Codex 의 순서대로."""
    found = []
    items = [m for m in (data.get("models") or []) if isinstance(m, dict)]
    items.sort(key=lambda m: m.get("priority") if isinstance(m.get("priority"), int) else 9999)
    for m in items:
        slug = m.get("slug")
        if not isinstance(slug, str) or not _safe_id(slug) or m.get("visibility", "list") != "list":
            continue
        levels = []
        for lv in m.get("supported_reasoning_levels") or []:
            e = lv.get("effort") if isinstance(lv, dict) else None
            if isinstance(e, str) and re.match(r"^[a-z]{1,16}$", e) and e not in levels:
                levels.append(e)
        label = m.get("display_name")
        found.append((slug, label.strip() if isinstance(label, str) and label.strip() else slug, tuple(levels)))
    return tuple(found)


def _newest_codex_list(version, fetched, found):
    """이번에 읽은 목록을 버전별 기록에 더하고, 가장 새 버전의 목록을 돌려준다.
    ~/.codex 를 여러 버전의 Codex 가 함께 쓰면(로그인 노드 여럿 · 업데이트 전에 켜 둔 VS Code 등) 모델 목록 파일을 마지막에 쓴
    쪽의 목록만 남는데, 서버는 버전마다 그 버전이 쓸 수 있는 모델만 준다 — 예전 버전이 덮어쓰면 새 모델(예: GPT-6.3)이 사라졌다.
    기록을 읽거나 쓰지 못하면 이번 목록을 그대로 쓴다."""
    path = codex_snapshot_path()
    try:
        with open(path, encoding="utf-8") as fh:
            snaps = json.load(fh)
        if not isinstance(snaps, dict):
            snaps = {}
    except (OSError, ValueError):
        snaps = {}
    old = json.dumps(snaps, sort_keys=True)
    if version and found:
        snaps[version] = {"fetched_at": fetched or "", "models": [[mid, label, list(levels)] for mid, label, levels in found]}
    limit = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - CODEX_SNAPSHOT_DAYS * 86400))
    keep = sorted((v for v, e in snaps.items()
                   if isinstance(e, dict) and isinstance(e.get("models"), list) and str(e.get("fetched_at") or "") >= limit),
                  key=_version_key, reverse=True)[:CODEX_SNAPSHOT_MAX]
    snaps = {v: snaps[v] for v in keep}
    if json.dumps(snaps, sort_keys=True) != old:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snaps, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError:
            pass
    if not keep:
        return found
    try:
        best = []
        for mid, label, levels in snaps[keep[0]]["models"]:
            if isinstance(mid, str) and _safe_id(mid) and isinstance(label, str) and isinstance(levels, list):
                best.append((mid, label, tuple(e for e in levels if isinstance(e, str) and re.match(r"^[a-z]{1,16}$", e))))
        return tuple(best) or found
    except (TypeError, ValueError, KeyError):
        return found


def codex_models():
    """Codex 로 고를 수 있는 모델 ((ID, 표시 이름, (강도, …)), …) 과 출처 'cache' · 'builtin'.
    Codex 가 받아 두는 models_cache.json 에서 목록에 보이는 모델만 Codex 의 순서대로 읽는다 (파일이 바뀔 때만 다시 읽음).
    여러 버전의 Codex 가 그 파일을 번갈아 쓰면 가장 새 버전이 받은 목록을 쓴다 (_newest_codex_list).
    파일이 없거나 형식이 바뀌어 읽지 못하면 CODEX_MODELS."""
    path = codex_cache_path()
    try:
        st = os.stat(path)
    except OSError:
        return CODEX_MODELS, "builtin"
    key = (path, st.st_mtime, st.st_size)
    if _codex_memo.get("key") != key:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            found = _parse_codex_cache(data)
            version = data.get("client_version") if isinstance(data.get("client_version"), str) else None
            fetched = data.get("fetched_at") if isinstance(data.get("fetched_at"), str) else None
        except (OSError, ValueError, AttributeError, TypeError):
            found, version, fetched = (), None, None
        _codex_memo.update(key=key, models=_newest_codex_list(version, fetched, found) if version else found)
    models = _codex_memo["models"]
    return (models, "cache") if models else (CODEX_MODELS, "builtin")


_muse_memo = {}


def muse_catalog_path():
    """Muse 가 받아 두는 모델 목록 파일 (~/.local/share/muse/model-catalog/<제공자>__<프로필>.json) 중 가장 최근 것. 없으면 None."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    hits = glob.glob(os.path.join(base, "muse", "model-catalog", "*__*.json"))
    try:
        return max(hits, key=os.path.getmtime) if hits else None
    except OSError:
        return None


def _parse_muse_catalog(data):
    """목록에 보이는(visibility: visible) 모델 ((ID, 표시 이름, (강도, …)), …), Muse 의 순서대로."""
    found = []
    for m in data.get("rows") or []:
        mid = m.get("model_id") if isinstance(m, dict) else None
        if not isinstance(mid, str) or not _safe_id(mid) or m.get("visibility") != "visible":
            continue
        levels = []
        for v in m.get("reasoning_effort_variants") or []:
            e = v.get("tier") if isinstance(v, dict) else None
            if isinstance(e, str) and re.match(r"^[a-z]{1,16}$", e) and e != "none" and e not in levels:
                levels.append(e)
        label = m.get("display_label")
        found.append((mid, label.strip() if isinstance(label, str) and label.strip() else mid, tuple(levels)))
    return tuple(found)


def muse_models():
    """Muse 로 고를 수 있는 모델 ((ID, 표시 이름, (강도, …)), …) 과 출처 'cache' · 'builtin'.
    Muse 가 실행할 때마다 새로 받는 목록 파일을 읽는다 (muse exec --list-models 와 같은 목록 + 모델별 강도, 파일이 바뀔 때만).
    Muse 의 내부 형식이라 바뀔 수 있다 — 없거나 읽지 못하면 MUSE_MODELS."""
    path = muse_catalog_path()
    try:
        st = os.stat(path) if path else None
    except OSError:
        st = None
    if not st:
        return MUSE_MODELS, "builtin"
    key = (path, st.st_mtime, st.st_size)
    if _muse_memo.get("key") != key:
        try:
            with open(path, encoding="utf-8") as fh:
                found = _parse_muse_catalog(json.load(fh))
        except (OSError, ValueError, AttributeError, TypeError):
            found = ()
        _muse_memo.update(key=key, models=found)
    models = _muse_memo["models"]
    return (models, "cache") if models else (MUSE_MODELS, "builtin")


def catalog():
    """웹의 모델 선택 목록 (index.json 의 models)."""
    claude, claude_source = claude_models()
    codex, source = codex_models()
    muse, muse_source = muse_models()
    return {
        "claude": [{"id": mid, "label": label, "efforts": list(levels or CLAUDE_EFFORTS), "family": fam}
                   for mid, label, levels, fam in claude],
        "claude_source": claude_source,
        "codex": [{"id": mid, "label": label, "efforts": list(levels)} for mid, label, levels in codex],
        "codex_source": source,
        "muse": [{"id": mid, "label": label, "efforts": list(levels)} for mid, label, levels in muse],
        "muse_source": muse_source,
    }


# ---------------------------------------------------------------------------- 지금 세션의 모델 · 강도
def session_model():
    """이 명령을 실행한 AI 세션의 (모델, 강도). 모르는 값은 None.
    DEVTRACK_MODEL · DEVTRACK_EFFORT(devtrack watch 가 넣어 줌) > Claude Code · Codex 의 세션 기록 > CLAUDE_EFFORT."""
    model = (os.environ.get("DEVTRACK_MODEL") or "").strip() or None
    effort = (os.environ.get("DEVTRACK_EFFORT") or "").strip() or None
    if model and effort:
        return model, effort
    found = (None, None)
    try:
        if os.environ.get("CLAUDE_CODE_SESSION_ID"):
            found = claude_session_model(os.environ["CLAUDE_CODE_SESSION_ID"])
            if not found[1] and os.environ.get("CLAUDE_EFFORT"):
                found = (found[0], os.environ["CLAUDE_EFFORT"])
        elif os.environ.get("CODEX_THREAD_ID"):
            found = codex_session_model(os.environ["CODEX_THREAD_ID"])
    except Exception:  # 보조 기능 — 기록 형식이 바뀌어도 명령은 그대로 진행
        found = (None, None)
    return model or found[0], effort or found[1]


def _tail_lines(path, size=512 * 1024):
    """파일 끝부분의 줄을 뒤에서부터 (긴 대화 기록도 끝만 읽는다)."""
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        end = fh.tell()
        fh.seek(max(0, end - size))
        data = fh.read()
    lines = data.split(b"\n")
    if end > size:
        lines = lines[1:]  # 잘린 첫 줄
    return reversed(lines)


def _safe_id(value):
    return bool(value) and re.match(r"^[A-Za-z0-9._-]+$", value) is not None


def claude_transcript(session_id):
    """Claude Code 세션 기록 파일 (~/.claude/projects/<폴더>/<세션>.jsonl). 없으면 None."""
    if not _safe_id(session_id):
        return None
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    hits = glob.glob(os.path.join(base, "projects", "*", session_id + ".jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def claude_session_model(session_id):
    path = claude_transcript(session_id)
    if not path:
        return None, None
    for raw in _tail_lines(path):
        if b'"assistant"' not in raw or b'"model"' not in raw:
            continue
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant":
            continue
        model = (d.get("message") or {}).get("model")
        if not model or model.startswith("<"):  # <synthetic> 등 실제 모델이 아닌 기록
            continue
        return model, d.get("effort")
    return None, None


def codex_transcript(thread_id):
    """Codex 대화 기록 파일 (~/.codex/sessions/<연>/<월>/<일>/rollout-…-<대화>.jsonl). 없으면 None."""
    if not _safe_id(thread_id):
        return None
    base = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    hits = glob.glob(os.path.join(base, "sessions", "*", "*", "*", "rollout-*{}.jsonl".format(thread_id)))
    return max(hits, key=os.path.getmtime) if hits else None


def codex_turn_context(thread_id, size=4 * 1024 * 1024):
    """Codex 대화의 마지막 차례 설정 (모델 · 강도 · 폴더 · 샌드박스). 없으면 {}."""
    path = codex_transcript(thread_id)
    if not path:
        return {}
    for raw in _tail_lines(path, size):
        if b'"turn_context"' not in raw:
            continue
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "turn_context" and isinstance(d.get("payload"), dict):
            return d["payload"]
    return {}


def codex_session_model(thread_id):
    p = codex_turn_context(thread_id, 512 * 1024)
    return p.get("model"), p.get("effort")
