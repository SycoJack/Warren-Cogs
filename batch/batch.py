"""Batch cog — run several commands from one message.

``[p]batch`` then one command per line::

    [p]batch
    ping
    remind 2h check the load

Lines may optionally start with the bot prefix; blank lines and
``#`` comments are ignored; cap is configurable (default 10, hard
maximum 25); nested ``batch`` is rejected. Prefix-only — slash has
no multiline input, and a modal is not worth it for this.

Dispatch: each line runs through Red's full pipeline on a
synthetic copy of the invoking message with the line as its
content: ``message_eligible_as_command`` (ignore lists,
allow/block), ``get_context``, ``bot.can_run(call_once=True)``
(global once-checks, as ``Bot.invoke`` does), then
``command.invoke`` (command/cog/parent checks incl. Red's
disabled-command and permissions rules, cooldowns, converters,
hooks). That is deliberate: everything applies exactly as if the
line had been typed alone. Batch grants no extra authority —
anyone may batch, but every line is governed by its own checks.
The batch command itself is cooldown-limited per user
(configurable, default 30s) since it amplifies output. Invalid
submissions (empty / over cap) do not consume the cooldown, and
expired cooldown timestamps are pruned.

Adverse mod actions are excluded by default with a per-line
error: they often run confirmation flows and batch must never
steamroll those. The list is owner-configurable by canonical
qualified command name (``[p]batchset adverse``). Policy is
applied only after the complete canonical command path has been
resolved through groups and aliases, so ``m k`` is judged as
``mod kick``; a line whose complete path cannot be determined
unambiguously (e.g. a group whose callback arguments are parsed
before its subcommand trigger) is declined, never guessed.
Resolution mirrors ``Group.invoke`` word semantics: the trigger
is a plain whitespace-delimited word with quotes literal, so
``mod "kick"`` does not invoke ``mod kick`` in either group
mode — the parent group fallback runs with the quoted word as
its argument, and Batch judges that actual parent path (no
bypass: execution is the parent too). Trigger case rules are
each group's own ``case_insensitive``, not bot-wide.

Alias cog interaction: batch judges whatever command object
``get_context`` resolves. If Red's Alias cog (or any alias layer)
resolves a typed alias to the canonical command — including
straight to a nested leaf, e.g. ``k`` -> the ``mod kick`` command
object — resolution starts from that canonical path and adverse
policy applies to it, so an alias cannot smuggle an adverse
action past the exclusion list. If an alias does not resolve
(``get_context`` finds no command), the line is declined as
unknown and never guessed or echoed.

One batch per user at a time: a second batch from a user whose
batch is still running is declined immediately (the in-flight
guard is taken before any await, so concurrent submissions
cannot both slip through), without consuming the cooldown. Each
line also runs under a per-line timeout (``[p]batchset timeout``,
default 120s, 0 disables, clamped to 3600s): on expiry the line
is cancelled where possible and reported as timed out — never
as success, even if the callback consumes the cancellation and
returns normally, and no command_completion event is emitted
for it — with the caveat that work it already handed off may
still complete in the background; check before retrying. The
same holds for external cancellation of the batch itself: a
cancelled line never emits command_completion. The same holds
for a callback cancellation absorbed inside the framework
(``ctx.command_failed`` set on a normal return, e.g. awaiting a
cancelled dependency): the line counts as failed, never as
success. Subcommand resolution follows each group's case
rules exactly as Red would run it.

Dry run: ``[p]batch --dry-run`` as the first line previews the
batch — each line is resolved, the global checks run with
``call_once=True`` exactly as in real dispatch, guild
disabled-command lists are consulted explicitly (Red enforces
them at invoke time, which preview never reaches), declared bot
permissions are checked best-effort, and ``can_run`` is
evaluated for every command on the resolved path (parent and
child), each check seeing the runtime context state for its
group mode (``invoked_parents`` as typed trigger strings,
``invoked_subcommand``/``subcommand_passed`` reconstructed).
Nothing is invoked and arguments/cooldowns/hooks are not
evaluated, so a passing line is labelled unverified, not success.

Results: a summary reply lists the line number, canonical command
name, and a sanitized outcome per line — never the line's
arguments, which may be sensitive and which the summary would
otherwise repeat after the original message is gone. Batch logs
likewise carry only line number, command name, and error class.
That guarantee covers Batch's own summaries and logs only: Red
core, other cogs, command callbacks, check predicates and error
handlers see each line exactly as if typed alone and may log or
echo its arguments themselves.
Summaries paginate by whole lines under Discord's 2000-character
limit, every page sent with mentions suppressed. Completion/error
events are still dispatched for metrics and Red's error handler.
Commands still send their own output as usual; the summary is in
addition. One line failing never aborts the batch.

Attachments/reply references from the batch message are NOT
carried into lines (each line stands alone), so reply-dependent
commands do not work inside a batch — pass arguments instead.

Logic (parsing, cap, resolution, exclusion, summary format) lives
in batch_core.py — pure and unit-tested.
"""

import asyncio
import copy
import logging
import re
import time

import discord
from redbot.core import Config, commands

from . import batch_core as core

log = logging.getLogger("red.batch")
__version__ = "1.4.0"

_USER_MENTION = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION = re.compile(r"<@&(\d+)>")


class Batch(commands.Cog):
    """Batch commands: [p]batch then one command per line."""

    def __init__(self, bot, clock=time.monotonic):
        self.bot = bot
        # Injectable monotonic clock (tests drive a fake one; no
        # test should depend on real time advancing).
        self._clock = clock
        self.config = Config.get_conf(
            self, identifier=719101, force_registration=True)
        self.config.register_global(
            max_commands=core.DEFAULT_MAX_COMMANDS,
            cooldown_seconds=core.DEFAULT_COOLDOWN_SECONDS,
            adverse_commands=sorted(core.DEFAULT_ADVERSE_COMMANDS),
            line_timeout_seconds=core.DEFAULT_TIMEOUT_SECONDS,
        )
        # user_id -> monotonic timestamp of last valid batch.
        # In-memory only; expired entries are pruned amortized
        # (see core.cooldown_remaining). Nothing about end users
        # is stored.
        self._last_batch = {}
        self._cooldown_prune_state = {}
        # user_ids with a batch currently running.
        self._in_flight = set()

    async def _settings(self):
        return (
            await self.config.max_commands(),
            core.normalize_cooldown(
                await self.config.cooldown_seconds()),
            core.normalize_adverse(
                await self.config.adverse_commands()),
            core.normalize_timeout(
                await self.config.line_timeout_seconds()),
        )

    async def _send(self, ctx, text):
        # Every cog reply suppresses mentions: summaries and
        # settings echoes must never ping from echoed names.
        await ctx.send(
            text, allowed_mentions=discord.AllowedMentions.none())

    def _synthetic_message(self, ctx, line):
        """Copy of the invoking message carrying one batch line."""
        msg = copy.copy(ctx.message)
        prefix = ctx.prefix or "!"
        msg.content = f"{prefix}{line}"
        # Lines stand alone: don't leak the batch message's
        # attachments, stickers, or reply reference into lines.
        msg.attachments = []
        msg.stickers = []
        msg.reference = None
        # Recompute mentions from the line itself; converters mostly
        # parse the string, but some commands read message.mentions.
        # IDs are deduplicated (first occurrence wins), matching
        # how Discord reports mentions on a real message.
        # discord.py sets mention_everyone only for a real mass
        # mention by an author allowed to make one; mirror that
        # instead of a substring guess (code spans, escapes and
        # embedded forms do not count).
        perms = getattr(
            ctx.author, "guild_permissions", None)
        allowed = True
        if perms is not None:
            allowed = bool(
                getattr(perms, "mention_everyone", False)
                or getattr(perms, "administrator", False))
        msg.mention_everyone = bool(
            allowed and core.contains_everyone_mention(line))
        mentions = []
        seen_users = set()
        for uid in _USER_MENTION.findall(line):
            if uid in seen_users:
                continue
            seen_users.add(uid)
            user = None
            if ctx.guild is not None:
                user = ctx.guild.get_member(int(uid))
            if user is None:
                user = self.bot.get_user(int(uid))
            if user is not None:
                mentions.append(user)
        msg.mentions = mentions
        role_mentions = []
        seen_roles = set()
        if ctx.guild is not None:
            for rid in _ROLE_MENTION.findall(line):
                if rid in seen_roles:
                    continue
                seen_roles.add(rid)
                role = ctx.guild.get_role(int(rid))
                if role is not None:
                    role_mentions.append(role)
        msg.role_mentions = role_mentions
        # channel_mentions is a read-only cached_slot_property in
        # discord.py 2.7.1 (backing slot _cs_channel_mentions);
        # assigning it raises AttributeError. Clear the cached
        # slots instead so channel_mentions / raw_*_mentions /
        # clean_content recompute from the new content on access.
        for slot in ("_cs_channel_mentions", "_cs_raw_mentions",
                     "_cs_raw_channel_mentions",
                     "_cs_raw_role_mentions", "_cs_clean_content",
                     "_cs_system_content"):
            try:
                delattr(msg, slot)
            except AttributeError:
                pass
        return msg

    async def _resolve_line(self, ctx, line, adverse):
        """Resolve one line to its complete canonical path.

        Returns ``(line_ctx, resolved_path, command_name, error)``;
        on error the first two are None and ``command_name`` is the
        canonical (partial) path or a placeholder — never a typed
        token, which may be a sensitive argument. Shared by real
        runs and dry runs so both judge the same resolved command,
        and policy is applied here, after resolution, never to the
        typed text."""
        msg = self._synthetic_message(ctx, line)
        # Red's global gate: ignored guild/channel/category,
        # allow/block lists, bot authors. Same gate a typed
        # command passes in process_commands.
        eligible = getattr(
            self.bot, "message_eligible_as_command", None)
        if eligible is not None and not await eligible(msg):
            return (None, None, "(unresolved)",
                    "did not run (disabled here or blocked)")
        line_ctx = await self.bot.get_context(msg)
        # Preview/disabled/permission checks read guild/me/channel
        # off the line context; backfill from the invoking context
        # if the framework left them unset, so preview judges the
        # same guild execution would run in.
        for attr in ("guild", "me", "channel", "author"):
            if getattr(line_ctx, attr, None) is None:
                value = getattr(ctx, attr, None)
                if value is not None:
                    try:
                        setattr(line_ctx, attr, value)
                    except AttributeError:
                        pass
        command = getattr(line_ctx, "command", None)
        if command is None:
            return None, None, "(unknown)", core.UNKNOWN_REASON
        remaining = core.remaining_tokens(
            line, command, view=getattr(line_ctx, "view", None))
        # Bot flag is only a fallback: each group's own
        # case_insensitive governs its children's triggers.
        resolved, error = core.resolve_command_path(
            command, remaining,
            case_insensitive=bool(
                getattr(self.bot, "case_insensitive", False)))
        name = (resolved.qualified_name if resolved is not None
                else "(unresolved)")
        if error is not None:
            return None, None, name, error
        # Nested batch by identity as well as by canonical name,
        # so an alias (or a future grouping) of this cog's own
        # command cannot recurse.
        for seen in resolved.commands:
            if (getattr(seen, "name", None) == "batch"
                    and getattr(seen, "cog", None) is self):
                return None, None, name, core.NESTED_REASON
        rejection = core.classify_resolved(
            resolved.qualified_name, adverse=adverse)
        if rejection is not None:
            return None, None, name, rejection
        return line_ctx, resolved, name, None

    async def _run_line(self, ctx, line, adverse, line_number,
                        timeout=core.DEFAULT_TIMEOUT_SECONDS):
        holder = {}
        state = core.LineExecutionState()
        holder["state"] = state
        try:
            name, ok, detail = await core.run_with_timeout(
                self._run_line_inner(
                    ctx, line, adverse, line_number, holder),
                timeout, execution_state=state)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            name = holder.get("command_name", "(unresolved)")
            core.log_line_error(log, line_number, name, exc)
            return name, False, core.TIMEOUT_REASON
        if state.timed_out:
            # Defence in depth: a consumed cancellation that
            # somehow returned success is still a timeout.
            return name, False, core.TIMEOUT_REASON
        if state.cancelled:
            return name, False, core.CANCELLED_REASON
        return name, ok, detail

    async def _run_line_inner(self, ctx, line, adverse,
                              line_number, holder):
        """Dispatch one line; return (command_name, ok, detail)."""
        command_name = "(unresolved)"
        try:
            line_ctx, resolved, command_name, error = \
                await self._resolve_line(ctx, line, adverse)
            holder["command_name"] = command_name
            if error is not None:
                return command_name, False, error
            ok, detail = await core.dispatch_line(
                self.bot,
                line_ctx,
                make_check_failure=commands.CheckFailure,
                command_error_types=(commands.CommandError,),
                adverse=adverse,
                logger=log,
                resolved_path=resolved,
                line_number=line_number,
                execution_state=holder.get("state"),
                case_insensitive=bool(
                    getattr(self.bot, "case_insensitive", False)),
            )
            return command_name, ok, detail
        except Exception as exc:
            # Never let one line kill the batch. Log line number,
            # command name, and error class only — the exception
            # message and the line itself can carry arguments.
            core.log_line_error(
                log, line_number, command_name, exc)
            return command_name, False, core.GENERIC_ERROR

    async def _dry_run_line(self, ctx, line, adverse, line_number,
                            timeout=core.DEFAULT_TIMEOUT_SECONDS):
        holder = {}
        state = core.LineExecutionState()
        holder["state"] = state
        try:
            name, ok, detail = await core.run_with_timeout(
                self._dry_run_line_inner(
                    ctx, line, adverse, line_number, holder),
                timeout, execution_state=state)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            name = holder.get("command_name", "(unresolved)")
            core.log_line_error(log, line_number, name, exc)
            return name, False, core.TIMEOUT_REASON
        if state.timed_out:
            return name, False, core.TIMEOUT_REASON
        if state.cancelled:
            return name, False, core.CANCELLED_REASON
        return name, ok, detail

    async def _dry_run_line_inner(self, ctx, line, adverse,
                                  line_number, holder):
        """Preview one line; return (command_name, ok, detail).

        Resolves the complete path and evaluates checks along it
        (global call_once checks plus parent and child can_run)
        without invoking. A pass is unverified: arguments,
        cooldowns, hooks, and execution were not evaluated."""
        command_name = "(unresolved)"
        try:
            line_ctx, resolved, command_name, error = \
                await self._resolve_line(ctx, line, adverse)
            holder["command_name"] = command_name
            if error is not None:
                return command_name, False, error
            ok, detail = await core.preview_resolved_path(
                self.bot, line_ctx, resolved,
                command_error_types=(commands.CommandError,),
                execution_state=holder.get("state"))
            return command_name, ok, detail
        except Exception as exc:
            core.log_line_error(
                log, line_number, command_name, exc)
            return command_name, False, core.GENERIC_ERROR

    @commands.command(name="batch")
    async def batch(self, ctx, *, body: str = ""):
        """Run commands in bulk: one per line after [p]batch.

        Example:
        [p]batch
        ping
        remind 2h check the load

        Blank lines and # comments ignored. Adverse mod actions
        can't batch (confirm flow). Prefix-only.
        `[p]batch --dry-run` previews checks without executing;
        a passing line is unverified, not a success guarantee.
        """
        # In-flight guard first, synchronously before any await,
        # so two concurrent batches from one user cannot both
        # slip through. A declined second batch consumes no
        # cooldown.
        user_id = ctx.author.id
        if user_id in self._in_flight:
            await self._send(
                ctx,
                "You already have a batch running — wait for it "
                "to finish.")
            return
        self._in_flight.add(user_id)
        try:
            max_commands, cooldown, adverse, timeout = \
                await self._settings()
            remaining = core.cooldown_remaining(
                self._last_batch, user_id, self._clock(), cooldown,
                prune_state=self._cooldown_prune_state)
            if remaining > 0:
                await self._send(
                    ctx,
                    f"Batch is on cooldown — try again in "
                    f"{remaining:.0f}s.")
                return
            dry_run, body = core.split_dry_run(body)
            commands_list, error = core.parse_batch(
                body, max_commands=max_commands,
                prefix=ctx.prefix or "!")
            if error:
                # Invalid submission: nothing ran and the
                # cooldown is not consumed.
                await self._send(ctx, error)
                return
            # Consume the cooldown only for a valid submission,
            # synchronously before any line runs.
            if cooldown > 0:
                self._last_batch[user_id] = self._clock()
            results = []
            for line_number, line in enumerate(commands_list, 1):
                if dry_run:
                    name, ok, detail = await self._dry_run_line(
                        ctx, line, adverse, line_number,
                        timeout=timeout)
                else:
                    name, ok, detail = await self._run_line(
                        ctx, line, adverse, line_number,
                        timeout=timeout)
                results.append((line_number, name, ok, detail))
            for page in core.paginate_summary(
                    results, dry_run=dry_run):
                await self._send(ctx, page)
        finally:
            self._in_flight.discard(user_id)

    @commands.group(name="batchset", invoke_without_command=True)
    @commands.is_owner()
    async def batchset(self, ctx):
        """Show or change batch settings (owner only)."""
        max_commands, cooldown, adverse, timeout = \
            await self._settings()
        timeout_text = f"{timeout:g}s" if timeout > 0 else "off"
        header = (
            f"Batch settings: cap **{max_commands}** commands, "
            f"cooldown **{cooldown:g}s** per user, per-line "
            f"timeout **{timeout_text}**.\n"
            f"Excluded (adverse) commands:")
        for page in core.paginate_name_list(adverse, header):
            await self._send(ctx, page)

    @batchset.command(name="cap")
    @commands.is_owner()
    async def batchset_cap(self, ctx, max_commands: int):
        """Set the maximum commands per batch (1-25)."""
        if not 1 <= max_commands <= core.MAX_COMMANDS_LIMIT:
            await self._send(
                ctx,
                f"Cap must be between 1 and "
                f"{core.MAX_COMMANDS_LIMIT}.")
            return
        await self.config.max_commands.set(max_commands)
        await self._send(ctx, f"Batch cap set to {max_commands}.")

    @batchset.command(name="cooldown")
    @commands.is_owner()
    async def batchset_cooldown(self, ctx, seconds: float):
        """Set the per-user batch cooldown in seconds (0-3600)."""
        if not 0 <= seconds <= core.MAX_COOLDOWN_SECONDS:
            await self._send(
                ctx, "Cooldown must be between 0 and 3600s.")
            return
        await self.config.cooldown_seconds.set(seconds)
        # Prune under the new window so a shortened cooldown
        # frees users (and the dict) immediately.
        core.prune_cooldowns(
            self._last_batch, self._clock(),
            core.normalize_cooldown(seconds))
        await self._send(
            ctx, f"Batch cooldown set to {seconds:g}s.")

    @batchset.command(name="timeout")
    @commands.is_owner()
    async def batchset_timeout(self, ctx, seconds: float):
        """Set the per-line timeout in seconds (0-3600, 0=off).

        On expiry the line is cancelled where possible; work it
        already handed off may still complete in the background.
        """
        if not 0 <= seconds <= core.MAX_TIMEOUT_SECONDS:
            await self._send(
                ctx, "Timeout must be between 0 and 3600s "
                     "(0 disables it).")
            return
        await self.config.line_timeout_seconds.set(seconds)
        if seconds > 0:
            await self._send(
                ctx, f"Batch per-line timeout set to {seconds:g}s.")
        else:
            await self._send(ctx, "Batch per-line timeout off.")

    @batchset.group(name="adverse", invoke_without_command=True)
    @commands.is_owner()
    async def batchset_adverse(self, ctx):
        """List commands excluded from batch (qualified names)."""
        _, _, adverse, _ = await self._settings()
        for page in core.paginate_name_list(
                adverse, "Excluded from batch:"):
            await self._send(ctx, page)

    @batchset_adverse.command(name="add")
    @commands.is_owner()
    async def batchset_adverse_add(self, ctx, *, qualified_name: str):
        """Exclude a command from batch, e.g. `mod kick`."""
        name = core.validate_adverse_name(qualified_name)
        if name is None:
            # Never echo the rejected input back.
            await self._send(
                ctx,
                "Give a qualified command name: 1-"
                f"{core.MAX_ADVERSE_TOKENS} plain name tokens "
                "(letters, digits, - or _), e.g. `mod kick`.")
            return
        async with self.config.adverse_commands() as adverse:
            if name not in adverse:
                adverse.append(name)
        await self._send(
            ctx, f"`{core.escape_echo(name)}` excluded from batch.")

    @batchset_adverse.command(name="remove")
    @commands.is_owner()
    async def batchset_adverse_remove(
            self, ctx, *, qualified_name: str):
        """Allow a command in batch again, e.g. playful `kick`."""
        # Removal accepts the stored spelling even if it would
        # fail add-side validation (hand-edited config), but the
        # echo is always escaped and capped.
        name = " ".join(qualified_name.strip().lower().split())
        if not name or len(name) > core.MAX_ADVERSE_NAME_LENGTH:
            await self._send(ctx, "Give a qualified command name.")
            return
        async with self.config.adverse_commands() as adverse:
            if name in adverse:
                adverse.remove(name)
        await self._send(
            ctx, f"`{core.escape_echo(name)}` may batch again.")

    @batchset_adverse.command(name="reset")
    @commands.is_owner()
    async def batchset_adverse_reset(self, ctx):
        """Restore the default adverse-command exclusion list."""
        await self.config.adverse_commands.set(
            sorted(core.DEFAULT_ADVERSE_COMMANDS))
        await self._send(ctx, "Adverse list reset to defaults.")
