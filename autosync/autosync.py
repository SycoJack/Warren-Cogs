"""Red cog: startup slash auto-sync.

On load, after ready + settle delay, syncs the app-command tree —
only when the version stamp (env AUTOSYNC_VERSION or cog version,
git HEAD of this cog's own directory, selected package set, hash
of the selected command definitions, enable policy) changed since
the last verified sync.

Enable policy is safe by default (see sync_core): commands the
owner deliberately disabled are preserved, proposed/new commands
are only auto-enabled after the owner opts in (`[p]autosync set
enable_new true`), and the first run is always a preview that
DMs the owner the proposed list instead of enabling anything
new — even if an opt-in was set before that first sync; the
opt-in then applies on the next restart or manual sync. Hybrid
roots enumerated, expected set verified before the record is
saved, failure retains the stamp, rolls back anything this sync
newly enabled, records the last error, and DMs the owner;
15-minute rate guard with in-process retry. Manual syncs,
startup syncs, status snapshots and every config change
(include/exclude/set) serialize on one lock, and sync state is
refreshed inside it, so config writes can never interleave with
a sync's reads.

The global-removal guard also fetches Discord's published
commands: a command existing only on Discord (no config entry,
no loaded cog) would be deleted by a global sync, so the sync
refuses — as it does when that fetch fails — unless the owner
set allow_global_removal. A failure after the success-record
save was attempted invalidates the stamp (pre-sync record
restored), so a rolled-back sync never claims it succeeded;
cleanup failure after a recorded success never rolls it back.

Package filters constrain what AutoSync enables and verifies,
not global publication: Red's tree.sync() publishes every
command in the global tree, including enabled commands outside
the filter. Status partitions enabled/intended outside-filter
commands by Discord's fetched published set (verified
published / verified missing / not verified) instead of
claiming publication from config alone, and its remedial
guidance is generated from the same typed next-sync plan it
displays; a sync result only claims outside-filter
publication for commands in the actual sync result. Nothing
outside the filter is silently disabled. Include/exclude with
no argument (or `show`) displays the current filter and changes nothing;
the explicit token `clear` clears it.

First run / fresh config: before the first write, the exact
remote-minus-outgoing removal set is previewed and the sync
refuses (nothing written, no failure recorded) until the owner
confirms with allow_global_removal — a loaded-but-disabled
command cannot be told apart from a missing enablement record
without a baseline. Status shows the same preview, warnings
and recovery state first, paginated in full; unreadable inputs
render as unknown, never empty. Interaction commands defer
ephemerally before any slow work. Host logs record phase and
error class only (never exception text or tracebacks); host
log retention is governed by the host/Red logging setup and
is separate from the cog's bounded, sanitized error history.
Once the success record commits, cancellation propagates with
no rollback; an ambiguous commit is verified by re-reading
the durable record before any rollback decision.

Delivery is never embed-only and never truncated: owner DMs
and replies paginate in full (decision/counts/next step
first, every name/warning/instruction preserved, markdown
spans closed/reopened at page breaks, global page markers),
each page carrying a plain one-line summary as message
content. A closed-DM prefix reply falls back to one public
note total, not one per page. The stored result is a bounded
summary; the structured result_details beside it preserve
every name set for status. Status never claims clean for an
unchecked Discord published set (no get_commands/fetch
surface reads "not checked", not "no Discord-only
commands") and never claims "Up to date" from an unchanged
stamp alone: it compares config-enabled, local-tree and
Discord-published sets and names any drift (missing from
Discord, enabled but missing from the tree, in-tree but not
enabled, disabled but still published); status is read-only
and does not sync to repair drift. Instruction prefixes use
ctx.clean_prefix / a
deterministic display choice from Red's prefix list (whose
order is not a primary-prefix guarantee), never the raw
mention form.
"""
import asyncio
import copy
import logging
import os
import subprocess
import time

import discord
from redbot.core import Config, commands

from . import sync_core

log = logging.getLogger("red.autosync")
__version__ = "1.5.5"

_SETTABLE = ("enable_new", "allow_reenable", "notify_owner",
             "allow_global_removal")


def _log_failure(phase, exc):
    """Host-log a failure as phase + error class ONLY (N2).

    Exception text and tracebacks can carry paths, URLs,
    tokens and chained provider messages; none of that reaches
    retained host logs. Detail lives in the cog's bounded,
    sanitized error history and owner replies instead."""
    log.warning("slash auto-sync phase=%s error=%s",
                phase, type(exc).__name__)
_COG_DIR = os.path.dirname(os.path.abspath(__file__))
_EMBED_COLOR = 0x2B6CB0
_EMBED_ERROR_COLOR = 0x9B2C2C


def _embed(text):
    """Wrap one already-paginated page in a grouped embed;
    warnings/failures get the error color. Pages arrive
    <=1900 chars from sync_core.paginate_message; the 4096
    description cap here is a safety net, never the delivery
    length limit."""
    bad = any(mark in text for mark in
              ("FAILED", "⚠️", "❌", "Needs attention"))
    return discord.Embed(
        description=sync_core.truncate_message(text, 4096),
        color=_EMBED_ERROR_COLOR if bad else _EMBED_COLOR)


class AutoSync(commands.Cog):
    """Deploy unification: enable + sync slash commands on change."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=719100, force_registration=True)
        self.config.register_global(
            # Single result record: {stamp, at, result, known,
            # proposed, last_error, last_error_at}. Written in
            # one set() after a verified sync (or, for a failure,
            # with stamp/at/result/known/proposed preserved and
            # only the last-error fields updated), so the record
            # can never be persisted half-updated or interleaved
            # by overlapping syncs/config changes. `known` is the
            # seen-command baseline; `proposed` is the subset
            # only ever proposed, kept separate so proposed and
            # owner-disabled commands stay distinguishable.
            sync_record={},
            # Legacy keys (pre-1.1), read once for migration when
            # sync_record is empty; no longer written.
            sync_last_stamp="", sync_last_at=0, sync_last_result="",
            include_packages=[], include_prefixes=[], exclude_packages=[],
            # Single-key include filter {packages, prefixes},
            # written atomically; the two legacy keys above are
            # read once for migration and no longer written.
            include_filter={},
            # Safe defaults: do not auto-enable new commands and
            # never re-enable owner-disabled ones until the owner
            # explicitly opts in. allow_global_removal guards
            # against tree.sync() removing enabled commands
            # whose cog is not loaded. See sync_core docstring.
            enable_new=False, allow_reenable=False,
            notify_owner=True, allow_global_removal=False)
        self._sync_task = None
        self._sync_lock = asyncio.Lock()
        # Bumped after every completed sync; a manual `now` that
        # waited on the lock while another sync completed is
        # satisfied by that sync instead of syncing twice.
        self._sync_generation = 0

    async def cog_load(self):
        self._sync_task = asyncio.create_task(self._startup_auto_sync())

    async def cog_unload(self):
        task, self._sync_task = self._sync_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _git_commit(self):
        def _run():
            try:
                # cwd pinned to this cog's directory: the bot
                # process may run from an unrelated repo (or no
                # repo), and its HEAD is not this cog's version.
                return subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"],
                    text=True, timeout=10, cwd=_COG_DIR,
                    stderr=subprocess.DEVNULL).strip()
            except Exception:
                return "unknown"
        return await asyncio.to_thread(_run)

    async def _filter_snapshot(self):
        """(selected, outside, filters): {package: [cogs]} for
        the owner's filter and for everything not selected, plus
        (include, prefixes, exclude) as stored. Callers hold the
        sync lock, so the three filter reads and the cog list
        cannot interleave with a config write. This cog is
        always in the selected set so /autosync is enumerated
        and hashed; the enable policy still decides whether it
        is enabled."""
        by_pkg = sync_core.group_cogs_by_package(
            list(self.bot.cogs.values()))
        include, prefixes = await self._include_filter()
        exclude = await self.config.exclude_packages()
        selected_names = sync_core.select_packages(
            by_pkg, include=include, prefixes=prefixes,
            exclude=exclude)
        if "autosync" in by_pkg:
            selected_names = sorted(set(selected_names) | {"autosync"})
        selected = {p: by_pkg[p] for p in selected_names if p in by_pkg}
        outside = {p: cogs for p, cogs in by_pkg.items()
                   if p not in selected}
        return selected, outside, (include or [], prefixes or [],
                                   exclude or [])

    async def _include_filter(self):
        """(packages, prefixes) from the single-key include
        filter, migrating the legacy two-key form on read."""
        stored = await self.config.include_filter() or {}
        if stored:
            return (list(stored.get("packages") or []),
                    list(stored.get("prefixes") or []))
        return (await self.config.include_packages() or [],
                await self.config.include_prefixes() or [])

    async def _selected_packages(self):
        selected, _outside, _filters = await self._filter_snapshot()
        return selected

    async def _policy(self):
        return (bool(await self.config.enable_new()),
                bool(await self.config.allow_reenable()))

    async def _record(self):
        """Last sync record, migrating legacy keys on read. A
        legacy record has no known baseline, so the next sync is
        a first-run preview (nothing new enabled)."""
        record = await self.config.sync_record() or {}
        if record:
            return record
        legacy_stamp = await self.config.sync_last_stamp()
        if legacy_stamp:
            return {"stamp": legacy_stamp,
                    "at": await self.config.sync_last_at() or 0,
                    "result": await self.config.sync_last_result()}
        return {}

    async def _stamp_for(self, selected, enable_new, allow_reenable):
        roots = sync_core.enumerate_app_roots(
            sync_core.flatten_cogs(selected))
        version = os.environ.get("AUTOSYNC_VERSION", __version__)
        return sync_core.make_stamp(
            version, await self._git_commit(),
            packages=sorted(selected),
            definitions=sync_core.definitions_hash(roots),
            enable_new=enable_new, allow_reenable=allow_reenable)

    async def _run_sync(self, force=False, prefix='!'):
        """One serialized sync. All state (packages, definitions,
        policy, record, baseline, proposed list) is refreshed
        *inside* the lock, and config changes take the same lock,
        so a sync that waited behind another sync or a config
        write acts on one consistent snapshot. Persists exactly
        one result record per completed sync; a failure persists
        only the last error, preserving stamp/baseline/proposed."""
        generation = self._sync_generation
        async with self._sync_lock:
            record = {}
            # Snapshot of the record as this sync found it,
            # taken before execute_sync mutates anything. If
            # the success-record save fails after possibly
            # persisting, rollback invalidates the stamp by
            # restoring this snapshot (see _save_failure).
            pre_sync_record = None
            failure_recorded = False

            async def _save_failure(message, error_record=None):
                # Preserve stamp/at/result/known/proposed/journal
                # exactly; only the error fields move. Errors
                # persist as structured, sanitized records (see
                # sync_core), history capped at
                # ERROR_HISTORY_LIMIT, never raw exception text.
                nonlocal failure_recorded, record
                if error_record is None:
                    error_record = sync_core.make_error_record(
                        RuntimeError(message), phase="sync",
                        at=time.time())
                if error_record.get("invalidate_stamp") \
                        and pre_sync_record is not None:
                    # The success save may have persisted before
                    # raising and the sync was rolled back:
                    # restore stamp/at/result/known/proposed to
                    # the pre-sync snapshot so no stamp claims
                    # the rolled-back sync succeeded. Error
                    # history still accumulates below.
                    updated = copy.deepcopy(pre_sync_record)
                    updated["error_history"] = list(
                        record.get("error_history") or [])
                else:
                    updated = dict(record)
                updated["last_error"] = \
                    sync_core.format_error_record(error_record)
                updated["last_error_record"] = error_record
                updated["last_error_at"] = time.time()
                history = list(record.get("error_history") or [])
                history.append(error_record)
                updated["error_history"] = history[
                    -sync_core.ERROR_HISTORY_LIMIT:]
                await self.config.sync_record.set(updated)
                record = updated
                failure_recorded = True

            async def _save_journal(journal):
                nonlocal record
                updated = dict(record)
                if journal is None:
                    updated.pop("journal", None)
                else:
                    updated["journal"] = journal
                await self.config.sync_record.set(updated)
                record = updated

            try:
                selected, outside, _filters = \
                    await self._filter_snapshot()
                enable_new, allow_reenable = await self._policy()
                record = await self._record()
                pre_sync_record = copy.deepcopy(record)
                stamp = await self._stamp_for(
                    selected, enable_new, allow_reenable)
                if stamp == record.get("stamp") and (
                        not force
                        or generation != self._sync_generation) \
                        and not sync_core.journal_pending(
                            record.get("journal")):
                    # Auto-sync with an unchanged stamp, or a
                    # manual `now` whose wait overlapped a
                    # completed sync of the same stamp: already
                    # done, do not burn the Discord rate limit
                    # syncing again.
                    return sync_core.format_already_synced(stamp)
                known = [sync_core.key_from_str(k)
                         for k in record.get("known") or []]
                proposed = [sync_core.key_from_str(k)
                            for k in record.get("proposed") or []]

                async def _save(saved_stamp, result, known_strs,
                                proposed_strs,
                                result_details=None):
                    # One atomic write: success record saved
                    # and journal cleared together (the new
                    # record has no journal key). Core's later
                    # journal-clear is best-effort cleanup; its
                    # failure cannot roll this back.
                    nonlocal record
                    updated = {
                        "stamp": saved_stamp, "at": time.time(),
                        # Bounded display summary; the full
                        # structured history rides beside it in
                        # the same atomic write.
                        "result": result,
                        "result_details": result_details or {},
                        "known": known_strs,
                        "proposed": proposed_strs,
                        "last_error": "", "last_error_at": 0,
                        "error_history": list(
                            record.get("error_history") or [])[
                            -sync_core.ERROR_HISTORY_LIMIT:]}
                    await self.config.sync_record.set(updated)
                    record = updated

                result = await sync_core.execute_sync(
                    bot=self.bot, cogs_by_package=selected,
                    stamp=stamp, save_record=_save,
                    save_failure=_save_failure,
                    known_keys=known, proposed_keys=proposed,
                    outside_roots=sync_core.enumerate_app_roots(
                        sync_core.flatten_cogs(outside)),
                    enable_new=enable_new,
                    allow_reenable=allow_reenable,
                    baseline_established="known" in record,
                    save_journal=_save_journal,
                    pending_journal=record.get("journal"),
                    allow_global_removal=bool(
                        await self.config.allow_global_removal()),
                    record_stamp=record.get("stamp", ""),
                    # Ambiguous-commit verification re-reads
                    # the durable record fresh from config,
                    # never the in-memory snapshot.
                    read_record=lambda: self.config.sync_record(),
                    prefix=prefix,
                    app_command_types={
                        1: discord.AppCommandType.chat_input,
                        2: discord.AppCommandType.user,
                        3: discord.AppCommandType.message})
            except sync_core.RemovalPreviewRequired:
                # Read-only first-run preview refusal: recording
                # a failure would itself be a write. Status
                # re-derives the preview live.
                raise
            except Exception as exc:
                if not failure_recorded:
                    # Failure before execute_sync's own error
                    # recording (snapshot/policy/stamp): record it
                    # the same way, best-effort.
                    try:
                        if not record:
                            record = await self._record()
                        await _save_failure(
                            sync_core.sanitize_error_text(exc),
                            sync_core.make_error_record(
                                exc, phase="prepare",
                                at=time.time()))
                    except Exception as record_exc:
                        _log_failure("record_failure", record_exc)
                raise
            self._sync_generation += 1
            return result

    async def _resolve_prefix(self, ctx=None):
        """Prefix to show in instructions. From a context, the
        *clean* prefix (a mention invocation reads ``@BotName``,
        never the raw ``<@id>`` of ctx.prefix). Slash contexts
        have no prefix, and startup has no context: fall back
        to Red's valid-prefix list via display_prefix (Red
        gives no primary-prefix guarantee — list order is
        storage/matching order, mentions appended — so
        prefixes[0] is not assumed primary). '!' only when
        nothing is determinable."""
        clean = None
        if ctx is not None:
            try:
                clean = getattr(ctx, "clean_prefix", None)
            except Exception:
                clean = None  # display string; never fatal
        if clean:
            return clean
        get_prefixes = getattr(self.bot, "get_valid_prefixes",
                               None)
        if callable(get_prefixes):
            try:
                return sync_core.display_prefix(
                    await get_prefixes())
            except Exception as exc:
                _log_failure("prefix", exc)
        return "!"

    async def _dm_owner(self, text):
        """DM every owner the full text, paginated — never
        truncated to one message. Each page carries the plain
        one-line summary (plus page marker) as content, full
        page in the embed. One owner's closed DMs stop that
        owner's remaining pages (logged) without blocking the
        other owners."""
        if not await self.config.notify_owner():
            return
        pages = sync_core.paginate_message(text)
        summary = sync_core.plain_summary(text)
        for oid in (getattr(self.bot, "owner_ids", None) or []):
            try:
                user = self.bot.get_user(oid) or \
                    await self.bot.fetch_user(oid)
                for index, page in enumerate(pages):
                    content = summary
                    if len(pages) > 1:
                        content += (f" (page {index + 1}/"
                                    f"{len(pages)})")
                    await user.send(content, embed=_embed(page))
            except Exception as exc:
                # One owner's closed DMs must not block the
                # rest, but the failure is logged, never
                # swallowed, and remaining pages to that owner
                # are not attempted into closed DMs.
                _log_failure("dm_owner", exc)

    async def _startup_auto_sync(self):
        prefix = '!'
        try:
            await self.bot.wait_until_ready()
            await asyncio.sleep(10)

            async def _fetch():
                # Snapshot under the lock so the decision cannot
                # interleave with a config write or a manual
                # sync; _run_sync re-reads everything inside the
                # lock before acting anyway.
                async with self._sync_lock:
                    selected, _outside, _filters = \
                        await self._filter_snapshot()
                    enable_new, allow_reenable = await self._policy()
                    record = await self._record()
                    stamp = await self._stamp_for(
                        selected, enable_new, allow_reenable)
                    if sync_core.journal_pending(
                            record.get("journal")):
                        # A pending journal must reconcile even
                        # when the stamp is unchanged.
                        stamp += "|journal-pending"
                    return (stamp, record.get("stamp", ""),
                            record.get("at", 0) or 0)

            # Not prefixes[0]: Red's list order is not a
            # primary-prefix guarantee (see _resolve_prefix).
            prefix = await self._resolve_prefix()

            async def _do_sync(_stamp):
                # Stamp is refreshed inside the lock; the value
                # the decision loop computed may be stale by the
                # time a queued manual sync finishes.
                return await self._run_sync(prefix=prefix)

            action, detail = await sync_core.startup_auto_sync(
                fetch_state=_fetch, clock=time.time,
                sleep=asyncio.sleep, do_sync=_do_sync)
            # Action only: detail carries command names and
            # stamps, which stay in owner DMs/status.
            log.info("slash auto-sync phase=startup action=%s",
                     action)
            if action == "synced" and not detail.startswith(
                    sync_core.ALREADY_SYNCED_PREFIX):
                await self._dm_owner(detail)
        except asyncio.CancelledError:
            raise
        except sync_core.DetailedRefusal as exc:
            # Preview/global-removal refusal: DM the full
            # paginated decision, never a truncated line.
            _log_failure("removal_preview", exc)
            await self._dm_owner(str(exc))
        except Exception as exc:
            _log_failure("startup_sync", exc)
            await self._dm_owner(
                "Slash auto-sync FAILED ("
                f"{type(exc).__name__}: "
                f"{sync_core.sanitize_error_text(exc)}). "
                "Stamp not updated; next restart retries. "
                f"`{prefix}autosync now` to force.")

    async def _reply(self, ctx, text, embed=False,
                     summary=None, page_label=None):
        """Deliver the full text, paginated — never truncated
        to one message. Interaction: ephemeral pages. Prefix:
        DM pages; on any DM failure (closed DMs), exactly one
        public fallback note that leaks none of the reply
        text, and no further pages are attempted. Returns
        True when every page was delivered."""
        pages = sync_core.paginate_message(text)
        headline = summary or sync_core.plain_summary(text)
        if ctx.interaction:
            for index, page in enumerate(pages):
                if embed:
                    content = headline
                    label = page_label
                    if label is None and len(pages) > 1:
                        label = (f"(page {index + 1}/"
                                 f"{len(pages)})")
                    if label:
                        content += " " + label
                    await ctx.send(content, ephemeral=True,
                                   embed=_embed(page))
                else:
                    await ctx.send(page, ephemeral=True)
            return True
        delivered = 0
        try:
            for index, page in enumerate(pages):
                if embed:
                    content = headline
                    label = page_label
                    if label is None and len(pages) > 1:
                        label = (f"(page {index + 1}/"
                                 f"{len(pages)})")
                    if label:
                        content += " " + label
                    await ctx.author.send(
                        content, embed=_embed(page))
                else:
                    await ctx.author.send(page)
                delivered += 1
        except Exception as exc:
            # Prefix invocation with closed DMs (Forbidden):
            # log it and fall back to ONE channel note that
            # does not leak the owner-only reply text in
            # public — however many pages remained.
            _log_failure("reply_dm", exc)
            scope = ("the full AutoSync reply" if delivered
                     else "the AutoSync reply")
            try:
                await ctx.send(
                    f"I couldn't DM you {scope} (your DMs may "
                    "be closed). Use the `/autosync` slash "
                    "command for a private reply, or open DMs "
                    "and retry.")
            except Exception as fallback_exc:
                _log_failure("reply_fallback", fallback_exc)
                raise
            return False
        return True

    async def _defer(self, ctx):
        """Acknowledge an interaction ephemerally before any
        slow work (lock waits, remote fetch, sync), so a delayed
        fetch cannot lose the response window (A7). Prefix
        invocations have nothing to defer."""
        if ctx.interaction:
            await ctx.defer(ephemeral=True)

    async def _reply_pages(self, ctx, pages):
        """Deliver pre-paginated pages (status) with one
        consistent headline summary plus each page's global
        marker. Stops at the first undeliverable page: a
        closed-DM prefix invocation gets one public fallback
        total from _reply, never one per page."""
        if not pages:
            return True
        headline = sync_core.plain_summary(pages[0])
        for index, page in enumerate(pages):
            label = (f"(page {index + 1}/{len(pages)})"
                     if len(pages) > 1 else None)
            if not await self._reply(
                    ctx, page, embed=True, summary=headline,
                    page_label=label):
                return False
        return True

    async def _status_pages(self, prefix='!'):
        # One consistent snapshot under the lock: filters,
        # policy, record, plan and outside-filter publication
        # all describe the same moment, even if a sync or config
        # change was in flight when status was invoked.
        async with self._sync_lock:
            selected, outside, filters = await self._filter_snapshot()
            include, prefixes, exclude = filters
            enable_new, allow_reenable = await self._policy()
            notify_owner = bool(await self.config.notify_owner())
            record = await self._record()
            roots = sync_core.enumerate_app_roots(
                sync_core.flatten_cogs(selected))
            outside_roots = sync_core.enumerate_app_roots(
                sync_core.flatten_cogs(outside))
            baseline = "known" in record
            # Preview the plan without changing anything: what
            # would be proposed / preserved on the next sync.
            # An unreadable enabled list is unknown, never an
            # empty set: the plan fields render as unknown.
            unknown_inputs = []
            try:
                enabled = await sync_core.enabled_keys(self.bot)
            except Exception as exc:
                _log_failure("status_enabled", exc)
                enabled = None
                unknown_inputs.append("enabled commands")
            if enabled is None:
                preserved = proposed = to_enable = None
                enabled_count = None
            else:
                known = [sync_core.key_from_str(k)
                         for k in record.get("known") or []]
                proposed_keys = [sync_core.key_from_str(k)
                                 for k in record.get("proposed")
                                 or []]
                plan = sync_core.plan_enable(
                    roots, enabled, known, enable_new=enable_new,
                    allow_reenable=allow_reenable,
                    baseline_established=baseline,
                    proposed_keys=proposed_keys)
                # Mirror execute_sync: a needs_reconcile
                # journal under the recorded stamp forces its
                # rolled-back commands back to will-enable,
                # whatever the policy plan alone would say.
                force_keys = sync_core.journal_force_enable_keys(
                    record.get("journal"),
                    record.get("stamp", ""))
                if force_keys:
                    for bucket in ("preserved_disabled",
                                   "proposed_new"):
                        moved = [
                            c for c in plan[bucket]
                            if sync_core.command_key(c)
                            in force_keys]
                        plan[bucket] = [
                            c for c in plan[bucket]
                            if c not in moved]
                        plan["to_enable"].extend(moved)
                # Typed display names: a chat-input `demo` and
                # a user `demo` are different commands, and
                # status guidance is matched to this plan by
                # typed key, never by bare name.
                def _typed(cmds):
                    return [sync_core.display_key(
                        sync_core.command_key(c)) for c in cmds]
                preserved = _typed(plan["preserved_disabled"])
                proposed = _typed(plan["proposed_new"])
                to_enable = _typed(plan["to_enable"])
                enabled_count = len(enabled)
            # Discord-only commands: published remotely with no
            # loaded root. Fetch failure is reported as unknown
            # (sync refuses in that state), never as none. On
            # the first run, also preview the exact
            # remote-minus-outgoing removal set (A4). The same
            # fetched set feeds publication drift (WC-1):
            # config-enabled vs local tree vs published, so an
            # unchanged stamp cannot claim "Up to date" over
            # commands missing from Discord or from the tree.
            # Status stays read-only — drift is reported with a
            # manual next step, never auto-synced away.
            remote_only = []
            first_run_removals = []
            remote_status = "not checked"
            tree_cmds = None
            remote = None
            get_tree = getattr(self.bot.tree, "get_commands", None)
            if callable(get_tree):
                try:
                    tree_cmds = list(get_tree() or [])
                except Exception as exc:
                    _log_failure("status_tree", exc)
                    tree_cmds = None
                    unknown_inputs.append("local command tree")
                try:
                    remote = await sync_core.remote_command_keys(
                        self.bot)
                except Exception as exc:
                    _log_failure("status_remote", exc)
                    remote_status = (
                        "unknown: fetch failed ("
                        + type(exc).__name__ + ")")
                    unknown_inputs.append(
                        "Discord published commands")
                else:
                    if remote is not None:
                        if tree_cmds is None:
                            # Fetched, but nothing trustworthy to
                            # compare against: not "checked".
                            remote_status = (
                                "unknown: local command tree "
                                "unreadable")
                        else:
                            remote_status = "checked"
                            remote_only = [
                                sync_core.display_key(k) for k in
                                sync_core.remote_only_keys(
                                    remote, tree_cmds,
                                    list(roots)
                                    + list(outside_roots))]
                            if not baseline:
                                first_run_removals = [
                                    sync_core.display_key(k)
                                    for k in
                                    sync_core.removal_keys(
                                        remote,
                                        {sync_core.command_key(c)
                                         for c in tree_cmds})]
            drift = sync_core.publication_drift(
                enabled, tree_cmds, remote,
                list(roots) + list(outside_roots))
            # Outside-filter publication is judged against the
            # fetched remote set above, never from config
            # alone (WC-2): verified published / verified
            # missing / not verified (remote is None).
            outside_status = sync_core.outside_filter_status(
                enabled, roots, outside_roots, remote)

            def _drift_names(field):
                keys = drift[field]
                if keys is None:
                    return None
                return [sync_core.display_key(k) for k in keys]
            return sync_core.format_sync_status_pages(
                current_stamp=await self._stamp_for(
                    selected, enable_new, allow_reenable),
                last_stamp=record.get("stamp", ""),
                last_at=record.get("at") or None,
                last_result=record.get("result", ""),
                last_error=record.get("last_error", ""),
                enable_new=enable_new,
                allow_reenable=allow_reenable,
                notify_owner=notify_owner,
                include_packages=include,
                include_prefixes=prefixes,
                exclude_packages=exclude,
                preserved=preserved,
                proposed=proposed,
                to_enable=to_enable,
                outside_published=outside_status["published"],
                outside_enabled_missing=outside_status[
                    "missing"],
                outside_enabled_unknown=outside_status[
                    "unknown"],
                journal=record.get("journal"),
                allow_global_removal=bool(
                    await self.config.allow_global_removal()),
                selected_packages=sorted(selected),
                enabled_count=enabled_count,
                baseline_established=baseline,
                error_history_count=len(
                    record.get("error_history") or []),
                remote_only=remote_only,
                remote_status=remote_status,
                missing_published=_drift_names(
                    "missing_published"),
                enabled_missing_tree=_drift_names(
                    "enabled_missing_tree"),
                tree_not_enabled=_drift_names(
                    "tree_not_enabled"),
                published_disabled=_drift_names(
                    "published_disabled"),
                first_run_removals=first_run_removals,
                unknown_inputs=unknown_inputs, prefix=prefix,
                last_result_details=record.get(
                    "result_details"),
                last_error_record=record.get(
                    "last_error_record"))

    async def _status_text(self):
        """First status page (warnings/recovery first)."""
        return (await self._status_pages())[0]

    @commands.hybrid_group(name="autosync", invoke_without_command=True,
                           description="Slash auto-sync (owner)")
    @commands.is_owner()
    async def autosync(self, ctx):
        """Slash auto-sync status. See subcommands: status, now,
        include, exclude, set."""
        await self._defer(ctx)
        await self._reply_pages(
            ctx, await self._status_pages(
                await self._resolve_prefix(ctx)))

    @autosync.command(name="status",
                      description="Slash auto-sync status (owner)")
    @commands.is_owner()
    async def autosync_status(self, ctx):
        await self._defer(ctx)
        await self._reply_pages(
            ctx, await self._status_pages(
                await self._resolve_prefix(ctx)))

    @autosync.command(name="now",
                      description="Force sync now; enable policy still applies (owner)")
    @commands.is_owner()
    async def autosync_now(self, ctx):
        await self._defer(ctx)
        try:
            result = await self._run_sync(
                force=True,
                prefix=await self._resolve_prefix(ctx))
        except sync_core.DetailedRefusal as exc:
            # Full paginated refusal (preview or global
            # removal), not a sanitized/truncated line.
            result = str(exc)
        except Exception as exc:
            result = (
                f"Slash sync FAILED ({type(exc).__name__}: "
                f"{sync_core.sanitize_error_text(exc)}). "
                "Stamp not updated.")
        await self._reply(ctx, result, embed=True)

    @autosync.command(
        name="include",
        description="Show/set/clear include filter, one string (owner)")
    @commands.is_owner()
    async def autosync_include(self, ctx, *, packages: str = ""):
        """Show, set or clear the include filter. Empty (or
        `show`) displays the current filter and changes nothing.
        `clear` clears it (all loaded cogs). Otherwise one
        string, space/comma separated; trailing * = prefix, e.g.
        `foo bar*`, replacing the current filter. Filters
        control what AutoSync enables/verifies, not global
        publication: filtering never unpublishes an enabled
        command, and status reports outside-filter commands
        as verified published / verified missing / not
        verified against Discord's fetched set."""
        await self._defer(ctx)
        try:
            action, pkgs, prefixes = sync_core.parse_filter_command(
                packages, allow_prefix=True)
        except ValueError as exc:
            await self._reply(ctx, f"Invalid include filter: {exc} "
                              "Nothing changed.")
            return
        prefix = await self._resolve_prefix(ctx)
        async with self._sync_lock:
            if action == "show":
                current_pkgs, current_prefixes = \
                    await self._include_filter()
                text = (
                    "Current include packages="
                    f"{current_pkgs} prefixes={current_prefixes} "
                    "(empty = all loaded cogs). Pass package names "
                    "to replace, or `clear` to clear.")
            else:
                # One config key, one write: packages and
                # prefixes can never be persisted half-updated.
                await self.config.include_filter.set(
                    {"packages": pkgs, "prefixes": prefixes})
                text = ("Include filter cleared (all loaded cogs)."
                        if action == "clear" else
                        f"Include packages={pkgs} "
                        f"prefixes={prefixes}.")
                text += (f" Applies on `{prefix}"
                         "autosync now` or next "
                         "restart.")
        await self._reply(ctx, text)

    @autosync.command(
        name="exclude",
        description="Show/set/clear exclude filter, one string (owner)")
    @commands.is_owner()
    async def autosync_exclude(self, ctx, *, packages: str = ""):
        """Show, set or clear the exclude filter. Empty (or
        `show`) displays the current filter and changes nothing.
        `clear` clears it. Otherwise one string, space/comma
        separated, e.g. `foo bar`, replacing the current filter.
        Filters control what AutoSync enables/verifies, not
        global publication: already-enabled commands outside
        the filter remain published and are warned about in
        status."""
        await self._defer(ctx)
        try:
            action, pkgs, _prefixes = sync_core.parse_filter_command(
                packages, allow_prefix=False)
        except ValueError as exc:
            await self._reply(ctx, f"Invalid exclude filter: {exc} "
                              "Nothing changed.")
            return
        prefix = await self._resolve_prefix(ctx)
        async with self._sync_lock:
            if action == "show":
                text = (
                    "Current exclude packages="
                    f"{await self.config.exclude_packages() or []}. "
                    "Pass package names to replace, or `clear` "
                    "to clear.")
            else:
                await self.config.exclude_packages.set(pkgs)
                text = ("Exclude filter cleared."
                        if action == "clear" else
                        f"Excluded: {pkgs}.")
                text += (f" Applies on `{prefix}"
                         "autosync now` or next "
                         "restart.")
        await self._reply(ctx, text)

    @autosync.command(
        name="set",
        description="Set enable_new/allow_reenable/notify_owner/allow_global_removal (owner)")
    @commands.is_owner()
    async def autosync_set(self, ctx, setting: str, value: str):
        """Set a boolean: enable_new (auto-enable proposed/new
        commands; the first run is still a preview),
        allow_reenable (re-enable commands you disabled),
        notify_owner (DM sync results), allow_global_removal
        (permit a sync that removes enabled commands whose cog
        is not loaded from Discord globally, and confirm
        first-run removals previewed in status). Enable/removal
        switches default to false; notify_owner defaults true."""
        await self._defer(ctx)
        if setting not in _SETTABLE:
            await self._reply(
                ctx, f"Unknown setting `{setting}`. "
                f"Choose: {', '.join(_SETTABLE)}.")
            return
        try:
            parsed = sync_core.parse_bool(value)
        except ValueError as exc:
            await self._reply(ctx, f"Invalid value: {exc} "
                              "Nothing changed.")
            return
        async with self._sync_lock:
            await getattr(self.config, setting).set(parsed)
        prefix = await self._resolve_prefix(ctx)
        await self._reply(
            ctx, f"{setting} = {str(parsed).lower()}. "
            f"Applies on `{prefix}autosync now` or next restart.")
