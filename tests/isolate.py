"""부른 쪽(AI 대화 · 실행기 · devtrack run)의 DevTrack · AI 환경에서 떼어 낸다 — 시험 파일을 바로 실행해도 실제 기록 · 공개 폴더에 쓰지 않게.
모든 시험이 가장 먼저 import 한다. 2026-12-22 에 DEVTRACK_PUBLISH_DIR 이 남은 채 돌린 시험의 작업이 실제 기록에 T-0001 로 섞였다."""
import os, tempfile

DROP, KEEP = ("DEVTRACK", "CLAUDE", "CODEX", "FAKE_"), ("DEVTRACK_TEST_",)


def clean_env(tmp):
    """부른 쪽의 환경에서 DevTrack · AI 변수를 지우고 기록 위치를 없는 폴더(tmp 아래)로 돌린 것."""
    env = {k: v for k, v in os.environ.items() if k.startswith(KEEP) or not k.startswith(DROP)}
    env.update(DEVTRACK_DATA=os.path.join(tmp, "none"), XDG_CONFIG_HOME=os.path.join(tmp, "cfg"), XDG_DATA_HOME=os.path.join(tmp, "xdg"),
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", DEVTRACK_TEST_CLEAN="1")
    return env


if not os.environ.get("DEVTRACK_TEST_CLEAN"):  # run.py 가 이미 떼어 냈으면 그대로
    _env = clean_env(os.path.join(tempfile.gettempdir(), "devtrack-test-none"))
    os.environ.clear(); os.environ.update(_env)
