# Monitoring Gaius

Start with one report. The default invocation reads local state without
creating a history. It does not run an agent or send data to a service.

```sh
gaius monitor
gaius monitor --json
gaius doctor --hours 24 --json
gaius domains --json
```

The monitor combines a 24-hour sample of [hook and retrieval signals](health-signals.md),
a [domain review](domain-advice.md) covering up to seven days of exposure,
a source inventory and a small in-memory search check. It reports the
worker as offline on installations that use direct ranking. Most
installations should leave `--managed` off. That option expects a warm worker
and separately installed standalone hooks from a matching source checkout.

## Comparing prompt policies

Inspect `retrieval.context_policies` in `gaius monitor --json`. For each
policy, divide `selected` and `empty` by `completed` when it is nonzero.
These give notes per retrieval and the share with no mined notes.
`excluded` counts [filter reasons](retrieval.md#prompt-policies).
One request can exclude several candidates. The `incomplete` counter
counts withheld groups. Manual previews also count. A high empty rate
can reflect useful abstention or a scope parser missing relevant evidence.
Check a labeled sample before changing the policy.
Keep time windows, clients and workloads comparable. Confirm correctness
separately before interpreting fewer notes as an improvement.

## Recording history

```sh
gaius monitor --record
gaius monitor --latest --check
gaius monitor --history 24 --json
```

Recording stores aggregate reports in `$XDG_STATE_HOME/gaius/health.db`
or `~/.local/state/gaius/health.db`. The database is private to the user.
Each UTC hour has a single slot. Another run in that hour replaces its
sample. Recording deletes entries older than 35 days and keeps at most
840 samples. The program stores counts, timings, bounded category names,
a source digest, and the names of the five longest functions. It omits
prompt text, note text, embeddings, raw session identifiers and transcripts.

The JSON object uses schema `gaius.monitor.v1`. History returns an array in
time order. A blank window means the observation was unavailable. With
`--check`, exit status 1 indicates a warning or critical finding on the last
sample. The default exit status for a recorded warning is 0 so a scheduler
can distinguish findings from a failed collection. Missing or unreadable
history returns 2 when reading saved samples. A sample more than three
hours old triggers a warning. Check the timer as well as its reports.

### Optional hourly schedule on Linux

After installing the CLI on your path, these commands install a user
timer. Inspect existing unit files first if you already run Gaius.
The registration uses the currently selected executable.

```sh
gaius_bin=$(command -v gaius) && test -x "$gaius_bin" || exit 1
mkdir -p "$HOME/.config/systemd/user"
printf '%s\n' '[Unit]' 'Description=Gaius local health sample' \
  '[Service]' 'Type=oneshot' 'UMask=0077' \
  "ExecStart=\"$gaius_bin\" monitor --record --notify" \
  > "$HOME/.config/systemd/user/gaius-health.service"
printf '%s\n' '[Unit]' 'Description=Hourly Gaius health check' \
  '[Timer]' 'OnCalendar=hourly' 'RandomizedDelaySec=120' 'Persistent=true' \
  '[Install]' 'WantedBy=timers.target' \
  > "$HOME/.config/systemd/user/gaius-health.timer"
systemctl --user daemon-reload
systemctl --user enable --now gaius-health.timer
systemctl --user start gaius-health.service
gaius monitor --latest
```

`--notify` requests a local desktop notification on a new warning level or
when warnings clear. It needs `/usr/bin/notify-send` and an active desktop
notification session. It sends only a generic message. Inspect the report
or service journal for details. Notifications are best effort.

```sh
systemctl --user list-timers gaius-health.timer
journalctl --user -u gaius-health.service -n 30 --no-pager
```

To stop the schedule and leave the history in place, run
`systemctl --user disable --now gaius-health.timer`.

## Interpreting code and performance signals

- The search check expects one eligible result and one abstention per
  ranking mode. It also checks that rejected and tombstoned fixtures stay
  out of the results. A failure merits investigation before changing weights.
- Source checks parse installed Python modules. Long functions span at least
  150 lines and large modules at least 1,500 lines. Growth of at least 20%
  since the oldest retained sample raises a warning if at least three
  functions or two modules were added to those groups. Review the reported
  functions and their tests. Line counts alone cannot measure maintainability.
- For slow prompts, check failure rates and stage timings first. The
  [sustained signal](health-signals.md#when-to-profile) requires evidence
  from three independent daily windows. If CPU profiling then identifies
  a dominant ranking operation, benchmark a smaller implementation of that
  operation against identical inputs. Include memory cost, cold startup,
  abstentions and exact selection parity.
- [Inspect a trace](retrieval.md) before acting on an evidence warning.
  A successful hook exit measures emission. Compare verified task outcomes
  separately before deciding whether extra context helped.
