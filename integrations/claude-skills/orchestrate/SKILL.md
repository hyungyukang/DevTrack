---
name: orchestrate
description: Supervise a DevTrack task in supervisor mode (감독 모드) - decide whether to split it, plan cards and waves, hand cards to Claude, Codex or Muse with `devtrack delegate`, merge their short reports, verify, and report or ask for approval, while keeping token use low and leaving enough on the card board and handoff note for a new conversation to take over. Use when the DevTrack inbox, `devtrack start` or `devtrack show` prints "감독 모드", or when the user asks to supervise, orchestrate or split a DevTrack task across AIs - "감독 모드로", "나눠서 맡겨줘".
argument-hint: "<T-ID>"
allowed-tools: Bash(devtrack *)
---

# Supervise a DevTrack task

Task: $ARGUMENTS

The rules live in one place, shared by Claude Code and Codex. Load them and follow them exactly:

1. Run `devtrack show <T-ID> --brief` (state, handoff note, card counts) and `devtrack rules orchestrate` (the procedure). Read them every time this skill is invoked; do not rely on what an earlier turn loaded.
2. If the task already has cards or a handoff note, go to the "이어 가기" part of the rules first - do not triage or plan again.
3. Before the first `devtrack delegate` in this conversation, also run `devtrack rules cards` (card options and limits).

Without a task ID, reply only: `사용법 / Usage: /orchestrate <T-ID>`. Without the `devtrack` command, say that this skill needs DevTrack and stop.
Write records, card sheets and the handoff note in the task language (`언어` in `devtrack show`).
