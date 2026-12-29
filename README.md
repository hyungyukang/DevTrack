# DevTrack — AI collaboration hub

**English** · [한국어](README.ko.md)

DevTrack is a web dashboard for the work that AI agents such as Claude and Codex do for you: code development, code review,
papers and LaTeX, document review, data analysis, visualization, AI model development and brainstorming.
You see each task's **progress, issues and artifacts**, get **notified when something needs your approval** (approve,
request changes or reject), and can give new instructions from the web. After you approve a code change, the agent commits and
pushes it to the target repository.

![The DevTrack dashboard showing the demo data in the English UI](docs/images/dashboard.png)

1. **New task** — give an AI agent a task from the web (you can also just ask it in the chat).
2. **Work areas** — tasks grouped by kind: code development, code review, paper writing, slides, posters, document review, visualizer, data analysis, brainstorming.
3. **At a glance** — how many tasks are in progress, waiting for your approval, have open issues, or are done.
4. **Needs attention** — what the agents are asking you: commit and push, check a result, choose which review comments to post, pick an idea.
   **Review** opens the diff or report so you can approve, request changes or reject.
5. **Recent activity** — what the agents recorded, newest first.
6. **Top bar** — `Live · local server` means your clicks on the web are saved directly. Next to it: refresh, **한** (switch to Korean), dark mode, and the bell with the number of pending approvals.

<sub>The demo data from [Quick start](#quick-start-see-the-example-locally). Task titles and records are written by the agents — in Korean here, because the demo tasks were given in Korean; an English instruction gets English records.</sub>

```text
 User ── instruction ──▶ AI agent (Claude, Codex)
   ▲                         │ records with the devtrack CLI
   │                         ▼   (steps · issues · artifacts · approval requests)
   │                 data/  (JSON per task + artifact files)
   │                         │
   └── web dashboard ◀───────┘   notification → approve / request changes / reject
            │
            └─ approved ─▶ agent runs devtrack apply ─▶ git commit + push
```

> New here? → **[DevTrack Guide (step-by-step manual)](web/guide.en.md)** — also under **Guide** at the bottom left of the dashboard.
> The dashboard opens in English. Click **한** at the top right to switch to Korean; the browser remembers your choice.
> The CLI's messages and the agent rules ([docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md)) are in Korean, and the rules ask agents
> to write their records and reports in Korean. Korean guide: [web/guide.md](web/guide.md).

## Tasks that build on each other

Real work rarely fits in one task, so DevTrack makes it easy to link tasks. Link a task when you create it (pick one or more in the **Related tasks**
field on **New task** or type their numbers, or `devtrack new … --related T-ID …`) or later with `devtrack link T-0008 T-0005`. Linked tasks appear on each
other's pages, so you and the agents can follow the thread and build on earlier results. The agent rules also ask agents to link
the follow-up tasks they create, such as an analysis made for a paper.

In the demo data, for example:

- **Data analysis → paper:** the analysis `T-0008` is linked to the paper `T-0005`. It is listed under **Linked data analysis** on
  the Paper writing page, and the LaTeX preview of the manuscript finds its figures by file name.
  **New analysis for this paper** starts the next analysis already linked.
- **Analysis → brainstorming → new task:** `T-0009` turns that analysis into follow-up research ideas (I1, I2…). Tick the ones to
  pursue, and **New task from these ideas** creates a task linked to the brainstorming.
- **Paper → document review:** `T-0010` reviews the manuscript before submission. It is linked to the paper, so the review and the
  writing stay side by side.

## The right model for each task

Each task can name the AI model and effort that should handle it: say **Opus 5.5 · Extra high** for a hard port and **Sonnet 5.5**
for a quick cleanup. Set it in the **Model** and **Effort** fields on **New task**, or with `devtrack new … --model claude-opus-5-5 --effort xhigh`.
Change it later from the task page or with `devtrack model T-0006 sonnet-5.5`.
The list holds the Claude models and the Codex models this computer's Codex has fetched, and each model offers only the effort levels it
takes (`devtrack model --list` shows them). Any other model name can be typed in.

- **The runner keeps to it:** `devtrack watch --claude` (or `--codex`) starts the AI with each task's own model and effort every time it runs
  that task. Later messages and decisions on the task continue the same conversation, for Claude and Codex alike.
- **A chat in wait mode skips the tasks that are not its own:** a running chat can't switch its own model, so it leaves tasks set to
  another model or effort alone, and the task page says why and what to do. The demo task `T-0006` is set to Opus 5.5 · Extra high.

## AIs that review each other

A code task can be set to get a review from another AI when the work is done: Claude develops, Codex reviews, or the other way round.
Choose the reviewer under **Get a review** on **New task** (or `devtrack new … --review-by Codex --review-rounds 3`).

1. When the work is done, the developing AI runs `devtrack review-request`. DevTrack makes a review task holding the diff of the changed code
   and gives it to the reviewer.
2. The reviewer records findings R1, R2… and a verdict with `devtrack review-done`. The result reaches the developing AI as an `[AI 메시지]` (AI message).
3. If changes are requested, the developer fixes them and asks again. Later rounds also carry the diff since the last review, and the reviewer
   continues the same conversation, so it checks its earlier findings.
4. Once the review passes, the developer asks for commit approval. **You still approve every commit.** If the rounds run out first, the AI asks you to decide.

Some rules are enforced. A task set to get a review cannot ask for commit approval before the review passes, or after the code changes again.
The same AI, even the same model, can review: the review always runs in a new conversation, not the one that wrote the code
(one `devtrack watch --claude` runs each task in its own conversation). **Diffs hold only changed code:** CMake build folders, `CMakeFiles/`, object files,
libraries and executables are left out of review diffs and commits even when `.gitignore` misses them, and the request lists what was left out.
With both AIs running (`devtrack watch --claude` and `devtrack watch --codex`), the loop goes on by itself.
In the demo, `T-0006` (Claude) passed review in round 2 by Codex in `T-0012`.

**Papers get a journal review the same way.** For a paper task, the reviewer acts as a referee for the target journal
(`--review-doc paper/main.tex --review-venue "J. Fluid Mech."`). The verdict is accept, minor revision, major revision or reject.
Each round carries the manuscript (LaTeX with its `\input` files, `.bib` and the figures it loads, Word, PDF or Markdown). From round 2 on it also carries
the changes since the last review and the author's response to reviewers. The response answers every open item by its ID
(`## R1 — …`), or the request is refused. DevTrack gathers the referee's questions and requests and the author's answers, round
by round, into a **review & response record** on the paper task. The author attaches it when reporting the result. In the demo,
`T-0005` went from major revision to minor revision in `T-0013`.

Each paper task also keeps a **manuscript folder** in the records, `tasks/<T-ID>/paper/`: the latest `.tex` and `.bib` under their
own names, plus the figures the manuscript loads, gathered into `figures/` from figure artifacts of the same name. You can compile it
as is or upload it to Overleaf, and it moves with the records to another computer. `devtrack paper T-ID` shows missing figures.

## What is in this repository

| Component | Description |
|---|---|
| `bin/devtrack` | CLI for the agents. Python 3.7+ standard library only (nothing to install) |
| `web/` | The dashboard. Static HTML/JS with no build step, so it can be hosted as is |
| `devtrack serve` | Local web server. Approvals, feedback and new tasks from the web are saved directly |
| `devtrack publish` | Publishes the dashboard and the data to a static directory (e.g. a web server's public folder) |
| `devtrack password` | Puts a password on the web. Only browsers that entered it can read the records (Apache `.htaccess` and `devtrack serve` enforce it) |
| `devtrack mailbox` | Uses the issues of a private GitHub repository as a mailbox: instructions, messages and approvals sent from the static web as issues are recorded by the waiting `watch` · wait mode. Links to files uploaded to that repository come along as the task's sent files |
| `devtrack doctor` | Checks the setup and what is running (storage, permissions, published pages, runners, mailbox, hooks, skills). Read-only; it tells you how to fix each item |
| `devtrack tmux` | Starts every tmux session (such as `devtrack watch`) again after a login node restarts: `save` writes down what is running, `start` starts whatever is not running on any node and lists the `devtrack run` jobs that were cut off (Linux) |
| `devtrack config` | Shows or sets the records folder and the publish folder. `devtrack config data <dir>` keeps every terminal and program writing to the same place |
| `devtrack pptx` | Builds an editable PowerPoint (slides or a poster) from a JSON spec with the standard library, checks text overflow, and renders a preview PDF/PNG — used by `/make-slides` and `/make-poster` |
| `devtrack doc` · `devtrack svgcheck` | Path of the document a task is about · check an SVG diagram (unsafe code, overflowing or overlapping text) with a PNG preview — used by `/visualize-doc` |
| `docs/AGENT_PROTOCOL.md` | The rules agents follow when recording, and the text to put in CLAUDE.md (Korean) |
| `docs/AGENT_QUICK.md` | The short rules agents read first (`devtrack rules`, Korean) |
| `templates/review_report.md` · `templates/doc_review_report.md` | Report forms for code review and document review, readable by non-specialists |
| `integrations/claude-skills/` | Claude Code skills that record in DevTrack (`/review-pr`, `/review-doc`, `/visualize-doc`, `/write-paper`, `/make-slides`, `/make-poster`, and `/prove-fix`, `/surgical-check`, `/adversarial-review`, `/deep-read` adapted from [claude-skills](https://github.com/alirezarezvani/claude-skills), MIT) |

## Quick start (see the example locally)

```bash
bin/devtrack --data demo-data demo        # create 13 example tasks (including a real git repository)
bin/devtrack --data demo-data serve --open
# → http://localhost:8765
```

The example includes a commit request awaiting approval (with a real diff), a PR review report (md/pdf), a blocked
training task, a LaTeX paper draft, analysis notebooks, document reviews, an AI-to-AI code review (`T-0006` → `T-0012`), a journal review
of the paper (`T-0005` → `T-0013`) and more. Approve the commit request of `T-0006` on
the web, then run the following to make a real commit:

```bash
bin/devtrack --data demo-data inbox             # see the approval decision
bin/devtrack --data demo-data apply T-0006 A-1  # commit (the demo repository has no remote, so no push)
```

To use it from anywhere, link it into your PATH: `ln -s "$PWD/bin/devtrack" ~/bin/devtrack`

## The dashboard

- **Dashboard** — what an AI is working on right now, dedicated conversations that are on, counts of in progress / awaiting approval / open issues / done, the items that need attention, cards for tasks in progress, recent activity
- **Task details** — instruction, current step and progress, plan checklist, progress log timeline, issues, artifacts, approval requests.
  At the top right: **Mark as done** (moves an unfinished task to done, with an optional note) · **Cancel task** (a cancelled task can be restarted with **Resume task**) · **Delete**.
  The assigned AI and the model and effort set for the task (click either to change). The assigned AI can be a name you type (e.g. `Claude-long`),
  and a long task can be put in a **dedicated conversation** — one conversation works on it alone while other conversations keep the other tasks.
  With **supervisor mode** on in a new task, the assigned AI splits large work into cards for Claude, Codex and Muse and merges the results (`devtrack new --orchestrate`).
  A task set to get a review has an **AI review** / **AI journal review** box: each round's verdict, open findings, the reviewed changes (and for papers the response and the review & response record).
  For a task not started yet, it shows whether the assigned AI is waiting for web instructions right now (wait mode · `devtrack watch`) and, if not, how to wake it (local server mode)
- **Approvals** — open the commit diff or the report, then **Approve / Request changes / Reject** with a comment
- **Code development** — a card per code development task (type `code`) with the target repository · branch and what the agent is working on, the commits made (commit · push records after approval, with GitHub links), code · diff artifacts. The `Awaiting approval` filter shows only tasks that need your check
- **Code review** — **Review at a glance** (PR info, verdict, plain-language summary, remaining items by severity, findings R1, R2… with plain explanations and links to the GitHub location),
  a viewer for the review report (Markdown · PDF), **ticking the findings to comment on and proceeding**, approval of the draft comments before they are posted, and feedback on the review.
  The Claude Code `/review-pr` skill: [integrations/claude-skills](integrations/claude-skills/README.md)
- **Paper writing** — a card per paper (type `paper`): manuscript outline (plan), **compiled PDF** (latest build · warnings · failure alerts), manuscript files, figures, linked data analyses, open issues. All paper artifacts (PDF · manuscript · figures · tables/data) in one place.
  Skills: `/write-paper` drafts and revises tied to an evidence ledger (missing facts stay `[[MISSING]]`), `/make-slides` and `/make-poster` build editable PowerPoint talks and posters (A0…) from the paper's figures and numbers with `devtrack pptx` — no external service, no image-generation AI
- **LaTeX document view** — shows a `.tex` artifact as a readable document instead of code: section headings · equations (KaTeX) · tables · lists · footnotes, numbered `\cite`/`\ref`/`\eqref` links, and for `\includegraphics` the figure uploaded under the same name (in the same task or a linked analysis task). `Source` switches back to the code. It is a preview: numbering and layout can differ from the real PDF
- **Slides · Posters · Visualizer** — gather the PowerPoint decks, posters (one large slide) and visual summaries (category `visual`) of all tasks:
  a list on the left, the preview PDF or the diagrams and summary report on the right, PowerPoint download, and **New slides / New poster / New visualization**
  that open New task with the skill call filled in. They are also task types (`slides`, `poster`, `visual`), and each type is handled with its skill
  (paper → `/write-paper`, slides → `/make-slides`, poster → `/make-poster`, visual → `/visualize-doc`, docreview → `/review-doc`, review → `/review-pr`)
- **Document review** — review tasks (type `docreview`) for papers, reports and proposals (PDF · Word · LaTeX). For the selected task: **Review at a glance** (verdict · one-line conclusion, document summary, rating per area, strengths, the parts to improve or fix R1… with location and **original → suggested revision**), the review report (PDF) and the original document. Word originals get a preview of their text and tables (standard library only). On New task you enter the document path, kind and purpose.
  **Ask for a visualization** in the message box of a paper or document-review task: the `/visualize-doc` skill posts a structured summary and 1–3 diagrams that Claude draws as SVG (the document never goes to an outside image service), shown in the task's **Visualization** box
- **Data analysis** — data analysis and visualization tasks (types `analysis`, `visualization`) with a figure gallery, data · notebooks · reports. The `For paper` filter shows only analyses linked to a paper task
- **Brainstorming** — brainstorming tasks (type `brainstorm`). For the selected task: topic and plan, the idea notes the AI wrote, **ticking the ideas to pursue** (`request --choices "I1=…"`), the ideas picked so far, feedback, and a new task from the picked ideas (shown as a linked task)
- **Artifacts** — Markdown, PDF, images/SVG, diff, code/LaTeX (highlighted), CSV tables, Jupyter notebooks, HTML.
  On the Artifacts page and a task's Artifacts tab, the button at the top right switches between **cards** and a **list** (full titles, one per row).
  The order switches between **Newest** (most recently added or updated first, the default) and **By task** (grouped by task, in the order made within each task).
  An opened artifact ends with a **Request changes · further instructions** box: the message reaches the AI as one about that artifact, the AI uploads the fix as a new version, and the requests and versions so far are listed above the box
- **Activity** — the records of all tasks, by date
- **New task** — create a task with a title, type, assigned AI, model and effort, repository, a reviewer AI (code and paper tasks), related tasks and instruction
- **Guide** — a step-by-step manual for first-time users (install → set up Claude → give a task → approve → use by field → HPC). Source: [web/guide.en.md](web/guide.en.md), Korean: [web/guide.md](web/guide.md)
- **Notifications** — the bell at the top (number awaiting approval), pop-ups for new approval requests / issues / completions, and desktop notifications if you turn them on. Refreshes every 10 seconds
- **Display language** — the page opens in English. The `한` / `EN` button at the top switches the page frame (menus, headings, buttons, status labels) between English and Korean,
  and the Guide follows (`web/guide.en.md` / `web/guide.md`). Task content (instructions, progress logs, artifacts, review reports) stays as written. The browser remembers your choice

### Two modes

| | Local server mode (`devtrack serve`) | Static mode (a public web folder) |
|---|---|---|
| Progress · notifications | ✅ refreshes automatically | ✅ refreshes automatically |
| Approvals · feedback · new tasks | saved directly from the web | **a message/command is generated** for you to paste into the Claude session — or **sent as a GitHub issue** that DevTrack picks up (`devtrack mailbox`, [Guide 10-8](web/guide.en.md#10-8-send-instructions-from-the-static-web-as-github-issues-mailbox)) |

The badge at the top right (`Live · local server` / `Static · read-only`) shows the current mode.

> ⚠️ Anything in a published folder (code diffs, reports, logs) can be seen by anyone who knows the URL.
> Set a password with `devtrack password`: the site asks for it once per browser, and the web server (Apache `.htaccess`) refuses the data without it.
> On a server that ignores `.htaccess` the site warns you that the data is still public ([Guide 10-7](web/guide.en.md#10-7-put-a-password-on-the-static-web-recommended)).

Running DevTrack on a remote server such as an HPC system (static web, SSH tunnel, Claude in tmux): [Guide step 10](web/guide.en.md#10-using-devtrack-on-an-hpc-system).

## Using it from the agent

Full rules: [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md) (Korean). Main commands:

```bash
TID=$(devtrack new "Task title" -t code --repo ~/project --plan "Analyze" "Implement" "Test")
devtrack step    $TID "What I am doing now" -p 40
devtrack check   $TID 1
devtrack issue   $TID "Problem" -s high -d "Details"
devtrack artifact $TID result.png -n "Result figure"
devtrack review  $TID review_report.md
AID=$(devtrack request $TID "Commit the changes" --commit -m "Commit message")
devtrack wait    $TID $AID --timeout 1800   # exits 0 when approved
devtrack apply   $TID $AID                  # commit + push
devtrack note    $TID - < notes.md          # handoff note: what this task found out (other tasks read it first)
devtrack done    $TID -m "Summary"
devtrack inbox                              # new instructions · messages · decisions from the web
```

| Command | Description |
|---|---|
| `new` / `start` / `done` | Create a task / start a queued task / finish it (`--by-user`: record that the user moved an unfinished task to done, the same as **Mark as done** on the web) |
| `cancel` / `delete` | Cancel a task (records are kept, pending approval requests are withdrawn) / delete a task (cannot be undone; confirm by typing the task ID again — also possible on the web) |
| `resume` | Restart a cancelled task — it goes back to queued and the assigned AI carries on from the earlier records (also **Resume task** on the web) |
| `step` / `status` / `log` | Current step / change status · progress (`status --repo` sets the repository, `--lang` the task language) / add a log entry |
| `plan` / `check` | Set the plan / mark a step done |
| `link` | Link tasks (e.g. data analysis → paper). `new --related T-ID` links them when the task is created |
| `assign` | Change the assigned AI (any name, e.g. `Claude-long`) or make a task dedicated: `devtrack assign T-0090 Claude-long --dedicated --by-user` (also from the assigned AI on the task page) |
| `dedicate` | Dedicated conversation: `start T-0090 --dedicated` or `dedicate T-0090` binds this conversation to a long task — its inbox shows only that task, other conversations and the default runner leave it alone (`--take` moves it here, `--off` releases it, no argument lists them). `watch --task T-0090` is a runner for that one task |
| `model` | Show or set the AI model and effort for a task (`devtrack model T-0006 opus-5.5 --effort xhigh`, `--clear`, `--list` for the models and levels). `new --model --effort` sets it when the task is created |
| `review-request` · `review-done` | AI-to-AI review loop: `review-request T-ID --reviewer Codex` sends the changed code (build outputs left out) for review, and the reviewer answers with `review-done T-ID --verdict approve\|changes`. For papers, `--doc` · `--venue` · `--response` and verdicts `accept\|minor\|major\|reject`. `new --review-by` sets it up front, `request --commit --skip-review` only when the user says so |
| `send` | Message a task another AI has (`[AI 메시지]` in its inbox) |
| `issue` / `resolve` | Record an issue / resolve it |
| `artifact` / `review` | Attach an artifact (file, `--url`, `--git-diff`, `--source` = the original under review in a document review) / register a code or document review report: `--findings` records the findings (R1, R2…) (plus `doc` · `checks` · `strengths` for document reviews), `--pdf` also makes and attaches a PDF. Uploading under the same name replaces it with a new version (earlier versions are kept; `artifact --replace` does the same). `artifact report.md --with fig.png run.py` uploads a report with its related files grouped under it (files the report points to and a PDF of the same name are grouped by themselves; `--parent F-n` · `--no-group`) |
| `group` | Show artifact groups, group (`group T F-3 F-4`), take out (`--release`), tidy earlier artifacts (`--auto`, `--all --auto`, regroup with `--redo`) — artifact lists show only the report, and its related files are listed under it |
| `text` | Extract a document's text — Word (`.docx`) → Markdown (standard library), PDF → text (when `pdftotext` is installed). The AI uses it to read the original in a document review |
| `pdf` | Convert a Markdown document to PDF (A4, Korean fonts, the same look as the web; uses headless Chrome/Chromium, path set with `DEVTRACK_CHROME`) |
| `latex` | Compile LaTeX. On success, record the PDF as a build (page count, undefined citations/references, overfull warnings); on failure, record where the error is and the log. `--pdf` records a PDF built elsewhere |
| `paper` | Rebuild a paper task's manuscript folder (`tasks/<T-ID>/paper`: the latest `.tex` · `.bib` and the figures the manuscript loads) and list figures LaTeX would not find (wrong extension, no figure artifact). It is also rebuilt whenever a manuscript or figure artifact changes |
| `request` / `wait` / `apply` | Approval request (`--commit` attaches the diff automatically, `--choices` lets the user tick items on the web) / wait for the decision / run an approved commit |
| `withdraw` | Take back an approval request that is not decided yet (e.g. to add more changes and request the commit again) |
| `usage` | AI token usage per task — measures calls, input-token-equivalent cost, largest context and cache rewrites from this computer's Claude Code and Codex conversation records and compares ways of working (VS Code direct chat · wait mode · watch runner). `usage T-0012` per conversation, `--type` like with like, `--scan` older conversations too, `--save` keeps it on the task page |
| `ask` / `council` | Ask another AI (Claude, Codex or Muse) a short question mid-task: read-only, a fresh conversation, 120 s limit, prints only the answer. `council` sends one question to 2–3 AIs at once and lines their answers up by number without another model call; `--round 2 --points "2,3"` lets them rebut the disputed points once. Question, answers and token usage are kept on the task (`asks/Q-n.md`; answers to questions sent with `--files` stay in the unpublished `.agent/asks/`) |
| `delegate` / `cards` | Hand one self-contained piece of a task to another AI's CLI in the background: `delegate T --card C1 --wave 1 --to Codex --goal … --inputs … --done-when … --write none\|folder\|worktree`. The worker sees only its card. One alert comes when the whole wave has finished, or as soon as a card fails. At most 3 run at once and 12 per task; a worker that dies is retried once. `--verify C1` has an AI from another company reproduce C1's result and rule pass or mismatch, without seeing the author's report. `cards T --wave 1` prints the reports, `--stop` stops a card |
| `tiers` / `budget` | The routing table that turns a tier into a model and effort (defaults in `devtrack/routing.json`, overrides in `routing.json` in the data folder; also card budgets and the order for `delegate --to auto`) / the budget of a task for cards and consultations: `budget T 10M`, `--enforce` to block instead of only recording |
| `strengths` | Reference a supervisor reads before choosing an AI for a card: which AI to try first for each kind of work and why, plus the track record so far (default `docs/ai_strengths.md`, your own version in `ai_strengths.md` in the data folder) |
| `route` | Track record of finished cards: first-try pass rate and cost per pass for each kind of work (`delegate --kind`) and model (`--stats`, one line per run with `--rows`). When another model has at least 5 cards, costs less and passes at least as often, `--propose T` asks the user to change the routing table; `apply` makes the change once approved |
| `run` / `runs` | Run a long command (build, simulation, training) in the background: checks progress every `--every` minutes and logs it, opens a "may be stuck" issue after `--stall` minutes with no new output, CPU use or file changes, and tells the AI when it ends or stalls. `--slurm JOBID` · `--pid` follow a job or process that is already running / list runs, `--log` last output, `--wait`, `--stop` (also a **Stop** button on the web) |
| `rules` | Agent rules: the short rules (`docs/AGENT_QUICK.md`), or with a topic just that section of `docs/AGENT_PROTOCOL.md` |
| `decide` / `comment` | Record a user decision (`--select R1 R3`) · message (`--artifact F-ID` for a message about one artifact; in static mode the agent records them for the user) |
| `inbox` | User input to handle, for tasks assigned to me only (`--ack` marks what this conversation has read as handled; `--wait` waits until new input arrives, so an agent that runs it in the background reacts to web instructions right away; `--all-agents` for all AIs; `--task` for one task; `--any-model` also for tasks set to another model) |
| `hook` | PreToolUse hook for Claude Code · Codex: if the user marked the session's task as done, cancelled or deleted it, the next tool call is blocked so the agent stops. Always hook up `bin/devtrack-hook`, which always exits 0 (setup: Guide 5-4 and step 11 ⑤) |
| `watch` | AI runner: runs the AI for each input sent to it from the web (`--claude` = `claude -p`, `--codex` = `codex exec`, `--muse` = `muse exec`, or `-- command`). With `--claude` · `--codex` · `--muse`, each task runs with its own model and effort, and the same task continues the same conversation. For AIs without a wait mode, such as Codex, and for keeping each task on its model. `--fresh T` starts that task's next input in a new conversation that reads the handoff note (saves tokens on long tasks; if the note is out of date, the old conversation updates it first). If a `--claude` run ends on a usage limit, it waits until the reset time and continues the same conversation by itself (`--no-limit-wait` turns this off) |
| `show` / `list` | Task details / task list |
| `serve` / `publish` / `demo` | Local server / static publish / example data |

Common options: `--data DIR` (default: `$DEVTRACK_DATA`, then the folder set with `devtrack config data`, then `<repository>/data`), `--as NAME` (who records, i.e. my AI's name; default `$DEVTRACK_AGENT` or Claude), `--json`.

**Several AIs together:** each task has an assigned AI (Claude · Codex · Muse · Gemini · anyone), and each AI takes only the tasks assigned to it
(`start` checks the assignment; `start --take` takes another AI's task). For Codex setup, see step 11 of the Guide and
[AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md#agentsmd-에-넣을-내용-codex).
Task and item IDs can be shortened: `devtrack step 3 "..."` = `T-0003`, `resolve 3 1` = `I-1`.

### Commit safeguards

- `request --commit` stores a fingerprint of the changes at that moment. `apply` computes it again and **refuses to run if it differs from the approved diff** (`--force` overrides this).
- It also refuses requests that are not approved, that were already applied, or that were approved for a different branch than the current one.
- If the commit succeeds but the push fails, this is recorded and shown as an error on the web. Running the same `apply` again only repeats the push.
- Other commits that a push would publish are listed in the request, and the commit does not run if another one is added after approval.
- If a git hook changes the files or the title/body of the message, nothing is committed or pushed. Hooks that only add trailers (such as `Change-Id`) are fine.
- New files that may hold passwords or keys (`.env`, `*.pem` and so on) are left out of the diff and the commit unless they are named explicitly.
- `apply -m` can change the commit message only to one the user wrote in the approval comment as `Commit message: …`, exactly as written.

## Data layout

```text
data/
  index.json                      summary for the dashboard (rebuilt on every write)
  live.json                       AIs working right now and runners that are on (updated by runners and wait mode)
  tasks/T-0001/task.json          instruction, plan, log, issues, artifacts, approvals
  tasks/T-0001/artifacts/F-1_...  artifact files
  tasks/T-0005/paper/             manuscript folder of a paper task (rebuilt by DevTrack; do not edit)
```

The web only reads these files, so it works on static hosting too. Only the CLI and the local server write them (file locks + atomic writes).

## Development

- Tests: `python3 tests/run.py` (1–2 minutes, standard library only; real AIs, GitHub and your records are not touched). To pick suites: `python3 tests/run.py watch cards`
- Frontend: `web/js/app.js` (views · routing · polling), `web/js/viewers.js` (artifact viewers), `web/js/latex.js` (LaTeX → document preview), `web/js/util.js`, `web/js/i18n.js` (English/Korean page frame), `web/css/app.css`
- Backend: `devtrack/store.py` (data), `devtrack/cli.py`, `devtrack/runner.py` (parts of `watch`), `devtrack/runs.py` (long runs), `devtrack/doctor.py` (checks), `devtrack/server.py`, `devtrack/gitops.py`, `devtrack/demo.py`, `devtrack/latex.py`, `devtrack/pdf.py` (Markdown → PDF), `devtrack/docx.py` (Word → Markdown), `devtrack/models.py` (model and effort per task), `devtrack/manuscript.py` (manuscript snapshots and figures for journal reviews)
- External libraries are vendored in `web/vendor/` at fixed versions (marked 12.0.2, DOMPurify 3.1.6, highlight.js 11.9.0, KaTeX 0.16.11)
- Documentation comes in pairs — keep them in step: `README.md` / `README.ko.md` and `web/guide.en.md` / `web/guide.md`
