---
name: recall
description: |
  Search past Claude Code (and Codex) work and conversations to recall "when did I do what."
  Use for recall-style questions — "when did I do X", "remember when we did X",
  "what was that error", "how did I handle X last time", "the thing I worked on
  earlier". Search the curated daily timeline first; drill down into the raw
  conversations only when you need an exact phrase, code snippet, or error message.
allowed-tools:
  - Bash
  - Read
---

# recall — search past work

Find "when / in which project / what you did" across past Claude Code sessions.
Two layers are searched:

- **Timeline** (`$CONFIG/work-timeline/*.md`) — curated daily summaries + per-bucket prompts. Clean and small. **Default search target.**
- **Raw conversations** (`$CONFIG/projects/**/*.jsonl`) — the exact messages/code/errors exchanged that day. Only when you need the detail.

Codex sessions are included in both layers when Codex is installed on the machine. They are marked `Codex` in the results, and their raw text is a converted copy under `$CONFIG/recall-codex/projects/**/*.jsonl` (prompts, replies, tool calls; tool output shortened to 4,000 characters).

(`$CONFIG` = `$CLAUDE_CONFIG_DIR` if set, else `~/.claude`.)

`<skill dir>` below is the "Base directory for this skill" path shown above this file. It differs between a plugin install and an `install.sh` install, so always take it from there.

## Procedure

### Step 1 — search the timeline (the answer is almost always here)

Pull **1–3 key terms** from the user's question. Drop particles and pronouns; keep
the distinctive tokens (service / project / error / tool names, e.g. `fargate`,
`openssl`, `alert`).

```
python3 "<skill dir>/recall.py" "<terms>"
```

- Separate multiple terms with spaces. Blocks that match more of the terms sort to the top (partial matches still show).
- Full sentences are tolerated (the tool drops particles/stopwords itself), but curated keywords rank better.
- English terms of 3 letters or fewer (`ai`, `db`, `sql`) match whole words only, so `sql` won't find `mysql`. Pass the full name (`mysql`, `sslerror`) when that is what you mean.
- Use the result's `[date] section` + matched prompts to tell the user **when / which project / what happened**.
- Each hit ends with a `↳` file. For a timeline hit it also gives the entry's line range: **Read** just those lines for the full entry.
- If nothing lands, retry with the **canonical tokens the log would have used**: official service/tool names, English abbreviations (`GSC`, not "검색 노출"), exact error strings — or switch language (Korean↔English). Retry at least once before giving up.
- If the output starts with an `[AMBIGUOUS]` line, the leading threads are tied and rank 1 is wrong about half the time. Don't answer from the top hit — ask the user which of the listed candidates they mean (AskUserQuestion, candidates as options), then answer from their pick.

### Step 2 — raw drill-down (only when an exact phrase/code/error is needed)

After Step 1 gives you a date, narrow to that range and search the raw transcripts:

```
python3 "<skill dir>/recall.py" "<terms>" --raw --since YYYY-MM-DD [--until YYYY-MM-DD] [--project NAME]
```

- `--raw` returns only messages that contain **all** of the terms (AND). Don't pass too many terms.
- Narrowing with `--since` is fast (avoids scanning the entire raw history).
- Results are newest first.
- When a recall server is configured (`RECALL_SERVER_URL` + `RECALL_TOKEN`, or `recall-remote.json`), `--raw` also queries it after the local hits and prints an `=== Other machines (recall server) ===` section. Entries with `↳ server: <relpath> (original on: <machine>)` exist only on that machine's disk or the server; there is no local file to Read.
- To see what happened around such a hit (the question asked, the decision, the exact command or error), run the `↳ read:` command printed under it, `python3 "<skill dir>/recall.py" --session <sid> --around "<time>"`. It prints about 30 messages of that conversation from the server, starting a little before the hit; follow the `(earlier: --start N · later: --start N)` hint to page, and `--count N` (max 200) for a wider window. Tool calls and results are shortened and thinking is left out. Do this whenever the snippet alone does not answer the question, and name the machine the conversation came from.
- Hits whose file exists locally are not repeated in that section. If the server is asleep or slow, a one-line notice says to retry later (a cold start can take a few minutes); the local results are unaffected.
- `--no-remote` skips the server; `--remote-timeout SECONDS` sets how long to wait for it (default 25).
- For deeper context, open the `.jsonl` path printed in the results with **Read** to see the surrounding session.
- Claude Code deletes local transcripts after 30 days by default. For older raw conversations, use the `recall_raw` tool of the recall MCP server if it is connected.

## Answering principles

- Report only what you found (date / project / what was done); don't invent anything that isn't in the logs.
- If you can't find it, say so plainly ("not in the timeline"), and suggest the terms you tried and a next step (raw search / different terms).
- The timeline only covers dates that have been backfilled or accumulated since install. For earlier dates, search the raw transcripts with `--raw`. New sessions are appended automatically right after each turn (event-driven Stop hook, bucketed into 15-minute windows by default).
