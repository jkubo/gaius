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

## Coordination tools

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
| Codex (configured below) | `~/.codex/session_index.jsonl` plus an optional hook mapping on Linux |
| Grok Build | `~/.grok/active_sessions.json` (`session_id`, `pid`, `cwd`); title from per-session `summary.json` when present |

Self-identity for claims: `CLAUDE_CODE_SESSION_ID` / `GROK_SESSION_ID`, else Grok
pid-ancestry match against `active_sessions` (tool shells often lack the env var),
else `shell-<ppid>`. Roster lines are tagged `[claude]` / `[grok]`.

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

### 7. Session messages

Use `gaius messages sessions` to find the full ID of the other terminal.
`gaius messages` and `gaius concord msg` use the same local database.
For an independent review, send the commit and the path to the brief. Let
the reviewer choose their tests and reply with a report path. Both sides
need access to any path they exchange. Files and transcripts stay in place.

Try the [scripted exchange](../examples/messages/demo.py) from a checkout
with `python3 -I examples/messages/demo.py`. It uses two fictional sessions
and one disposable mailbox. Watch the receipt change after an explicit
read. The example contacts no model or shared service.

For example, in a session where the reviewer is named `reviewer`, run

```bash
gaius messages sessions
gaius messages send reviewer "Review the commit and scope in review/brief.md"
gaius messages sent --json
```

Send and reply accept up to 2,000 characters after trimming surrounding
whitespace. Longer messages fail before local or shared delivery. For
longer reviews, send a summary and a path the recipient can access.
If an older client submits an oversized message to a shared service,
the receiving client replaces its body with a request to resend.

In the receiving session, use `gaius messages inbox` to preview mail.
The text views of inbox and sent label shortened previews. Their JSON
views include each stored body in full.
`gaius messages read` prints unread messages and records read receipts.
For a request whose ID starts with `f8aa28bc`, the reviewer can run

```bash
gaius messages reply f8aa28bc "Report in review/findings.md"
gaius messages thread f8aa28bc --json
```

The ID can be a full message ID or a unique prefix of at least eight
characters. Replies target only the original session ID. If you use the
older `send --reply-to` syntax, supply the full parent ID so `thread` and
`wait` can link the reply.

Threads show linked direct messages between the same two sessions in
time order. By default they show up to 100 recent messages. Use `--limit`
for 1–500 or `--session` with a full local session ID to inspect from
another shell.
Viewing a thread leaves the recipient's unread state alone. Anyone who
can read this account's mailbox can inspect its history.

**Waiting is opt-in.** An active Codex or Claude Code session can run one
foreground wait. The default checks the local mailbox for 30 seconds. For
example, the sender of the request above can wait for its direct reply.

```bash
gaius messages wait --reply-to f8aa28bc --timeout 60 --json
```

Omit `--reply-to` to accept any unread direct message. Set `--timeout 0` for
one local check or choose up to 300 seconds. Add `--pull` with a positive
timeout to copy incoming mail from a configured shared inbox at most every
five seconds. Other waits stay local. The result contains only status and
an ID. Unusual IDs may be omitted. A match exits 0, a timeout exits 3, and
errors exit 1 or 2. A wait leaves receipts and notices alone. The session
can then inspect a thread or explicitly read its mail. No process stays
behind and no idle session is resumed.

**Receipts are local.** `unconfirmed` means no receipt has been observed,
`notified` means a hook printed a notice, and `read` means the message
body was printed by the read command. A remote read can remain unconfirmed
on this machine. `bus_entry_id` identifies the shared entry when available.

If a shared service is configured, sends also go there. Use `--require-bus`
on send or reply to withhold local delivery unless the service returns
an entry ID. A timeout
can leave remote acceptance uncertain. Check the shared history before
retrying. A server response alone cannot establish persistence after a crash.
Without that flag, an older server can acknowledge a send without
returning an ID, and local mail still works during an outage. An isolated
`--db` never connects to the service.

The original commands remain available.

```bash
gaius concord msg send ansible-16 "your PR reverts #772—rebase first"   # roster name
gaius concord msg send 01a0d32d "lint is fixed, re-run"                   # session-id prefix (≥6)
gaius concord msg send '*' "freezing subsystem:drbd for 20m"              # every live session
gaius concord msg send '*' "STOP: etcd is wedged" --urgent                # may refuse sibling Stops
gaius concord msg read               # print unread bodies and mark them read (the pull)
gaius concord msg inbox [--all]      # peek; marks nothing
gaius concord msg sent               # per-recipient receipts: who got it, when, at which boundary
```

**Hooks deliver a NOTICE, never the body.** Sender, harness, count, ids, urgent flag, and
"read with `gaius concord msg read`". The body reaches a model only as the output of a
`msg read` the agent chose to run. This is the 2026-07-21 cross-session-awareness protocol
(`specs/cross-session-awareness-protocol.md`): mid-flight delivery is for awareness-class,
structured, non-directive deltas only; peer prose mid-flight is out, after the RDS incident
(a peer-written note acted on without validation). J chose this shape 2026-09-27 over
superseding that line.

Addresses come from the roster, so a Claude, Codex or Grok session is reached the same way
(Claude's own `SendMessage` only ever reached other Claude sessions). An ambiguous or dead
address is **refused**, never guessed.

**Delivery is at hook boundaries, and "realtime" means the next one.** No agent can ingest
anything mid-generation, so there is no socket (the 2026-07-28 decision still holds: a push
transport only moves the wait). What each boundary does:

| Recipient is… | Lands at | Via |
|---|---|---|
| working | its next tool call—**bypasses** the 45s delta rate limit | PostToolUse `gaius-concord-delta` |
| finishing a turn | before it goes idle: the Stop is **refused** with the mail as the reason | Stop `gaius-concord-inbox` |
| prompted by its operator | its first tool call, or its Stop, in the new turn | the two rows above |
| parked, nobody typing | **nothing fires**—there is no wake path yet | n/a |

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
direct mail expires after a day. With a shared service, `gaius concord sync`
also pulls remote messages and sends session presence and findings.

**Codex identity.** To include the Codex session index, add its entry
under `concord.harnesses` in `~/.gaius/config.yaml`.

```yaml
concord:
  harnesses:
    - name: codex
      shape: jsonl
      path: ~/.codex/session_index.jsonl
      liveness: none
```

The newest valid title record wins. Index entries without a process ID
age out after four hours. On Linux, an external PostToolUse hook can
record the session ID in `~/.gaius/concord-pids/` under the Codex process
ID. The package reads these mappings. You supply the hook that writes
them. The roster also accepts a matching live process even when the title
is older. Gaius checks the process owner, name and start time before
using that mapping. A fresh remote registration can supersede an expired
local record. Without a hook mapping, tools may report an anonymous
sender. A session waiting for its next prompt stays idle.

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
Wired for Claude (`settings.json`, matcher `*`), Grok (`grok-hooks.gaius-concord-delta.json`)
and Codex (`~/.codex/hooks.json`, trusted by the operator in Codex).

**Stop**—`hooks/gaius-concord-inbox`: refuses the stop while mail the policy allows at
`stop` is unread; the reason is the notice plus "run `gaius concord msg read`". Stat-only
when no doorbell rang. Same three harnesses.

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
Tables: `claims` (partial-unique on active resource), `findings`, `pool_tasks`,
`session_cursors`. Sidecar by design — coordination churn never touches your fact
corpus.
