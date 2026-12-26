"""DevTrack — AI 에이전트 개발 진행상황 기록 · 확인 · 승인 도구.

Python 3.8+ 표준 라이브러리만 사용한다 (HPC 같은 공유 서버에서도 추가 설치 불필요).
"""

__version__ = "0.1.0"


class DevTrackError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류. str(e) 는 한국어.
    en: 영어 문구 — 영어로 답하는 곳(영어 작업의 GitHub 우편함 답글, 영어 웹 화면)이 쓴다. 없으면 한국어 그대로."""

    def __init__(self, message="", en=None):
        Exception.__init__(self, message)
        self.en = en


class TaskMissing(DevTrackError):
    """그런 작업이 없다. deleted: 사용자가 지운 것이 확실한지(삭제 기록이 있음) — 아니면 기록 폴더가 잠깐 안 보이는 것일 수 있으므로,
    도는 명령 · AI 를 멈추는 쪽은 deleted 일 때만 '지워졌다' 고 판단한다."""
    def __init__(self, message, en=None, deleted=False):
        DevTrackError.__init__(self, message, en=en)
        self.deleted = deleted
