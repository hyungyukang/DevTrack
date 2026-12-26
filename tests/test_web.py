"""웹 화면을 브라우저 없이 (web_check.mjs — node 가 없으면 건너뜀): 정적 · 실시간, 한국어 · 영어. python3 test_web.py [이름 …]"""
import isolate  # 가장 먼저 — 부른 쪽의 환경에서 떼어 냄
import json, os, re, shutil, subprocess
from util import HERE, REPO, Box, main

NODE = shutil.which("node")


def web(b, **env):
    if not NODE:
        print("     node 가 없어 웹 화면 시험을 건너뜀"); return
    b.ok("demo", "--data", b.at("demo"))
    data = next(d for d, _, f in os.walk(b.at("demo")) if "index.json" in f)
    p = subprocess.run([NODE, os.path.join(HERE, "web_check.mjs"), REPO, data], env=dict(b.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    out = p.stdout.decode(); assert p.returncode == 0 and out.count("ok ") >= 6, out[-3000:]

def t_static(b): "정적 웹 (한국어)"; web(b)
def t_live(b): "로컬 서버 (한국어)"; web(b, WEB_LIVE="1")
def t_english(b): "정적 웹 (영어)"; web(b, WEB_LANG="en")

def t_words(b):
    """화면의 L('…') 문구에는 모두 영어가 있음 · 화면 문구에 번역 없이 적은 한국어가 없음 (latex 미리보기)"""
    js = lambda n: open(os.path.join(REPO, "web", "js", n), encoding="utf-8").read()
    have = set(re.findall(r"^\s*'((?:[^'\\]|\\.)+)':", js("i18n.js"), re.M)); miss = set()
    for n in ("app.js", "viewers.js", "latex.js", "lock.js", "util.js"):
        for s in re.findall(r"\b(?:L|LH|tr)\('((?:[^'\\]|\\.)*)'", js(n)):
            if re.search("[가-힣]", s) and s not in have: miss.add((n, s))
    assert not miss, sorted(miss)[:10]
    left = [ln.strip() for ln in js("latex.js").splitlines() if re.search("[가-힣]", re.sub(r"tr\('[^']*'\)", "", re.sub(r"(^|\s)//.*|/\*.*", "", ln))) and not ln.strip().startswith("*")]
    assert not left, left[:5]

if __name__ == "__main__": main(globals())
