"""승인된 변경사항의 commit/push 를 위한 git 헬퍼."""

import contextlib
import fnmatch
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from . import DevTrackError

# 커밋이 하나도 없는 저장소에서 diff 기준으로 쓰는 git 의 빈 트리 해시
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _run(repo, args, check=True, env=None):
    proc = subprocess.run(
        ["git", "-C", repo] + list(args),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise DevTrackError(
            "git {} 실패 (exit {}):\n{}".format(" ".join(args), proc.returncode, (err or out).strip())
        )
    return proc.returncode, out, err


def git(repo, *args):
    return _run(repo, args)[1]


def is_repo(path):
    if not path or not os.path.isdir(path):
        return False
    rc, _, _ = _run(path, ["rev-parse", "--git-dir"], check=False)
    return rc == 0


def require_repo(path):
    if not is_repo(path):
        raise DevTrackError("git 저장소가 아닙니다: {}".format(path))
    return os.path.abspath(path)


def current_branch(repo):
    rc, out, _ = _run(repo, ["symbolic-ref", "--short", "HEAD"], check=False)
    return out.strip() if rc == 0 else None


def remote_url(repo, remote="origin"):
    rc, out, _ = _run(repo, ["remote", "get-url", remote], check=False)
    return out.strip() if rc == 0 else None


def _base(repo):
    rc, _, _ = _run(repo, ["rev-parse", "--verify", "-q", "HEAD"], check=False)
    return "HEAD" if rc == 0 else EMPTY_TREE


# ---------------------------------------------------------------------------- 바뀐 파일 · 빌드 결과물 제외
# diff · 커밋에는 바뀐 코드만 넣는다. 빌드 결과물과 비밀일 수 있는 새 파일은 .gitignore 에 없어도 뺀다 (어떤 파일을 뺐는지는 따로 알려 준다).
CMAKE_MARKER = "CMakeCache.txt"            # 이 파일이 있는 폴더 = CMake 빌드 폴더 (추적되는 파일이 없으면 통째로 뺌)
BUILD_DIR_NAMES = ("CMakeFiles", "__pycache__")  # 이 이름의 폴더 아래는 어디서든 뺌
BUILD_FILE_NAMES = ("CMakeCache.txt", "cmake_install.cmake", "CTestTestfile.cmake", "install_manifest.txt",
                    ".ninja_deps", ".ninja_log")
# 아래는 git 이 추적하지 않는 새 파일에만 (저장소에 올려 둔 파일은 일부러 둔 것으로 본다)
UNTRACKED_BUILD_DIRS = ("build", "_build", "builddir", "build-*", "build_*", "cmake-build-*")
UNTRACKED_BUILD_FILES = ("compile_commands.json", "build.ninja", "a.out")
UNTRACKED_BUILD_EXT = (".o", ".obj", ".a", ".lib", ".so", ".dylib", ".dll", ".exe", ".pyc", ".pyo", ".class",
                       ".gch", ".pch", ".mod", ".smod")  # .mod · .smod = Fortran 모듈 (go.mod 는 제외)
# 실행 파일 · 오브젝트 · 라이브러리의 첫 바이트 (ELF, Mach-O, 유니버설 바이너리, 정적 라이브러리, Windows PE)
# 추적되지 않는 새 파일 가운데 비밀번호 · 키가 들었을 수 있는 것 — diff 는 웹 폴더에 복사되므로 이름을 --files 로 적어야만 넣는다
UNTRACKED_SECRET = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa", "id_ecdsa", "id_ed25519", ".netrc", ".pypirc",
                    ".git-credentials", ".htpasswd", "credentials", "credentials.json", "client_secret*.json", "service-account*.json",
                    "settings.local.json")
SECRET_OK = ("*.example", "*.sample", "*.template", "*.dist")
BINARY_MAGIC = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",
                b"\xca\xfe\xba\xbe", b"!<arch>\n", b"MZ")


def _literal_env(index=None):
    env = dict(os.environ, GIT_LITERAL_PATHSPECS="1")  # 파일 이름의 * ? [ 를 패턴으로 보지 않는다
    if index:
        env["GIT_INDEX_FILE"] = index
    return env


def _chunks(items, n=200):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def toplevel(repo, files=None):
    """저장소 맨 위 폴더와, 그 폴더 기준으로 고친 files (repo 가 하위 폴더여도 경로가 어긋나지 않게)."""
    rc, out, _ = _run(repo, ["rev-parse", "--show-toplevel"], check=False)
    top = out.strip() if rc == 0 and out.strip() else repo
    rel = os.path.relpath(os.path.realpath(repo), os.path.realpath(top))
    if files and rel not in (".", ""):
        files = [os.path.normpath(os.path.join(rel, f)) for f in files]
    return top, files


def changed_paths(repo, files=None):
    """HEAD 대비 바뀐 파일 [(저장소 맨 위 기준 경로, 상태)] — 스테이징 여부와 상관없이, .gitignore 는 지킨다.
    상태: 'head' (커밋된 파일) · 'added' (스테이징만 한 새 파일) · 'untracked' (git 이 모르는 새 파일)."""
    args = ["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"]
    out = git(repo, *(args + (["--"] + list(files) if files else [])))
    found, dropped = [], set()
    for entry in out.split("\0"):
        if len(entry) > 3:
            code = entry[:2]
            if code[0] == "D":  # git rm --cached 로 추적만 끊은 파일은 '??' 로 한 번 더 나온다 — 지우는 변경으로만 본다
                dropped.add(entry[3:])
            found.append((entry[3:], "untracked" if code == "??" else "added" if code[0] == "A" else "head"))
    return [(p, state) for p, state in found if state != "untracked" or p not in dropped]


def _untracking(repo, paths):
    """paths 가운데 추적만 끊은 파일 (git rm --cached — 파일은 폴더에 남아 있다). add 하면 다시 추적되므로 따로 다룬다."""
    out = []
    for chunk in _chunks(paths):
        out += [p for p in _run(repo, ["diff", "--cached", "--name-only", "--no-renames", "--diff-filter=D", "-z", "--"] + chunk,
                                env=_literal_env())[1].split("\0") if p and os.path.lexists(os.path.join(repo, p))]
    return out


SECRET = "비밀번호 · 키일 수 있음"


class _BuildFilter(object):
    def __init__(self, repo):
        self.repo = repo
        self._marker = {}
        self._tracked = {}

    def _has_tracked(self, d):
        """d 폴더 아래에 커밋된 파일이 있는지 (있으면 소스 폴더 — 통째로 빼지 않는다)."""
        if d not in self._tracked:
            base = _base(self.repo)
            if base == EMPTY_TREE:
                self._tracked[d] = False
            else:
                rc, out, _ = _run(self.repo, ["ls-tree", "-r", "--name-only", "-z", base, "--", d or "."],
                                  check=False, env=_literal_env())
                self._tracked[d] = rc != 0 or bool(out.strip("\0"))
        return self._tracked[d]

    def _cmake_any(self, path):
        """path 의 폴더나 그 위에 CMakeCache.txt 가 있는지 (소스 폴더 안에서 빌드한 경우 포함)."""
        d = os.path.dirname(path)
        while True:
            if os.path.isfile(os.path.join(self.repo, d, CMAKE_MARKER)):
                return True
            if not d:
                return False
            d = os.path.dirname(d)

    def _cmake_dir(self, path):
        """path 를 담은 CMake 빌드 폴더 (추적되는 파일이 없는 폴더만). 없으면 None."""
        d = os.path.dirname(path)
        while True:
            if d not in self._marker:
                self._marker[d] = (os.path.isfile(os.path.join(self.repo, d, CMAKE_MARKER))
                                   and not self._has_tracked(d))
            if self._marker[d]:
                return d
            if not d:
                return None
            d = os.path.dirname(d)

    def reason(self, path, tracked):
        """빌드 결과물이면 (묶을 이름, 이유), 아니면 None. tracked: HEAD 에 커밋된 파일인지."""
        parts = path.split("/")
        name = parts[-1]
        if not tracked:
            d = self._cmake_dir(path)
            if d:
                return d + "/", "CMake 빌드 폴더"
        for i, part in enumerate(parts[:-1]):
            if part in BUILD_DIR_NAMES:
                return "/".join(parts[:i + 1]) + "/", "{} 폴더".format(part)
        if name in BUILD_FILE_NAMES:
            return path, "CMake 가 만든 파일"
        if tracked:
            return None
        if any(fnmatch.fnmatchcase(name, p) for p in UNTRACKED_SECRET) and not any(fnmatch.fnmatchcase(name, p) for p in SECRET_OK):
            return path, SECRET
        for i, part in enumerate(parts[:-1]):
            if any(fnmatch.fnmatchcase(part, pat) for pat in UNTRACKED_BUILD_DIRS):
                return "/".join(parts[:i + 1]) + "/", "빌드 폴더"
        if name in UNTRACKED_BUILD_FILES:
            return path, "빌드가 만든 파일"
        if name in ("Makefile", "build.ninja") and self._cmake_any(path):
            return path, "CMake 가 만든 파일"
        ext = os.path.splitext(name)[1].lower()
        if ext in UNTRACKED_BUILD_EXT and name != "go.mod":
            return "*" + ext, "컴파일 결과물"
        try:
            with open(os.path.join(self.repo, path), "rb") as fh:
                head = fh.read(8)
        except (IOError, OSError):
            return None
        if any(head.startswith(m) for m in BINARY_MAGIC):
            return path, "실행 파일 · 라이브러리"
        return None


def capture_changes(repo, files=None):
    """HEAD 대비 바뀐 코드 (스테이징 여부 무관 + 추적되지 않는 새 파일, 빌드 결과물 · 비밀일 수 있는 새 파일은 뺌).
    → {"diff": 전체 diff, "paths": diff 에 넣은 파일, "excluded": [{"path": 폴더 · 파일 · *.확장자, "reason", "count"}]}
    files 에 파일 이름을 그대로 적은 것은 빌드 결과물처럼 보여도 넣는다. 경로는 저장소 맨 위 기준."""
    repo, files = toplevel(repo, files)
    keep, groups = _pick(repo, files)
    excluded = [{"path": g, "reason": why, "count": n}
                for (g, why), n in sorted(groups.items(), key=lambda kv: (-kv[1], kv[0][0]))]
    paths = sorted(p for p, _ in keep)
    return {"diff": _work_diff(repo, paths), "paths": paths, "excluded": excluded}


def _pick(repo, files):
    """→ (diff 에 넣을 [(경로, 상태)], 뺀 것 {(묶음, 이유): 수})."""
    explicit = set(os.path.normpath(f) for f in files or [])
    keep, groups, flt = [], {}, _BuildFilter(repo)
    for path, state in changed_paths(repo, files):
        why = None if path in explicit else flt.reason(path, state == "head")
        if why:
            groups[why] = groups.get(why, 0) + 1
        else:
            keep.append((path, state))
    return keep, groups


@contextlib.contextmanager
def _temp_index(repo):
    """HEAD 의 내용으로 채운 임시 index 의 환경 변수 — 사용자의 index(스테이징)는 건드리지 않는다."""
    fd, index = tempfile.mkstemp(prefix="devtrack-index-")
    os.close(fd)
    os.remove(index)
    try:
        env = _literal_env(index)
        base = _base(repo)
        _run(repo, ["read-tree", base] if base != EMPTY_TREE else ["read-tree", "--empty"], env=env)
        yield env
    finally:
        for f in (index, index + ".lock"):
            if os.path.exists(f):
                os.remove(f)


def _work_diff(repo, paths):
    """HEAD 와 지금 작업 폴더의 diff (paths 만). 임시 index 에 새 파일을 '추가 예정'(add -N)으로 적고 한 번에 비교한다 — 스테이징했는지와
    상관없이 같은 변경이면 같은 글이고(승인 지문), 새 파일이 많아도 git 을 파일마다 부르지 않으며, 저장소에 아무것도 쓰지 않는다.
    --full-index: 줄인 해시는 저장소가 커지면 길이가 바뀌어 같은 변경의 지문이 달라진다."""
    if not paths:
        return ""
    gone = _untracking(repo, paths)
    with _temp_index(repo) as env:
        for chunk in _chunks(gone):
            _run(repo, ["rm", "-q", "--cached", "--ignore-unmatch", "--"] + chunk, env=env)
        known = set()
        for chunk in _chunks(paths):
            known.update(p for p in _run(repo, ["ls-files", "-z", "--"] + chunk, env=env)[1].split("\0") if p)
        new = [p for p in paths if p not in known and p not in gone and os.path.lexists(os.path.join(repo, p))]
        for chunk in _chunks(new):
            _run(repo, ["add", "-N", "-f", "--"] + chunk, env=env)
        out = _diff(repo, [_base(repo)], paths, env)
    return out


def _diff(repo, old_new, paths, env=None):
    return "".join(_run(repo, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--full-index", "--submodule=short"] + old_new + ["--"] + chunk,
                        env=env or _literal_env())[1] for chunk in _chunks(paths, 1000))


# 하위 모듈 안의 커밋하지 않은 변경은 작업 폴더의 diff 에만 나오고(-dirty) 커밋에는 들어가지 않는다
_DIRTY_ONLY = re.compile(r"^diff --git .*\n(?:index .*\n)?--- .*\n\+\+\+ .*\n@@ .*\n-Subproject commit ([0-9a-f]+)\n\+Subproject commit \1-dirty\n", re.M)
_DIRTY = re.compile(r"^(\+Subproject commit [0-9a-f]+)-dirty$", re.M)


def tree_diff(repo, base, tree, paths=None):
    """커밋 base(없으면 None — 첫 커밋)와 트리의 diff. paths 를 주면 그 파일만 (capture_changes 와 같은 모양)."""
    repo, base = toplevel(repo)[0], base or EMPTY_TREE
    return _diff(repo, [base, tree], tree_paths(repo, base, tree) if paths is None else paths)


def tree_paths(repo, base, tree):
    return [p for p in _run(repo, ["diff", "--name-only", "--no-renames", "-z", base or EMPTY_TREE, tree])[1].split("\0") if p]


def holds(repo, base, tree, changes):
    """트리가 base 에 changes(capture_changes)를 얹은 것과 꼭 같은가 — 둘을 만드는 사이에 파일이나 HEAD 가 바뀌었으면 다르다."""
    if set(tree_paths(toplevel(repo)[0], base, tree)) - set(changes["paths"]):
        return False
    return tree_diff(repo, base, tree, changes["paths"]) == _DIRTY.sub(r"\1", _DIRTY_ONLY.sub("", changes["diff"]))


def old_fingerprint(repo, files=None):
    """2026-12 전에 올린 승인 요청의 지문 계산법 (새 파일은 뒤에 따로 붙이고, 스테이징하면 달라짐) — 그때 올려 결정을 기다리는 요청에만 쓴다."""
    repo, files = toplevel(repo, files)
    keep, groups = _pick(repo, files)
    tracked, new = [p for p, s in keep if s != "untracked"], sorted(p for p, s in keep if s == "untracked")
    if not groups:
        out = git(repo, "diff", "--no-color", "--no-ext-diff", _base(repo), *(["--"] + list(files) if files else []))
    else:
        out = "".join(_run(repo, ["diff", "--no-color", "--no-ext-diff", _base(repo), "--"] + chunk, env=_literal_env())[1]
                      for chunk in _chunks(sorted(tracked)))
    for name in new:
        out += _run(repo, ["diff", "--no-color", "--no-index", "--", "/dev/null", name], check=False)[1]
    return fingerprint(out)


def capture_diff(repo, files=None):
    """HEAD 대비 바뀐 코드의 diff (빌드 결과물 제외 — capture_changes)."""
    return capture_changes(repo, files)["diff"]


_REASON_EN = {"CMake 빌드 폴더": "CMake build folder", "CMake 가 만든 파일": "made by CMake", "빌드 폴더": "build folder",
              "빌드가 만든 파일": "made by the build", "컴파일 결과물": "compiled output",
              "실행 파일 · 라이브러리": "executable · library", SECRET: "may hold a password or key"}


def _reason_en(reason):
    if reason in _REASON_EN:
        return _REASON_EN[reason]
    return reason[:-3] + " folder" if reason.endswith(" 폴더") else reason


def excluded_text(excluded, limit=6, en=False):
    """'build/ (CMake 빌드 폴더) 1,234개 · *.o (컴파일 결과물) 12개' 처럼 (en: 영어 작업이면 영어로)."""
    parts = ["{} ({}){}".format(e["path"], _reason_en(e["reason"]) if en else e["reason"],
                                ((" {:,} files" if en else " {:,}개").format(e["count"]) if e["count"] > 1 else ""))
             for e in excluded[:limit]]
    if len(excluded) > limit:
        parts.append(("and {} more" if en else "외 {}곳").format(len(excluded) - limit))
    return " · ".join(parts)


def _addable(repo, paths, env=None):
    """git add 에 넘길 수 있는 경로 — 작업 폴더에도 index 에도 없는 경로(git rm · git mv 로 삭제를 이미 스테이징한 파일)는
    add 하면 'pathspec did not match' 로 실패하므로 뺀다 (삭제는 이미 스테이징되어 있음)."""
    gone = [p for p in paths if not os.path.lexists(os.path.join(repo, p))]
    in_index = set()
    for chunk in _chunks(gone):
        out = _run(repo, ["ls-files", "-z", "--"] + chunk, env=env or _literal_env())[1]
        in_index.update(x for x in out.split("\0") if x)
    skip = set(gone) - in_index
    return [p for p in paths if p not in skip]


def snapshot_tree(repo, paths):
    """HEAD 에 paths 의 지금 내용을 얹은 git 트리 ID — 리뷰 차례 사이의 diff 와 '리뷰한 코드 그대로인지' 확인에 쓴다."""
    repo = toplevel(repo)[0]
    gone = _untracking(repo, paths)
    with _temp_index(repo) as env:
        for chunk in _chunks(gone):
            _run(repo, ["rm", "-q", "--cached", "--ignore-unmatch", "--"] + chunk, env=env)
        for chunk in _chunks(_addable(repo, [p for p in paths if p not in set(gone)], env)):
            _run(repo, ["add", "-A", "--"] + chunk, env=env)
        return _run(repo, ["write-tree"], env=env)[1].strip()


def has_object(repo, sha):
    """그 트리 · 커밋이 저장소에 아직 있는지 (snapshot_tree 는 가지에 없는 것이라 git gc 가 오래된 것을 지운다)."""
    return bool(sha) and _run(repo, ["cat-file", "-e", sha], check=False)[0] == 0


AHEAD_SHOWN = 50  # 승인 요청에 이름까지 적는 앞선 커밋의 수 (견줄 때는 ahead_from 으로 모두 본다)


def unpushed(repo, remote="origin", tips=None):
    """tips(기본: 지금 HEAD 와 병합 중인 커밋)를 push 하면 원격에 새로 올라가는 커밋 전부 → {"ids": 새것부터, "tips", "base": 원격에 이미 있는 경계 커밋, "known"}.
    known 이 False 면 원격의 상태를 모른다(가져온 적 없음) — 그때는 모든 커밋을 새로 올라가는 것으로 본다.
    tips 에서 닿고 base 에서 닿지 않는 것이 ids 이므로(reachable), 두 가지만 적어 두면 나중에 같은 목록을 다시 만들 수 있다."""
    tips = next_parents(repo) if tips is None else list(tips)
    known = bool(_run(repo, ["for-each-ref", "--count=1", "refs/remotes/{}/".format(remote)])[1].strip())
    out = git(repo, "rev-list", "--boundary", *(tips + ["--not", "--remotes=" + remote])).split() if tips else []
    return {"ids": [x for x in out if x[0] != "-"], "tips": tips, "base": [x[1:] for x in out if x[0] == "-"], "known": known}


def reachable(repo, tips, base):
    """tips 에서 닿고 base 에서는 닿지 않는 커밋. 그 커밋들이 저장소에 없으면(gc 로 지워짐) 빈 집합."""
    rc, out, _ = _run(repo, ["rev-list"] + list(tips) + ["--not"] + list(base), check=False) if tips else (1, "", "")
    return set(out.split()) if rc == 0 else set()


def subjects(repo, ids):
    """[(sha, 제목)] — ids 의 차례대로."""
    out = git(repo, "log", "--no-walk=unsorted", "--format=%H%x09%s", *ids) if ids else ""
    return [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]


def head_commit(repo, rev="HEAD"):
    """{"commit", "parents", "tree", "message"} — 커밋이 없으면 None."""
    rc, out, _ = _run(repo, ["log", "-1", "--format=%H%n%P%n%T%n%B", rev, "--"], check=False)
    if rc:
        return None
    sha, parents, tree, message = (out.split("\n", 3) + ["", "", ""])[:4]
    return {"commit": sha, "parents": parents.split(), "tree": tree, "message": message.strip()}


def diff_trees(repo, old, new):
    return _run(toplevel(repo)[0], ["diff", "--no-color", "--no-ext-diff", old, new])[1]


def add_tree_worktree(repo, path, tree, base):
    """트리(snapshot_tree)의 내용으로 worktree 를 만든다 — base 바로 다음의 커밋 하나로 얹으므로 거기서 `git show` 가 그 변경이다.
    가지를 만들지 않아(detached) worktree 를 지우면 저장소에 남는 이름이 없다."""
    repo = toplevel(require_repo(repo))[0]
    who = {"GIT_AUTHOR_NAME": "devtrack", "GIT_AUTHOR_EMAIL": "devtrack@localhost", "GIT_COMMITTER_NAME": "devtrack", "GIT_COMMITTER_EMAIL": "devtrack@localhost"}
    commit = _run(repo, ["commit-tree", tree, "-p", base, "-m", "devtrack: changes to verify"], env=dict(os.environ, **who))[1].strip()
    git(repo, "worktree", "add", "--detach", path, commit)


def common_dir(repo):
    """worktree 를 등록하는 곳 (여러 체크아웃이 함께 쓰는 .git 폴더의 실제 경로)."""
    out = git(require_repo(repo), "rev-parse", "--git-common-dir").rstrip("\n")
    return os.path.realpath(os.path.join(repo, out))


def drop_worktree(gitdir, path):
    """add_tree_worktree 로 만든 것 하나만 지운다 — 폴더와 그 등록 (저장소의 다른 worktree 등록은 건드리지 않는다: prune 을 쓰지 않음).
    gitdir 는 만들 때 적어 둔 common_dir — --git-dir 로 정해 주어 그것이 없을 때 git 이 상위 폴더의 다른 저장소를 찾아 쓰지 않게 한다.
    폴더가 이미 없어도 등록이 남았으면 지운다 → 못 지웠거나 확인할 수 없는 까닭(저장소를 열 수 없음 등), 지웠거나 원래 없으면 None."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    env["LC_ALL"] = "C"

    def remove():
        rc, _, err = _run(os.sep, ["--git-dir=" + gitdir, "worktree", "remove", "--force", path], check=False, env=env)
        return None if not rc or "is not a working tree" in err else err.strip() or "git worktree remove failed"
    err = remove()
    if os.path.lexists(path):
        shutil.rmtree(path, ignore_errors=True)
        err = remove()
    return "folder still exists" if os.path.lexists(path) else err


def add_worktree(repo, path, branch):
    """repo 의 HEAD 에서 새 가지로 worktree 를 만든다 → 시작한 커밋."""
    repo = toplevel(require_repo(repo))[0]
    base = git(repo, "rev-parse", "--verify", "HEAD").strip()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, path, base)
    return base


def fingerprint(diff_text):
    return hashlib.sha256(diff_text.encode("utf-8", "replace")).hexdigest()[:16]


def diffstat(diff_text):
    files = adds = dels = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+") and not line.startswith("+++"):
            adds += 1
        elif line.startswith("-") and not line.startswith("---"):
            dels += 1
    return {"files": files, "additions": adds, "deletions": dels}


def push(repo, branch, commit, remote="origin"):
    """commit 까지만 원격의 branch 로 올린다 → 오류 글 (됐으면 None). 브랜치 이름으로 올리면 git 이 그때의 브랜치 끝을 다시 읽으므로, 그 사이에 쌓인
    다른 커밋이 승인 없이 함께 올라간다 — 언제나 커밋 ID 로."""
    env = dict(os.environ)
    if not sys.stdin or not sys.stdin.isatty():  # 물어볼 사람이 없는 곳(watch)에서 비밀번호를 기다리며 멈추지 않게
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
    rc, out, err = _run(repo, ["push", remote, "{}:refs/heads/{}".format(commit, branch)], check=False, env=env)
    if rc:
        return (err or out).strip() or "git push 실패 (exit {})".format(rc)
    if _run(repo, ["config", "--get", "branch.{}.merge".format(branch)], check=False)[0]:  # 처음 올린 브랜치면 git push -u 처럼 따라갈 곳을 (안 돼도 올린 것은 그대로)
        _run(repo, ["branch", "--set-upstream-to={}/{}".format(remote, branch), branch], check=False)
    return None


# 커밋하면 git 이 지우는 표시들 (병합 · cherry-pick · revert 하던 중)
_MERGE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "CHERRY_PICK_HEAD", "REVERT_HEAD", "SQUASH_MSG", "AUTO_MERGE")


def _git_path(repo, name):
    return os.path.join(repo, git(repo, "rev-parse", "--git-path", name).rstrip("\n"))


def merge_heads(repo):
    """끝내지 않은 병합이 있으면 합치는 커밋들 — 지금 커밋하면 부모로 들어간다."""
    try:
        with open(_git_path(repo, "MERGE_HEAD"), encoding="ascii") as fh:
            return fh.read().split()
    except OSError:
        return []


def next_parents(repo):
    """지금 커밋하면 그 커밋의 부모가 될 것들 (첫 커밋이면 빈 목록)."""
    head = head_commit(repo)
    return ([head["commit"]] if head else []) + merge_heads(repo)


def _tidy_message(text):
    """git commit --cleanup=whitespace 가 다듬은 것과 같은 메시지 (줄 끝 공백 · 이어진 빈 줄)."""
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.splitlines())).strip()


def same_message(a, b):
    return _tidy_message(a) == _tidy_message(b)


TRAILER = re.compile(r"[A-Z][\w-]+: \S")


def split_trailers(message):
    """(본문, 끝의 꼬리말 줄들) — 꼬리말은 마지막 문단이 모두 `Co-Authored-By: …` 같은 줄일 때만."""
    body, sep, last = _tidy_message(message).rpartition("\n\n")
    lines = last.split("\n")
    if sep and TRAILER.match(lines[0]) and all(TRAILER.match(x) or x[:1] in " \t" for x in lines):
        return body, lines
    return _tidy_message(message), []


def keeps_message(asked, made):
    """made 가 승인받은 메시지 asked 그대로이거나 끝에 꼬리말만 더한 것인가 (훅이 Change-Id 등을 더함). 제목 · 본문이 바뀐 것은 아니다."""
    (body, had), (new, have) = split_trailers(asked), split_trailers(made)
    if new == _tidy_message(asked):
        return True
    left = iter(have)
    return new == body and all(x in left for x in had)  # 있던 꼬리말은 차례대로 다 있어야


def _hook(repo, name, env, *args):
    """저장소의 git 훅을 git commit 이 부르듯 부른다 (없으면 그냥 지나감). 훅이 막으면 그 말을 담아 오류."""
    env = dict(env, GIT_EDITOR=":")
    version = [int(x) for x in re.findall(r"\d+", git(repo, "--version"))[:2]]
    if version >= [2, 36]:
        cmd = ["git", "-C", repo, "hook", "run", "--ignore-missing", name, "--"] + list(args)
    else:
        path = _git_path(repo, "hooks/" + name)
        if not os.access(path, os.X_OK) or os.path.isdir(path):
            return
        cmd = [path] + list(args)
    try:
        done = subprocess.run(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError:  # #! 줄이 없는 훅 — git 처럼 sh 로
        done = subprocess.run(["sh"] + cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        text = done.stdout.decode("utf-8", "replace").strip()
        raise DevTrackError("git 훅 {} 이(가) 커밋을 막았습니다 (exit {}) — 커밋하지 않았습니다:\n{}".format(name, done.returncode, text),
                            en="The git hook {} refused the commit (exit {}) — nothing was committed:\n{}".format(name, done.returncode, text))


def _on_branch(repo, branch, parents):
    """지금 이 저장소에서 커밋하면 branch 의 parents 위에 놓이는가 — 아니면 오류."""
    cur = current_branch(repo)
    if cur != branch:
        raise DevTrackError(
            "현재 브랜치({})가 승인된 브랜치({})와 다릅니다. 브랜치를 맞춘 뒤 다시 실행하세요.".format(cur or "없음 (detached HEAD)", branch or "없음 (detached HEAD)"),
            en="The current branch ({}) is not the approved one ({}). Switch to it and run this again.".format(cur or "none, detached HEAD", branch or "none, detached HEAD"))
    if next_parents(repo) != parents:
        raise DevTrackError("적용하는 사이 저장소에 다른 커밋이 생겼습니다 — 커밋하지 않았습니다. 확인한 뒤 다시 실행하세요",
                            en="Another commit appeared in the repository while applying — nothing was committed. Check it and run this again")


# 승인받은 커밋을 만드는 순서: make_commit(커밋만 만듦 — 브랜치 · index · 작업 폴더는 그대로) → 부른 쪽이 그 ID 를 적어 둠 → land(브랜치를 그 커밋으로 옮김).
# 실제 저장소에서 git commit 을 부르고 틀리면 되돌리던 때에는, 그 사이에 브랜치를 바꾸면 남의 커밋을 되돌리고(R12) 거절해도 스테이징이 달라져 있었다(R14).
# 여기서는 확인이 모두 끝난 커밋만 놓으므로 되돌릴 일이 없다.
def make_commit(repo, message, tree, parents, branch=None):
    """승인받은 내용(tree — snapshot_tree)으로 parents 위의 커밋을 만든다 → 커밋 ID. 저장소의 훅은 git commit 때처럼 부르되 따로 만든 index 에서 부르고,
    훅이 파일이나 메시지를 바꿨으면(꼬리말을 더한 것은 괜찮음) 오류. 아직 어느 브랜치에도 없는 커밋이라 실패해도 저장소는 그대로다."""
    repo = toplevel(require_repo(repo))[0]
    _on_branch(repo, branch, parents)
    if tree == (_run(repo, ["rev-parse", "--verify", "-q", "HEAD^{tree}"], check=False)[1].strip() or EMPTY_TREE) and len(parents) < 2:
        raise DevTrackError("커밋할 변경 사항이 없습니다.", en="There is nothing to commit.")
    check_merge(repo, parents, tree)
    tmp = tempfile.mkdtemp(prefix="devtrack-commit-")
    try:
        index = os.path.join(tmp, "index")
        _copy_index(repo, index)
        env = dict(os.environ, GIT_INDEX_FILE=index)
        _run(repo, ["-c", "core.splitIndex=false", "read-tree", "--reset", tree], env=env)
        _hook(repo, "pre-commit", env)
        got = _run(repo, ["write-tree"], env=env)[1].strip()
        if got != tree:
            files = tree_paths(repo, tree, got)
            what = ", ".join(files[:5]) + (" …" if len(files) > 5 else "")
            raise DevTrackError("커밋 훅이 승인받은 내용을 바꿨습니다 ({}) — 커밋하지 않았습니다. 훅이 고친 파일은 작업 폴더에 그대로 있으니 확인하고 새로 승인을 요청하세요".format(what),
                                en="A commit hook changed the approved content ({}) — nothing was committed. Its edits are still in the working folder: check them and ask for a new approval".format(what))
        note = os.path.join(tmp, "COMMIT_EDITMSG")
        with open(note, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(_tidy_message(message) + "\n")
        _hook(repo, "prepare-commit-msg", env, note, "message")
        _hook(repo, "commit-msg", env, note)
        with open(note, encoding="utf-8", errors="surrogateescape") as fh:
            text = _tidy_message(fh.read())
        if not keeps_message(message, text):
            head = (text.splitlines() or [""])[0]
            raise DevTrackError("커밋 훅이 승인받은 메시지를 바꿨습니다 (제목: {}) — 커밋하지 않았습니다. 훅을 확인하고, 그 메시지가 맞으면 그것으로 새로 승인을 요청하세요".format(head or "없음"),
                                en="A commit hook changed the approved message (subject: {}) — nothing was committed. Check the hook, and if that message is right, ask for a new approval with it".format(head or "none"))
        with open(note, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(text + "\n")
        sign = _run(repo, ["config", "--type=bool", "--get", "commit.gpgsign"], check=False)[1].strip() == "true"
        args = ["commit-tree", tree] + [x for q in parents for x in ("-p", q)] + (["-S"] if sign else []) + ["-F", note]
        return _run(repo, args, env=dict(os.environ, **_picked_author(repo)))[1].strip()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _picked_author(repo):
    """cherry-pick 하던 중의 커밋은 원래 지은이로 (git commit 과 같게)."""
    if not os.path.exists(_git_path(repo, "CHERRY_PICK_HEAD")):
        return {}
    who = git(repo, "log", "-1", "--date=raw", "--format=%an%n%ae%n%ad", "CHERRY_PICK_HEAD").split("\n")
    return {"GIT_AUTHOR_NAME": who[0], "GIT_AUTHOR_EMAIL": who[1], "GIT_AUTHOR_DATE": who[2]}


def _copy_index(repo, dest):
    """저장소의 index 를 dest 로 (없으면 아무것도) — 바뀌지 않은 파일의 확인 기록이 남아 git 이 모든 파일을 다시 읽지 않는다."""
    try:
        shutil.copyfile(_git_path(repo, "index"), dest)
    except FileNotFoundError:
        pass


@contextlib.contextmanager
def _undisturbed():
    """브랜치를 옮기고 index 를 바꾸는 사이에 멈추라는 신호(Ctrl-C · 실행기의 중지)를 받으면 끝난 뒤에 따른다 — 도중에 멈추면 index.lock 이 남거나,
    커밋한 것을 되돌리는 변경이 스테이징된 것처럼 보인다."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def land(repo, sha, branch=None):
    """make_commit 의 커밋을 branch(없으면 detached HEAD)에 놓는다. git 과 같은 잠금(index.lock)을 쥐고 브랜치 · 부모를 다시 본 뒤, 이름을 밝힌 그 브랜치를
    앞 커밋일 때만 옮긴다 — 그 사이에 무엇이 바뀌었으면 아무것도 바꾸지 않고 오류. index 는 커밋한 파일만 새 내용으로 (다른 스테이징은 그대로).
    브랜치를 옮긴 뒤 index 를 바꾸기 전에 끊기면 옮기기 직전의 index 사본(_spare)이 남고, settle 이 그것을 보고 마무리한다."""
    repo = toplevel(require_repo(repo))[0]
    made, index, spare = head_commit(repo, sha), _git_path(repo, "index"), _spare(repo, sha)
    parents = made["parents"]
    with _locked_index(repo) as (tmp, replace):
        moved = False
        try:
            _on_branch(repo, branch, parents)
            fresh = os.path.join(tmp, "index")
            _copy_index(repo, fresh)
            _stage(repo, fresh, _changes(repo, parents[0] if parents else None, sha))
            _copy_index(repo, spare)
            if not os.path.exists(spare):  # 첫 커밋 — 아직 index 가 없음
                _run(repo, ["read-tree", "--empty"], env=dict(os.environ, GIT_INDEX_FILE=spare))
            kind = " (initial)" if not parents else " (merge)" if len(parents) > 1 else " (cherry-pick)" if os.path.exists(_git_path(repo, "CHERRY_PICK_HEAD")) else ""
            target = ["refs/heads/" + branch] if branch else ["--no-deref", "HEAD"]
            rc, _, err = _run(repo, ["update-ref", "-m", "commit{}: {}".format(kind, made["message"].split("\n")[0])] + target + [sha, parents[0] if parents else ""], check=False)
            if rc:
                raise DevTrackError("브랜치를 옮기지 못했습니다 — 커밋하지 않았습니다. 그 사이 다른 커밋이 생겼는지 확인한 뒤 다시 실행하세요:\n{}".format(err.strip()),
                                    en="The branch could not be moved — nothing was committed. Check whether another commit appeared meanwhile, then run this again:\n{}".format(err.strip()))
            moved = True
            if current_branch(repo) == branch:  # 바로 이 순간 다른 브랜치로 옮겨 갔으면 index 는 그 브랜치의 것이다
                replace(fresh)
                _end_merge(repo, spare)
            os.remove(spare)
        finally:
            if not moved and not landed(repo, sha, branch):  # 옮기는 명령에서 난 오류면 옮겨졌는지 저장소에서 본다
                with contextlib.suppress(OSError):
                    os.remove(spare)
    with contextlib.suppress(DevTrackError):  # 커밋은 이미 됐다 — 알림용 훅의 결과는 보지 않는다
        _hook(repo, "post-commit", os.environ)


def settle(repo, sha, branch=None):
    """land 가 브랜치를 옮긴 뒤 index 를 바꾸지 못하고 끊겼으면 마저 바꾼다 (끊기지 않았으면 아무것도 하지 않음). 그대로 두면 커밋한 것을 되돌리는 변경이
    스테이징된 것으로 보이고, 모르고 커밋하면 정말 되돌려진다. 옮기기 직전과 꼭 같은 파일만 고친다 — 그 뒤 사용자가 스테이징하거나 커밋한 것은 그대로."""
    repo = toplevel(require_repo(repo))[0]
    spare = _spare(repo, sha)
    if not os.path.exists(spare):
        return
    parents = head_commit(repo, sha)["parents"]
    with _locked_index(repo) as (tmp, replace):
        if current_branch(repo) == branch:
            fresh = os.path.join(tmp, "index")
            _copy_index(repo, fresh)
            was, cur, later = _entries(repo, spare), _entries(repo, fresh), _changes(repo, sha, "HEAD")
            stale = {p: v for p, v in _changes(repo, parents[0] if parents else None, sha).items() if cur.get(p) == was.get(p) and p not in later}
            if stale:
                _stage(repo, fresh, stale)
                replace(fresh)
            _end_merge(repo, spare)
        os.remove(spare)


def _spare(repo, sha):
    return _git_path(repo, "devtrack-index-" + sha)


def _end_merge(repo, spare):
    """커밋으로 끝난 병합 · cherry-pick 의 표시를 지운다 — spare 를 뜬 뒤에 새로 시작한 것은 두고."""
    for name in _MERGE_FILES:
        with contextlib.suppress(OSError):
            path = _git_path(repo, name)
            if os.stat(path).st_mtime <= os.stat(spare).st_mtime:
                os.remove(path)


@contextlib.contextmanager
def _locked_index(repo):
    """git 과 같은 잠금(index.lock)을 쥔 동안 → (임시 폴더, replace(새 index 파일)). 중지 신호는 끝난 뒤에 따른다."""
    index = _git_path(repo, "index")
    lock = index + ".lock"
    tmp = tempfile.mkdtemp(prefix="devtrack-commit-")
    held = []

    def replace(fresh):
        shutil.copyfile(fresh, lock)
        if os.path.exists(index):
            os.chmod(lock, os.stat(index).st_mode & 0o777)
        os.replace(lock, index)
        held.clear()  # 놓은 뒤에는 다른 git 의 잠금일 수 있다
    with _undisturbed():
        try:
            os.close(_take_lock(lock))
            held.append(lock)
            yield tmp, replace
        finally:
            for x in held:
                with contextlib.suppress(OSError):
                    os.remove(x)
            shutil.rmtree(tmp, ignore_errors=True)


def _take_lock(lock, wait=10):
    end = time.time() + wait
    while True:
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            if time.time() > end:
                raise DevTrackError("다른 git 명령이 이 저장소를 쓰는 중입니다 ({}) — 끝난 뒤 다시 실행하세요. 도는 git 이 없는데 남아 있으면 그 파일을 지우세요".format(lock),
                                    en="Another git command is using this repository ({}) — run this again when it has finished. If no git is running, remove that file".format(lock))
            time.sleep(0.2)


def _changes(repo, base, tree):
    """base 에서 tree 로 바뀐 파일 → {경로(바이트): (모드, 내용 ID)}, 지운 것은 모드 000000."""
    raw = subprocess.run(["git", "-C", repo, "diff-tree", "-r", "-z", "--no-renames", "--raw", base or EMPTY_TREE, tree], check=True, stdout=subprocess.PIPE).stdout.split(b"\0")
    return {path: tuple(info.split(b" ")[1:4:2]) for info, path in zip(raw[0::2], raw[1::2])}


def _entries(repo, index):
    """index 파일의 내용 → {경로(바이트): [모드 · 내용 ID · 단계]} (충돌 중인 파일은 단계마다 하나씩)."""
    out = {}
    for x in subprocess.run(["git", "-C", repo, "ls-files", "-s", "-z"], env=dict(os.environ, GIT_INDEX_FILE=index), check=True, stdout=subprocess.PIPE).stdout.split(b"\0"):
        if x:
            info, path = x.split(b"\t", 1)
            out.setdefault(path, []).append(info)
    return out


def _stage(repo, index, changes):
    """index 파일에서 changes(_changes)의 파일만 그 내용으로 바꾼다 — 병합 중이어도 나머지 스테이징은 그대로 (충돌하던 파일이면 풀린 것이 된다)."""
    env = dict(os.environ, GIT_INDEX_FILE=index)
    lines = [(mode != b"000000", mode + b" " + blob + b"\t" + path + b"\0") for path, (mode, blob) in changes.items()]
    proc = subprocess.run(["git", "-C", repo, "-c", "core.splitIndex=false", "update-index", "-z", "--index-info"], env=env,
                          input=b"".join(x for _, x in sorted(lines)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # 지우는 것부터 — 파일이 같은 이름의 폴더로 바뀐 경우
    if proc.returncode:
        raise DevTrackError("git update-index 실패 — 스테이징을 바꾸지 않았습니다:\n{}".format(proc.stderr.decode("utf-8", "replace").strip()),
                            en="git update-index failed — the staging area was not changed:\n{}".format(proc.stderr.decode("utf-8", "replace").strip()))
    _run(repo, ["update-index", "-q", "--refresh"], check=False, env=env)


_CONFLICT_MARK = re.compile(r"^(<<<<<<<|>>>>>>>) ", re.M)


def check_merge(repo, parents, tree):
    """병합 · cherry-pick 하던 중이면, tree 로 커밋할 때 잃는 것이 없는지 — 풀지 않은 충돌이나 빠진 병합 변경이 있으면 오류. git 도 이런 커밋은 거절한다:
    병합 커밋에서 파일이 빠지면 합치는 쪽의 그 변경은 '되돌린 것' 이 되어, 나중에 다시 병합해도 돌아오지 않는다."""
    repo = toplevel(require_repo(repo))[0]
    names = lambda *a: {p for p in _run(repo, ["diff", "--name-only", "--no-renames", "-z"] + list(a), check=False)[1].split("\0") if p}
    taken, bad = set(tree_paths(repo, parents[0] if parents else None, tree)), {}
    if len(parents) > 1:
        changed = names("HEAD") | names("--cached", "HEAD")
        for m in parents[1:]:
            theirs = names("HEAD..." + m) if _run(repo, ["merge-base", "HEAD", m], check=False)[0] == 0 else names("HEAD", m)
            bad.update((p, ("합치는 쪽의 변경인데 커밋에서 빠짐", "changed by the other side, but left out of the commit")) for p in (theirs & changed) - taken)
    for x in _run(repo, ["ls-files", "-u", "-z"])[1].split("\0"):
        path = x.split("\t", 1)[1] if x else None
        if path and (path not in taken or _CONFLICT_MARK.search(_run(repo, ["cat-file", "blob", "{}:{}".format(tree, path)], check=False)[1])):
            bad[path] = ("충돌이 풀리지 않음", "conflict not resolved")
    if bad:
        some = sorted(bad.items())
        text = lambda n: ", ".join("{} ({})".format(p, why[n]) for p, why in some[:5]) + (" …" if len(some) > 5 else "")
        raise DevTrackError("병합하던 중이라 이대로 커밋할 수 없습니다: {} — 충돌을 풀고 git add 한 뒤, 합치는 파일을 모두 넣어(--files 로 고르지 않거나 그 이름도 적어) 새로 승인을 요청하세요".format(text(0)),
                            en="A merge is in progress, so this cannot be committed as it is: {} — resolve conflicts and git add them, then ask for a new approval that includes every merged file (without --files, or naming them too)".format(text(1)))


def landed(repo, sha, branch=None):
    """적용하다 끊겼을 때: 만들어 둔 커밋 sha 가 브랜치에 놓였는가. 커밋을 놓기 전에 ID 를 적으므로 이것만 보면 된다 — 메시지나 내용이 같은 다른 커밋을 짐작하지 않는다."""
    return bool(sha) and _run(repo, ["merge-base", "--is-ancestor", sha, "refs/heads/" + branch if branch else "HEAD"], check=False)[0] == 0
