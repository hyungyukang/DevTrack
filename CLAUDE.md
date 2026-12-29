# DevTrack 개발 가이드 (이 저장소에서 작업하는 에이전트용)

AI 에이전트의 작업 진행/문제/결과물을 기록하는 CLI(`devtrack/`)와, 이를 보여주고 승인받는 웹(`web/`)으로 구성된다.
사용자 문서는 README.md(영어 — GitHub 첫 화면) · README.ko.md(한국어판 — README.md 를 고치면 함께 고친다)와 web/guide.md(웹의 `사용 방법` 화면 — 기능을 바꾸면 함께 갱신) · web/guide.en.md(영어 화면의 같은 문서 —
guide.md 를 고치면 같은 절 번호로 함께 고친다), 에이전트 기록 규칙은 docs/AGENT_PROTOCOL.md (에이전트가 먼저 읽는 짧은 규칙은
docs/AGENT_QUICK.md = `devtrack rules` — 상세 규칙의 절을 바꾸면 `cli.RULE_TOPICS` 와 짧은 규칙의 '더 읽을 때' 표도 맞출 것).
README 맨 위 그림 `docs/images/dashboard.png`(영어 화면) · `dashboard.ko.png`(한국어 화면)는 데모 대시보드에 번호 표시를 얹은 캡처다 — 대시보드 모양이 크게 바뀌면 다시 찍는다.

## 반드시 지킬 제약
- **Python 표준 라이브러리만** (Python 3.7+). HPC(슈퍼컴퓨터) 같은 공유 서버에서 pip 설치 없이 돌아가야 한다. f-string 대신 `.format` 을 써 온 기존 스타일 유지.
- **웹은 빌드 단계 없음** — 순수 ES 모듈 + `web/vendor/` 의 고정 버전 라이브러리. npm/번들러 도입 금지.
- **정적 호스팅 호환** — 웹은 `data/` 의 JSON/파일을 읽기만 한다. URL 은 항상 상대경로(`data/...`, `api/...`)로 써서 하위 경로(`~/www/devtrack/`)에서도 동작해야 한다. 쓰기 기능은 `api/health` 가 live 일 때만, 정적 모드에서는 Claude 에게 보낼 메시지/명령을 보여준다.
  정적 웹 서버는 Cache-Control 을 못 정하는 곳이 많아(OLCF users.nccs.gov 는 `.htaccess` 의 `Header` · `Expires` 가 500 오류) `publish` 가
  index.html 의 화면 파일 주소에 내용 해시(`?v=`)와 js 모듈용 import map 을 넣는다(`store.write_versioned_index`). web/js 에 모듈을 더해도 저절로 들어간다.
- **보안** — 화면에 넣는 모든 동적 값은 `html`` ` 템플릿(자동 이스케이프)으로, markdown 은 `renderMarkdown()`(DOMPurify)으로만 넣는다. HTML 결과물은 sandbox iframe.
- **커밋은 승인 후에만** — `apply_approval` 의 fingerprint 검사, 브랜치 검사, 앞선 커밋(`action.ahead`) 검사를 약화시키지 말 것.
- **시험** — 고친 뒤 `python3 tests/run.py` 가 모두 통과해야 한다 (실제 AI · GitHub · 기록은 건드리지 않음, 1–2분). 버그를 고치면 고치기 전 코드에서 실패하는 시험을 더한다.
- **켜 둔 실행기가 이 폴더의 코드를 쓴다** — `devtrack watch` 여러 개가 `~/devtrack` 을 바로 import 하므로 반쯤 고친 코드를 두지 말 것. 큰 변경은 git worktree 에서
  고치고 시험한 뒤 옮긴다. 쉬는 실행기는 코드가 바뀌면 스스로 다시 켜진다 (`runner.Reload` — 새 코드로 `watch --help` 가 되는지 먼저 봄, `--no-reload`).
- **삭제는 확인 후에만** — `devtrack delete` 의 ID 재입력 확인, 서버 `api/tasks/<T>/delete` 의 `confirm` 검사를 약화시키지 말 것. 지운 ID 는 `.deleted.json` 으로 재사용을 막는다.
- UI 문구는 한국어. 화면 틀 문구(메뉴 · 머리말 · 버튼 · 라벨 · 안내)는 `L('한국어')` 로 감싸고 `web/js/i18n.js` 의 EN 표에 영어를 넣는다
  (영어 화면 전환). 같은 한국어가 자리마다 다른 영어가 되면 `L('취소§상태')` 처럼 `§` 뒤에 쓰임새를 붙인다.
  사용 방법 문서는 영어판 `web/guide.en.md` 를 따로 둔다 (절 번호 = 목차 ID `#/guide/s5` 가 두 판에서 같아야 한다).
  작업 내용 · 결과물 · AI 에게 보내는 메시지(`[DevTrack 결정]` 등)는 번역하지 않는다.

## 구조
- 기록 위치: `cli.data_location` — `--data` > `$DEVTRACK_DATA` > 설정 파일(`config_path()` = `$XDG_CONFIG_HOME` 또는
  `~/.config/devtrack/config.json`, `devtrack config`) > `<저장소>/data`. 웹 공개 폴더도 같은 순서(`publish_location`, 설정 파일 값은
  설정한 기록 폴더를 쓸 때만). 환경 변수는 그 셸에서 켠 프로세스에만 있으므로(먼저 켠 serve, VS Code 의 AI · 훅) 설정 파일이 기본 수단.
  `_warn_other_data` 가 init · serve · watch · `inbox --wait` 에서 다른 곳의 기록을 알린다 (`--data` 일 때는 조용히)
- 작업 언어: `devtrack/lang.py` — 작업의 `lang`(ko · en, 만들 때 제목 · 지시에서 `detect`, `new --lang`, 리뷰 · 심사 작업은 원래 작업을 따름,
  예전 작업은 `task_lang` 이 알아냄). 영어 작업이면 `Store._log` 가 DevTrack 의 자동 기록 문구를 `EN_LOG` 로 바꾼다 (사용자 · AI 가 쓴 글은 그대로) —
  store.py 의 기록 문구를 바꾸면 `EN_LOG` 도 함께 고칠 것. AI 에게는 inbox · `start` 의 `→ 작업 언어: 영어`, `show` 의 `언어` 로 알린다.
  리뷰 반복의 글(리뷰어 지시 `_review_instruction` · `_doc_review_instruction_en`, 판정 [AI 메시지] `_review_result_message`, 요청 메시지 ·
  결과물 제목, 심사 · 답변 기록 `RECORD_KO` · `RECORD_EN`, 빌드 결과물 이유 `gitops.excluded_text(en=)`)는 작업 언어로 직접 쓴다 — 한쪽을 고치면 다른 쪽도.
  `devtrack withdraw <T> <A>` 는 결정 전인 승인 요청을 요청한 쪽이 거둔다 (상태 `withdrawn`, 변경을 더해 커밋을 다시 요청할 때)
  웹의 화면 틀(새로 만들기 · 유형 틀 `DECK_NEW` · 시각화 요청 · 복사 문구)은 화면 언어를 따른다 — AI 에게 보내는 정해진 형식의 메시지만 한국어
- 토큰 절약 (T-0085 측정 → T-0086): AI 가 단계마다 inbox 를 부르지 않게, 작업 중 명령(`TASK_WORK_CMDS` · `NOTICE_CMDS`)의 끝에
  `_inbox_notice` 가 이 대화가 아직 안 본 입력이 있을 때만 `📬 DevTrack 새 입력 …` 한 줄을 **표준 오류로** 붙인다 (`AID=$(…)` 를 깨지 않게,
  어떤 오류도 조용히, `DEVTRACK_NO_NOTICE`). '본 것' 은 AI 단위(`inbox-seen-<AI>.json`, `inbox --wait` 용)와 대화 단위(`<AI>@<대화>`, `_session_seen`,
  14일 지나면 `prune_seen`)를 함께 적는다 — inbox · `inbox --wait` 가 둘 다 적고, 알림은 대화 단위로 본다
- 오래 걸리는 실행: `devtrack/runs.py` (`devtrack run` · `runs`) — 작업의 `runs` 목록(R-n, `Store.add_run` · `run_update` · `request_run_stop`).
  기본은 실행기를 떼어 내어(`spawn`, 새 세션 · `run <T> --runner <R>`) `Monitor` 가 명령을 돌리며 `--every` 분마다 진행 기록(kind `run`),
  `--stall` 분 동안 새 출력(`Growth`) · CPU(`tree_cpu` — ps 의 자손 합) · `--watch` 파일 변화가 없으면 멈춤 의심 문제(다시 움직이면 닫음).
  끝 · 실패 · 멈춤 · 중지 · 감시 끊김(`check_lost`)은 기록의 `meta.run_event` + `ack: False` → inbox `run` 항목([실행 알림], `inbox --wait` · watch 를 깨움).
  `devtrack run`(기다림) · `runs --wait` 는 알린 것을 `ack_run_events`. 기록 문구는 `runs.TEXT` 에 작업 언어로 직접 쓴다 (EN_LOG 가 아님).
  `--pid` · `--slurm`(squeue · sacct · scontrol · scancel) 은 따라가기만 — 작업 취소엔 따라가기만 멈추고 명시적 중지에만 멈춤.
  실행기는 `detach`(두 번 fork)로 띄운 쪽의 자손에서도 떼어 낸다 — 새 세션만으로는 Claude Code 가 백그라운드 명령을 멈출 때 함께 죽었다. Codex 샌드박스 안에서는 떼어 낼 수 없어 `--no-wait` 를 거절한다.
  PID 는 시작한 때(`started` · `pid_started`)와 함께 견준다 — 살아 있는지는 `same_process`, 신호는 `signal_same` 으로만(번호를 다른 프로그램이 다시 쓴 것을 멈추지 않게. `--pid` 는 등록할 때의 시작 시각을 적음). 시작 · 끝 기록은 `SAVE_HOURS` 동안 되풀이하고, 실행기가 죽은 것은 `_CardsWatch` 가 부르는 `watch_lost` 가 찾아
  알린다 — 다른 컴퓨터의 실행기는 `silence`(확인 간격의 3배, 적어도 `SILENT_MIN`)로만 판단하고, 다시 소식이 오면 '실행 중' 으로 되돌린다. Slurm 은 배열이면 가장 나쁜 상태, 끝내 알 수 없으면 '실행 결과를 모름'(lost)
  cli `_parse` 가 `run` 의 `--` 뒤를 명령으로 떼어 낸다. 웹 `runsCard` · `runsBadge`, 서버 `api/tasks/<T>/runs/<R>/stop`
- `devtrack/store.py` 데이터 모델과 모든 쓰기 (잠금 + 원자적 쓰기, 저장 시 `index.json` 재생성, `DEVTRACK_PUBLISH_DIR` 동기화 —
  기록 폴더가 곧 공개 폴더의 `data/` 이면(`publish_is_root`, 심볼릭 링크 · 다른 경로 이름도 `same_dir` 로 판단) 복사 · 정리를 건너뜀)
  잠금(`Store.locked` → `_flock`)은 블로킹 flock 대신 비차단 시도를 되풀이한다 — OLCF ~/www(wwwusers, NFS v3)는 잠금이 풀렸다는
  서버 콜백(NLM)이 닿지 않아 블로킹 대기가 매번 30초씩 걸렸다(watch 둘이 서로 막아 우편함 확인 · 모든 기록 명령이 느려짐). 블로킹으로 되돌리지 말 것.
  블로킹 줄은 `_LOCK_SPIN`(600초) 뒤의 마지막 수단 — 15초였을 때 기다리던 프로세스들이 모두 블로킹 줄로 넘어가 줄서기가 스스로 이어졌다 (T-0086).
  대기 프로세스(watch · `inbox --wait`)가 주기적으로 하는 일은 잠금 없이 먼저 할 일이 있는지 보고 있을 때만 잠근다 (`mailbox._lease` —
  예전에는 대기 프로세스마다 30초마다 잠갔다. T-0086: 잠금을 0.1초만 쥐는데 한 번에 76–79초, 우편함 이슈가 기록되기까지 1.5–4분)
- 오류 문구: `DevTrackError(한국어, en=영어)` — `str(e)` 는 한국어(CLI · AI 용), `e.en` 은 영어 작업의 우편함 답글(`mailbox._err`)과
  영어 웹 화면(서버 `_error` 의 `error_en` → app.js `api()`)이 쓴다. 우편함 · 서버 API 에서 닿는 Store · models 오류에는 `en=` 을 함께 적을 것
  (새 오류를 더하거나 문구를 고칠 때 두 쪽 모두)
- 기록이 없음 · 잠깐 못 읽음: `TaskMissing`(`devtrack/__init__.py`, store · runs · cards 가 씀)의 `deleted` 가 참일 때만 '지워짐' 이다. NFS 가 잠깐 답하지 않은 것(OSError · 삭제 기록 없음)을
  지워진 것으로 보고 도는 명령 · 일꾼 · AI 를 멈추지 말 것 (예전에는 그렇게 죽었다)
- 저장 실패: 결과물 파일은 `_put_file` · `_new_version` 으로만 놓는다 — 임시 파일에 다 쓴 뒤 이름을 바꾸고, `edit()` 이 저장하지 못하면 `_undo` 로 되돌린다. 기록(task.json)이 저장된 **뒤의** 일(색인 · 공개 사본 ·
  원고 폴더, `_after_save`)이 실패해도 오류로 올리지 않는다 — 부른 쪽이 실패로 알고 같은 것을 다시 기록하면 둘이 된다 (할당량이 찬 2026-12-21 에 겪음)
- `store.memo`: 명령 하나가 도는 동안만 쓰는 기억 (`cli.main` 이 짧은 명령에만 준다 — `_my_dedication` 이 작업 전부를 여러 번 읽지 않게). 전용 대화를 바꾸는 명령은 비울 것
- 커밋 승인 (`Store.request_approval` · `apply_approval`, `gitops.py`): 지문은 `action.fp` = 2 (임시 index 로 HEAD 와 작업 폴더를 한 번에 비교 — 스테이징했는지와 무관. `fp` 가 없는 예전 요청만 `old_fingerprint`).
  `.env` · 키 파일처럼 비밀일 수 있는 새 파일은 diff 에서 빼고(`excluded`) `--files` 로 이름을 적어야 넣는다. push 하면 함께 올라갈 앞선 커밋은 `gitops.unpushed` 로 찾아
  이름은 앞 50개만 `action.ahead` 에, 전체 수는 `ahead_count` 에 적고, 견주는 것은 목록이 아니라 `ahead_from`(요청 때의 `tips` · `base`)에서 닿는 커밋 전부다(`_check_ahead` — 예전 요청만 `ahead` 목록으로). 원격을 가져온 적이 없으면 `ahead_unknown`.
  이 검사는 커밋하기 전에(끊겼다 이어 할 때도) 하고, push 는 브랜치가 아니라 그 커밋 ID 까지만 올린다. 병합 도중이면 `action.merge` 에 합치는 커밋을 적고 부모까지 견준다.
  커밋은 `git commit` 으로 만들고 틀리면 되돌리는 것이 **아니라**, 먼저 만들어 보고 맞을 때만 놓는다 — 되돌리기는 그 사이 다른 브랜치로 바뀌었으면 남의 커밋을 지우고, 사용자의 스테이징을 잃게 했다.
  `gitops.make_commit`(승인받은 트리로, 따로 만든 index 에서 훅을 부르고 `commit-tree` — 훅이 파일이나 제목 · 본문을 바꿨으면 거절, 꼬리말을 더한 것만 됨 `keeps_message`) → `land`(git 과 같은 `index.lock` 을 쥐고 브랜치 · 부모를 다시 본 뒤
  이름을 밝힌 그 브랜치를 앞 커밋일 때만 `update-ref`, index 는 병합이어도 커밋한 파일만 갱신). 브랜치를 옮긴 뒤 index 를 바꾸지 못하고 끊기면 `.git/devtrack-index-<커밋>`(옮기기 직전의 index)이 남고, `settle` 이 push 전에 그때와 같은 파일만 마저 고친다.
  병합 · cherry-pick 중에는 풀지 않은 충돌이나 빠진 병합 변경이 있으면 요청할 때와 커밋할 때 거절한다(`check_merge` — 빠지면 합치는 쪽의 변경이 조용히 되돌려진다). `HEAD` 로 옮기거나 사용자의 index 를 먼저 건드리지 말 것. 그 사이의 중지 신호는 끝난 뒤에 따르고(`_undisturbed`), 잠금은 우리가 쥔 것만 지운다. 하위 모듈은 가리키는 커밋만 견준다(`--submodule=short`, 안이 더러운 것은 뺌).
  적용은 커밋을 만듦 → 그 ID 를 `applying`(부모들 · 브랜치와 함께)에 저장 → 놓기 → push → 기록 순서이고, 도중에 끊겨도 `apply` 를 다시 부르면 그 ID 가 브랜치에 놓였는지(`landed`)만 보고 마무리한다 — 제목 · 내용이 같은 남의 커밋을 우리 것으로 짐작하지 말 것.
  push 는 늘 `<커밋 ID>:refs/heads/<브랜치>` 로만(`gitops.push` — 브랜치 이름으로 올리면 그 사이 쌓인 커밋까지 올라간다), 실패했으면 다시 부를 때 올리기만 한다(`_push_again`). 기록에는 훅까지 거친 실제 메시지를 적고, `--force` 로 다른 것이 커밋되면 무엇이 커밋됐는지 남긴다.
  메시지를 바꾸는 `apply -m` 은 사용자가 결정 코멘트에 `커밋 메시지: …` · `제목: …` · 메시지는 `` `…` `` 처럼 밝혀 적은 글 **전체**와 같을 때만 된다 (`_approved_message` · `_named_messages` — 코멘트에 들어 있기만 한 토막은 거절. 승인받은 본문 · 꼬리말을 그대로 붙이는 것은 됨)
- 설치 점검: `devtrack/doctor.py` (`devtrack doctor`) — 읽기만 하고 고치는 명령을 알려 준다. 항목은 `(상태, 제목, 설명, 고치는 방법)`, ✗ 가 있으면 종료 코드 1. 저장소 밖에 새 설정(훅 · 스킬 · 토큰)을 더하면 여기 점검도 더할 것
- tmux 세션 다시 켜기: `devtrack/tmux.py` (`devtrack tmux` · `save` · `start`) — 메모는 기록 폴더가 아니라 설정 파일 옆 `sessions.txt`(`cli.sessions_path`, 웹에 공개되지 않게). 도는 명령은 `/proc` 의 터미널 앞 묶음(tpgid)으로 찾는다(`foreground` — `bash -c` 껍데기만 아래를 봄).
  이미 도는지는 이 컴퓨터 + 메모의 `노드:` 줄 + 기록에 적힌 컴퓨터(실행기 · 도는 실행)를 ssh 로 `tmux --scan` 해서 본다 — 이름 규칙으로 노드를 짐작해 접속하지 말 것. 원격에서는 `python3` 이 3.7 보다 낮을 수 있어 `sys.executable` 을 먼저 쓴다.
  켤 때의 환경은 빈 환경에서 로그인 셸을 한 번 읽은 것(`login_env`): 부른 쪽 AI 의 환경(세션 ID)이 실행기에 섞이지 않게, `TERM` 은 `screen-256color`(모르는 값이면 로그인 설정의 `tset` 이 'Terminal type?' 을 묻고 멈춤). 세션마다 로그인하게 바꾸지 말 것(로그인 설정이 같은 폴더에 쓰는 파일을 서로 덮었다).
  바로 끝난 세션은 까닭을 보여 주고 창을 닫는다(다시 `start` 하면 켜지게), Ctrl-C 로 멈춘 창은 남긴다. `save` 는 꺼진 것을 `--drop` 없이 지우지 않고, 도는 것이 하나도 없으면 거절한다(재부팅 직후 저장해 메모를 잃지 않게).
  끊긴 실행(`broken_runs`)은 보여 주기만 하고 기록을 바꾸지 않는다 — '감시 끊김' 으로 바꾸고 AI 를 깨우는 것은 `runs.watch_lost`.
  보통의 재부팅은 종료 신호를 먼저 보내므로 실행기가 스스로 '중지됨'(알림 `stopped`)으로 적는다 — 이것도 AI 가 확인할 때까지 끊긴 실행으로 보여 준다(2026-12-29 재부팅에서 겪음). 점검은 `tmux.check`(doctor)
- `devtrack/cli.py` argparse CLI, `devtrack/server.py` 로컬 서버(정적 + POST API), `devtrack/gitops.py` diff/commit/push, `devtrack/demo.py` 예시 데이터
- 담당 AI: 작업의 `agent` (`누구나` = 미정). `Store.inbox(agent=, task=)` 는 그 AI 의 입력만, `update_task(claim=)` 는 시작할 때 담당 확인.
  `devtrack watch` (cli.py) 는 Codex 등 대기 모드가 없는 AI 의 실행기 — 입력마다 `codex exec`/명령을 작업별로 실행
- 실행기의 부품은 `devtrack/runner.py`: `Talk`(AI 한 번 띄우기 — 명령 · 대화 ID · 결과 읽기), `Unfinished`(끝내지 못한 실행, `.agent/watch-unfinished-<AI>.json`), `Reload`, `PidFile`, `stop_on_signals`.
  실패한 실행은 `RETRY_AFTER`(1 · 5 · 15분) 뒤 다시 하고, 다 실패하면 입력을 남긴 채 멈추고 사용자에게 알린다 (모델이 없는 것처럼 다시 해도 같은 실패는 바로, `NO_RETRY`). 끊긴 실행은 다시 켤 때 이어 하며,
  그때 앞 실행이 이미 받은 입력(시작한 새 작업 · ack 한 메시지)도 `Unfinished.items` 가 다시 넣는다. 끝냈는데 ack 를 저장하지 못한 것은 다시 실행하지 않고 표시만 다시 한다(`late`).
  기록 파일을 잠깐 못 읽은 것(OSError)을 '없음' 으로 보고 덮어쓰지 말 것 — `_all` 은 오류를 올리고, 없는 파일(`_absent`)만 빈 것으로 보며, 깨진 파일은 `.bad` 로 옮긴다. 못 읽어서 못 이어 한 것은 다음 차례에 되살린다(`_revive`).
  작업을 못 읽은 것(`TaskMissing.deleted` 가 거짓)도 끝난 것으로 보지 않는다
- 처리 표시(`inbox --ack`): 이 대화가 읽었거나(`_session_seen`) 실행기가 지시문에 넣어 준(`$DEVTRACK_GIVEN` = `inbox_key` 들) 입력만 표시하고, 일하는 사이에 온 것은 남겨 `📬` 로 알린다. 세션 ID 를 주지 않는 AI ·
  터미널의 사람은 예전처럼 보여 준 것 모두. 취소 · 삭제 · 완료 처리 알림(`NOTICE_TYPES`)은 늘 표시된다. 취소된 작업은 ack 뒤에도 `resume` 전까지 기록 명령을 거절한다(`_guard_task`)
- 전용 대화 (오래 걸리는 작업): 작업의 `dedicated` — `{"wanted"}` (사용자가 정함, 맡은 대화 없음) · `{"key", "agent"}` (그 대화가 맡음,
  key = 대화 ID 의 해시 `store.session_key` — 웹에 공개되므로 ID 그대로 두지 않음). 완료되면 끝 (`store.dedication`). `Store.set_dedicated` ·
  `session_dedication`(한 대화 한 작업) · `set_agent`(담당 바꾸기 — 묶임은 풀어 wanted 로). cli: `_inbox_scope` 가 묶인 대화는 그 작업만,
  `_split_by_session` 이 다른 대화의 전용 작업을 알림까지 뺌(`held_for`, `--task` 면 알림은 보임), `_guard_dedicated` 가 양쪽 기록을 거절,
  `start --dedicated` · `_bind_key`, `dedicate` · `assign`, `watch --task`(전용 실행기, 기본 watch 는 전용 작업을 건너뜀). `DEVTRACK_TASK` 가
  그 작업인 실행(watch 가 띄운 AI)은 전용으로 봄. 서버 `api/tasks/<T>/agent`, 웹 `agentChip` · `openAgentTask` · `agentField`(직접 입력) ·
  `dedicatedWaitBox` · `agentListeners`(전용 작업은 그 작업을 기다리는 쪽만), 우편함 `[DevTrack 담당 지정]` · `전용 대화:` 머리말,
  전용 작업 등록 · 담당 지정 답글의 다음 단계 안내 `mailbox.dedicated_hint`. 전용 대화를 여는 명령 · 전용 실행기 명령은
  `store.dedicated_launch` · `dedicated_runner` (cli `_dedicated_how` · 우편함이 씀) ↔ app.js `dedicatedHow` — 담당 AI 별 규칙
  (Codex · Gemini 는 실행기로만, 직접 지은 이름은 `DEVTRACK_AGENT=…`)을 두 쪽 함께 고칠 것
- 우편함 답글은 작업 언어로: `mailbox.TEXT` (ko · en 짝) · `HELP` / `HELP_EN` · `_t(lang, key)`, 작업 언어 `_task_lang`, 작업을 모르면
  `_issue_lang` (새 작업 지시는 제목 · 지시, 아니면 이슈 글). 해석 단계의 거절은 `reason` + `reason_en` → `apply` 가 `DevTrackError(en=)` 로 올리고
  `_err` 가 고름. 받지 못한 파일도 `reason_en`. 대화 이슈 상태에 `lang` 을 적어 작업이 지워진 뒤에도 씀.
  한쪽 문구를 고치면 다른 쪽도 고칠 것
  담당 AI 이름 규칙은 `store.AGENT_NAME_RE` ↔ app.js `AGENT_NAME_RE` 를 함께 고칠 것
- 취소한 작업 재개: `Store.resume_task` (`devtrack resume` · 서버 `api/tasks/<T>/resume` · 웹 `openResumeTask` · 우편함 `재개` 댓글 ·
  `[DevTrack 작업 재개]`) — 상태를 '대기'로, `t["resumed"]`, inbox 새 작업 항목의 `resumed` → `[재개]`. 키가 `task:<T>:resumed:<시각>` 이라
  예전에 본 새 작업과 달라 watch · `inbox --wait` 가 깨어난다 (웹 `seenKey` 도 같은 모양). 우편함은 취소로 닫은 대화 이슈(`closed_for`)를 재개하면 다시 연다
- 취소 · 완료 처리 전달: 작업 기록 명령(`TASK_WORK_CMDS`)이 `.agent/sessions/<세션>.json` 에 세션 ↔ 작업을 적고 (`CLAUDE_CODE_SESSION_ID` ·
  `CODEX_THREAD_ID` — 명령이 된 뒤에, `LONG_CMDS` 만 먼저), `devtrack hook`(PreToolUse)이 그 세션 작업의 미확인 취소 · 삭제 · 사용자 완료 처리(`Store.stop_notice`)를 보면 도구 실행을 막는다.
  훅은 어떤 오류에도 통과(fail-open)해야 한다 — 종료 코드 2 는 AI 의 모든 도구 실행을 막으므로 훅에는 항상 0 으로 끝나는
  `bin/devtrack-hook` 을 건다. 확인 전 기록 명령은 `_guard_task` 가 거절
- 기다리는 AI 표시: `inbox --wait` · `watch` 가 `_Listening` 으로 `.agent/listeners/<kind>-<agent>-<pid>.json` 을 남기고(30초 갱신),
  `Store.listeners()` 가 살아 있는 것만(같은 컴퓨터는 PID, 다른 컴퓨터는 120초) 돌려준다. 서버 `api/agents` → 웹 `waitingBox`.
- 지금 일하는 AI (대시보드 맨 위): `devtrack/live.py` — 실행기 기록의 state `running`(토큰 한도로 쉬면 `paused_until`) + 직접 대화
  (`.agent/sessions` 의 `current` 작업, 그 대화 기록 파일 끝이 차례 중인지 `chat_busy`; `watch` 표시가 있으면 뺌). `Store.write_live` 가 `data/live.json`
  에 적는다: 상태가 바뀔 때 바로(`_Listening.set` · `pause`), 그 밖에는 `LIVE_EVERY`(45초) 가 지났을 때 아무 실행기나 하나만(NFS 부담). 웹에 공개되므로 컴퓨터 이름 · PID 는 넣지 않는다.
  웹 `livePanel` · `workingNow`(카드는 index.json 의 `cards_running`), `LIVE_STALE`(3분)보다 오래되면 '확인할 수 없음'. 서버는 `api/agents` 의 `live`
  `seen_tasks` 는 그 프로세스가 이미 본 새 작업 — 다시 깨어나지 않으므로 '이미 확인함'으로 표시
- 선택표 · 예산: `devtrack/routing.py` + 기본값 `devtrack/routing.json` ← 기록 폴더의 `routing.json` (바꿀 칸만, 모르는 칸 · 잘못된 값은 오류). `aicli.pick(table, …)` · `delegate` 가 부를 때마다 읽음 (`devtrack tiers`).
  `choose`(`--to auto`) · `raise_card`(`--retry --up`, 카드의 `raises`) · `balance`(작업의 `budget` — 웹 `budgetLine` 이 같은 셈, 함께 고칠 것) · `caps`(막기를 켰을 때 CLI 옵션, 카드의 `caps`) · `budget_for`(카드의 기본 예산 — `--verify` 카드는 `budgets` 대신 `verify_budgets`). 막기 검사는 `Store._card_budget` 이 카드를 더하는
  잠금 안에서. 상한에 걸려 멈춘 것은 `aicli._BUDGET_RE` → 오류 `budget_cap` → 카드 `over_budget`. Claude 는 이때 `usage` 가 0 이라 `modelUsage` 를 읽는다. Haiku 5.5 는 입력 10만 토큰을 넘는 호출의 단가가 5배
- 실적표: `devtrack/record.py` (`devtrack route --stats · --rows · --propose T`). 따로 쌓는 파일 없이 카드의 시도 기록에서 그때그때 뽑는다(`rows` — 끝난 시도 하나가 한 줄). 일의 종류는 `routing.KINDS`
  (`delegate --kind` · `cards T C --kind` → 카드의 `kind`, 없으면 `kind_of` 가 짐작), AI 탓이 아닌 실패는 `routing.NOT_AI`(카드에 새 오류를 더하면 여기 드는지 볼 것), 검증 판정은 검증 카드의 시도에 적힌 `of`(시작할 때, `_give_lease`) · `verdict`(끝날 때) 로 찾고, 세지 않는 시도(끊김 · 중지 · 한도)는 앞선 판정을 지우지 않는다
  (시도에 적기 전에 끝난 카드는 다시 돌리기 직전에 `_keep_verdict` 가 카드의 값을 마지막 시도로 옮긴다 — `retry_card` 가 카드를 고치기 전에).
  통과에는 '완료였지만 다시 맡긴 것' 을 넣지 않는다. 제안은 종류 × 등급 안에서 첫 시도끼리만 (`better`: 둘 다 `RECORD_MIN` 건 이상 · 더 쌈 · 통과율이 같거나 높음 — 약하게 하지 말 것). Claude 의 다른 모델끼리는 `claude_input_usd` 의 단가를 곱해 견주고, 한쪽이라도 단가를 모르면 견주지 않는다(`_costs` 가 None — 짝마다 다른 자로 재면 추천이 돌고 돈다).
  적용은 승인 요청의 `routing`(`patch` · 제안이 기댄 값 `base` = `routing.slot`: 그 종류 · 등급의 칸과 견준 Claude 단가) → `apply_approval` → `Store._apply_routing` 만. `base` 는 **제안을 계산한 표**에서 나오고, 등록할 때(잠금 안) · 적용할 때 지금 표와 다르면 거절한다.
  승인됐지만 `record.stale` 인 요청은 새 요청을 막지 않으며, 같은 변경을 뒤에 다시 물었으면 앞 승인은 `--force` 로도 적용되지 않는다(`record.asked` — 마지막 요청의 결정만 유효. 차례는 시각이 아니라 등록할 때 잠금 안에서 매긴 `seq`).
  작업을 지워도 물은 기록(`record.left_behind` — 거절 · 적용한 결정은 그대로, 더는 정하거나 적용할 수 없는 것은 `withdrawn`)은 `.deleted.json` 의 그 항목 `routing` 에 남으므로, `asked` · `next_seq` 에는 `all_tasks()` 가 아니라 `Store.routing_tasks()` 를 넘길 것. 삭제 기록은 폴더를 지우기 **전에** 쓴다.
  되돌리는 방법은 요청이 아니라 **적용할 때** 바로 전의 파일 내용으로 만들어 진행 기록에 남긴다(`record.undo_text` — 요청 뒤에 적힌, 기본값과 같은 칸도 돌려놓게).
  적용은 이전 값(`routing.applying.was`, `record.prior`)을 작업에 저장 → 선택표 쓰기 → `applied` 저장 — 순서를 바꾸지 말 것 (도중에 끊겨도 `apply` 를 다시 부르면 그 값으로 마무리). 바뀌는 곳은 표의 `kinds`(종류 · 등급마다 AI 칸 · `first`)이고 `routing.for_kind` 가 그 종류의 카드에만 덮는다 (모델 · 강도를 직접 정해 등급이 없는 카드는 기본 표 — `cmd_delegate` 의 `plain`)
- AI 간 자문 · 토론: `devtrack/aicli.py` (세 CLI 공통 호출부 — `find_*` · `command` · `parse_*` · `call_many`) + `devtrack/ask.py`
  (질문 틀 `TEXT` ko · en, `read_files`, `split_items` · `summary`) + `Store.add_ask`. 질문은 명령줄에 싣지 않고(`ps`) 표준입력 · `--prompt-file` 로,
  빈 임시 폴더에서 도구를 끄고 부른다. `transient` 만 남은 시간 안에서 1회 재시도, 한도(`limit`) · 시간 초과는 그대로 끝.
  기록은 작업의 `asks` (Q-n) · `asks/Q-n.md` · `.json`(파일 발췌는 이름만), 파일을 실은 자문(`private`)은 발췌 · 답 · 오류 문구를
  공개되지 않는 `.agent/asks/<T>/`(`Q-n.answers.md` · `.json`)에만 두고 공개 기록에는 `ask.public_answers`(상태 · 사용량)만. 전문은 `Store.ask_record`
  로만 읽는다 — 확정된 기록의 `private` 이 폴더를 정하고 `uid` 가 맞아야 한다 (저장에 실패하면 번호가 다시 쓰이므로).
  반박은 `Store.rebut_lease`(`Q-n.rebut` — 같은 컴퓨터는 프로세스가 사는 동안, 다른 컴퓨터는 `REBUT_LEASE` 초 갱신이 없을 때까지)로 예약하고,
  예약 파일은 잠금 아래에서만 바꾸고 갱신은 표마다 다른 `Q-n.rebut.<표>` 에만 적는다 (늦은 갱신이 넘겨받은 예약을 덮지 않게).
  `add_ask(token=)` 이 저장할 때 예약의 주인인지 다시 본다.
  멈출 때는 `terminate` 가 대표가 아니라 프로세스 묶음 전체가 끝났는지 본다. 제한 시간은 CLI 찾기부터 종료 시각(`end`) 하나로 센다
  사용량은 대화 기록이 없으므로 `asks` 에서 `usage.ask_sessions` 로 만들어 `usage.with_asks` 가 대화별 기록에 끼운다 (진행 방식 `ask`).
  CLI 옵션이 바뀌면 `command` · `parse_*` 만 고친다. 요약은 `SUMMARY_LINES`(40줄)를 넘지 않게
- 카드 위임: `devtrack/cards.py` (`devtrack delegate` · `cards`) + `Store.start_card` · `retry_card` · `claim_card` · `finish_card` · `expire_card`. 작업의 `cards`
  (상태 queued · running · done · failed · over_budget · stopped, 시도 `attempts` ↔ 실행 R-n 의 `card`), 공개되는 `tasks/<T>/cards/<C>/`(card.md · result.md ·
  answer.md · files/<번호>.bin). 일꾼이 만든 파일은 원래 이름 · 확장자로 공개하지 말 것 — HTML · SVG 가 DevTrack 과 같은 출처에서 열린다 (R1). 원래 이름은
  `card.files` 의 순서 = 번호, 원본은 비공개 `.agent/cards/<T>/<C>/files`(`cards.files_dir`). 흐름: `start_card`(실행권) → `cards.launch` → `runs.spawn` 의 `Monitor` → 자식 `delegate <T> --worker <C> --lease <ID>`(`cards.work`) →
  `aicli.work`(쓰기 범위별 명령 `worker_command`) → `finish_card`. **등록 · 연결 · 갱신은 지금 실행권을 가졌고 기한이 남은 시도만**(`_valid` · `cards.renew` — 갱신은 `next` 로 먼저 저장하고 앞선 기한 안이었을 때만 `until` 로 확정, 읽는 쪽은 `until` 만) — 이 검사를 건너뛰는 길을 만들지 말 것.
  카드 번호는 잠금 안에서만 정한다 (`_add_card`, `--as-task` 는 `create_task(card=)` 가 작업과 카드를 한 잠금에서).
  저장 순서: `--as-task` 는 카드 → 작업(`_save_card_task`, 실패하면 되돌림), `--retry` 는 새 시도의 기록 → 앞선 결과 파일 지우기(`_fresh_card_dir`, 끊겼으면 `attach_card` 가 다시) — 순서를 바꾸지 말 것.
  실행권 갱신은 잠금 없이 `.agent/cards/<T>/<C>.<실행권>.json` 에(30초), 120초 끊기거나 같은 컴퓨터의 프로세스가 없으면 `cards.sweep` 이 거둬 한 번 다시 돌린다
  (부르는 곳: 기다리는 프로세스의 `_CardsWatch`, 다른 일꾼의 갱신, delegate · cards 명령, Monitor 의 끝). 시도마다 따로인 비공개 폴더
  `.agent/cards/<T>/<C>/<n>/work` 에서 일하고 등록될 때만 보통 파일을 옮긴다. 알림은 `_close_card` 한곳 — 묶음 도중 첫 실패 1번 + 묶음 끝 1번, 카드 실행의
  보통 실행 알림은 `run_update` 가 끈다. 도는 카드가 있는 묶음에 카드를 더하면 알림 상태를 그대로 둔다(`_open_wave`). 중지 · 작업 취소는 Monitor 와
  일꾼(`STOP_CHECK`)이 함께 보고 `finish_card` 가 잠금 안에서 다시 본다(`cards.stop_wanted`). 일꾼 환경의 `DEVTRACK_CARD` 가 있으면 cli 가 기록 명령을 거절한다. `--as-task` 작업은 `card_of`, 끝나면 `edit()` 가 카드를 닫음.
  검증 카드(`delegate --verify C3`, T-0116): 카드의 `verify`(대상) · `of`(본 시도 번호) · `extra`(더한 기준 · 입력) · `note` · `verdict`(pass · mismatch), 결과는 `verdict.md`. 대상에 맞추기는 `Store._aim_verify`
  (맡길 때 · 다시 돌릴 때), 지시서 `verify_text`, 놓아 주기 `_lay_out`(결과 파일 사본 `given/` · worktree 카드는 시도의 `tree` 를 얹은 `repo/`, 끝나면 지움). **만든 쪽의 보고 · 목표 · 이름 · 폴더 경로를 검증자에게
  주는 길을 만들지 말 것** (`check_blind` 는 잠금 안의 최종 입력 목록에, `VERIFY_ENV` 면 cli 가 show · cards 도 거절). 대상 카드의 표시는 저장하지 않고 `cards.verdicts` ↔ app.js `cardRow` 의 `checks` 가 `of` 로 찾는다 — 두 쪽을 함께 고칠 것. 웹 `CARD_VERDICT`.
  만들 때의 입력 표시(시도의 `inputs`, `stamp_inputs`)와 다르면 `inputs_moved` 로 실패. 놓아 준 체크아웃은 `_tidy` 가 그것 하나만 지운다(`git worktree prune` 금지 — 사용자의 다른 worktree 등록을 지운다),
  만들기 전에 시도의 `leftover` · `gitdir`(등록한 저장소 — 지울 때 `--git-dir` 로 정해 상위 폴더의 저장소를 찾지 않게)에 적고 지운 것을 확인해야 뗀다 → 남은 것은 `sweep`(index.json 의 `cards_left`)이 다시. 폴더 안까지 보는 검사(`check_blind(deep=)`)는 느리니 잠금 안에서 부르지 말 것.
  Claude 의 쓰기 범위는 지시뿐이다(이 서버에 bwrap 이 없음 — Codex · Muse 는 자기 샌드박스). 웹 `cardsBoard` · `CARD_STATE` · `CARD_ERROR` (상태 · 까닭을 더하면 함께)
- AI 강점 참고: `docs/ai_strengths.md`(기본값) ← 기록 폴더의 `ai_strengths.md`(사용자가 고친 판, 통째로 대신함). `devtrack strengths`(`cmd_strengths`)가 그 글과 견줄 만큼 쌓인 실적(`record.enough`, 지금 선택표의 모델 · 강도만) · 승인된 `first` · 한도에 걸린 AI 를 함께 보여 줄 뿐, 글을 해석하지 않고 `--to auto`(`routing.choose`)도 이 파일을 보지 않는다.
  평판과 실적 · 경험을 구분해 적고 확인한 날짜와 모델을 남길 것. 일꾼 · 검증자에게는 주지 않는다 (`WORKER_CMDS` 에 넣지 말 것).
- 감독 모드: 작업의 `orchestrate`(true, `create_task(orchestrate=)` — `new --orchestrate` · 서버 · 웹 `orchestrateField` · 우편함 `감독 모드: 켬`). 담당은 정해져 있어야 하고
  Muse 는 안 됨(`store.check_supervisor` ↔ app.js `submitNewTask`). inbox 는 작업마다 한 번 `_orchestrate_line` 을 붙인다 — 새 작업뿐 아니라 카드 묶음 알림 · 메시지 · 결정에도
  (새 대화가 어떤 입력으로 깨어나도 규칙부터 읽게). 규칙 본문은 AGENT_PROTOCOL 의 '감독 모드' 절 하나이고 스킬 `orchestrate` 는 그것을 불러 따르기만 한다 — 두 곳에 적지 말 것.
  이어 가기는 게시판 + 인계 메모: 틀 · `note_handoff_gaps` 에 `카드 계획` 칸(`PLAN_SECTION`)이 더해지고, 카드 · 묶음 자동 기록(meta `card` · `wave`)은 메모 뒤 기록으로 세지 않는다
  (세면 `watch --fresh` 마다 이전 대화를 한 번 더 부른다). 데모 T-0006.
  Codex 감독: `codex exec` 의 샌드박스는 프로세스 번호 공간이 따로라 그 안에서 띄운 일꾼은 실행이 끝날 때 함께 죽고, 바깥 프로세스는 죽은 것으로 보인다. watch 가 `DEVTRACK_PIDNS` 로
  자기 공간을 알려 주고 `runs.sandboxed()` 면 delegate 는 카드를 '대기' 로만 두며(`defer`) `cards.sweep` 은 아무것도 하지 않는다 — 띄우기는 watch 가 입력 하나를 처리한 직후(`--once` 도)와 `_CardsWatch` 가 한다.
  실행기 · 실행권에 `ns` 를 적고 `runs.proc_alive` 가 같은 공간이면 번호로, 그 공간을 품은 곳(`INIT_SPACE` · 기록의 `outer` = 샌드박스를 띄운 실행기의 공간)이면 NSpid 로 보며, 알 수 없으면 None(끊김으로 판단하지 않음).
  `foreign` 인 번호에는 신호를 보내지 않는다. 새 대화 예약(`fresh`)은 `id` 가 있어 실행기가 쓴 예약만 푼다(`set_fresh(only=)`)
- 작업별 AI 모델: `devtrack/models.py` — 작업의 `model` · `effort`, 이름 정리(`normalize_model`), 맞는지(`spec_matches`),
  고를 수 있는 목록(`catalog()` → `index.json` 의 `models`: Claude Code 의 `~/.claude/cache/model-catalog/*-cc.json` + Codex 의 `~/.codex/models_cache.json`, 웹은 `setModelCatalog`)과
  (Claude: `claude_models` 가 `_parse_claude_catalog` 로 `section: main` 만, `min_claude_code_version` 이 설치한 판(`claude_cli_version` — claude 링크의
  `versions/<판>`)보다 새면 뺌, 강도는 `runtime.effort_levels`, 가족 이름 `runtime.family`. 못 읽으면 기본 `CLAUDE_MODELS`. 이름 규칙 · 담당만 정한
  강도는 그 가족들(`claude_families` · `_claude_union`) ↔ util.js `claudeFamilies` · `claudeUnion` — 두 쪽을 함께 고칠 것)
  (그 파일은 여러 버전의 Codex 가 번갈아 덮어쓰고 서버는 버전마다 쓸 수 있는 모델만 준다 — 예전 버전이 덮으면 새 모델이 사라졌다.
  `_newest_codex_list` 가 버전별 목록을 `~/.config/devtrack/codex-models.json` 에 적어 두고 가장 새 버전 것을 씀, `CODEX_SNAPSHOT_DAYS` 지나면 버림.
  index.json 은 저장할 때만 다시 만들어지므로 `Store.refresh_models` 를 기다리는 프로세스(`_ModelsWatch`, 1분, 두 파일의 `catalog_sources`) · `model --list` 가 부름.
  기본 목록 `CODEX_MODELS` ↔ util.js `MODELS.codex` 는 함께 고칠 것)
  모델별 강도(`allowed_efforts` · 웹 `effortsFor`, 저장할 때 `check_effort`),
  지금 세션의 모델 · 강도(`session_model`: `$DEVTRACK_MODEL` > Claude Code · Codex 세션 기록 > `$CLAUDE_EFFORT`).
  `inbox` 는 다른 모델의 작업을 `[다른 모델 지정]` 으로 빼고 `start` 는 거절(`--any-model`), `watch --claude` · `--codex` 는 그 모델로 실행
  (`.agent/watch-sessions-<AI>.json` 으로 같은 작업을 같은 대화로 이어 감 — Claude `--resume`, Codex `exec resume` + `-c` 샌드박스 설정). 웹은 `util.js` 의 `specMatches` 로 기다리는 AI 를
  거른다 — 이름 · 맞는지 규칙은 두 쪽을 함께 고칠 것
- Muse (`watch --muse`, T-0112): `devtrack/muse.py` (명령 · `--json` 이벤트 읽기 · 결과물 폴더 · 프롬프트) + cli `_watch_run_muse`.
  Muse 의 샌드박스는 작업 폴더(`--workspace`) 밖에 쓰지 못하므로(읽기는 됨) 실행기가 시작 · 요약 · 사용량(`Store.add_usage`) · 결과물
  (`<작업 폴더>/.devtrack-out/<T>/`, 링크는 뺌, `notes.md` 는 인계 메모) · 완료 / 확인 요청(답 끝의 `상태:` 줄, `_muse_finish`)을 대신 적는다.
  Muse 가 쓰는 폴더의 경로는 믿지 않는다 — `muse.copy_out` 이 링크를 거절하며 연 파일에서 읽은 것만 `.agent/muse/` 로 복사해 올린다 (경로로 다시 열지 말 것).
  작업 폴더가 기록 · 공개 · 설정 폴더와 겹치면 실행하지 않는다 (`_muse_workspace` — 약화시키지 말 것).
  마무리 전의 실행은 `.agent/muse/<T>.json`(`Store.runner_pending` — 실행 전 파일 상태 · 남긴 파일 · 띄운 Muse · 받은 답)에 남겨 실패 · 끊김 뒤 이어 간다.
  Muse 의 출력은 처음부터 `.agent/muse/<T>.run/` 의 파일로 받고(파이프 아님), 다시 켠 실행기는 이전 Muse 가 아직 돌면(`muse.running` — ps 의 대화 ID)
  기다렸다 그 답을 쓴다 (`_muse_rejoin`). 다른 컴퓨터에서 시작한 실행은 끝났는지 추정하지 않고 기다린다 — 사용자가 확인하고 `watch --forget-run <T>`. 시작 · 결과물 · 인계 메모 · 마무리는 모두 잠금 안에서 `run_stopped(t, mark)` 로 시작 뒤의 취소 · 완료 처리를
  다시 본다 (취소하고 바로 재개해도 예전 실행은 무효). 결과물이 같은 것인지는 파일 이름이 아니라 `source_path` 로 본다.
  대화는 같은 `--session-id` 로 이어 가고(없는 ID 면 빈 대화가 열리므로 `session_exists` 로 확인), 모르는 모델 이름에도 Muse 는 종료 코드 0 으로
  답하므로 실행 전에 목록으로 확인(`_muse_model_ok`) · 실행 뒤 `run.usage` 의 모델과 비교한다. 실패하면 상태를 되돌려 입력이 남는다.
  모델 목록은 `models.muse_models` (Muse 의 목록 파일, 기본 `MUSE_MODELS` ↔ util.js `MODELS.muse`), 환산 비율은 `usage.MUSE_WEIGHTS` 한 곳 (임시).
  리뷰어는 안 됨 (`_norm_review_plan` · 웹 `REVIEWERS`)
- 토큰 한도 자동 재개 (`watch --claude`, T-0074): `_watch_run` 이 claude -p 결과 글을 `_usage_limit` 로 보고(실패면 앞 3줄 · 2000자 이하,
  성공이면 결과 글 자체가 짧은 한도 문구일 때만 — AI 요약 속 '한도' 는 아님) `_limit_until` 이 리셋 시각(`resets 3am (TZ)` · `Dec 8, 3am` ·
  `resets in 2h` · 예전 `…|<epoch>`)을 읽어 `LIMIT_MARGIN` 뒤로, 모르면 `LIMIT_RECHECK` 마다. `_limit_wait` 는 우편함 · 사용자 중지를 보며 기다리고,
  기다리기 전에 `set_runner_session` 을 먼저 적어 껐다 켜도 같은 대화로 이어 간다. 다시 실행은 `_limit_resume_prompt` 로 `--resume`
  (대화 기록이 없으면 처음 입력 그대로). `LIMIT_GIVE_UP` 뒤에는 예전처럼 실패(입력 ack 안 함). 문구 형식은 Claude Code 2.1 의 바이너리에서
  확인한 것 (`You've hit your <5-hour|weekly|…> limit · resets …`) — 형식이 바뀌면 `_LIMIT_HEAD_RE` · `_RESET_AT_RE` 를 고칠 것. `--no-limit-wait` 로 끔
- AI 끼리 리뷰 반복: 개발 작업의 `review_loop`(리뷰어 · 횟수 · 차례별 `history` — diff 결과물 · 트리 · 판정), 리뷰 작업의 `review_of`.
  `Store.review_request` (첫 차례에 리뷰 작업 생성, 다음 차례는 `[AI 메시지]`) · `review_done` (판정 → 개발 AI 에게 `[AI 메시지]`) ·
  `_commit_review_check` (통과한 트리와 같을 때만 커밋 요청, `--skip-review`). AI 메시지는 로그 kind `agent` + `ack: False` → inbox `agent_message`.
  같은 AI · 같은 모델의 리뷰도 되지만 개발한 대화는 못 맡는다: cli `_own_review` (세션 기록 `Store.task_sessions`) 가 inbox 에서 빼고 `_guard_task` 가 거절,
  `--same-session` 은 사용자 허락
- 논문 · 문서 심사 반복: `review_loop.kind == "doc"` (논문 작업 · `--doc`). `devtrack/manuscript.py` 가 원고를 떠 둠 (LaTeX `\input` · `.bib` ·
  Word → Markdown · PDF → pdftotext) → `Store._doc_review_request` 가 심사 작업(`docreview`)에 원고 · 지난 심사 이후 diff · 답변서를 붙이고
  차례마다 `.snapshots/round<n>.json` 을 남김. 판정은 `DOC_VERDICTS` (게재 가능이면 통과, `rework` = 게재 불가 → `rejected`), 커밋은 막지 않음.
  `\includegraphics` 그림은 `manuscript.find_graphic`(LaTeX 순서, 심사는 확장자 무관)으로 찾아 `_attach_figures` 가 심사 작업에 붙인다
  (결과물의 `figure` = 원고 폴더 기준 이름, 바뀐 그림은 새 버전, 지문 `digest` 에 그림 포함 — 그림이 없으면 예전 지문 그대로).
  심사 · 답변 기록: `review_done` 이 그 차례의 항목을 `review_rounds[].findings` 로 떠 두고, 답변서는 `response_sections` 가 항목 ID 제목
  (`## R1` · `**R1**`)으로 나눈다 (지난 차례의 열린 항목에 답이 없으면 `review-request` 거절). `_save_review_record` 가 논문 작업의
  `review_response_record.md` 결과물(`review_record`, `review_loop.record`)을 판정 · 답변서마다 새 버전으로 고친다
- 논문 원고 폴더: `tasks/<T>/paper/` (`Store.paper_folder`) — 최신 `.tex` · `.bib` 결과물 + 원고가 부르는 그림(같은 이름 결과물, 이 작업 > 연결된 작업)을
  LaTeX 가 찾는 폴더에. 원고 · 그림 결과물이 바뀌면 `_mark_paper` → `_save` 에서 그 작업과 연결된 논문 작업을 다시 만든다(`_refresh_papers`).
  DevTrack 이 관리하는 폴더라 없는 파일은 지우고, 공개 폴더도 `_mirror_paper` 로 맞춘다. `devtrack paper <T>` 는 다시 만들기 · 빠진 그림 확인
- diff 범위: `gitops.capture_changes` 가 빌드 결과물(CMake 빌드 폴더 · CMakeFiles · 오브젝트 · 실행 파일 등)을 빼고 `paths` · `excluded` 를 돌려준다.
  커밋(`commit_and_push(paths=)`)도 그 파일만. `snapshot_tree` 는 임시 index 로 트리를 만들어 차례 사이 diff · 리뷰 후 변경 확인에 쓴다 (사용자 index 는 건드리지 않음)
- 웹 비밀번호: `devtrack/access.py` (`devtrack password`) — 기록 폴더 `.auth.json`(salt · 반복 · 열쇠의 SHA-1, 비밀번호 · 열쇠는 저장 안 함),
  공개 폴더 `auth.json`(비밀번호 없으면 `password: false`) · `data/.htaccess`(Apache `Require expr` 가 쿠키 `devtrack_key` 의 sha1 확인 —
  OLCF users.nccs.gov 에서 동작 확인, `Header` · `Expires` 와 달리 `Require` 는 허용됨).
  `Store.sync_access` · `publish` 가 맞추고 (publish 는 기록 폴더에 설정이 없어도 공개 폴더에 걸린 보호를 풀지 않고 `access.site_auth` —
  auth.json 의 salt · 반복 + data/.htaccess 의 확인값 — 로 기록 폴더에 옮겨 적는다 `adopt_site_password`, 반쪽만 남았으면 멈춤, 푸는 것은 `password --off` 뿐), `server.py` 가 같은 쿠키로 `data/` · `api/` 를 막는다(망가진 설정이면 닫힘). 웹 `lock.js` 가 PBKDF2(WebCrypto)로
  열쇠를 만들어 쿠키(https · localhost 는 `SameSite=None; Secure` — sandbox iframe 의 HTML 결과물이 옆 파일을 부를 때 필요)에 둔다.
  열쇠 계산(`derive_key` ↔ `deriveKey`, NFC)은 두 쪽을 함께 고칠 것. 쿠키 없이 data/ 가 열리면 '보호가 동작하지 않음' 경고
- 새 대화로 넘기기: `devtrack watch --fresh <T>` (`--off`) — 작업의 `fresh` 표시(`Store.set_fresh`). `_watch_run` 이 표시를 보면
  이전 실행기 대화를 이어 가지 않는다: `store.note_handoff_gaps`(메모 없음 · 메모 뒤 AI 기록 — 사용자 · 다른 AI 메시지와 meta `runner`·`fresh`·
  `note_version` 은 뺌 · `HANDOFF_SECTIONS` 칸이 빔)가 있으면 먼저 `_watch_handoff` 가 이전 대화에 `_handoff_prompt`(메모만 정리, ack 안 함)를
  보낸 뒤, `_watch_prompt(fresh=True)` 로 새 대화를 열고 새 대화가 기록되면 `_fresh_done` 이 표시를 푼다 (직접 적은 명령은 `DEVTRACK_FRESH=1`).
  정리할 이전 대화가 없거나(VS Code 에서 하던 작업 · 기록이 지워짐 · 직접 적은 명령) 정리 뒤에도 빠진 게 있으면 `_fresh_prompt` 가
  `_watch_prompt(gaps=)` 로 새 대화에 메모부터 채우게 한다. '메모 뒤 기록' 은 `Store._after_note` (메모 저장 기록 다음 — 같은 초에 남긴 기록도 셈)
  `_watch_log` 는 meta `runner` 를 붙인다. 대시보드 '최근 활동' 은 작업마다 index.json 요약의 `last_activity` 하나 — `_routine_log`
  (실행기의 info 기록 · 인계 메모 저장 · 연관 결과물 묶음)를 건너뛴 마지막 기록이므로, 실행기가 사용자에게 알릴 일은 warning · error 로 남길 것. 서버 `api/tasks/<T>/fresh` {on}, 웹 `freshRow`(인계 메모 칸 — 작업 화면 · 작업 하나를 고른 분야 화면의 `noteCard(t, {fold})`) · `freshMini`(목록 화면의 작업 카드 `taskCard({fresh})` ·
  논문 카드 — index.json 의 `fresh`) · `actFresh`, 우편함 `새 대화` · `fresh`
  낱말(`WORD_CMD_RE` — 뒤에 글이 있으면 새 대화로 처리할 메시지) · `[DevTrack 새 대화]` 붙여 넣기. 메시지와 함께: 정적 웹 보내기 창의 체크박스 →
  메시지 끝 문단 `FRESH_TRAILER`(app.js ↔ mailbox.py 같은 첫머리, 우편함이 표시를 먼저 남기고 메시지를 넣음), 실시간 메시지 칸의 체크박스 →
  `api/tasks/<T>/comments` 의 `fresh`
- 토큰 사용량: `devtrack/usage.py` (`devtrack usage`) — 대화 ↔ 작업은 `.agent/sessions` · `watch-sessions-*` (`--scan` 은 모든 대화 기록),
  Claude Code 기록(`message.id` 로 한 번만, 서브에이전트 `<대화>/subagents/`) · Codex rollout(누적 `token_count` 가 바뀐 것)을 읽어
  호출마다 작업 명령(`TASK_WORK_CMDS`, heredoc 본문 · 다른 `--data` 는 뺌)이 가리킨 작업으로 나눈다. 진행 방식 `chat` · `wait`(`inbox --wait`) ·
  `watch`(watch 가 띄운 대화 · `_watch_prompt` 첫 줄). 환산 비율 `CLAUDE_WEIGHTS` · `CODEX_WEIGHTS`. `--save` 는 `Store.save_usage` 가
  작업의 `usage` 에 대화 키(`session_key`, ID 는 공개 안 함)별로 — 기록이 지워진 대화는 예전 값 유지(`usage.merge`), `updated_at` 은 그대로.
  웹 `usageCard` (진행 방식 이름 `USAGE_MODE` · `USAGE_ENTRY` 는 `usage.MODE_LABELS` · `ENTRY_LABELS` 와 함께 고칠 것)
- `devtrack/latex.py` LaTeX 컴파일 · 로그 분석 (`Store.record_build` 로 기록)
- `devtrack/pdf.py` Markdown → PDF (web/vendor 렌더러 + 헤드리스 Chrome 인쇄, `review --pdf` · `devtrack pdf`)
- `devtrack/docx.py` Word(.docx) → Markdown (zipfile + ElementTree). `.docx` 결과물을 올리면 `preview`(웹 미리보기)를 만들고, `devtrack text` 가 쓴다
- 문서 리뷰(`docreview`): 원본은 결과물 분류 `source`, 리뷰 결과는 코드 리뷰와 같은 `t["review"]` 에 `doc` · `checks` · `strengths`, 항목의 `location` · `quote` · `suggestion`.
  `verdict` 는 `DOC_VERDICTS`. 웹 `viewDocReview` · `docReviewPanel`, 코드 리뷰 화면(`viewReviews`)은 문서 리뷰 화면과 같은 틀(분야 머리말 · 통계 · 작업 목록 · 작업 카드 · 리포트 탭)로 `codeReviewTasks()` = 코드 리뷰 작업 + 코드 리뷰 리포트가 있는 작업 (`codeReviews()` 가 문서 리뷰 · 논문 작업의 리포트를 뺌)
- 인계 메모: `tasks/<T>/notes.md` (`Store.set_note` · `read_note` · `note_template`, 작업의 `note` = 쓴 때 · 쓴 사람 · 글자 수 · 판, 바로 전 판 `notes.prev.md`).
  `devtrack note` 보기 · 쓰기(`-` 표준입력) · `--template` · `--clear`, `show --brief` 는 상태 · 주요 결과물 · 메모만 (다른 작업이 먼저 읽는 것),
  `start` · inbox 새 작업 · `watch` 안내가 관련 작업의 메모를 가리키고, `request` · `done` 은 메모가 없거나 `NOTE_STALE` 건 넘게 지나면 알린다.
  웹 `noteCard`(개요, 실시간은 **고치기** → `api/tasks/<T>/note`, 고치는 글은 `state.noteEdit` 로 다시 그려도 남음)
- GitHub 이슈 우편함: `devtrack/mailbox.py` (`devtrack mailbox`) — 정적 웹 보내기 창의 'GitHub 이슈로 보내기'(app.js `ghIssueBlock`, 정적 모드 ·
  `index.json` 의 `mailbox` 가 있을 때만)가 붙여 넣기 메시지를 본문으로 새 이슈 주소를 연다 (7000자 넘으면 본문은 클립보드, `devtrack-paste-here`).
  안드로이드는 브라우저 설정에 따라 github.com 링크가 앱으로 안 넘어가므로 **GitHub 앱으로 보내기**(`ghAppUrl` — `intent://…;package=com.github.android;S.browser_fallback_url=<웹 주소>`) · **웹으로 보내기** 둘을 둔다.
  `watch` · `inbox --wait` 의 `on_tick` 이 `Poller` 로 `.agent/mailbox-state.json` 의 시각을 보고 한 프로세스만 확인 → `parse_issue` · `parse_comment`
  (붙여 넣기 메시지 `[DevTrack …]` · 제목 `T-0041 …` · `이름: 값` 머리말 · 라벨) → `apply` 가 서버 POST 와 같은 Store 호출. **본인 계정의 글만**,
  GitHub 의 이슈 · 댓글 목록 API 는 늦게 반영될 때가 있다(2026-12-02: 새 이슈가 1시간 반 넘게 목록에 없음, 번호로는 보임) — `_missed_issues` 가
  빠진 번호(`GAP_WINDOW`) · 다음 번호(`PROBE_MAX`, 404 까지)를 `GET issues/<번호>` 로 직접 보고, 댓글은 `LIST_LAG` 만큼 겹쳐 읽는다(ID 로 중복 거름).
  가짜 GitHub 서버로 시험할 때 `issues/<번호>` 도 흉내 낼 것.
  삭제는 거절, 새 작업 이슈 = 그 작업의 대화(댓글 → 메시지 · `승인 A-1` …, 승인 요청 🔔, 끝나면 닫음). 우리 답글은 `BOT_MARK` 로 건너뜀(토큰이 사용자 것).
  설정은 기록 폴더 `.mailbox.json`(저장소 · 계정), 토큰은 `~/.config/devtrack/github-token`(0600) · `$DEVTRACK_GITHUB_TOKEN` — 기록 폴더에 두지 말 것.
  웹의 붙여 넣기 메시지 형식을 바꾸면 `mailbox._paste` 도 함께 고칠 것.
  지시 하나는 한 번만 기록한다(`_record`): 이미 기록했는지 확인 → 작업에 기록 → 처리했다고 저장(`_save`) → 답글. 지시마다 고유 이름(`mail` — `저장소/issue/N` · `저장소/comment/ID`, 폴더의 파일은 하나하나 `저장소/file/<경로>@<sha>#<몇 번째>`)을
  기록과 **같은 저장**에 적고, 기록하기 전에 **언제나** 그 이름이 있는지 본다(`Store.mail_done` · `mailed_files`, 잠금 안에서 한 번 더 — `MailRecorded`). '하던 것' 표시를 따로 두지 말 것(다른 지시가 먼저 처리되면 덮였다), 글이 같은지로 짐작하지 말 것(같은 글을 두 번 보내면 하나가 사라졌다).
  폴더의 파일을 본 표시(`seen`)는 작업에 저장한 **뒤에만** 고친다. 작업을 잠깐 못 읽은 것은 `_unread` 로 가려 다음 확인에서 다시 한다(`UNREAD_WAIT`). 기록하는 방식이 바뀌면 `PROTOCOL` 을 올릴 것 — 예전 판의 실행기가 하나라도 켜져 있으면 새 판은 나서지 않고(`_left_to_older` — 오래 확인하지 않아도 대신하지 말 것, 돌아와 두 번 기록한다) 다 꺼지면 이어받는다. 새 작업은 읽지 못한 작업이 하나라도 있으면 만들지 않고 미룬다(`MailUnsure` · 상태 `waiting`, `UNREAD_WAIT` 뒤에는 망가진 것으로 보고 만듦). 순서를 바꾸거나 저장을 끝으로 미루지 말 것
  (할당량이 찬 2026-12-21 에 같은 메시지가 30초마다 다시 기록됐다). 보내지 못한 답글 · 닫기는 `unsent` 에 두고 `RESEND_FOR` 동안 다시, 못 받은 파일은 `FOLDER_TRIES` 번. 글 하나의 뜻밖의 오류가 우편함 전체를 멈추지 않는다
  보낸 파일: GitHub 끌어다 놓기 첨부(user-attachments)는 비공개 저장소에서 토큰으로 못 받는다(직접 · `body_html` 모두 404 · 서명 없음 확인).
  그래서 정적 웹 새 작업 · 메시지 창의 **파일 올리기**(`ghFolderId` → `https://github.com/<저장소>/upload/<브랜치>/inbox/<날짜>-<무작위>`)로 우편함 저장소에
  올리고 이슈 본문에 `<!-- devtrack-files: 폴더 -->`(`FOLDER_RE`, 웹 `data-marks`)를 남긴다. `fetch_folder`(Contents API 목록 · raw)가 받아
  `create_task(sent=)` · `add_user_comment(sent=)` 가 기록과 한 저장에서(`Store._take_sent` — 분류 `source`, `sent`, 같은 이름은 새 버전) 올린다. 상태 `folders` 가 새 작업 폴더(표시 없으면 `inbox/issue-<번호>`)는 작업이 끝날 때까지,
  메시지 폴더는 `FOLDER_WAIT` 동안 지켜보고(`_watch_folders` — 브랜치 머리 `branch_head` 가 바뀔 때만 폴더를 봄), 새 파일은 그 작업에 메시지(`meta.attachments`)로.
  글 속 저장소 파일 링크(`…/blob/<브랜치>/<경로>` · raw)도 `fetch_files` 가 받아 `📎 F-n` 으로 바꾼다 (새 작업은 같은 저장에서 지시를 고침 — `sent_files`).
  inbox 항목의 `attachments` · cli `_sent_lines` 가 파일 경로와 `devtrack text` 를 보여 준다. 토큰 권한 Contents: Read (`can_read_files`, 설정 `files` · `branch`,
  `index.json` 의 `mailbox.files` · `branch` — 웹은 `files` 가 false 면 버튼을 숨김)
- 마크다운 리포트 안의 그림 · 링크: 결과물은 `artifacts/F-<n>_<이름>` 으로 저장되므로 `![](fig.png)` 같은 상대 경로는 그대로면 깨진다.
  `renderMarkdown(…, { resolveFile })` (viewers.js `linkLocalFiles`) 가 app.js `resolveFile` 로 같은 이름의 결과물(index.json `filename` = 올릴 때 이름,
  없던 기록은 `_safe_name` 과 같은 `safeName`)에 잇는다 — 이름 정리 규칙은 두 쪽을 함께 고칠 것. `devtrack pdf` 는 `<base>` 를 원본 .md 폴더로 둔다
- 결과물 묶음: 결과물의 `parent` (같은 작업의 다른 결과물 ID, 한 단계만) — 연관 결과물(그림 · 표 · 스크립트 · PDF 판)은 목록에 따로 두지 않고
  묶은 결과물 화면 아래에 (웹 `topArts` · `kidCount` · `kidBadge` · `groupNav`, 화면 `viewArtifact` 의 **연관 결과물**). 전체 목록 · 작업의 결과물 탭 ·
  분야별 '리포트 · 기타' 목록은 묶은 결과물만, 종류 필터 · 그림 모음은 연관 결과물도(`↳ F-3`). `Store.add_artifact(parent=, group=)` → `_place`:
  리포트(`_REF_DOC_EXT` · 같은 이름 PDF 는 `_TWIN_DOC_EXT`)가 가리키는 파일(`file_refs` — md 링크 · 그림 · `` `이름` `` · HTML src/href ·
  LaTeX `\includegraphics` · `\input` · `.bib`)이면 자동으로 묶음 (같은 분류 `GROUP_CATEGORIES` 끼리, 빌드 · 원고 그림 · 보낸 파일 제외,
  사용자가 뺀 것 `ungrouped` · `--no-group` 은 다시 묶지 않음). 자기 파일을 부르는 문서(`_hub` — 올린 결과물이 아니라 글이 부르는 이름 `_file_like` 로 봐서
  올린 순서와 무관)는 다른 문서 아래로 가지 않고, 원고가 `\input` 하는 장(`_doc_includes`)만 예외 (`_adopt` 가 장의 자동 묶음도 원고로 올림).
  연관 결과물의 `grouped` = auto · manual — `group --auto --redo` 는 auto 만 풀고 다시 계산 (표시가 없던 예전 것은 `_auto_kids` 가 기록의 meta.group 으로 판단).
  cli `artifact --with` · `--parent` · `--no-group`, `group` (`--release` · `--auto` · `--all` · `--redo`)
- 결과물에 대한 메시지: 결과물 화면 맨 아래 `feedbackBox(t, …, { artifact })` → `add_user_comment(artifact=)` 가 로그 `ref` · `meta.artifact`(보낼 때 버전)로 남긴다.
  결과물은 새 버전도 같은 ID 라 `ref` 로 그 결과물의 요청 · 버전 기록(`artifactThread`)이 이어지고, inbox 항목에는 `_comment_artifact` 가 지금 파일과
  새 버전으로 올리는 명령(`artifact --replace` · `review`)을 붙인다. 사용자 메시지의 `ack` 는 웹에 'AI 확인함 / 확인 전' 으로 표시
- 문서 시각화: `integrations/claude-skills/visualize-doc/SKILL.md` (WilsonWukz/visual-architect 를 고친 것, MIT — `LICENSE-visual-architect.txt`).
  결과물 분류 `visual` (`artifact --visual`) → 웹 `visualPanel`(작업 개요의 **시각화** 칸) · `catBadge`, 메시지 칸의 **시각화 요청**
  (`VISUAL_TYPES` 작업만, `fillVisualRequest`). inbox 는 그 작업들의 시각화 요청 문구(`cli.VISUAL_RE`)에 `_skill_hints` 로 스킬을 가리킨다 —
  작업 유형 목록은 두 쪽(`cli.VISUAL_TYPES` · app.js `VISUAL_TYPES`)을 함께 고칠 것. `Store.task_documents` (`devtrack doc`) 가 읽을 문서를 찾고,
  `devtrack/svgcheck.py` (`devtrack svgcheck`) 가 SVG 안전(실행 코드 · 외부 주소) · 모양(넘치거나 겹친 글자 · 캔버스 밖)을 보고 `--png` 로 그린다.
  `Store.add_artifact` 는 안전하지 않은 SVG 를 거절한다 (웹에서 새 탭으로 직접 열릴 수 있음). 데모 T-0010 의 시각화는 `devtrack/demo_assets/visualize/`
- 과학 글쓰기 스킬: `integrations/claude-skills/` 의 `write-paper` · `make-slides` · `make-poster` (K-Dense scientific-agent-skills, MIT —
  각 폴더 `LICENSE-k-dense.txt`). 외부 연결(이미지 생성 API · 문헌 검색 · arXiv) · 원작자 논문 인용 지시 · pip 의존은 뺐다 — 다시 가져올 때도 넣지 말 것.
  `review-doc` 과 저널 심사위원 지시(`store._doc_review_instruction`)에는 K-Dense peer-review 의 심사 기준을 더했다.
  inbox 의 스킬 안내는 `cli._skill_hints` (시각화 `VISUAL_RE` + `SKILL_HINTS`, 메시지는 메시지 글만, 요청하는 말 `_ASK_RE` 가 있을 때만)
- PowerPoint: `devtrack/pptx.py` (`devtrack pptx`) — 설명 JSON(`EXAMPLE_SLIDES` · `EXAMPLE_POSTER`)의 레이아웃(title · section · bullets · figure ·
  figure-bullets · two-figures · table · statement · free · poster)을 EMU 로 계산해 zipfile + XML 문자열로 pptx 를 쓰고(제목 자리표시자 · 발표자 노트 ·
  SVG 는 svgBlip + PNG 대체 — 같은 이름 .png > Chrome > 투명 그림), 같은 계산으로 HTML 미리보기 → Chrome 으로 PDF · PNG.
  글자 넘침 · 작은 글자 · 그림 해상도 · 포스터 단 채움은 `_check` 가 어림한다 (`svgcheck.text_width`). 결과물 종류 `pptx` → 웹 `viewers.js` 가 같은 이름의
  PDF 결과물을 미리보기로 붙인다 (app.js `mountArtifact` 의 `previewPdf`). `Store.task_figures` (`devtrack doc --figures`) 는 작업 · 연결된 작업의 그림.
  데모 T-0005 의 발표 자료 · 포스터는 `write_pptx(svg_fallback=False)` 로 Chrome 없이 만든다.
  메뉴 **발표 자료** · **포스터** (`#/slides` · `#/posters`, app.js `viewDecks`) 는 pptx 결과물을 `pptx.poster`(`Store._pptx_meta` · `pptx_info` —
  한 장이고 긴 변 `POSTER_MIN_MM` 이상)로 나누고 같은 이름 PDF 를 미리보기로, **시각화** (`#/visuals`, `viewVisuals`) 는 분류 visual 을 작업별로.
  새로 만들기는 `newHref` 가 새 작업 지시에 `?title=` · `?instruction=` (스킬 호출)을 채운다.
  작업 유형 `slides` · `poster` · `visual` (분야 `SECTION_OF_TYPE` — 결과물이 아직 없는 그 유형의 작업도 목록에). 유형별 스킬은
  `store.TYPE_SKILLS` 와 app.js `TYPE_SKILL` (두 쪽을 함께 고칠 것): inbox 의 새 작업과 `FOLLOWUP_TYPES` 메시지에 `→ 유형 …: /스킬`,
  새 작업 지시 폼의 유형 아래 안내 · 지시 틀(`TYPE_TEMPLATE`), 정적 모드 지시문의 마지막 안내 문단(우편함 `strip_trailer` 가 뗌).
  유형 이름은 우편함이 이름으로도 찾으므로 겹치지 않게 (데이터 가시화 `visualization` = 시각화, 문서 시각화 `visual`)
- 코드 리뷰: `Store.set_review`(검토 항목 R1… 은 같은 ID 끼리 합침) · 승인 요청의 `choices`/`selected`(웹 체크박스 선택). `integrations/claude-skills/` 는 이를 쓰는 `/review-pr` · `/review-doc` 스킬 (사용자가 `~/.claude/skills` 로 복사해 설치)
- 교차 리뷰 (T-0130): 절차는 AGENT_PROTOCOL 의 '교차 리뷰' 절 하나(`devtrack rules dual-review`) — 스킬 `review-pr` 의 `dual` 과 inbox 안내(`cli.DUAL_RE`, 코드 리뷰 유형만)는 그곳을 가리키기만 한다. 리뷰 · 확인은 보통 카드(`delegate`), 반박은 `ask` 이고
  새로 있는 것은 기록뿐: 항목의 `found` · `checks` · `split`, 리뷰의 `reviewers` (`store._norm_cross`). `_check_cross` 가 스스로 확인한 것 · 틀림인데 열린 것을 거절하고, `split` 은 코멘트 선택에서 미리 체크하지 않는다. 판정 이름 `CROSS_VERDICTS` ↔ util.js `CROSS_VERDICT`. 웹 `crossLine` · `crossSummary` (데모 T-0004).
- 외부 스킬: `integrations/claude-skills/` 의 `prove-fix` · `surgical-check` · `adversarial-review` · `deep-read` 는 claude-skills(MIT)를 DevTrack 에 맞게 다시 쓴 것 —
  출처 · 원저작자 · 라이선스 원문은 `NOTICE.md` (지울 수 없음). 고칠 때도 지킬 것: 직접 커밋 · 푸시 · `git stash`/`reset` 금지(커밋은 `request --commit`),
  diff · 리뷰는 바뀐 소스만, 리포트는 저장소 밖(`mktemp -d`)에 써서 결과물로(리포트는 PDF 도), 결과는 한국어. 스킬 안의 devtrack 명령을 바꾸면 임시 데이터로 돌려 볼 것
- 자동 갱신: `poll`(10초 · 탭으로 돌아올 때)이 바뀐 화면을 `render({auto})` 로 다시 그린다. 입력 중(`isBusy` — 입력 칸 포커스 · 누르는 중 ·
  `api` 쓰기 중 · 승인 선택지 · 새 작업 폼)이면 `deferRender` 로 미루고 입력 칸에서 나오면 `applyPending`. 써 두기만 한 글은 같은 화면이면
  `saveDrafts` 로 남기고 탭을 옮겨도 `state.drafts`(새 작업 폼은 sessionStorage)에 남으므로, 보낸 뒤에는 칸을 비우고 다시 그릴 것. 결과물 주소는 `artifactUrl` 이 `?v=<버전>` 을 붙인다 (새 버전도 같은 파일 이름)
  폴링은 한 번에 하나(`poll` → `pollOnce`)이고 정적 웹의 `index.json` 은 `cache: 'no-cache'` 로 다시 확인만 한다(`?_=` 를 붙이면 매번 통째로 받는다). 바뀐 작업은 `state.tasks` 에서 지우지 않고 `state.stale` 에 적어
  `loadTask` 가 다시 받는다(실패하면 표시를 남겨 다음 폴링에서 다시 — 화면이 쓰는 작업은 `state.used`, 겹친 요청은 `loads` 로 하나만). 초안 칸의 이름은 작업 · 결과물마다 다르게(`feedbackId`) — 지우면 글을 쓰는 동안 버튼이 말없이 안 들었다. 새로 만든 마크업이 지금과 같으면(<time> 글자는 무시) DOM 을 바꾸지 않는다 (읽던 자리 · iframe 유지)
- `web/js/app.js` 라우팅 · 폴링(10초) · 알림 · 모든 화면, `web/js/viewers.js` 결과물 뷰어, `web/js/latex.js` LaTeX → 문서 미리보기, `web/js/util.js` 템플릿/아이콘/라벨,
  `web/js/i18n.js` 화면 틀 한/영 전환(`L()`, 라벨 표는 `translated()`, `index.html` 은 `data-i18n`)

## 확인 방법
```bash
python3 tests/run.py                  # 시험 전부 (1–2분). 묶음만: tests/run.py cards watch · 시나리오만: python3 tests/test_cards.py ok worktree
bin/devtrack --data demo-data demo --force && bin/devtrack --data demo-data serve   # http://localhost:8765
```
- 시험 묶음(`tests/test_<이름>.py`): `store` 저장 · 결과물 · 실패 되돌리기, `approve` 승인 · 커밋 · 리뷰 반복, `watch` 실행기 · 재시도 · 한도 · 새 대화, `runs` 실행 감시 · Slurm, `cards` · `verify` · `orch` 카드 · 검증 · 감독,
  `mailbox` 가짜 GitHub, `server` 로컬 서버 · 비밀번호, `cmd` 명령 · inbox · 작업 언어, `web` 가짜 DOM 으로 app.js (node 가 없으면 건너뜀), `doctor` 점검, `tmux` 세션 메모 · 다시 켜기(tmux 가 없으면 건너뜀), `ask` · `muse` · `route` · `budget` · `record` · `strengths` · `dual`.
  시험마다 임시 폴더와 가짜 AI(`fake_*.py`)를 쓰고, 부른 쪽의 `DEVTRACK_*` · `CLAUDE*` 환경은 `tests/isolate.py` 가 떼어 낸다(새 시험 파일도 가장 먼저 `import isolate` — 빠뜨리면 실제 기록에 시험 작업이 섞인다). 아래 목록은 손으로 볼 것과 시험을 더할 때 볼 경우들이다.
- Python 코드를 바꾸면 실행 중인 `serve` 를 재시작해야 반영된다 (웹 파일은 새로고침만).
- 화면 변경 후: 주요 경로(`#/`, `#/tasks`, `#/task/T-0006/approvals`, `#/code`, `#/reviews`, `#/task/T-0004`, `#/papers`, `#/docreview`, `#/analysis`, `#/brainstorm`, `#/artifacts`, `#/activity`, `#/new`, `#/guide`)를 라이트/다크, 390px 폭에서 확인하고 콘솔 오류가 없는지 본다.
  화면은 처음 열면 영어다 (`i18n.js` — 고른 적이 없으면 en). 문구를 바꿨으면 영어 화면과 한국어 화면(상단 `한`)을 모두 보고,
  EN 표에 빠진 문구가 없는지 확인한다.
- 정적 모드 확인: `bin/devtrack --data demo-data publish --to /tmp/x/devtrack` 후 `python3 -m http.server` 로 열기.
- CLI 변경 후: 임시 git 저장소로 `new → request --commit → decide → apply` 흐름을 돌려 본다.
- 담당 AI · watch 변경 후: 임시 데이터에 담당이 다른 작업을 만들고 `--as Codex inbox` · `start` 를 확인, 가짜 AI 스크립트로
  `devtrack watch --agent Codex --once -- ./fake.sh` 를 돌려 본다 (실제 codex 호출은 필요할 때만).
- 훅 변경 후: 임시 데이터에서 `DEVTRACK_SESSION=s1 devtrack start` → 사용자 취소(`Store.cancel_task(author=USER)`) →
  `echo '{"session_id":"s1","tool_input":{"command":"ls"}}' | devtrack hook` 이 deny, devtrack 단독 명령은 통과하는지 본다
  (실제 Claude 는 `claude -p --settings <훅 설정>` 으로 필요할 때만).
- 모델 지정 변경 후: 임시 데이터에 모델을 정한 작업을 만들고 `DEVTRACK_MODEL=… DEVTRACK_EFFORT=… devtrack inbox` · `start` 를 확인,
  가짜 claude 스크립트(`DEVTRACK_CLAUDE=…`, `CLAUDE_CONFIG_DIR=…`)로 `watch --claude --once` 의 `--model` · `--effort`,
  `--session-id` → 다음 입력 `--resume` 을 본다. Codex 는 가짜 codex(`DEVTRACK_CODEX=…`, `CODEX_HOME=…` 에 rollout 파일,
  `--json` 출력에 `thread.started`)로 `exec --json` → 다음 입력 `exec resume <ID>` + `-c` 샌드박스 설정, 실패 시 새 대화를 본다
  (실제 claude · codex 호출은 필요할 때만).
  Muse 는 가짜 muse(`DEVTRACK_MUSE=…`, `XDG_DATA_HOME=…` 에 `muse/sessions/<연>/<월>/<일>/<ID>/`)가 `run.usage` · `run.terminal.completed` 이벤트를 내게 해
  완료 · 이어 감(같은 `--session-id`) · 결과물 / 링크 파일(안 올림) · 저장소 파일 수정(diff + 확인 요청) · `상태: 확인 필요` · 상태 줄 없음 ·
  실패 뒤 다시 켜면 처리(실패한 실행이 남긴 파일 · diff 포함) · 목록에 없는 모델 · 다른 모델이 답함(확인 요청) · 실행 중 / 끝나는 순간 취소 ·
  취소하고 바로 재개 · 완료 뒤 질문(전용 실행기도) · 답을 읽기 직전 / 마무리 도중 끊김(다시 부르지 않음) · 실행기만 kill -9(남은 Muse 의 답을 씀) ·
  지정 모델과 다른 모델이 섞임(확인 요청) · 작업 폴더와 기록 폴더 · 실행기 자리(`runner_paths`, 링크여도)가 겹침(거절) · 다른 컴퓨터의 실행(기다림 · `--forget-run`) · 완료 전 메시지는 안 실행 · 결과물 폴더를 밖으로 가는 링크로 바꿔치기(안 올림)를 본다. 실제 muse 는 `XDG_CONFIG_HOME` 을 바꾸면 로그인 정보를 못 찾는다.
  토큰 한도 자동 재개는 가짜 claude 가 첫 호출에 `{"is_error": true, "result": "You've hit your 5-hour limit · resets <조금 전 시각>"}` · exit 1 을 내게 하고
  `cli.LIMIT_MIN_WAIT` 등을 줄인 채 `watch --claude --once` → 기다림 · 같은 세션 `--resume` + 재개 프롬프트, 대화 기록 없는 한도(처음 입력 그대로),
  연달아 두 번, 성공 종료지만 결과 글이 한도 문구, `--no-limit-wait`(예전 실패), `LIMIT_GIVE_UP` 초과, 기다리는 중 사용자 취소,
  기다리는 중 Ctrl+C → 다시 켜면 같은 대화로 이어 가는지 본다.
- 리뷰 반복 · diff 범위 변경 후: 임시 git 저장소에 CMake 빌드 폴더(`build/CMakeCache.txt` · `CMakeFiles/` · 실행 파일)와 소스 변경을 만들고
  `new --review-by Codex` → `--as Claude review-request` → `--as Codex review --findings` · `review-done --verdict changes` → `--as Claude inbox` 의 `[AI 메시지]` →
  수정 후 2차 → 통과 → `request --commit` (리뷰 전 · 통과 후 변경은 거절) → `apply` 의 커밋에 소스만 들어가는지 본다.
  가짜 AI 두 개를 `watch --agent Claude -- dev.sh` · `watch --agent Codex -- rev.sh` 로 켜 두면 반복이 저절로 도는지 볼 수 있다.
  논문 심사는 임시 폴더에 `\input` 이 있는 LaTeX 원고를 두고 `new -t paper --review-by Codex --review-doc main.tex` → `review-request` →
  `review --findings` · `review-done --verdict major` → 원고 수정 → `--response` 없이 거절 · 함께 2차 → `지난 심사 이후 바뀐 부분` diff 를 본다.
  그림: `\graphicspath{{figures/}}` 와 PNG 그림을 두고 1차에 `그림: …` 결과물이 붙는지, 그림 하나만 고친 2차가 받아지고 메시지에 그 이름이 나오는지,
  아무것도 안 바꾼 3차는 거절되는지 본다. 원고 폴더는 논문 작업에 그림 · `.tex` 를 올리고(연결된 분석 작업의 그림 포함) `devtrack paper` 의
  `확장자를 빼야 할 그림` · `그림 결과물이 없는 그림`, 연결 해제 · 다시 공개 뒤 빠진 그림이 지워지는지 본다.
  심사 · 답변 기록: `severity: question` 이 섞인 항목으로 1차 판정 → 한 항목이 빠진 답변서는 거절 · `**R2.**` 로 더하면 2차 → accept 판정
  메시지에 `-a <기록 ID>` 가 나오는지, 기록의 표(답변 수 · 해결 수)와 항목별 저자 답변을 본다. 데모 T-0005 의 기록도 확인.
  같은 AI 리뷰는 `DEVTRACK_SESSION=s1` 로 개발 · 요청한 뒤 s1 의 inbox (`[다른 대화가 리뷰]`) · `start` 거절 · `inbox --wait` 안 깨어남, s2 는 처리되는지 본다.
- 기록 위치 변경 후: `XDG_CONFIG_HOME=<임시>` 로 실제 `~/.config` 를 건드리지 않고 `config data` · `config publish` →
  환경 변수 없이 `new` 가 그곳에 쓰고 공개 폴더로 반영되는지, 훅(`bin/devtrack-hook`)이 그곳의 취소를 보는지, `$DEVTRACK_DATA` 가 다르면
  `config` 가 경고하는지, `--data` 로 연 폴더에서는 공개 · 경고가 꺼지는지 본다.
- 웹 비밀번호 변경 후: 임시 데이터에 `echo '<비밀번호>' | devtrack --data <임시> password --stdin` → `serve` 에서 curl 로 쿠키 없이 403 ·
  `access.derive_key` 로 만든 쿠키로 200 · POST 403, 웹은 잠금 화면 → 틀린 비밀번호 · 맞는 비밀번호 → 다시 열 때 안 묻는지 · **잠그기**.
  `publish --to` 한 폴더를 `python3 -m http.server`(.htaccess 무시)로 열면 경고가 나오는지. 실제 Apache 는 `~/www` 아래 임시 폴더에 데모를 공개해 보고 지운다.
- 인계 메모 변경 후: 임시 데이터에서 `note --template` → `note <T> -` (표준입력) → `show --brief` · `show` → `--related` 로 만든 대기 작업의 inbox 안내 ·
  `start` 안내 → 메모 없이 `request` · `done` 의 `💡`, 기록 15건 뒤 오래된 메모 알림 → `serve` 의 `api/tasks/<T>/note` 로 사용자가 고친 뒤 AI 가 쓰면 경고 ·
  `notes.prev.md` → `--clear`. 웹은 실시간에서 고치기 → 저장, 정적 화면은 보기만 (390px · 영어 포함).
- GitHub 우편함 변경 후: 가짜 GitHub 서버(`$DEVTRACK_GITHUB_API`, `/user` · `/repos/o/r` · issues · comments · labels · reactions 흉내)와
  `XDG_CONFIG_HOME=<임시>` 로 `echo <토큰> | devtrack --data <임시> mailbox o/r --stdin` → 손으로 쓴 이슈 · 붙여 넣기 형식 · `T-0001 메시지` ·
  `T-0001 A-1 승인` · 삭제(거절) · 다른 계정(건너뜀) · 대화 이슈 댓글(메시지 · `승인 A-1` · `완료`) → `mailbox --check` 와 답글 · 닫힘을 본다.
  웹은 `publish --to` 한 정적 폴더에서 보내기 창의 버튼이 연 주소를 그대로 가짜 서버에 이슈로 넣어 폼 값이 그대로 돌아오는지(왕복), 긴 지시의
  붙여 넣을 자리, 실시간(`serve`)에는 버튼이 없는지 본다. `inbox --wait` 두 개를 함께 켜 이슈가 한 번만 들어오는지도.
  파일 올리기 폴더: 가짜 서버에 폴더 목록(JSON) · raw · `branches/<브랜치>` 머리(파일을 올릴 때마다 바뀜)와 호출 수를 두고, 먼저 올린 폴더 + 표시 있는 새 작업 이슈 →
  나중에 올린 파일(메시지) → 그대로면 폴더를 안 봄 → 같은 이름 다시 올림(새 버전) → 표시 없는 이슈(`inbox/issue-N`, 첫 답글의 올리기 링크) → 메시지 이슈 폴더의
  기한 지남 · 작업 완료 뒤 그만 봄 → 권한 없는 토큰(버튼 · 링크 숨김)을 본다. 웹은 보내기 창의 두 버튼 주소 · 이슈 본문의 폴더 표시(긴 본문일 때도)를 본다.
  보낸 파일: 가짜 서버에 `contents/<경로>?ref=`(raw) 응답과 Contents 권한이 없는 토큰(403)을 두고, 새 작업 이슈에 Word · 슬래시 브랜치 파일 ·
  끌어다 놓기 첨부 · 없는 파일 · 다른 사이트 링크, 붙여 넣기 형식 끝의 링크, 대화 이슈 댓글의 raw 주소, `T-0041 완료` 에 붙인 링크(받지 않음),
  너무 큰 파일(`ATTACH_MAX` 를 낮춰서) → 지시의 `📎 F-n` · 답글 · `--as Claude inbox` 의 `→ 보낸 파일` 줄 · `devtrack text` · 웹 '보낸 파일' 표시를 본다.
- 문서 시각화 변경 후: 임시 데이터의 데모 T-0010 에 시각화 요청 메시지 → `inbox` 의 `→ 문서 시각화 요청` → `devtrack doc T-0010` →
  일부러 글자가 넘치고 겹친 SVG · `<script>` 가 든 SVG 로 `svgcheck --png` (경고 · 오류 · 미리보기) → `artifact --visual` 거절 확인 →
  실제 도식 2개 · 요약 md 를 올려 `#/task/T-0010` 의 **시각화** 칸, `#/artifact/T-0010/<md>` 의 그림, 390px · 다크, 정적 모드(`publish --to`)를 본다.
  논문 · 문서 리뷰 작업에만 **시각화 요청** 버튼이 있는지(코드 작업은 없음)도.
- PowerPoint(`pptx.py`) 변경 후: `devtrack pptx --example slides` · `poster` 를 임시 폴더에 저장하고 그림(PNG · SVG)을 두어 `--pdf --png` →
  경고(넘침 · 해상도 · 단 채움)와 PNG 를 보고, 패키지 점검(모든 XML 파트 파싱 · 관계 대상 존재 · Content_Types 등록)과 `qlmanage -t` 렌더를 확인.
  `DEVTRACK_CHROME=/없음` 으로 SVG 대체 그림 경고, 데모 T-0005 의 pptx 두 개, 웹 `#/artifact/T-0005/<pptx>` 의 미리보기 PDF. 실제 PowerPoint 로도 한 번 열어 본다.
- 과학 글쓰기 스킬 · inbox 안내 변경 후: 임시 데이터에 "발표 자료 만들어 주세요" · "A0 포스터" · "4장 초안 다시 써 주세요" · "슬라이드 잘 봤어요"(안내 없음)
  메시지와 그런 지시의 새 작업을 넣어 `inbox --all-agents` 의 `→ … 요청` 줄을 본다. 스킬 파일에 외부 주소 · 원작자 인용 지시가 다시 들어오지 않았는지 grep.
- 자문 · 토론(`aicli.py` · `ask.py`) 변경 후: 가짜 claude · codex · muse(`DEVTRACK_CLAUDE` · `DEVTRACK_CODEX` · `DEVTRACK_MUSE`, 받은 명령 · 표준입력 ·
  프롬프트를 파일에 적음)로 성공 · 첫 번만 일시적 실패(두 번 부름) · 계속 실패 · 없는 모델 · 한도(한 번만 부름) · 빈 답 · 깨진 출력 · SIGTERM 을
  무시하는 자식이 있는 멈춤(`--timeout 10` → exit 3, 프로세스가 안 남음) · 답을 내고 끝나지 않음(답은 살림) · 부른 쪽 SIGTERM,
  `council` 의 동시 호출 · 40줄 이내 · 한쪽 실패 · `--round 2`(고른 번호만, 두 번째는 거절), 질문이 명령줄에 없는지, 발췌가 `asks/` 에 없는지,
  발췌를 옮긴 답 · 오류가 공개 기록(`asks/` · task.json · index.json · 공개 폴더)에 없는지, 대표만 먼저 끝나고 자식이 남는 경우, 동시 반박(하나만 부름), 저장 실패 뒤 같은 번호의 다른 토론,
  `usage --save` 뒤에도 자문 사용량이 남는지, 영어 작업 문구를 본다. 실제 CLI 는 `--tier small` 로 한 번씩만
- 카드 위임(`cards.py`) 변경 후: 가짜 CLI 와 `DEVTRACK_CARD_BEAT` · `DEVTRACK_CARD_LEASE` · `DEVTRACK_RUN_POLL` 을 줄인 값으로 성공 · 실패 · 미완 · 예산 초과 · 시간 초과 ·
  일꾼 `kill -9`(한 번 다시, 두 번째는 실패) · 만료 뒤 늦은 등록(버림 — 아직 거두기 전에도) · 실행기만 `kill -9` 뒤 중지 · 일꾼 시작 실패 · 도는 묶음에 카드 추가(첫 실패 알림 유지) · HTML 결과 파일(`.bin` · 내려받기) · `--as-task` · `--retry` 중 저장 오류 · 갱신을 쓴 직후 멈춘 일꾼 · 여러 프로세스의 동시 `sweep`(재시도 하나) · 동시 4번째 / 13번째 카드 거절 · 일꾼의 `delegate` 거절 ·
  묶음 알림 횟수 · `--retry` · `--stop` · 작업 취소 · 삭제 · `worktree`(원본 그대로) · `--as-task` 완료 / 취소 · 영어 작업을 본다.
  검증 카드는 틀린 값을 내고 완료라고 하는 일꾼 → 다시 계산해 견주는 검증자(불일치 · 지시서와 작업 폴더에 만든 쪽 보고가 없음) → 대상 `--retry`(판정 빠짐) → 검증 `--retry`(통과), 근거 없는 통과 · 확인 못 함 · 판정 줄 없음(실패),
  worktree 대상(`repo/` 에 변경, 끝나면 · 일꾼 kill -9 뒤에도 `git worktree list` 에 안 남음), 보고를 `--inputs` 로(링크여도 거절), 검증 중 대상 `--retry` 거절을 본다. 실제 CLI 는 `--tier small` 로 하나씩,
  `watch --claude --once` 가 띄운 감독 대화가 `[실행 알림]` 으로 깨어나는지. 웹은 데모 T-0006 의 **카드 게시판** (결과 펼치기 · 390px · 다크 · 영어 · 정적)
- 강점 참고(`strengths`) 변경 후: 임시 데이터에서 기본값 · 기록 폴더의 고친 판 · 빈 파일 · 파일 없음(`--to auto` 안내), 같은 칸 5건부터 실적 줄(예전 모델은 빠짐), 승인된 `first` · 한도 줄, `DEVTRACK_CARD` 에서 거절, 파일이 있어도 없어도 `--to auto` 의 선택이 같은지 본다
- 감독 모드 변경 후: 임시 데이터에서 `new --orchestrate`(누구나 · Muse 는 거절) → inbox · `start` · `show --brief` 의 `감독 모드` 줄, 카드 묶음 알림만 있는 inbox 에도 그 줄,
  웹 붙여 넣기 지시문 ↔ `mailbox.parse_issue` 왕복, 가짜 claude 의 `watch --claude` 로 맡김 → 메모 → `watch --fresh` → 묶음 알림이 이전 대화를 거치지 않고 새 대화를 여는지.
  실제 AI 로는 작은 연습 작업 하나만 (계획 → 카드 → 새 대화 → 통합 → 보고)
- 선택표 · 예산(`routing.py`) 변경 후: 가짜 CLI 로 표를 고치면 `delegate` · `ask` 의 모델이 바뀌는지, 잘못된 표는 부르기 전에 오류, `--up` 세 번(등급 위 → 다른 AI → 거절) · 한도 실패(바로 다른 AI),
  `--to auto` 의 순서, `budget` 의 기록만 · `--enforce`(거절되면 카드가 그대로) · CLI 상한 옵션, `usage <작업>` 의 카드별, 웹 게시판의 예산 줄(데모 T-0006)을 본다
- tmux 다시 켜기(`tmux.py`) 변경 후: 시험은 `DEVTRACK_TMUX_SOCKET` 의 따로 켠 서버만 쓴다. 실제로는 `devtrack tmux` · `devtrack tmux start -n` 을 두 노드에서 돌려 도는 세션이 모두 '그대로' 인지 본다 (읽기만)
- 실행 감시(`runs.py`) 변경 후: 임시 데이터에서 `DEVTRACK_RUN_POLL=0.2` 로 줄이고 `--every 0.05 --stall 0.1` 같은 짧은 값으로
  성공(`--progress`) · 실패 · 출력 없이 쉬는 명령(멈춤 의심 → 다시 움직임 → 문제 닫힘, `runs --wait` exit 4 → 0) · `--no-wait` + `inbox --wait` 깨어남 ·
  `runs --stop` · 사용자 취소(명령 종료, 알림 없음) · 실행기 `kill -9` 뒤 `runs`(감시 끊김) · `--pid` · `--fg --watch` · 영어 작업 문구,
  가짜 `squeue` · `sacct` · `scontrol` · `scancel` 을 PATH 앞에 두고 `--slurm`(대기열 → RUNNING → 멈춤 의심 → COMPLETED, 중지 → scancel),
  `serve` 의 `api/tasks/<T>/runs/<R>/stop` 을 본다. 웹은 데모 T-0006(실행 중) · T-0003(실패) · T-0008(끝남)의 **실행** 칸 (390px · 다크 · 정적)
- 새 대화(`watch --fresh`) 변경 후: 가짜 claude(`DEVTRACK_CLAUDE`, 받은 `--resume` · `--session-id` 와 프롬프트 종류를 파일에 적고, 메모 정리
  프롬프트면 `devtrack note <T> -`)로 첫 입력 → 다음 입력(이어 감) → `--fresh`(메모 없음) → 메모 정리 차례(이전 대화) + 새 대화(새 ID, 표시 풀림) →
  메모가 최신이면 바로 새 대화 → `--off` 면 이어 감 → 메모 뒤 AI 기록 + 메모를 못 고친 경우 경고 + 새 대화 프롬프트에 메모 채우기 지시,
  실행기 대화 없이 AI 기록만 있는 작업(VS Code 에서 하던 것)도 채우기 지시, 이전 대화가 고친 경우엔 지시 없음. 가짜 codex(`exec resume` · `thread.started`) ·
  `-- 명령`(`DEVTRACK_FRESH`) 도. 서버 `api/tasks/<T>/fresh` (끝난 작업 거절), 우편함 `T-0001 새 대화` · 대화 이슈 `새 대화` 댓글 · 붙여 넣기,
  웹 인계 메모 칸의 단추 · 예약 표시 · 취소 (정적은 메시지 · 명령, 390px · 다크 · 영어)
- 토큰 사용량(`usage.py`) 변경 후: `CLAUDE_CONFIG_DIR` · `CODEX_HOME` 을 임시 폴더로 두고 가짜 대화 기록을 만든다 — 대기 모드 대화 하나가
  규칙 읽기 → `inbox --wait` → 작업 A start · done → 쉬었다 깨어나 문맥 전체를 다시 쓰고 작업 B (A 의 heredoc 속 예시 · `--data /다른곳` 명령은 무시),
  서브에이전트 기록(`<대화>/subagents/`), watch 가 띄운 대화(`watch-sessions-*`), 같은 누적값을 두 번 알린 Codex rollout, `.agent/sessions` 에 없는 예전 대화
  (`--scan` 으로만) · 다른 기록 폴더 대화(빠져야 함). `usage` · `usage A B` · `--scan` · `--since` · `--type` · `--json` 과 나뉜 호출 수 · 캐시 다시 쓰기,
  `--save` 뒤 task.json 의 `usage`(대화 ID 없음, `updated_at` 그대로) · 기록이 없는 대화의 예전 값 유지를 본다. 실제 기록은 `devtrack usage` 를 읽기만.
  웹은 데모 T-0005 의 **AI 토큰 사용량** 칸 (390px · 다크 · 영어)
- 기다리는 AI 표시 변경 후: 데모 데이터에 담당별 대기 작업을 만들고 `inbox --wait` · `watch --agent Codex -- ./fake.sh` 를
  백그라운드로 켠 채 `api/agents` 와 대기 작업 화면(기다리는 중 / 없음 / 이미 확인함)을 보고, 끈 뒤 다음 폴링에 바뀌는지 본다.
