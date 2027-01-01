# concord — cross-session coordination

`gaius concord` lets multiple AI coding sessions on one machine **divide work instead of
colliding**. It was born from a real incident: a network outage took a remote
coordination service dark while 11 interactive Claude Code sessions triaged the same
storage cascade — invisible to each other, re-deriving the same diagnosis, overwriting
each other's fixes.

The design lesson: **coordination must live where the sessions live.** concord is a
local, offline-first sidecar — one SQLite file (`~/.gaius/concord.db`), no daemon, no
network dependency. It keeps working when everything else is down, which is exactly
when you have five terminals open.

Why it matters beyond incident response: claims turn "shared mutable everything" into
per-session **ownership**. A session that owns its lane can afford to go deep on it,
instead of defensively re-verifying the whole world every turn.

---

## The four primitives

### 1. Claims — advisory leases

```bash
gaius concord claim subsystem:db --note "running schema migration" [--ttl 14400]
gaius concord claims                # list active leases
gaius concord steal subsystem:db   # deliberate takeover (previous holder is told)
gaius concord release subsystem:db # or --all
```

- **Atomic single-winner**: a partial `UNIQUE` index on active claims — the second
  claimer loses immediately (exit 1) and is told who holds the lease. No queueing.
- **Self-expiring**: a lease dies on TTL (default 4h — a lease is a shift, not a squat)
  or when the holder's pid is gone. Dead sessions cannot squat.
- **Re-claim renews**: claiming a resource you already hold resets the lease clock.
- **Tab retitle**: winning a claim retitles your terminal tab (`⚑ db · session-name`),
  so ownership is visible across a wall of tabs. `--no-title` opts out.
- **Overlap warning**: claims on *differently-named but similar* resources
  (`subsystem:db` vs `subsystem:db-migration`) surface a warning — naming drift is the
  most common way two sessions end up on the same work.

**Resource key conventions**: `subsystem:<name>` (a shared subsystem), `node:<host>`
(a specific machine), `svc:<name>` (a service/namespace), `incident:IC` (incident
commander — first session to claim it runs coordination).


### 2. Findings — shared discoveries with adversarial review

```bash
gaius concord finding add --summary "replica lag is the root cause" \
    --files db/replica.conf --severity major        # info|minor|major|critical
gaius concord finding list [--status open]
gaius concord finding review <id-prefix> --status confirmed   # or refuted|reviewing
```

> 🔴 **`--summary` is truncated to 280 chars at write, silently.** `SUMMARY_LIMIT = 280`
> (`concord.py:50`, matching `concordSummaryLimit` in concord.go) is applied as
> `ns.summary[:SUMMARY_LIMIT]` at the INSERT (`:684`) and again on the remote-pull path
> (`:1100`). There is no warning, no error, and the command exits 0 — so an over-long finding
> looks like it posted cleanly. **Front-load the payload.**
>
> ```bash
> sqlite3 ~/.gaius/concord.db \
>   "SELECT length(summary) L, COUNT(*) FROM findings GROUP BY L ORDER BY L DESC LIMIT 3"
> #   280|857   ← 857 rows truncated; the spike at exactly 280 is the signature
> ```

A discovery one session makes is published for all siblings, and any sibling can
adversarially review it (`open → reviewing → confirmed/refuted`). This is the
max-rigor loop across sessions: one session finds, another verifies.

### 3. Task pool — seeded division of labor

```bash
gaius concord task add "verify backups" --detail "check last 3 snapshots" --resource svc:backup
gaius concord task list | next
gaius concord task take [ID]        # atomic — exactly one winner per task
gaius concord task done ID [--evidence E]
gaius concord task drop ID          # board: cancelled, dependents stay blocked
gaius concord task accept ID --accept-pr OWNER/REPO#N   # mirror it on the verified-tasks board
```

An incident commander (or you) seeds the pool once; each new terminal takes the next
task atomically. Tasks taken by a session whose pid has died are reclaimed to the pool
automatically. For tasks on the board, the prompt and tool hooks start a detached
`task board-sync` at most once a minute per session, sooner when a board call is queued.
That sync renews the session's board leases and retries the queued calls. The hooks
themselves never wait on the board.

### 4. Roster — who is alive

```bash
gaius concord roster    # live sessions + the claims each holds
gaius concord status    # one-screen sitrep: sessions · claims · findings · pool
```

The roster merges each coding CLI's own session registry, with pid-liveness layered
on top (registries have no GC):

| Harness | Source |
|---------|--------|
| Claude Code | `~/.claude/sessions/{pid}.json` (`sessionId`, `name`, `status`, …) |
| Codex | Config-declared `jsonl` reader in `~/.gaius/config.yaml` (`concord.harnesses`, `session_index.jsonl`, liveness `none`, 4h window). The index date moves only when a thread is named, so the time its `sessions/**/rollout-*-<id>.jsonl` was last written counts too |
| Grok Build | `~/.grok/active_sessions.json` (`session_id`, `pid`, `cwd`); title from per-session `summary.json` when present |
| OpenCode v2 | `~/.local/share/opencode/opencode.db` (`session_v2`, read-only): top-level sessions active in the last 4 h. It records no pid, so a session closed within that time still shows. A session marked busy but unchanged for 15 minutes shows as `unknown`. Title and folder are left out on purpose: every Claude session prints this list at startup, and a title can give away work that session should not know about |
| agy | `~/.gemini/antigravity-cli/presence/<id>.lock` held open by a living `agy` process of this user, joined with `conversation_summaries.db` (`waiting`, `busy`, `idle`, `?`). Sub-agents, title and folder are left out on purpose |

Self-identity for claims: `CLAUDE_CODE_SESSION_ID`, `CODEX_SESSION_ID` / `CODEX_THREAD_ID`,
`GROK_SESSION_ID`, `OPENCODE_SESSION_ID`, or `ANTIGRAVITY_CONVERSATION_ID`, else
pid-ancestry match against the registry, else `shell-<ppid>`. Roster lines are tagged
`[claude]`, `[codex]`, `[grok]`, `[opencode]`, or `[agy]`.

**Shared helper (do not re-copy the registry):** `gaius.concord._live_sessions(harness=None)`
is the single reader used by roster/status/brief and by the baton watcher.
Pass `harness="claude"` (or `"grok"`) when a consumer only understands one harness's
transcript layout — the baton still spawns Claude successors today, so it filters
to Claude rather than forking a second `~/.claude/sessions/*.json` scanner.

### 5. Context spin — HITL loop when a handoff already exists

At RED/BLACK, if a same-skill handoff is already on disk, **do not** fire
`gaius concord handoff` just to spin context — that is `gaius spin`.
`gaius-session-handoff --new` still writes a new file and
`prune_old_handoffs` deletes `existing[3:]`. Bare session-handoff now
replaces. `gaius baton` is a tombstone.

```bash
gaius spin --skill mnemos              # reuse; write nothing; print successor card
cat body | gaius spin --skill mnemos   # replace newest in place; no prune
```

The operator starts a fresh `grok`/`claude` and types `/{skill}`. Spin does not
release claims, hot-stamp, or spawn. Spec: `specs/context-spin.md`.

### 6. Baton pass — hand a saturated session to a fresh successor

```bash
gaius concord handoff --next "verify quorum,re-run playbook 03"   # or pipe a full body on stdin
gaius concord handoff --no-handoff                                # claim→pool transfer only
gaius concord handoff --spawn                                     # + LAUNCH an inert plan-mode successor
```

When a session's context window saturates (the ⛽ context gauge hits 🔴 RED — or ⚫ BLACK,
the "stop now" band above it), pushing more work through a degraded working set is how
plan-drift and confidently-wrong creep in.
`handoff` passes the baton to a fresh context instead. In one command it:

1. **writes a structured handoff** (via `gaius-session-handoff --replace` when stdin
   has a body; empty/--next against an existing same-skill file reuses that file
   and does not skeletonize it),
2. **converts this session's active claims into `baton:<resource>` pool tasks** a fresh
   successor can atomically `take` and re-`claim`. The parent's claims are released with
   reason `handed-off`, so nothing is orphaned and no sibling silently double-owns a lane, and
3. **prints the successor bootstrap** — `task next` → `take` → read the handoff → continue.

The successor picks up near the context floor with full reasoning capacity. This is
**model-initiated, never a hook**: the saturated session decides to hand off and runs the
command; nothing auto-relaunches behind the operator's back.

**`--spawn`** goes one step further and *launches* the successor for you — a labeled
`claude --bg --name baton:<skill>:<sid8> --permission-mode plan` session, pre-hydrated with the
handoff via `--append-system-prompt-file`, opening prompt = the compact baton loader (so it
starts near the context floor). It is gated by a **y/N confirmation read off `/dev/tty`** (stdin
carries the piped handoff body); declined / headless / spawn-failure all fall back to a
paste-ready `~/.gaius/baton/<sid>.launch`. Because plan mode is physically read-only and a
`--bg` agent does nothing until you adopt it (`claude /resume "baton:<skill>:<sid8>"`), `--spawn`
**still executes nothing** — it only stages a hydrated successor waiting for you. This is the
model-initiated twin of the `gaius-baton-watch` step-7 spawner; the two build the identical
command (that watcher is the source of truth if they ever drift).

**The baton moves context + claims + capacity — never authorization.** The successor still
hits every gate; a handed-off destructive or irreversible operation still stops for the
operator (the bright line below). `handoff` only moves the baton — it never executes the
handed-off work.

> Terminal cue: the claim tab-retitle (`--no-title`) writes OSC sequences to `/dev/tty`,
> which is a silent no-op on Claude Code ≥ 2.1.139 (hooks/tools run detached from the
> terminal). Saturation is surfaced instead by the `gaius-statusline` context-band bar
> (🟢→🟡→🟠→🔴), which appends `⚑ baton` at ORANGE/RED.

### 7. Session messages (`gaius messages` / `gaius concord msg`)

`gaius messages` and `gaius concord msg` share the same local SQLite mailbox.
Use `gaius messages sessions` (or `gaius concord roster`) to look up the full
ID of another live session on Claude Code, Codex, Grok, OpenCode, or agy. Try
the [scripted exchange](../examples/messages/demo.py) from a source checkout
with `python3 -I examples/messages/demo.py`.

```bash
gaius messages sessions                                             # list live sessions with full IDs
gaius messages send reviewer "check the migration lock"             # roster name or session-id prefix
gaius messages reply f8aa28bc "verified, lock clears cleanly"       # reply to an incoming direct message
gaius messages thread f8aa28bc --json                               # inspect direct thread without marking read
gaius messages wait --reply-to f8aa28bc --timeout 60 --json         # bounded 0–300s wait (exit 0 match / 3 timeout)
gaius concord msg send '*' "freezing subsystem:db for 20m"          # broadcast to every live session
gaius concord msg send '*' "STOP: primary is wedged" --urgent       # may refuse sibling Stops
gaius concord msg send "Chat page" "please take this on" --wake     # also start if idle (Codex, OpenCode)
gaius concord msg wait                                              # background wait for incoming mail
gaius concord msg read                                              # print unread bodies and mark them read
gaius concord msg inbox [--all]                                     # peek; marks nothing
gaius concord msg sent                                              # per-recipient receipts: who got it, when, at which boundary
```

Send and reply accept up to 2,000 characters after trimming surrounding
whitespace; longer bodies fail before local or shared delivery. Pass
`--require-bus` to withhold local delivery unless a configured shared bus
returns a ledger entry ID.

**Hooks deliver a NOTICE, never the body.** Sender, harness, count, ids, urgent flag, and
"read with `gaius concord msg read`". The body reaches a model only as the output of a
`msg read` the agent chose to run, keeping mid-flight delivery strictly non-directive.

Addresses come from the roster, so a Claude, Codex, Grok, OpenCode or agy session is reached the same way
(Claude's own `SendMessage` only ever reached other Claude sessions). An ambiguous or dead
address is **refused**, never guessed.

OpenCode needs a plugin that asks for mail between two steps and at the end of a turn. A server that
runs one signs `~/.gaius/opencode-mail/<pid>` with its start time (`concord_opencode.py`). Without such a
server on this machine a direct message to an OpenCode session is refused, and so is one to a session
that `retire.exclude_dirs.opencode` [leaves out](getting-started.md), or any while these settings are not
clear. `gaius opencode-scope` says which. Subagents get no mail. The session holds only a sentence that
mail waits and a placeholder. The plugin puts the notice in when the request goes to a model server that
[may have it](getting-started.md); any other model sees the sentence alone.

**Delivery is at hook boundaries, and "realtime" means the next one.** No agent can ingest
anything mid-generation, so there is no socket (the 2026-07-28 decision still holds: a push
transport only moves the wait). What each boundary does:

| Recipient is… | Lands at | Via |
|---|---|---|
| working | its next tool call—**bypasses** the 45s delta rate limit | PostToolUse `gaius-concord-delta` |
| finishing a turn | before it goes idle: the Stop is **refused** with the mail as the reason | Stop `gaius-concord-inbox` |
| prompted by its operator | its first tool call, or its Stop, in the new turn | the two rows above |
| working in OpenCode, or finishing a turn there | its next step, or once more at the end of the turn, at most once per typed prompt | the plugin |
| working in agy, or finishing a turn there | its next model call (`PreInvocation`), or at `Stop` (`continue` on `NO_TOOL_CALL`) | `gaius-hook-agy` |
| idle or closed Codex, sender passed `--wake` | a new turn, within seconds | `codex queue --resume` |
| idle OpenCode, sender passed `--wake` | a new turn, within seconds | OpenCode's background server |
| idle Claude or agy running `msg wait` in the background | a new turn, when the wait ends | the harness's own task notification |
| parked, neither of those | **nothing fires** until someone prompts it | n/a |

Mail moves only when a hook passes `--boundary` (`tool` or `stop`). Callers that predate
mail (`gaius-inject-prompt`, `gaius-inject-grok`, an old installed delta hook) call
`brief` without one and take nothing, because some of them print where no model reads
(Grok discards UserPromptSubmit stdout). `_deliver_now(boundary, direct, urgent)` is the policy: direct and `--urgent` mail may refuse
a Stop; a plain broadcast waits for the next tool call or prompt, because every refused Stop
buys a whole extra turn and `'*'` multiplies that by every live session. Withheld mail is
re-rung, never dropped. A Stop forced by a Stop hook (`stop_hook_active`) is never refused
again, so two agents mailing each other cannot volley forever.

Mechanics: the DB is the truth; per-session `/tmp` state is keyed on the FULL session id
(Grok and Codex ids are UUIDv7, and their first 8 hex chars collide for ~65s); a **doorbell file** (`~/.gaius/concord-mail/<sid>`, `_all`
for broadcasts) lets hooks skip SQLite on the tool calls with no mail. Receipts (notified, then read)
commit only after the text is printed (at-least-once). The mail phase waits at most 1.5s for
the write lock, below the hooks' 4s kill; any failure re-rings the doorbell and is logged to
`~/.gaius/logs/concord-mail.log`, so a busy DB delays a notice and never strands it. Broadcasts are news for an hour; undelivered
direct mail expires after a day.

**Waking.** `--wake` starts one Codex session, whether it is closed, in the background or open in
a window. The turn it gets is the notice, never the body. A wake grants nothing: an open window
runs the turn with its own settings, and any other session is run **read-only** by Codex's
background server, even one that was started with write access (measured 2026-12-24, codex 0.180),
so it has to ask for each write. For a long build, keep the session open in a window. A wake costs
the recipient a turn, so it is opt-in per message, refused for `'*'`, and capped at 10 an hour per
recipient (`wakes` table) so two agents cannot start each other forever. If the start fails the message is still delivered and
the command exits 3. An OpenCode session is started through OpenCode's background server, with its own
settings; the server's address and login are read from OpenCode's `service.json` and only used on this
machine. One that is already working is not started: it sees the notice at its next step. Claude
and agy sessions cannot be started from outside: after sending work out they run `msg wait`
in the background, and their harness starts a turn when the answer ends the wait. A Grok session
cannot be started from outside either; it sees mail at its next prompt.

**Codex identity.** Codex names itself in its tool shells (`CODEX_SESSION_ID`, 0.180), and
`_self_session` takes that first. It has to: the background server runs many sessions under one pid.
For a Codex without that env, its PostToolUse hook records `codex-pid → session-id`
(`~/.gaius/concord-pids/`) and `_self_session` walks the caller's ancestry to it; before its first
completed tool call such a session is anonymous (`shell-<ppid>`), and `msg send` says so. Identity
follows the NEAREST harness process above the caller: a Codex launched from Claude's Bash inherits
`CLAUDE_CODE_SESSION_ID`, and must not send as its parent.

### 8. Leads—who runs which session graph

```bash
gaius concord lead grant media codex-voice --worker codex-art=author --for 12h \
    --quote "codex-voice leads media, codex-art works for it" --where "chat, 27 Dec"
gaius concord lead seat media codex-cut --quote "add codex-cut" --where "chat, 27 Dec"
gaius concord lead unseat media codex-cut
gaius concord lead revoke media
gaius concord lead list [--json]
```

A session graph is a few sessions working on one thing. The **lead** runs it, on a lease from the
operator. A lease covers one graph for three days by default and seven at most. It never renews itself. When it ends, its workers'
seats end too, and more time is a new grant. An agent may type the command, but only with the operator's
own words in `--quote`; `me` stands for the session typing it. Ending a lease or a seat needs no quote.

When the operator names a successor up front, include `--successor` with that session
in the original grant. The current lead or operator can run `gaius concord lead handoff media`
for the example graph above if it has a successor. The successor must have a free seat and
meet the graph’s harness rules. The handoff preserves the workers, lease ID and deadline.
The former lead immediately loses its seat. Each lease permits one such transfer.

- One lead per graph, and one seat per session: it leads or works in one graph.
- **A lease is not permission.** It allows running that graph. Every other gate stays as it was.
- The roster shows `LEAD:media 23h59m`, `worker:media` or `LEAD expired`. The operator's terminal shows
  all of them. An agent sees only its own graph, and a worker only itself, so one graph does not learn
  about another here. Anything with an agent above it, or an agent's variables in its environment,
  counts as an agent.
- **It is cooperative.** Every session runs as the same user, so an agent can read the database, edit it
  or invent a quote. The record makes that visible. It does not prevent it.
- Every step and every refusal is a row in `lead_events`, chained by hash and replayed on each read. If
  a row was changed, removed or could not have happened, the roster says `LEAD state error` and nobody
  is a lead. The operator repairs it: copy `concord.db`, then
  `DELETE FROM lead_events WHERE seq >= <the row it names>` and grant again. An agent does this only when
  told to.

**The whole picture, drawn like `tree`:**

```bash
gaius concord tree           # operators, their graphs, and who works in each
gaius concord tree --all     # also the closed graphs: no lease, no pane, nothing waiting for you
gaius concord tree --json    # the same tree for a page
```

```
operators
└── planner [claude] idle · claude-planner
    └── media · 1d04h left · written 9m ago
        ├── lead: codex-voice [codex] working · codex-voice-2
        └── author · working · draft 2/3 · codex-art
            └── reviewer · idle · done · claude-check

graphs with no operator on record
└── docs · written 3h10m ago
    └── writer · closed · draft · old-pane
```

- The operator here is the session that recorded the grant, while it is open. Otherwise it is the lead.
  A session that sits in tmux has the name to attach to at the end of its line.
- A graph file (`<name>.yaml` in `~/.gaius/graphs`, or the folder in `GAIUS_GRAPHS`) says what its lead last
  wrote down. The word after a node's name is read from tmux and the roster at that moment, so the two can
  differ: `closed` and `agent exited` mean nobody works there, whatever the file says. `open` means the pane
  is there and does not tell whether a turn is running.
- A node stands under the one it waits for. One that waits for several stands at the graph's own level and
  names them (`after a, b`).
- A graph with no lease is listed as having no operator on record. A `lead grant` moves it under its operator.
- Who may see what is the same as for `lead list`.

**Leads write to each other by graph**, so nobody needs to know which session leads it:

```bash
gaius concord lead send media ask "Is the clip ready?" --for 12h      # open for 1 day by default, 7 at most
gaius concord lead send docs answer "Yes" --result accepted --reply-to 1a2b3c4d
gaius concord lead send media handoff "Final text" --file ./card.md   # path and digest, not the content
gaius concord lead send media notice "docs is done" --label workers   # its workers may see it too
gaius concord lead send media stop "You are writing to our folder"
gaius concord lead inbox [--all]
```

- Only an active lead sends or reads. The operator's terminal shows every message and marks none read.
- A message is information. The other lead decides, and it is never the operator's go.
- An `ask` or `stop` is answered `accepted`, `declined` or `done`. Unanswered when its time is up, it is
  closed and not accepted. A `notice` gets no reply.
- Between two graphs: 2 open asks, 20 messages in 24 hours, 4 replies in a thread. The same ask is not
  sent twice under one lease. `stop` and its answers are never held back. At a limit, both carry on with
  their own work and tell the operator.
- A wrong message is refused whole. Nothing is shortened or repaired, and nothing looks for secrets in it.
- The text is an event in `lead_events`. The other lead also gets it as mail, and so it is in the chat
  history, which every agent can search: `--label leads` asks the other lead not to pass it on, and does
  not hide it. A lead whose OpenCode session gets no mail runs `lead inbox` itself.
- Where a deployment names opposed graphs, their leads cannot write to each other, their messages to
  others stay out of mail and history, and their sessions can send ordinary mail only inside their graph.
  A session that served one side never writes to one that served the other, even after its lease ended.

---

## Hook wiring (optional, recommended)

> 🔴 **Hook OUTPUT shape decides whether anything is delivered.** Plain stdout reaches the
> model only from **SessionStart** and **UserPromptSubmit**. From **PostToolUse**, Claude
> records plain stdout as a `hook_success` attachment (transcript view) and **never shows it
> to the model**; Grok requires JSON too. Emit
> `{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"…"}}`, and for
> **Stop** `{"decision":"block","reason":"…"}` (`gaius_hook_envelope.context_output` /
> `stop_block_output`). Verified 2026-09-27 by probe: `gaius-concord-delta` had printed plain
> stdout since 2026-07-28, so every mid-loop delta was recorded, **consumed** (it advances
> the shared cursor), and never seen. A test that asserts a stamp file appeared cannot catch
> this—assert on what the harness reads.

concord is fully usable as a bare CLI, but it shines wired into session hooks. All hook
integration should be gated on a **kill-switch flag file** so you can disable the whole
layer instantly without editing scripts:

```bash
touch ~/.gaius/concord-hooks-enabled     # enable
rm    ~/.gaius/concord-hooks-enabled     # instant kill-switch
```

**SessionStart** — inject the orientation brief (who's live, what's claimed, open
findings, unclaimed pool tasks):

```bash
if [[ -f "$HOME/.gaius/concord-hooks-enabled" ]]; then
    CONCORD=$(timeout 6 gaius concord brief --scope session-start --session "$SESSION_ID" 2>/dev/null)
    # append $CONCORD to your hook's additionalContext output
fi
```

**UserPromptSubmit** — inject only the *delta* since this session's last prompt (new
sibling findings, **new peer claims**, takeovers of your claims). A per-session cursor
guarantees each item is delivered at most once; timestamps are microsecond-resolution so
a finding published the same second as a prompt cannot be skipped:

> **Why peer claims are in the delta (added 2026-07-27).** The full roster renders only at
> `--scope session-start`, so a claim acquired *after* a session started used to be invisible
> to it for the session's entire life — the delta carried findings and steals but never a peer
> acquiring a lane. That is the one event most likely to mean "you are about to duplicate
> someone's work". It cost a real collision: one session audited a subsystem for about
> an hour while a sibling held the claim on it, and nothing surfaced until the operator
> asked. The delta keys on `claims.first_claimed_at`, not
> `created_at` — `created_at` is reset by every same-session re-claim, and
> claim-renewal hooks re-touch `created_at` on a sliding TTL, so a `created_at`-keyed
> delta would re-announce the same lane forever. Dead/expired holders are filtered so a ghost
> lease is never announced.

```bash
if [[ -f "$HOME/.gaius/concord-hooks-enabled" ]]; then
    DELTA=$(timeout 4 gaius concord brief --scope prompt --session "$SESSION_ID" 2>/dev/null)
fi
```

**PostToolUse (all tools)**—`hooks/gaius-concord-delta`: the same delta mid-loop, rate
limited to once per 45s per session, plus mail whenever that session's doorbell rang. Shared
cursor with the prompt hook, so a delta is delivered by whichever boundary fires first.
Wired for Claude (`settings.json`, matcher `*`), Grok (`grok-hooks.gaius-concord-delta.json`),
Codex (`~/.codex/hooks.json`, trusted by the operator in Codex), OpenCode (plugin via `gaius-opencode`),
and agy (`hooks/agy-hooks.json` via `gaius-hook-agy mail`).

**Stop**—`hooks/gaius-concord-inbox`: refuses the stop while mail the policy allows at
`stop` is unread; the reason is the notice plus "run `gaius concord msg read`". Stat-only
when no doorbell rang. Wired for all five harnesses (directly on Claude, Grok and Codex; through
`gaius-opencode` on OpenCode; through `gaius-hook-agy stop` on agy).

**PreToolUse (warn-only)** — if a session is about to run a mutating command on a
resource another live session has claimed, surface a warning. Query the DB directly
(fast path, no CLI startup); render **structured fields only** (resource, holder, age)
— never the peer's free-text note. Burn in as warn-only and review the log for false
positives before ever promoting to a hard block.

**Remote federation (optional)** — `gaius concord sync` dual-writes a heartbeat and
findings to any server implementing the same `/concord/heartbeat` + `/concord/finding`
contract, and pulls sibling findings back. Configure `concord.base_url` (and optionally
`concord.api_key`) in `~/.gaius/config.yaml`. Fail-silent with a short timeout: the
local sidecar stays authoritative, and the remote is *allowed to be dark* — that is the
entire point of the local tier. Rate-limit the call (e.g. once per 60s per session)
from your prompt hook.

---

## Design notes (the bright line)

**Automate awareness. Gate action.** Everything concord does is advisory:

- A claim tells a sibling "this is held" — it never acts on the sibling.
- A finding is an **observation**, never an instruction. Inbound sibling text is
  rendered provenance-tagged ("session X observed …") and is not authorization for
  anything: destructive operations still require the operator's confirmation in the
  session that runs them.
- Peer free-text is never rendered mid-tool-loop — warnings show structured fields
  only. Delivery of sibling context happens at prompt boundaries, where a session
  (and its human) can actually deliberate.

Deliberate non-features, learned the hard way:

- **No claim release on session Stop hooks** — stop-style hooks fire after every
  response, not at session end. Releasing there would drop a lease *between the turns*
  of an ongoing session — exactly when a sibling could grab it. Ghost leases are
  handled structurally instead: pid-death reaping + TTL.
- **No enforcement in the module** — enforcement (even warn-only) lives in hooks the
  operator installs and can kill instantly. The coordination substrate itself never
  says no.
- **No custom presence store** — the coding CLI already maintains a session registry;
  concord reads it rather than duplicating it.

## Storage

One SQLite file, WAL mode: `~/.gaius/concord.db` (override: `GAIUS_CONCORD_DB`; any DB
but the default is a sandbox and never reaches the cluster bus).
Tables include `claims` (partial-unique on active resource), `findings`, `pool_tasks`,
`session_cursors` and `lead_events` (append-only). Sidecar by design — coordination churn never touches your fact
corpus.
