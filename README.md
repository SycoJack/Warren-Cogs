# Warren Cogs

[![CI](https://github.com/SycoJack/Warren-Cogs/actions/workflows/ci.yml/badge.svg)](https://github.com/SycoJack/Warren-Cogs/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Red-DiscordBot](https://img.shields.io/badge/Red--DiscordBot-3.5.25%2B-red.svg)](https://github.com/Cog-Creators/Red-DiscordBot)

**Deploy and admin utilities for [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot), by Warren Productions.**

Two cogs, two sides of the same coin: **AutoSync** removes the
command-typing from deploys, **Batch** removes it from admin setup
sequences. Install either or both — they are independent.

| Cog | Version | What it does |
|---|---|---|
| **autosync** | 1.5.5 | Enable + sync slash/hybrid commands on startup when the build changes — safely, preserving commands you deliberately disabled |
| **batch** | 1.4.0 | Run several commands from one message, one per line, with per-line permission fidelity, adverse-action exclusion, and a `--dry-run` preview |

## Install

Via Red's Downloader:

```
[p]repo add warren-cogs https://github.com/SycoJack/Warren-Cogs
[p]cog install warren-cogs autosync
[p]cog install warren-cogs batch
[p]load autosync batch
```

Manual install: copy `autosync/` and/or `batch/` into a cog path,
`[p]addpath`, `[p]load <cog>`. Requires Red **3.5.25+**
(AutoSync uses `enable_app_command`; Batch uses
`message_eligible_as_command`). No third-party dependencies.

> **Safe by default.** AutoSync's first run is a preview that enables
> nothing new; new commands auto-enable only after you opt in, and
> commands you deliberately disabled stay disabled. Batch grants no
> extra authority — every line runs through Red's full dispatch as
> the invoking user, and adverse mod actions are excluded by default.

---

## autosync — deploy unification (1.5.5)

Stop typing `[p]slash enablecog <cog>` + `[p]slash sync` after
every deploy. On startup, if the version stamp changed since the
last **verified** sync, AutoSync syncs the app-command tree.
Otherwise it does nothing.

### Safe by default: your disabled commands stay disabled

Red only records which app commands are enabled — "you disabled
it" and "never enabled" look identical. AutoSync keeps its own
baseline of commands it has seen, so it can tell them apart:

- **Already enabled** — kept and synced (definition changes
  deploy automatically).
- **Known but disabled** — you disabled it. Preserved, never
  re-enabled, unless you set `allow_reenable` (below).
- **Never seen before** — a new command. Auto-enabled only if
  you have opted in with `enable_new`. Otherwise it is listed
  as *proposed* in the owner DM and in `[p]autosync status`,
  and left disabled.

Both switches default to **false**. The first run (including
upgrading from a version without the baseline) is always a
**preview**, even if `enable_new` was set beforehand:
already-enabled commands sync, everything not enabled is listed
as proposed in a DM to the owner, nothing new is enabled, and
the baseline is recorded.

Fresh config gets one more guard: with no baseline, a
loaded-but-disabled command that is still published on Discord
cannot be told apart from a missing enablement record. Before
the first write of the first sync, AutoSync previews the exact
**remote-minus-outgoing** removal set and refuses — writing
nothing — until you enable the command(s) via Red, remove them
from Discord yourself, or confirm with
`[p]autosync set allow_global_removal true`. If Discord's
published set cannot be fetched on the first run, the removal
set is unknown (not empty) and the sync likewise refuses.
`[p]autosync status` shows the same preview. Once a baseline
exists, a known-but-disabled command is your intentional
disable and its removal needs no confirmation. Opt in once:

```
[p]autosync set enable_new true
[p]autosync now
```

After that, new commands from future deploys auto-enable;
commands you deliberately disable still stay disabled.
`[p]autosync set allow_reenable true` additionally lets
AutoSync re-enable known-but-disabled commands (use it to undo
a batch of disables, then turn it back off). `[p]autosync now`
forces sync *timing* — the enable policy always applies, so
`now` will not resurrect a command you disabled unless
`allow_reenable` is on (then re-enabling it is the plan, and
status says so). Note the reverse also holds: disabling a
command with `[p]slash disable` removes it from Discord only
after a sync, which `now` (or the next stamp change) performs
without re-enabling it while `allow_reenable` is off.

### Why not just sync on every connect?

Syncing on every startup burns Discord's global app-command rate
limit and hides failures. AutoSync instead:

- **Stamp detection** — stamp = `AUTOSYNC_VERSION` (or cog
  version) + git short HEAD + selected package set + a hash of
  the selected command *definitions* (name/type/description/
  options, recursively, subcommands included) + the enable
  policy. Unchanged build = no sync. New cog loaded, an option
  added, a subcommand renamed, or a policy switch flipped =
  stamp changes = resync. Set `AUTOSYNC_VERSION` in the bot
  environment to your build version if you do not deploy from a
  git checkout.
- **Hybrid enumeration** — walks both `cog.get_app_commands()`
  and hybrid roots via `cog.get_commands().app_command`, for
  every cog instance in a package. On Red 3.5.26 hybrid roots
  appear only in the second list; missing them stamps success
  with nothing enabled on fresh installs. Context menus (user/
  message commands) are enabled with their own command type,
  not as chat-input.
- **Verify before stamp** — the commands this sync is
  responsible for (already enabled + newly enabled) must appear
  in the enabled tree *and* the `tree.sync()` result before the
  sync record is saved. Preserved/proposed commands are
  excluded from verification. Failure retains the stamp; next
  restart retries.
- **Journal + reconciliation** — each sync writes a journal
  (command names/types only) before mutating anything and
  advances it after publication. If anything then fails or is
  cancelled — including the record save *after* Discord was
  updated — newly enabled commands are rolled back and the
  reconciled set is republished so Discord and local config
  agree again. If repair cannot finish, the journal stays as
  `needs_reconcile` and the next sync (or startup, even with an
  unchanged stamp) reconciles before new work. Status shows
  the journal state. The success record and journal clear are
  one atomic write with no awaited cleanup after it: once
  committed, cancellation propagates with **no rollback**, so
  the stamp always matches the published/enabled state. If
  the commit write's outcome is ambiguous (it raised or was
  cancelled but may have persisted), the durable record is
  re-read before deciding — a verified commit stands; anything
  else rolls back and invalidates the stamp (pre-sync record
  restored) so a rolled-back sync can never claim it already
  succeeded.
- **No unintended global removal** — `tree.sync()` bulk-
  overwrites Discord's global commands with the tree's
  contents, so an enabled command whose cog is not loaded
  would be removed globally by a sync — and so would a
  command that exists only on Discord (another instance, a
  deleted cog), which has no local config entry at all.
  AutoSync fetches Discord's published set and refuses such a
  sync, listing the commands; it also refuses when that fetch
  fails and removal cannot be ruled out. Load their cog(s),
  disable them via Red's slash settings, or opt in with
  `[p]autosync set allow_global_removal true` (the result
  then warns what was removed). A loaded but disabled command
  is not protected once a baseline exists — removing it is
  your intended disable; on the first run it is protected by
  the removal preview above.
- **Sanitized error records** — failures persist as structured
  records (timestamp, phase, error class, redacted one-line
  message, rollback outcome, journal phase); paths, URLs,
  webhook paths, bearer/JWT/dotted tokens, provider keys,
  quoted names/values, IPs, IDs and mentions are stripped.
  Only the last five are kept. Host logs are stricter still:
  **phase and error class only**, never exception text or
  tracebacks. Host log retention is governed by your host/Red
  logging setup and is separate from the cog's bounded error
  history.
- **Rate guard + retry** — minimum 15 minutes between
  auto-syncs; a changed build inside the interval waits and
  retries in-process. Manual and startup syncs serialize on one
  lock and refresh state inside it, so overlapping requests
  coalesce instead of double-syncing.
- **Owner DM** — result or failure, with counts and the
  proposed/preserved lists (`notify_owner` setting).
  Preserved commands are labelled *not re-enabled*. Delivery
  is never embed-only: DMs and embed replies also carry a
  plain one-line summary as message content, so the headline
  survives embed-suppressed clients and notifications.
  Delivery paginates in full instead of truncating: removal
  previews, refusals and results put the decision, counts,
  write state and next step first, then every name, warning
  and instruction across as many pages as needed (global
  page markers, markdown spans closed/reopened at breaks).
  The stored result is a bounded summary; structured result
  details beside it preserve every name set, so status
  reconstructs the full history. A closed-DM prefix reply
  falls back to one public note total, not one per page.
- **Filters** — default all loaded cogs; restrict with
  `[p]autosync include`, exclude with `[p]autosync exclude`
  (syntax below). Filters constrain what AutoSync enables and
  verifies; Discord publication is global, so enabled commands
  outside the filter that are in the tree publish with
  everything else. Enabled/intended is not proof of
  publication, though: status partitions outside-filter
  commands by Discord's fetched published set — **verified
  published**, **verified missing**, or **not verified** when
  the fetch is unavailable — and a sync result only claims
  outside-filter publication for commands in the actual sync
  result (enabled outside-filter commands absent from it are
  reported not published). AutoSync never disables them to
  enforce a filter. A failed sync rolls back commands it newly
  enabled.

### Commands (owner only)

Replies are ephemeral (slash) or DM (prefix).

- `[p]autosync` / `[p]autosync status` / `/autosync status` —
  status: recovery state and removal warnings first (journal,
  first-run removal preview, Discord-only commands,
  outside-filter publication state, unreadable inputs shown
  as unknown, never empty), then current/last stamp, policy
  switches, selected packages, enabled count, baseline state,
  filters, proposed/will-enable/preserved lists, last
  result/error and error-history count. Details paginate in
  full across ephemeral replies instead of truncating; slow
  interaction commands defer ephemerally before doing work.
  If Discord's published set was not fetched (no
  `get_commands`/fetch surface), Discord-only state reads
  **not checked** with a warning — never "up to date / no
  warnings" for a set nobody checked. Status also compares
  three sets — config-enabled, the local tree, and Discord's
  published set — and names any drift: enabled/in-tree
  commands **missing from Discord**, enabled commands
  **missing from the local tree**, in-tree-but-not-enabled
  commands, and disabled commands still published. An
  unchanged stamp is only a build identity, not proof of
  publication: "up to date" requires all three sets verified
  matching. Every remedial instruction is generated from the
  same typed next-sync plan status displays
  (will-enable / preserved-disabled / proposed / not planned,
  with the first-run preview overriding the plan), so a
  command the plan will re-enable is never also described as
  removed without re-enabling, and no command is both missing
  from Discord and claimed published. Status is read-only and
  never syncs to repair drift; run `[p]autosync now`
  (removal guard still applies) or fix the named cause first. Instruction prefixes
  use the invocation's clean prefix (`@BotName`, never the
  raw `<@id>` mention); with no invocation prefix (slash,
  startup DM) AutoSync shows the shortest textual valid
  prefix, because Red's prefix-list order is
  storage/matching order, not a primary-prefix guarantee
- `[p]autosync now` — force sync now (enable policy applies)
- `[p]autosync set enable_new <true|false>` — auto-enable new
  commands (default false)
- `[p]autosync set allow_reenable <true|false>` — re-enable
  commands you disabled (default false)
- `[p]autosync set notify_owner <true|false>` — DM results
  (default true)
- `[p]autosync set allow_global_removal <true|false>` — permit
  syncs that remove enabled-but-unloaded commands from Discord
  globally, and confirm first-run removals previewed in status
  (default false)
- `[p]autosync include <packages>` — restrict set; one string,
  space/comma separated, trailing `*` = prefix, e.g.
  `[p]autosync include foo bar*`. Empty/`show` displays the
  current filter; `clear` clears it. (One string because slash
  commands have no variadic option.)
- `[p]autosync exclude <packages>` — exclude packages, same
  one-string form (no prefixes); empty/`show` displays, `clear`
  clears.

### Deploy alias

Pair with a one-command deploy (adjust paths/service):

```bash
alias secdeploy='cd ~/your-bot && git pull && systemctl --user restart your-bot && sleep 5 && journalctl --user -u your-bot -n 30 --no-pager | grep -iE "sync|loaded|error"'
```

### Prior art

Injabie3's `slashsync` cog (lui-cogs-v3, Red Cog Index) syncs on
connect and exposes a manual sync command. AutoSync differs by
syncing only on stamp change, enumerating hybrid roots, verifying
before stamping, rate-limit retry, owner notification, and
preserving owner-disabled commands.

No end user data stored (sync stamp/result, seen command
names/types, owner filters/settings, transient sync journal,
and last five sanitized error records only).

---

## batch — many commands, one message

Run several commands from one message, one per line:

```
[p]batch
ping
remind 2h check the load
# comments and blank lines are ignored
!echo prefix per line is optional
```

Handy for setup sequences — enabling cogs, applying settings,
checking status — without sending ten separate messages.
Prefix-only; slash commands have no multiline input. No slash
sync needed.

### Safety model

Batch grants **no extra authority**. Each line runs through Red's
full dispatch pipeline as the invoking user: ignore lists,
allow/block lists, global checks, command/cog/parent checks,
permissions, guild disabled-command lists, cooldowns, and
converters all apply exactly as if the line had been typed alone.
Anyone may batch; every line is judged on its own checks. One line
failing never aborts the batch.

The ✅/❌ summary reports each line by **line number, canonical
command name, and sanitized outcome only** — line arguments are
never repeated in Batch's own summary or log lines (error
messages can embed the argument that failed, so outcomes are
fixed phrases
like `bad argument — run it alone for detail`). Long summaries
paginate by whole lines under Discord's 2000-character limit,
every page sent with mentions suppressed. Scope note: Red,
other cogs, callbacks and error handlers still see each line
as typed and may log arguments under their own policies —
Batch's guarantee covers only its own summaries and logs.

**Adverse mod actions are excluded by default** (`ban`, `hackban`,
`softban`, `massban`, `tempban`, `kick`, `modkick`, `mute`,
`unmute`, `warn`, `voiceban`, `voicemute`, `voiceunmute`, `unban`, plus
`purge`, `clean`, `cleanup`, `massrole`, `slowmode`, `nuke`
and common `mod …` qualified variants): they often run
confirmation flows, and batch must never
steamroll those. Run them one at a time. Exclusion is applied
only after the **complete canonical command path** has been
resolved through groups and aliases — `m k` is judged as
`mod kick` — so a nested alias cannot slip through. A line whose
complete path cannot be determined unambiguously (for example a
group whose callback arguments are parsed before its subcommand
trigger, so a later token might be the real subcommand) is
declined with an explanation rather than invoked on a guess.
Subcommand resolution follows Red's `Group.invoke` word
semantics exactly. The trigger is a plain whitespace-delimited
word with quotes literal, so `mod "kick"` does **not** invoke
`mod kick` in either group mode — the parent group fallback
runs with the quoted word as its argument, and Batch judges
that actual parent path (allowing it is not a bypass, because
execution is the parent too; if the parent itself is excluded,
the line is blocked as the parent). Trigger case rules are
per group: `mod KICK` is not `mod kick` under a case-sensitive
group even on a `case_insensitive` bot, and folds only when
that group itself is `case_insensitive`.

#### Playful `kick`?

In a stock Red install, top-level `kick` is the mod kick, so it is
excluded by default. If your bot repurposes `kick` as a harmless
action and the real mod kick lives under a group, swap the entries:

```
[p]batchset adverse remove kick
[p]batchset adverse add mod kick
```

Adverse entries are canonical qualified command names (aliases
resolve to the canonical name before the check, so list the
canonical name); listing a group (e.g. `mod`) excludes everything
under it. Defaults cover stock Red mod/destructive actions;
add destructive third-party commands for your install.
Existing installs keep their stored list — run
`[p]batchset adverse reset` to adopt new defaults.

### Usage

- `[p]batch` + one command per line. Cap configurable
  (default 10, hard maximum 25). Nested `batch` is rejected.
- `[p]batch --dry-run` previews without executing: each line is
  resolved to its complete command path, the global checks run
  with `call_once=True` exactly as in real dispatch, Red's
  authoritative guild-enabled state (`command.is_enabled(guild)`
  plus the `_config` disabled lists — the same state `prepare()`
  consults at invoke time) is checked for parent and child, and
  checks are evaluated for every command on the path, so a
  permitted parent cannot mask a denied child, and each check
  sees the runtime context state for its group mode
  (`invoked_parents` as the typed trigger strings, aliases
  preserved; `invoked_subcommand`/`subcommand_passed`
  reconstructed). Nothing is
  invoked and arguments, cooldowns, and hooks are not evaluated,
  so a passing line is labelled **unverified** (⚠️), not success
  — it can still fail when run for real. Check predicates
  themselves do run, as they would for a real invocation.
- Attachments and reply references from the batch message are not
  carried into lines; pass arguments explicitly.

### Owner settings

- `[p]batchset` — show cap, cooldown, excluded commands
- `[p]batchset cap <1-25>` — max commands per batch
- `[p]batchset cooldown <seconds>` — per-user batch cooldown
  (default 30s; batch amplifies output, so keep some limit).
  Invalid submissions (empty / over cap) do not consume the
  cooldown, one batch per user may run at a time, and expired
  cooldown timestamps are pruned from memory in bounded chunks
  (flat per-check cost at any table size).
- `[p]batchset timeout <seconds>` — per-line timeout
  (default 120s, 0 = off, max 3600). A timed-out line is
  cancelled and reported as a timeout failure — even if the
  command's callback consumes the cancellation and returns
  normally, it is never reported as success and no
  `command_completion` event is emitted for it. The same
  holds when the batch itself is cancelled externally, with
  the timeout on or off, and when a callback cancellation is
  absorbed inside the framework (`ctx.command_failed` set on a
  normal return, e.g. awaiting a cancelled dependency) — that
  line counts as failed, never as success. The command may
  still complete in the background, so check before retrying.
- `[p]batchset adverse` — list excluded commands
- `[p]batchset adverse add <qualified name>` — exclude a command
- `[p]batchset adverse remove <qualified name>` — allow it again
- `[p]batchset adverse reset` — restore defaults

### Prior art

Red core's **Alias** cog maps one shortcut to one command string,
and **fifo** (Bobloy) schedules commands for later; neither runs
several commands from one message with per-line permission
fidelity, adverse-action exclusion, dry-run preview, and a
per-line summary. batch is built for that gap.

No end user data stored (owner configuration only; cooldown
timestamps are in memory).

---

## Privacy

Neither cog stores end user data. AutoSync stores sync stamps,
seen command names/types, owner settings, a transient journal, and
the last five sanitized error records. Batch stores owner
configuration only; cooldown timestamps live in memory. Details in
each cog's section above and its `info.json` data statement.

## Development

```
python3 scripts/ci.py
```

Runs the pure-core suites (including CI's own outcome
accounting) plus a real-framework integration suite
(definition hashing of real app commands, Batch timeout,
external and absorbed callback cancellation, quoted-trigger
and per-group case resolution against real Red groups,
Discord-only detection, Red `is_enabled`, cog package
import). Passed, failed and skipped suites are counted
distinctly — a skip is never reported as a pass — each suite
runs under a per-suite deadline (`--timeout`, default 300s),
discovery is verified against `tests/test_*.py` so an
unlisted test file fails the run, and a suite executing zero
checks without explicitly skipping fails. The real-framework
suite skips when discord.py/Red are not installed; GitHub
Actions (`.github/workflows/ci.yml`) runs everything on
Windows and Linux with Python 3.11 and Red-DiscordBot 3.5.26
installed, with `--require-no-skip`, where a missing framework
fails the build. No Discord connection needed either way.

## License

MIT, Warren Productions.
