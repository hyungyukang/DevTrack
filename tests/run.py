#!/usr/bin/env python3
"""시험 전부를 함께 돌린다 — 실제 AI · GitHub · 사용자 기록은 건드리지 않는다 (가짜 CLI, 시험마다 임시 폴더). 1분쯤.

python3 tests/run.py            전부
python3 tests/run.py cards ask  고른 묶음만 (test_cards.py · test_ask.py)
한 묶음의 시나리오만: python3 tests/test_cards.py ok worktree
"""
import glob, os, re, subprocess, sys, tempfile, time
from isolate import clean_env

HERE = os.path.dirname(os.path.abspath(__file__))


def main(names):
    files = {os.path.basename(f)[5:-3]: f for f in sorted(glob.glob(os.path.join(HERE, "test_*.py")))}
    bad = [n for n in names if n not in files]
    if bad:
        print("없는 묶음: {} (있는 것: {})".format(", ".join(bad), ", ".join(files))); return 2
    start, failed = time.time(), []
    with tempfile.TemporaryDirectory(prefix="devtrack-test-") as tmp:
        jobs = []
        for n in names or files:
            log = open(os.path.join(tmp, n + ".log"), "w+", encoding="utf-8")
            jobs.append((n, log, subprocess.Popen([sys.executable, files[n]], cwd=tmp, env=clean_env(tmp), stdin=subprocess.DEVNULL,
                                                  stdout=log, stderr=subprocess.STDOUT)))
        for n, log, p in jobs:
            rc = p.wait(); took = time.time() - start; log.seek(0); text = log.read(); log.close()
            oks = sum(line.startswith("ok") for line in text.splitlines())
            slow = max([(float(m.group(2)), m.group(1)) for m in re.finditer(r"^(?:ok|FAIL)\s+(\S+)\s+([\d.]+)s", text, re.M)] or [(0, "")])
            print("{} {:<10} {}개 통과 · 가장 느린 것 {} {:.0f}초 (여기까지 {:.0f}초)".format("ok  " if not rc else "FAIL", n, oks, slow[1], slow[0], took), flush=True)
            if rc: failed.append(n); print(text[-6000:])
    print("{} · {:.0f}초".format("모두 통과" if not failed else "실패: " + ", ".join(failed), time.time() - start))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
