"""Tests for warren-cogs batch. Run: python3 -m pytest tests/
or python3 tests/test_batch_core.py

Core tests are pure. Cog tests import the real batch package with
discord.py / Red mocked in sys.modules (neither is installed in
the test environment), covering import, registration via setup(),
and end-to-end batch behaviour against a fake bot/context."""
import asyncio
import importlib.util
import logging
import math
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "batch_core",
    Path(__file__).resolve().parents[1] / "batch" / "batch_core.py")
bc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bc)

MARKER = "SECRET-MARKER-7f3a9"


def test_normalize_and_parse():
    assert bc.normalize_line("  ping  ") == "ping"
    assert bc.normalize_line("!ping") == "ping"
    assert bc.normalize_line("?ping", prefix="?") == "ping"
    assert bc.normalize_line("# note") is None
    assert bc.normalize_line("   ") is None
    cmds, err = bc.parse_batch("\n# heading\n\n!ping\nremind 2h x\n")
    assert err is None and cmds == ["ping", "remind 2h x"]
    cmds, err = bc.parse_batch("")
    assert cmds == [] and "Usage" in err


def test_cap_configurable():
    ten = "\n".join(f"ping {i}" for i in range(10))
    cmds, err = bc.parse_batch(ten)
    assert err is None and len(cmds) == 10
    cmds, err = bc.parse_batch(ten + "\nping 11")
    assert cmds == [] and "capped at 10" in err
    cmds, err = bc.parse_batch("a\nb\nc", max_commands=2)
    assert cmds == [] and "capped at 2" in err
    cmds, err = bc.parse_batch("a\nb\nc", max_commands=25)
    assert err is None and len(cmds) == 3
    # Hard maximum applies even if config was hand-edited higher.
    many = "\n".join(f"ping {i}" for i in range(26))
    cmds, err = bc.parse_batch(many, max_commands=1000)
    assert cmds == [] and "capped at 25" in err


def test_adverse_defaults_include_mod_kick():
    for name in ("ban", "hackban", "softban", "massban", "mute",
                 "warn", "kick", "modkick", "tempban", "voiceban",
                 "purge", "clean", "cleanup", "massrole",
                 "slowmode", "nuke",
                 # Qualified variants + group-prefix matching.
                 "mod kick", "mod ban", "mod purge", "mod cleanup",
                 "mod massrole", "mod slowmode", "mod nuke",
                 "cleanup messages", "cleanup user",
                 "massrole add", "slowmode 5"):
        assert bc.classify_resolved(name) is not None, name
    assert bc.classify_resolved("ping") is None
    assert bc.classify_resolved("batch") is not None  # no nesting
    assert bc.classify_resolved("") == "unknown command"
    # Canonicalisation: case does not matter, aliases resolve to
    # the canonical name before this check (see nested tests).
    assert bc.classify_resolved("BAN") is not None
    assert bc.classify_resolved("massban") is not None


def test_playful_kick_config():
    # Bot where top-level kick is playful and mod kick is qualified:
    adverse = (bc.DEFAULT_ADVERSE_COMMANDS - {"kick"}) | {"mod kick"}
    assert bc.classify_resolved("kick", adverse=adverse) is None
    assert bc.classify_resolved("mod kick", adverse=adverse) is not None
    # Group listing excludes everything under it.
    assert bc.classify_resolved("mod ban", adverse={"mod"}) is not None
    # Empty adverse list allows everything except nesting.
    assert bc.classify_resolved("ban", adverse=[]) is None
    assert bc.classify_resolved("batch", adverse=[]) is not None


class _FakeCommand:
    def __init__(self, qualified, fail=None, aliases=(),
                 invoke_without_command=None, clean_params=None,
                 can_run_result=True, case_insensitive=None,
                 autohelp=False):
        self.qualified_name = qualified
        self.name = qualified.split()[-1]
        self.aliases = tuple(aliases)
        self.fail = fail
        self.invoke_without_command = invoke_without_command
        self.clean_params = clean_params or {}
        self.can_run_result = can_run_result
        # None = does not declare a per-group case rule (the
        # resolver fallback applies); True/False = the group's
        # own rule, as a real Red/discord.py Group declares.
        self.case_insensitive = case_insensitive
        self.autohelp = autohelp
        self.all_commands = {}
        self.parents = []
        self.cog = None
        self.enabled = True
        self.invoked = False
        self.invoke_count = 0
        self.error_dispatched = False
        self.error_dispatch_count = 0
        self.dispatched_errors = []
        self.can_run_calls = []
        self.can_run_states = []

    def add_sub(self, sub, *aliases):
        self.all_commands[sub.name] = sub
        for alias in aliases:
            self.all_commands[alias] = sub
        sub.parents = [self]
        if self.invoke_without_command is None:
            self.invoke_without_command = False
        return sub

    async def invoke(self, ctx):
        self.invoked = True
        self.invoke_count += 1
        if self.fail is not None:
            raise self.fail

    async def dispatch_error(self, ctx, error):
        self.error_dispatched = True
        self.error_dispatch_count += 1
        self.dispatched_errors.append(error)
        # discord.py dispatch_error sets command_failed and
        # dispatches the single command_error event.
        ctx.command_failed = True

    async def can_run(self, ctx):
        self.can_run_calls.append(
            getattr(getattr(ctx, "command", None),
                    "qualified_name", None))
        sub = getattr(ctx, "invoked_subcommand", None)
        self.can_run_states.append((
            getattr(getattr(ctx, "command", None),
                    "qualified_name", None),
            list(getattr(ctx, "invoked_parents", [])),
            getattr(sub, "qualified_name", sub),
            getattr(ctx, "invoked_with", None),
            getattr(ctx, "subcommand_passed", None),
        ))
        if isinstance(self.can_run_result, Exception):
            raise self.can_run_result
        return self.can_run_result


def _mod_group():
    mod = _FakeCommand("mod", invoke_without_command=False)
    kick = mod.add_sub(_FakeCommand("mod kick"), "k")
    ping = mod.add_sub(_FakeCommand("mod ping"), "p")
    return mod, kick, ping


def test_nested_alias_resolution_before_policy():
    mod, _kick, _ping = _mod_group()
    adverse = set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"}
    # Alias of the group + alias of the adverse child resolves to
    # the complete canonical path before policy is applied.
    resolved, error = bc.resolve_command_path(
        mod, ("k", "@user", MARKER))
    assert error is None
    assert resolved.qualified_name == "mod kick"
    assert bc.classify_resolved(
        resolved.qualified_name, adverse=adverse) is not None
    # Harmless nested alias resolves and is allowed.
    resolved, error = bc.resolve_command_path(mod, ("p", MARKER))
    assert error is None
    assert resolved.qualified_name == "mod ping"
    assert bc.classify_resolved(
        resolved.qualified_name, adverse=adverse) is None
    # Deeper nesting through two alias hops.
    admin = _FakeCommand("admin", invoke_without_command=False)
    tools = admin.add_sub(
        _FakeCommand("admin tools", invoke_without_command=False),
        "t")
    tools.add_sub(_FakeCommand("admin tools ban"), "b")
    resolved, error = bc.resolve_command_path(
        admin, ("t", "b", "@user"))
    assert error is None
    assert resolved.qualified_name == "admin tools ban"
    assert bc.classify_resolved(
        resolved.qualified_name,
        adverse={"admin tools ban"}) is not None
    # Unknown subcommand token: the group callback itself is the
    # complete path; the token is an argument and never surfaces.
    resolved, error = bc.resolve_command_path(mod, (MARKER,))
    assert error is None and resolved.qualified_name == "mod"
    assert MARKER not in resolved.qualified_name


def test_ambiguous_paths_declined():
    # Group callback arguments are parsed before the subcommand
    # trigger, so a later token could be the real subcommand.
    tools = _FakeCommand(
        "tools", invoke_without_command=False,
        clean_params={"amount": object()})
    tools.add_sub(_FakeCommand("tools ban"), "b")
    for tokens in (("5", "ban", "@user"), ("ban", "@user")):
        resolved, error = bc.resolve_command_path(tools, tokens)
        assert error == bc.AMBIGUOUS_REASON
        assert resolved.qualified_name == "tools"
    # The same group with invoke_without_command=True reads the
    # trigger first, so resolution is determinate.
    tools.invoke_without_command = True
    resolved, error = bc.resolve_command_path(
        tools, ("b", "@user"))
    assert error is None
    assert resolved.qualified_name == "tools ban"
    resolved, error = bc.resolve_command_path(tools, ("5",))
    assert error is None and resolved.qualified_name == "tools"
    # Case-sensitive by default (Red's default): "kick" matches
    # neither "Kick" nor "KICK", so the group callback is the
    # path the framework would run. Exact case resolves.
    group = _FakeCommand("g", invoke_without_command=False)
    group.all_commands = {
        "Kick": _FakeCommand("g alpha"),
        "KICK": _FakeCommand("g beta"),
    }
    resolved, error = bc.resolve_command_path(group, ("kick",))
    assert error is None and resolved.qualified_name == "g"
    resolved, error = bc.resolve_command_path(group, ("Kick",))
    assert error is None and resolved.qualified_name == "g alpha"
    resolved, error = bc.resolve_command_path(group, ("KICK",))
    assert error is None and resolved.qualified_name == "g beta"
    # With case folding in effect, the collision between
    # distinct subcommands is then ambiguous.
    resolved, error = bc.resolve_command_path(
        group, ("kick",), case_insensitive=True)
    assert error == bc.AMBIGUOUS_REASON
    # Subcommands whose aliases cannot be enumerated: a token
    # that matches no known name might be a hidden alias.
    hidden = _FakeCommand("h", invoke_without_command=False)
    child = _FakeCommand("h kick")
    child.aliases = None
    hidden.all_commands = None
    hidden.commands = [child]
    resolved, error = bc.resolve_command_path(hidden, ("k",))
    assert error == bc.AMBIGUOUS_REASON
    resolved, error = bc.resolve_command_path(hidden, ("kick",))
    assert error is None and resolved.qualified_name == "h kick"
    # A group that exposes no subcommand map at all.
    opaque = _FakeCommand("o", invoke_without_command=True)
    opaque.all_commands = None
    resolved, error = bc.resolve_command_path(opaque, ("x",))
    assert error == bc.AMBIGUOUS_REASON
    # Remaining-token derivation prefers the context view.
    view = SimpleNamespace(buffer="!m k @user", index=3)
    assert bc.remaining_tokens(
        "m k @user", _FakeCommand("mod"), view=view) == (
            "k", "@user")
    assert bc.remaining_tokens(
        "mod kick @user", _FakeCommand("mod kick")) == ("@user",)


def test_dry_run_split():
    assert bc.split_dry_run("--dry-run\nping") == (True, "ping")
    assert bc.split_dry_run("--dry-run ping\npong") == (
        True, "ping\npong")
    assert bc.split_dry_run("ping\n--dry-run") == (
        False, "ping\n--dry-run")
    assert bc.split_dry_run("# c\n--dry-run\nping") == (True, "ping")


def test_summary_and_sanitized_errors():
    out = bc.format_summary([
        (1, "ping", True, ""),
        (2, "mod kick", False, bc.ADVERSE_REASON),
    ])
    assert "1. `ping`" in out and "2. `mod kick`" in out
    assert "1/2 succeeded." in out and "✅" in out and "❌" in out
    out = bc.format_dry_run_summary(
        [(1, "ping", True, bc.DRY_RUN_DETAIL)])
    assert "unverified" in out and "⚠️" in out
    assert "✅" not in out and "would run" not in out
    assert "1/1 passed checks (unverified)." in out
    # A typed token that is not a plain command name never echoes.
    assert bc.sanitize_command_name(f"ping {MARKER}!") == (
        "(unresolved)")
    assert MARKER not in bc.sanitize_command_name(MARKER + "!")
    detail = bc.sanitize_detail("<@123> @everyone `x`")
    assert "<@" not in detail and "@everyone" not in detail
    assert "`" not in detail
    assert bc.truncate("a`b") == "a'b"

    class BadArgument(Exception):
        pass

    class CheckFailure(Exception):
        pass

    class CommandOnCooldown(Exception):
        retry_after = 12.4

    class Boom(Exception):
        pass

    # Raw exception messages (which embed arguments) never surface.
    described = bc.describe_error(BadArgument(MARKER))
    assert described.startswith("bad argument")
    assert MARKER not in described
    assert bc.describe_error(CheckFailure(MARKER)) == "checks failed"
    assert bc.describe_error(CommandOnCooldown(MARKER)) == (
        "on cooldown — retry in 12s")
    assert bc.describe_error(Boom(MARKER)) == bc.GENERIC_ERROR


def test_summary_pagination_long_errors():
    long_detail = " ".join(["word"] * 100)
    for count in (bc.DEFAULT_MAX_COMMANDS, bc.MAX_COMMANDS_LIMIT):
        results = [
            (i, f"cmd{i}", False, long_detail)
            for i in range(1, count + 1)
        ]
        pages = bc.paginate_summary(results)
        assert all(len(page) <= 2000 for page in pages), count
        seen = [
            int(n) for page in pages
            for n in re.findall(r"^❌ (\d+)\.", page, re.M)
        ]
        assert seen == list(range(1, count + 1)), count
        assert f"0/{count} succeeded." in pages[-1]
        if count == bc.MAX_COMMANDS_LIMIT:
            assert len(pages) > 1
            assert "(continued)" in pages[1]
    # Dry-run pages stay labelled unverified on every page.
    results = [
        (i, f"cmd{i}", True, bc.DRY_RUN_DETAIL)
        for i in range(1, bc.MAX_COMMANDS_LIMIT + 1)
    ]
    pages = bc.paginate_summary(results, dry_run=True)
    assert len(pages) > 1
    assert all("unverified" in page for page in pages)
    assert all(len(page) <= 2000 for page in pages)


class _FakeCtx:
    def __init__(self, command, invoked_with=None):
        self.command = command
        self.invoked_with = invoked_with or (
            command.name if command else "nope")
        self.invoked_parents = []
        self.invoked_subcommand = None
        self.subcommand_passed = None
        self.command_failed = False


class _FakeBot:
    def __init__(self, can_run_result=True):
        self.events = []
        self.can_run_calls = []
        self.can_run_result = can_run_result

    def dispatch(self, name, ctx):
        self.events.append(name)

    async def can_run(self, ctx, call_once=True):
        self.can_run_calls.append(call_once)
        return self.can_run_result


class _FakeLogger:
    def __init__(self):
        self.records = []

    def error(self, message, *args):
        self.records.append(message % args)


def test_dispatch_line():
    async def run():
        bot = _FakeBot()
        cmd = _FakeCommand("ping")
        ok, detail = await bc.dispatch_line(
            bot, _FakeCtx(cmd),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert ok and detail == "" and cmd.invoked
        assert bot.events == ["command", "command_completion"]
        assert bot.can_run_calls == [True]

        # Adverse resolved command never invokes.
        bot2 = _FakeBot()
        ban = _FakeCommand("massban")
        ok, detail = await bc.dispatch_line(
            bot2, _FakeCtx(ban),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert not ok and not ban.invoked and "adverse" in detail

        # Nested adverse path resolved through aliases is judged
        # on the complete canonical path, before any dispatch.
        mod, _kick, _ping = _mod_group()
        resolved, error = bc.resolve_command_path(mod, ("k", "x"))
        assert error is None
        bot3 = _FakeBot()
        ok, detail = await bc.dispatch_line(
            bot3, _FakeCtx(mod),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,),
            adverse={"mod kick"}, resolved_path=resolved)
        assert not ok and "adverse" in detail
        assert not mod.invoked and bot3.events == []

        # A group with no resolved path / remaining tokens is
        # declined as ambiguous rather than invoked on a guess.
        ok, detail = await bc.dispatch_line(
            _FakeBot(), _FakeCtx(mod),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert not ok and detail == bc.AMBIGUOUS_REASON
        assert not mod.invoked

        # Harmless nested path invokes the root (group dispatch
        # reaches the child exactly as a typed command would).
        resolved, error = bc.resolve_command_path(mod, ("p", "x"))
        assert error is None
        ok, detail = await bc.dispatch_line(
            _FakeBot(), _FakeCtx(mod),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,),
            adverse={"mod kick"}, resolved_path=resolved)
        assert ok and mod.invoked

        # Internal error collapses to generic public detail and
        # the log carries no argument / exception text.
        logger = _FakeLogger()
        bad = _FakeCommand("ping", fail=ValueError(MARKER))
        ok, detail = await bc.dispatch_line(
            _FakeBot(), _FakeCtx(bad),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,),
            logger=logger, line_number=3)
        assert not ok and detail == bc.GENERIC_ERROR
        assert bad.error_dispatched
        assert len(logger.records) == 1
        assert "line 3" in logger.records[0]
        assert "command=ping" in logger.records[0]
        assert "error=ValueError" in logger.records[0]
        assert MARKER not in logger.records[0]

        # Unknown command detail never echoes the typed token.
        ok, detail = await bc.dispatch_line(
            _FakeBot(), _FakeCtx(None, invoked_with=MARKER),
            make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert not ok and detail == "unknown command"
        assert MARKER not in detail

    asyncio.run(run())


def test_preview_resolved_path():
    async def run():
        class CheckFailure(Exception):
            pass

        # Permitted parent, denied child: preview must fail and
        # name the child, evaluating checks along the whole path.
        mod, _kick, ping = _mod_group()
        ping.can_run_result = False
        resolved, error = bc.resolve_command_path(mod, ("p",))
        assert error is None
        bot = _FakeBot()
        ok, detail = await bc.preview_resolved_path(
            bot, _FakeCtx(mod), resolved,
            command_error_types=(CheckFailure,))
        assert not ok and "mod ping" in detail
        assert mod.can_run_calls == ["mod"]
        assert ping.can_run_calls == ["mod ping"]
        assert not mod.invoked and not ping.invoked
        # call_once consistency with real dispatch: once-checks
        # are evaluated, not silently skipped.
        assert bot.can_run_calls == [True]

        # Denied parent, permitted child also fails.
        mod2, _k2, ping2 = _mod_group()
        mod2.can_run_result = False
        resolved, _ = bc.resolve_command_path(mod2, ("p",))
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _FakeCtx(mod2), resolved,
            command_error_types=(CheckFailure,))
        assert not ok and detail == "checks would fail for mod"
        assert ping2.can_run_calls == []

        # A pass is labelled unverified, never success.
        mod3, _k3, _p3 = _mod_group()
        resolved, _ = bc.resolve_command_path(mod3, ("p",))
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _FakeCtx(mod3), resolved,
            command_error_types=(CheckFailure,))
        assert ok and "unverified" in detail
        assert "would run" not in detail

        # Global once-check denial is seen by the preview.
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(can_run_result=False), _FakeCtx(mod3),
            resolved, command_error_types=(CheckFailure,))
        assert not ok and "global checks" in detail

        # Check exceptions are sanitized like real-run errors.
        mod4, _k4, ping4 = _mod_group()
        ping4.can_run_result = CheckFailure(MARKER)
        resolved, _ = bc.resolve_command_path(mod4, ("p",))
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _FakeCtx(mod4), resolved,
            command_error_types=(CheckFailure,))
        assert not ok and detail == "checks failed"
        assert MARKER not in detail

    asyncio.run(run())


def test_cooldown_prune_and_normalize():
    # All times are injected values; nothing here reads a clock.
    last = {1: 900.0, 2: 990.0, 3: 970.0, 4: "bad"}
    assert bc.cooldown_remaining(last, 2, 1000.0, 30.0) == 20.0
    # Amortized pruning: a small table is not rescanned, so other
    # expired entries may linger (memory only) until a scan...
    assert 1 in last and 4 in last
    # ...but the querying user's own entry is always exact:
    # expired (incl. exactly-at-boundary) and invalid own entries
    # are dropped and report no cooldown.
    assert bc.cooldown_remaining(last, 3, 1000.0, 30.0) == 0.0
    assert 3 not in last
    assert bc.cooldown_remaining(last, 4, 1000.0, 30.0) == 0.0
    assert 4 not in last
    assert bc.cooldown_remaining(last, 99, 1000.0, 30.0) == 0.0
    # Explicit prune still removes everything expired/invalid.
    bc.prune_cooldowns(last, 1000.0, 30.0)
    assert last == {2: 990.0}
    bc.prune_cooldowns(last, 1000.0, 0.0)
    assert last == {}
    assert bc.normalize_cooldown(float("nan")) == (
        bc.DEFAULT_COOLDOWN_SECONDS)
    assert bc.normalize_cooldown(float("inf")) == (
        bc.DEFAULT_COOLDOWN_SECONDS)
    assert bc.normalize_cooldown(-5) == 0.0
    assert bc.normalize_cooldown(99999) == bc.MAX_COOLDOWN_SECONDS
    assert math.isfinite(bc.normalize_cooldown("x"))


def test_cooldown_prune_amortized_scan():
    # Small table + prune_state: no sweep until the interval.
    last = {1: 0.0, 2: 990.0}
    state = {}
    for _ in range(bc.COOLDOWN_PRUNE_INTERVAL - 1):
        assert bc.cooldown_remaining(
            last, 2, 1000.0, 30.0, prune_state=state) == 20.0
    assert 1 in last and state.get("sweeps", 0) == 0
    # The interval-th check starts a sweep and drops expired.
    assert bc.cooldown_remaining(
        last, 2, 1000.0, 30.0, prune_state=state) == 20.0
    assert 1 not in last and state["sweeps"] == 1

    # No performance cliff above the threshold: with a large
    # all-active table, 128 consecutive checks start at most
    # one sweep and each check processes at most one bounded
    # chunk (previously every check full-scanned the table).
    big = {i: 990.0 for i in range(5000)}
    state = {}
    for _ in range(128):
        assert bc.cooldown_remaining(
            big, 999999, 1000.0, 30.0, prune_state=state) == 0.0
    assert state["sweeps"] == 1
    # Chunked sweep drained over ~40 checks, then no new sweep
    # until the next interval despite the oversized table.
    assert state["queue"] == []
    # Expired entries in an oversized table are swept chunk by
    # chunk until gone; active entries survive.
    big = {i: 0.0 for i in range(300)}
    big[999999] = 990.0
    state = {}
    for _ in range(bc.COOLDOWN_PRUNE_INTERVAL + 10):
        bc.cooldown_remaining(
            big, 999999, 1000.0, 30.0, prune_state=state)
    assert list(big) == [999999]
    # Without prune_state, an oversized check sweeps one chunk.
    big = {i: 0.0 for i in range(bc.COOLDOWN_PRUNE_THRESHOLD + 5)}
    big[999999] = 990.0
    assert bc.cooldown_remaining(big, 999999, 1000.0, 30.0) == 20.0
    assert len(big) == (
        bc.COOLDOWN_PRUNE_THRESHOLD + 6 - bc.COOLDOWN_PRUNE_CHUNK)


def test_adverse_name_validation_and_echo_escape():
    assert bc.validate_adverse_name("  Mod   Kick ") == "mod kick"
    assert bc.validate_adverse_name("cleanup") == "cleanup"
    for bad in ("", "   ", "`kick`", "@everyone", "<@123>",
                "kick;rm", "kick\nban", "a" * 65,
                " ".join(["tok"] * 9), "mod " + "x" * 210,
                "-kick", "kick!"):
        assert bc.validate_adverse_name(bad) is None, bad
    echoed = bc.escape_echo("`x` <@123> @everyone @here " + "y" * 300)
    assert "`" not in echoed and "<@" not in echoed
    assert "@everyone" not in echoed and "@here" not in echoed
    assert len(echoed) <= 200


def test_paginate_name_list_large():
    names = [f"excluded-command-{i:03d}-with-long-name"
             for i in range(300)] + ["`bad` @everyone"]
    pages = bc.paginate_name_list(names, "Excluded from batch:")
    assert len(pages) > 1
    assert all(len(p) <= 1900 for p in pages)
    assert all("`bad`" not in p and "@everyone" not in p
               for p in pages)
    joined = "\n".join(pages)
    for i in range(300):
        assert f"excluded-command-{i:03d}-with-long-name" in joined
    assert bc.paginate_name_list([], "Excluded:") == [
        "Excluded: (none)"]


def test_timeout_normalize_and_run():
    assert bc.normalize_timeout(None) == bc.DEFAULT_TIMEOUT_SECONDS
    assert bc.normalize_timeout("x") == bc.DEFAULT_TIMEOUT_SECONDS
    assert bc.normalize_timeout(float("nan")) == (
        bc.DEFAULT_TIMEOUT_SECONDS)
    assert bc.normalize_timeout(0) == 0.0
    assert bc.normalize_timeout(-5) == 0.0
    assert bc.normalize_timeout(99999) == bc.MAX_TIMEOUT_SECONDS
    assert bc.normalize_timeout(45) == 45.0

    async def run():
        async def quick():
            return "ok"

        async def stalled():
            await asyncio.sleep(60)
            return "never"

        assert await bc.run_with_timeout(quick(), 5) == "ok"
        assert await bc.run_with_timeout(quick(), 0) == "ok"
        try:
            await bc.run_with_timeout(stalled(), 0.01)
        except (asyncio.TimeoutError, TimeoutError):
            pass
        else:
            raise AssertionError("expected timeout")
        assert "may still complete" in bc.TIMEOUT_REASON
        assert MARKER not in bc.TIMEOUT_REASON

    asyncio.run(run())


def _preview_ctx(command, guild=None, me=None, channel=None):
    ctx = _FakeCtx(command)
    ctx.guild = guild
    ctx.me = me
    ctx.channel = channel
    return ctx


def test_preview_guild_disabled_shapes():
    async def run():
        guild = SimpleNamespace(id=42)
        # Red-style config list of qualified names.
        mod, _kick, ping = _mod_group()
        resolved, _ = bc.resolve_command_path(mod, ("p",))

        class _Scope:
            def __init__(self, entries):
                self._entries = entries

            async def disabled_commands(self):
                return self._entries

        class _Config:
            def __init__(self, entries):
                self._entries = entries

            def guild(self, g):
                assert g is guild
                return _Scope(self._entries)

        bot = _FakeBot()
        bot._config = _Config(["mod ping"])
        ok, detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        # Ancestor group entry disables the child too.
        bot._config = _Config(["mod"])
        ok, detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        # Bare leaf name does not disable a nested command.
        bot._config = _Config(["ping"])
        ok, detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=guild), resolved)
        assert ok and "unverified" in detail
        # Guild-keyed container on the bot.
        bot2 = _FakeBot()
        bot2._disabled_commands = {42: ["mod ping"]}
        ok, detail = await bc.preview_resolved_path(
            bot2, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        bot2._disabled_commands = {7: ["mod ping"]}
        ok, _detail = await bc.preview_resolved_path(
            bot2, _preview_ctx(mod, guild=guild), resolved)
        assert ok
        # Name -> guild ids container.
        bot2._disabled_commands = {"mod ping": [42]}
        ok, detail = await bc.preview_resolved_path(
            bot2, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        # Bot helper method.
        bot3 = _FakeBot()
        bot3.command_disabled_in_guild = (
            lambda command, g: command.qualified_name == "mod ping")
        ok, detail = await bc.preview_resolved_path(
            bot3, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        # Unreadable disabled shape: fail labelled, never pass.
        bot4 = _FakeBot()
        bot4._config = _Config(12345)
        ok, detail = await bc.preview_resolved_path(
            bot4, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and "could not be verified" in detail
        assert "unreadable" in detail
        # No guild: guild lists do not apply.
        ok, _detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=None), resolved)
        assert ok

    asyncio.run(run())


def test_preview_bot_permissions_declared():
    async def run():
        guild = SimpleNamespace(id=42)
        mod, _kick, ping = _mod_group()
        ping.bot_permissions = {"manage_messages": True}
        resolved, _ = bc.resolve_command_path(mod, ("p",))
        me = SimpleNamespace(guild_permissions=SimpleNamespace(
            manage_messages=False))
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(),
            _preview_ctx(mod, guild=guild, me=me), resolved)
        assert not ok and detail == "bot missing permissions"
        me.guild_permissions.manage_messages = True
        ok, _detail = await bc.preview_resolved_path(
            _FakeBot(),
            _preview_ctx(mod, guild=guild, me=me), resolved)
        assert ok
        # Bitfield form.
        ping.bot_permissions = 0b100
        me.guild_permissions = SimpleNamespace(value=0b001)
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(),
            _preview_ctx(mod, guild=guild, me=me), resolved)
        assert not ok and detail == "bot missing permissions"

    asyncio.run(run())


# --- Cog import / registration with discord.py + Red mocked ---

_MENTIONS_NONE = "MENTIONS_NONE"


def _load_batch_package():
    """Import the real batch package with discord/redbot mocked.

    Returns (package_module, fake_config_class)."""
    discord_mod = types.ModuleType("discord")

    class AllowedMentions:
        @staticmethod
        def none():
            return _MENTIONS_NONE

    discord_mod.AllowedMentions = AllowedMentions

    class CommandError(Exception):
        pass

    class CheckFailure(CommandError):
        pass

    class _CommandObject:
        def __init__(self, func, name):
            self.func = func
            self.name = name

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            func = self.func
            return lambda *a, **k: func(obj, *a, **k)

        def command(self, *a, **k):
            return _decorator(k.get("name"))

        def group(self, *a, **k):
            return _decorator(k.get("name"))

    def _decorator(name=None):
        def wrap(func):
            return _CommandObject(func, name or func.__name__)
        return wrap

    class _Cog:
        pass

    commands_mod = SimpleNamespace(
        Cog=_Cog,
        CommandError=CommandError,
        CheckFailure=CheckFailure,
        command=lambda *a, **k: _decorator(k.get("name")),
        group=lambda *a, **k: _decorator(k.get("name")),
        is_owner=lambda *a, **k: (lambda func: func),
    )

    class _ConfigValue:
        # Red config values are both awaitable and usable as
        # ``async with config.x() as value:``.
        def __init__(self, value):
            self.value = value

        def __call__(self):
            return self

        def __await__(self):
            yield from ()
            return self.value

        async def set(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, *exc):
            return False

    class _Config:
        def __init__(self):
            self.defaults = {}
            self.values = {}

        def register_global(self, **defaults):
            self.defaults = dict(defaults)
            self.values = {
                key: _ConfigValue(value)
                for key, value in defaults.items()
            }

        def __getattr__(self, name):
            try:
                return self.__dict__["values"][name]
            except KeyError:
                raise AttributeError(name) from None

    class Config:
        calls = []

        @staticmethod
        def get_conf(cog, identifier=None, force_registration=False):
            Config.calls.append((identifier, force_registration))
            return _Config()

    redbot_mod = types.ModuleType("redbot")
    core_mod = types.ModuleType("redbot.core")
    core_mod.Config = Config
    core_mod.commands = commands_mod
    redbot_mod.core = core_mod

    saved = {name: sys.modules.get(name)
             for name in ("discord", "redbot", "redbot.core")}
    package = "warren_batch_under_test"
    for name in [n for n in sys.modules
                 if n == package or n.startswith(package + ".")]:
        del sys.modules[name]
    sys.modules["discord"] = discord_mod
    sys.modules["redbot"] = redbot_mod
    sys.modules["redbot.core"] = core_mod
    try:
        root = Path(__file__).resolve().parents[1] / "batch"
        spec = importlib.util.spec_from_file_location(
            package, root / "__init__.py",
            submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
        for name in [n for n in sys.modules
                     if n == package or n.startswith(package + ".")]:
            del sys.modules[name]
    return module, Config


class _CogFakeBot:
    def __init__(self, registry):
        self.registry = registry
        self.events = []
        self.can_run_calls = []
        self.added_cogs = []

    async def message_eligible_as_command(self, msg):
        return True

    async def get_context(self, msg):
        token = msg.content[1:].split()[0] if msg.content[1:] else ""
        return SimpleNamespace(
            command=self.registry.get(token),
            invoked_with=token,
            view=SimpleNamespace(
                buffer=msg.content, index=1 + len(token)),
            invoked_parents=[],
            invoked_subcommand=None,
            subcommand_passed=None,
            command_failed=False,
            message=msg,
        )

    def dispatch(self, name, ctx):
        self.events.append(name)

    async def can_run(self, ctx, call_once=True):
        self.can_run_calls.append(call_once)
        return True

    def get_user(self, user_id):
        return None

    async def add_cog(self, cog):
        self.added_cogs.append(cog)


class _CogFakeCtx:
    def __init__(self, author_id=1, guild=None):
        self.author = SimpleNamespace(id=author_id)
        self.guild = guild
        self.me = getattr(guild, "me", None)
        self.channel = None
        self.prefix = "!"
        self.message = SimpleNamespace(
            content="!batch", attachments=[], reference=None,
            mentions=[], role_mentions=[], stickers=[],
            mention_everyone=False)
        self.sent = []

    async def send(self, text, allowed_mentions=None):
        self.sent.append((text, allowed_mentions))


def _make_cog(registry, cooldown=0.0, cap=10, adverse=None,
              timeout=120.0, clock=None):
    module, _config_cls = _load_batch_package()
    bot = _CogFakeBot(registry)
    cog = module.Batch(bot, clock=clock) if clock else module.Batch(bot)
    cog.config.values["cooldown_seconds"].value = cooldown
    cog.config.values["max_commands"].value = cap
    cog.config.values["line_timeout_seconds"].value = timeout
    if adverse is not None:
        cog.config.values["adverse_commands"].value = adverse
    return module, cog, bot


def test_cog_import_and_registration():
    module, config_cls = _load_batch_package()
    bot = _CogFakeBot({})
    asyncio.run(module.setup(bot))
    assert len(bot.added_cogs) == 1
    cog = bot.added_cogs[0]
    assert isinstance(cog, module.Batch)
    assert config_cls.calls == [(719101, True)]
    assert cog.config.defaults["max_commands"] == 10
    assert cog.config.defaults["cooldown_seconds"] == 30.0
    assert cog.config.defaults["line_timeout_seconds"] == 120.0
    assert "ban" in cog.config.defaults["adverse_commands"]
    assert "purge" in cog.config.defaults["adverse_commands"]
    assert module.Batch.__init__.__globals__[
        "__version__"] == "1.4.0"
    assert "does not store end user data" in (
        module.__red_end_user_data_statement__)
    assert "per-line timeout" in (
        module.__red_end_user_data_statement__)


def test_cog_nested_alias_and_marker_safety():
    mod, _kick, _ping = _mod_group()
    adverse = sorted(
        set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"})
    _module, cog, bot = _make_cog(
        {"m": mod, "mod": mod}, adverse=adverse)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body=(
        f"m k @user {MARKER}\n"
        f"m p {MARKER}\n"
        f"unknowncmd {MARKER}")))
    assert len(ctx.sent) == 1
    text, mentions = ctx.sent[0]
    assert mentions == _MENTIONS_NONE
    assert "1. `mod kick`" in text and "adverse" in text
    assert "2. `mod ping`" in text
    assert "3. `(unknown)`" in text
    assert MARKER not in text
    # Only the harmless nested line invoked the root group.
    assert mod.invoke_count == 1
    assert bot.events == ["command", "command_completion"]
    assert bot.can_run_calls == [True]

    # Internal failure: summary and log carry no argument text.
    ping = _FakeCommand("ping", fail=ValueError(MARKER))
    _module, cog, _bot = _make_cog({"ping": ping})
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("red.batch")
    handler = _Handler()
    logger.addHandler(handler)
    try:
        ctx = _CogFakeCtx()
        asyncio.run(cog.batch(ctx, body=f"ping {MARKER}"))
    finally:
        logger.removeHandler(handler)
    text, _mentions = ctx.sent[0]
    assert bc.GENERIC_ERROR in text and MARKER not in text
    assert any("line 1" in r and "command=ping" in r
               and "error=ValueError" in r for r in records)
    assert all(MARKER not in r for r in records)


def test_cog_dry_run_unverified_and_child_checks():
    mod, _kick, ping = _mod_group()
    ping.can_run_result = False
    _module, cog, bot = _make_cog({"m": mod})
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(
        ctx, body=f"--dry-run\nm p {MARKER}"))
    text, mentions = ctx.sent[0]
    assert mentions == _MENTIONS_NONE
    assert "unverified" in text and "❌" in text
    assert "checks would fail for mod ping" in text
    assert MARKER not in text
    assert bot.can_run_calls == [True]
    assert mod.can_run_calls == ["mod"]
    assert ping.can_run_calls == ["mod ping"]
    assert mod.invoke_count == 0

    ping.can_run_result = True
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body="--dry-run\nm p"))
    text, _mentions = ctx.sent[0]
    assert "⚠️" in text and "✅" not in text
    assert "unverified" in text and "would run" not in text
    assert "1/1 passed checks (unverified)." in text
    assert mod.invoke_count == 0


def test_cog_summary_pagination_mention_suppression():
    registry = {}
    adverse = []
    lines = []
    for i in range(1, bc.MAX_COMMANDS_LIMIT + 1):
        name = f"excluded-command-{i:02d}-with-a-long-name"
        registry[name] = _FakeCommand(name)
        adverse.append(name)
        lines.append(f"{name} {MARKER}{i}")
    _module, cog, _bot = _make_cog(
        registry, cap=bc.MAX_COMMANDS_LIMIT, adverse=adverse)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body="\n".join(lines)))
    assert len(ctx.sent) > 1
    for text, mentions in ctx.sent:
        assert len(text) <= 2000
        assert mentions == _MENTIONS_NONE
        assert MARKER not in text
    seen = [
        int(n) for text, _m in ctx.sent
        for n in re.findall(r"^❌ (\d+)\.", text, re.M)
    ]
    assert seen == list(range(1, bc.MAX_COMMANDS_LIMIT + 1))


def test_cog_cooldown_invalid_and_prune():
    # Injected fake clock: no reliance on real time advancing.
    now = [10000.0]
    ping = _FakeCommand("ping")
    _module, cog, _bot = _make_cog(
        {"ping": ping}, cooldown=30.0, clock=lambda: now[0])
    cog._last_batch = {999: now[0] - 1000.0, 888: now[0]}
    # Invalid submission: no cooldown consumed. Other users'
    # expired entries are pruned amortized, so 999 may linger...
    ctx = _CogFakeCtx(author_id=1)
    asyncio.run(cog.batch(ctx, body=""))
    assert "Usage" in ctx.sent[0][0]
    assert 1 not in cog._last_batch
    assert 888 in cog._last_batch
    assert ping.invoke_count == 0
    # ...until an explicit/full prune (batchset cooldown path).
    bc.prune_cooldowns(cog._last_batch, now[0], 30.0)
    assert 999 not in cog._last_batch and 888 in cog._last_batch
    # Valid submission consumes the cooldown at the fake time.
    ctx = _CogFakeCtx(author_id=1)
    asyncio.run(cog.batch(ctx, body="ping"))
    assert ping.invoke_count == 1
    stamp = cog._last_batch[1]
    assert stamp == now[0]
    # On cooldown: neither a valid nor an invalid submission
    # runs or resets the timestamp.
    for body in ("ping", ""):
        ctx = _CogFakeCtx(author_id=1)
        asyncio.run(cog.batch(ctx, body=body))
        assert "on cooldown" in ctx.sent[0][0]
        assert cog._last_batch[1] == stamp
    assert ping.invoke_count == 1
    # Advancing the fake clock past the window frees the user.
    now[0] += 31.0
    ctx = _CogFakeCtx(author_id=1)
    asyncio.run(cog.batch(ctx, body="ping"))
    assert ping.invoke_count == 2
    assert cog._last_batch[1] == now[0]


def test_cog_synthetic_message_mentions_stickers():
    _module, cog, _bot = _make_cog({})
    member1 = SimpleNamespace(id=1)
    member2 = SimpleNamespace(id=2)
    role = SimpleNamespace(id=3)
    guild = SimpleNamespace(
        id=42,
        get_member=lambda uid: {1: member1, 2: member2}.get(uid),
        get_role=lambda rid: role if rid == 3 else None)
    ctx = _CogFakeCtx(guild=guild)
    ctx.message.stickers = ["sticker"]
    ctx.message.attachments = ["file"]
    ctx.message.mention_everyone = True
    msg = cog._synthetic_message(
        ctx, "ping <@1> <@1> <@!2> <@&3> <@&3>")
    assert msg.stickers == [] and msg.attachments == []
    assert msg.reference is None
    # Recomputed from the line, not inherited from the batch msg.
    assert msg.mention_everyone is False
    assert msg.mentions == [member1, member2]  # deduplicated
    assert msg.role_mentions == [role]  # deduplicated
    msg = cog._synthetic_message(ctx, "ping @here")
    assert msg.mention_everyone is True
    msg = cog._synthetic_message(ctx, "ping @everyone")
    assert msg.mention_everyone is True


def test_cog_alias_leaf_resolved_and_unresolved():
    # Alias cog simulation: get_context returns the canonical
    # nested leaf directly for the typed alias.
    mod, kick, ping = _mod_group()
    adverse = sorted(
        set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"})
    _module, cog, _bot = _make_cog(
        {"k": kick, "p": ping}, adverse=adverse)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body=(
        f"k @user {MARKER}\n"
        f"p {MARKER}\n"
        f"unresolvedalias {MARKER}")))
    text, mentions = ctx.sent[0]
    assert mentions == _MENTIONS_NONE
    assert "1. `mod kick`" in text and "adverse" in text
    assert "2. `mod ping`" in text
    # Unresolved alias: declined as unknown, never echoed/guessed.
    assert "3. `(unknown)`" in text and "unknown command" in text
    assert MARKER not in text
    assert kick.invoke_count == 0 and ping.invoke_count == 1


def test_cog_in_flight_guard_and_timeout():
    class Stalled(_FakeCommand):
        def __init__(self, name):
            super().__init__(name)
            self.started = None

        async def invoke(self, ctx):
            self.invoked = True
            self.invoke_count += 1
            if self.started is not None:
                self.started.set()
            await asyncio.sleep(60)

    async def scenario():
        stalled = Stalled("stall")
        stalled.started = asyncio.Event()
        pong = _FakeCommand("pong")
        _module, cog, _bot = _make_cog(
            {"stall": stalled, "pong": pong}, timeout=0)
        ctx1 = _CogFakeCtx(author_id=1)
        first = asyncio.ensure_future(
            cog.batch(ctx1, body="stall"))
        await stalled.started.wait()
        # Same user: declined immediately, no cooldown consumed.
        ctx2 = _CogFakeCtx(author_id=1)
        await cog.batch(ctx2, body="pong")
        assert "already have a batch running" in ctx2.sent[0][0]
        assert pong.invoke_count == 0
        # Another user is unaffected.
        ctx3 = _CogFakeCtx(author_id=2)
        await cog.batch(ctx3, body="pong")
        assert pong.invoke_count == 1
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        # Guard released even after cancellation.
        assert cog._in_flight == set()
        ctx4 = _CogFakeCtx(author_id=1)
        await cog.batch(ctx4, body="pong")
        assert pong.invoke_count == 2

    asyncio.run(scenario())

    # Per-line timeout: stalled line reported sanitized, batch
    # continues with the next line.
    stalled = Stalled("stall")
    pong = _FakeCommand("pong")
    _module, cog, _bot = _make_cog(
        {"stall": stalled, "pong": pong}, timeout=0.01)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body=f"stall {MARKER}\npong"))
    text, _mentions = ctx.sent[0]
    assert "1. `stall`" in text and "timed out" in text
    assert "may still complete" in text
    assert "2. `pong`" in text and "1/2 succeeded." in text
    assert MARKER not in text
    assert pong.invoke_count == 1

    # Dry-run checks are under the same per-line timeout.
    class StalledCheck(_FakeCommand):
        async def can_run(self, ctx):
            await asyncio.sleep(60)
            return True

    _module, cog, _bot = _make_cog(
        {"stall": StalledCheck("stall")}, timeout=0.01)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body="--dry-run\nstall"))
    assert "timed out" in ctx.sent[0][0]


def test_cog_dry_run_guild_disabled():
    ping = _FakeCommand("ping")
    _module, cog, bot = _make_cog({"ping": ping})
    guild = SimpleNamespace(id=42, me=None)

    class _Scope:
        async def disabled_commands(self):
            return ["ping"]

    bot._config = SimpleNamespace(guild=lambda g: _Scope())
    ctx = _CogFakeCtx(guild=guild)
    asyncio.run(cog.batch(ctx, body="--dry-run\nping"))
    text, _mentions = ctx.sent[0]
    assert "command disabled in this guild" in text
    assert "0/1 passed checks" in text
    assert ping.invoke_count == 0


def test_cog_batchset_pagination_validation_timeout():
    adverse = [f"excluded-command-{i:03d}-with-long-name"
               for i in range(300)]
    _module, cog, _bot = _make_cog({}, adverse=adverse)
    for call in (cog.batchset, cog.batchset_adverse):
        ctx = _CogFakeCtx()
        asyncio.run(call(ctx))
        assert len(ctx.sent) > 1
        for text, mentions in ctx.sent:
            assert len(text) <= 1900
            assert mentions == _MENTIONS_NONE
    # Invalid adverse names are rejected without echoing input.
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_adverse_add(
        ctx, qualified_name=f"`@everyone` {MARKER}"))
    assert MARKER not in ctx.sent[0][0]
    assert "@everyone" not in ctx.sent[0][0]
    assert all(MARKER not in name for name in
               cog.config.values["adverse_commands"].value)
    # Valid add normalizes; echo is escaped code span.
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_adverse_add(
        ctx, qualified_name="Mod  Kick"))
    assert "`mod kick` excluded" in ctx.sent[0][0]
    assert "mod kick" in cog.config.values[
        "adverse_commands"].value
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_adverse_remove(
        ctx, qualified_name="mod kick"))
    assert "`mod kick` may batch again" in ctx.sent[0][0]
    # Timeout setting: valid, off, and out-of-range.
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_timeout(ctx, 45.0))
    assert cog.config.values["line_timeout_seconds"].value == 45.0
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_timeout(ctx, 0.0))
    assert "timeout off" in ctx.sent[0][0]
    ctx = _CogFakeCtx()
    asyncio.run(cog.batchset_timeout(ctx, 99999.0))
    assert "between 0 and 3600" in ctx.sent[0][0]
    assert cog.config.values["line_timeout_seconds"].value == 0.0


def test_quoted_trigger_is_parent_fallback_not_subcommand():
    """B2 framework truth: Group.invoke reads the trigger with
    get_word (quotes literal), so mod "kick" never invokes
    mod kick in either group mode — the parent fallback runs
    with the quoted word as its argument. Batch judges that
    actual parent path; allowing it is not a bypass, because
    execution is the parent too."""
    adverse = set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"}
    variants = [
        '"kick"', "'kick'", '"k"', "'k'",
        "\u201ckick\u201d", "\u2018kick\u2019",
        "\u00abkick\u00bb", "\u300ckick\u300d",
        '"kick', "'kick", '"kick"x', '"nosuch"',
    ]
    for invoke_without in (False, True):
        mod, _kick, _ping = _mod_group()
        mod.invoke_without_command = invoke_without
        for trigger in variants:
            for remaining in (
                    (trigger, "@user"),
                    bc.remaining_tokens(
                        f"mod {trigger} @user", mod,
                        view=SimpleNamespace(
                            buffer=f"!mod {trigger} @user",
                            index=5)),
                    bc.remaining_tokens(
                        f"mod {trigger} @user", mod)):
                resolved, error = bc.resolve_command_path(
                    mod, remaining)
                assert error is None, (trigger, remaining)
                # Parent path, quoted token preserved as the
                # parent's argument, never the adverse child.
                assert resolved.qualified_name == "mod", trigger
                assert resolved.remaining_tokens[0] == \
                    remaining[0]
                assert bc.classify_resolved(
                    resolved.qualified_name,
                    adverse=adverse) is None
        # Plain trigger still resolves to the adverse child.
        resolved, error = bc.resolve_command_path(
            mod, ("kick", "@user"))
        assert error is None
        assert resolved.qualified_name == "mod kick"
        assert bc.classify_resolved(
            resolved.qualified_name, adverse=adverse) is not None
        # Quoted harmless alias is likewise the parent, and a
        # quoted argument after a real trigger is preserved.
        resolved, error = bc.resolve_command_path(
            mod, ('"p"', MARKER))
        assert error is None and resolved.qualified_name == "mod"
        resolved, error = bc.resolve_command_path(
            mod, ("p", '"hello world"', MARKER))
        assert error is None
        assert resolved.qualified_name == "mod ping"
        assert resolved.remaining_tokens == (
            '"hello world"', MARKER)
        assert resolved.triggers == ("mod", "p")
    # If the parent itself is adverse-listed, the quoted line
    # is judged (and blocked) as that parent.
    mod, _kick, _ping = _mod_group()
    resolved, error = bc.resolve_command_path(mod, ('"kick"',))
    assert error is None
    assert bc.classify_resolved(
        resolved.qualified_name, adverse={"mod"}) is not None
    # Deeper nesting: quoted trigger at the second level falls
    # back to that group, in both modes.
    for invoke_without in (False, True):
        admin = _FakeCommand(
            "admin", invoke_without_command=invoke_without)
        tools = admin.add_sub(
            _FakeCommand(
                "admin tools",
                invoke_without_command=invoke_without), "t")
        tools.add_sub(_FakeCommand("admin tools ban"), "b")
        resolved, error = bc.resolve_command_path(
            admin, ("t", '"b"', "@user"))
        assert error is None
        assert resolved.qualified_name == "admin tools"
        assert resolved.remaining_tokens == ('"b"', "@user")
        assert resolved.triggers == ("admin", "t")
        # Plain nested alias still reaches the leaf.
        resolved, error = bc.resolve_command_path(
            admin, ("t", "b", "@user"))
        assert error is None
        assert resolved.qualified_name == "admin tools ban"
    # invoke_without_command=False with callback params stays
    # ambiguous even for a quoted first token: it is consumed
    # as an argument, after which a plain word could invoke a
    # child (gg "x" kick), so the path cannot be judged.
    tools = _FakeCommand(
        "tools", invoke_without_command=False,
        clean_params={"amount": object()})
    tools.add_sub(_FakeCommand("tools ban"), "b")
    resolved, error = bc.resolve_command_path(
        tools, ('"x"', "ban"))
    assert error == bc.AMBIGUOUS_REASON
    # The same group with invoke_without_command=True reads the
    # trigger first: quoted word is its argument, parent path.
    tools.invoke_without_command = True
    resolved, error = bc.resolve_command_path(
        tools, ('"x"', "ban"))
    assert error is None and resolved.qualified_name == "tools"
    assert resolved.remaining_tokens == ('"x"', "ban")

def test_container_lookup_recognized_strictness():
    guild = SimpleNamespace(id=42)
    names = ["mod", "mod kick"]
    # Recognized shapes, matched and unmatched.
    assert bc._container_lookup(
        {42: ["mod kick"]}, guild, names) == (True, True)
    assert bc._container_lookup(
        {99: ["mod kick"]}, guild, names) == (False, True)
    assert bc._container_lookup(
        {"mod kick": [42]}, guild, names) == (True, True)
    assert bc._container_lookup(
        {"mod kick": ["99"]}, guild, names) == (False, True)
    assert bc._container_lookup({}, guild, names) == (False, True)
    assert bc._container_lookup(
        ["ping"], guild, names) == (False, True)
    # Unrecognized shapes never report a verified pass.
    for bad in ({"weird": {"nested": 1}}, {"foo": "bar"},
                {"mod kick": ["not-an-id"]}, {42: [123]},
                {"mod kick": [{"x": 1}]}, [123], {"a": [None]}):
        matched, recognized = bc._container_lookup(bad, guild, names)
        assert recognized is False, bad
        assert matched is False, bad


def test_everyone_mention_heuristic():
    assert bc.contains_everyone_mention("ping @everyone")
    assert bc.contains_everyone_mention("ping @here!")
    assert not bc.contains_everyone_mention("ping `@everyone`")
    assert not bc.contains_everyone_mention(
        "ping ```@everyone```")
    assert not bc.contains_everyone_mention(r"ping \@everyone")
    assert not bc.contains_everyone_mention("foo@everyone")
    assert not bc.contains_everyone_mention("@everyoneXYZ")
    assert not bc.contains_everyone_mention("@here-please")
    # Permission gate in the synthetic message.
    _module, cog, _bot = _make_cog({})
    ctx = _CogFakeCtx()
    ctx.author.guild_permissions = SimpleNamespace(
        mention_everyone=False, administrator=False)
    assert cog._synthetic_message(
        ctx, "ping @everyone").mention_everyone is False
    ctx.author.guild_permissions.mention_everyone = True
    assert cog._synthetic_message(
        ctx, "ping @everyone").mention_everyone is True
    assert cog._synthetic_message(
        ctx, "ping `@everyone`").mention_everyone is False


def test_timeout_consumed_cancellation_never_success():
    """EDI P0: a callback/framework wrapper that consumes
    cancellation and returns normally must be reported as a
    timeout failure — never success, no completion event."""
    async def run():
        # Core: consumed cancellation returning a success value.
        state = bc.LineExecutionState()

        async def consumes():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return "success-value"

        try:
            await bc.run_with_timeout(
                consumes(), 0.01, execution_state=state)
            raise AssertionError("expected timeout")
        except bc.BatchLineTimeout:
            pass
        assert state.timed_out and state.cancel_requested

        # Dispatch: invoke consumes cancellation, returns
        # normally; outcome is timeout, error event only.
        class Consuming(_FakeCommand):
            async def invoke(self, ctx):
                self.invoked = True
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    return  # framework-style consumption

        for _ in range(3):  # EDI reproduced 3/3; so do we
            bot = _FakeBot()
            cmd = Consuming("stall")
            state = bc.LineExecutionState()

            async def line():
                return await bc.dispatch_line(
                    bot, _FakeCtx(cmd),
                    make_check_failure=RuntimeError,
                    command_error_types=(ValueError,),
                    execution_state=state)

            try:
                await bc.run_with_timeout(
                    line(), 0.01, execution_state=state)
                raise AssertionError("expected timeout")
            except bc.BatchLineTimeout:
                pass
            assert state.timed_out
            assert "command_completion" not in bot.events
            assert "command_completion" not in state.events
            assert "command_error" in state.events
            assert cmd.error_dispatched

        # A task ignoring cancellation past the grace period is
        # abandoned, not awaited forever.
        async def ignores():
            # Ignores cancellation through the grace period,
            # then finishes on its own (so the test loop can
            # exit); Batch must not wait for it.
            for _ in range(3):
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue
            return "late"

        try:
            await bc.run_with_timeout(
                ignores(), 0.01, grace_seconds=0.05)
            raise AssertionError("expected timeout")
        except bc.BatchLineTimeout:
            pass

        # External cancellation propagates as cancellation.
        async def quick_stall():
            await asyncio.sleep(60)

        task = asyncio.ensure_future(
            bc.run_with_timeout(quick_stall(), 60))
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass

    asyncio.run(run())

    # Cog level: summary reports timeout failure, next line
    # still runs, no completion event for the timed-out line.
    class Consuming(_FakeCommand):
        async def invoke(self, ctx):
            self.invoked = True
            self.invoke_count += 1
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return

    stall = Consuming("stall")
    pong = _FakeCommand("pong")
    _module, cog, bot = _make_cog(
        {"stall": stall, "pong": pong}, timeout=0.01)
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body="stall\npong"))
    text, _mentions = ctx.sent[0]
    assert "❌ 1. `stall`" in text and "timed out" in text
    assert "✅ 2. `pong`" in text and "1/2 succeeded." in text
    assert bot.events.count("command_completion") == 1  # pong only


def test_preview_authoritative_is_enabled():
    """Red's Command.is_enabled(guild) is what prepare()
    consults; preview must use it (parent and leaf), plus
    _disabled_in state, ahead of heuristic shapes."""
    async def run():
        guild = SimpleNamespace(id=42)
        mod, _kick, ping = _mod_group()
        resolved, _ = bc.resolve_command_path(mod, ("p",))

        # Leaf disabled in guild via is_enabled.
        ping.is_enabled = lambda g=None: g is None or g.id != 42
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        # Parent disabled in guild.
        del ping.is_enabled
        mod.is_enabled = lambda g=None: False
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        del mod.is_enabled
        # _disabled_in SnowflakeList-style state.
        ping._disabled_in = SimpleNamespace(
            has=lambda gid: gid == 42)
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON
        del ping._disabled_in
        # Authoritative config (global + guild) readable and
        # clear, with is_enabled present: verified pass even if
        # a heuristic container shape is unreadable.
        ping.is_enabled = lambda g=None: True
        mod.is_enabled = lambda g=None: True

        class _Scope:
            async def disabled_commands(self):
                return []

        bot = _FakeBot()
        bot._config = SimpleNamespace(
            disabled_commands=lambda: _awaitable([]),
            guild=lambda g: _Scope())
        bot._disabled_commands = {"weird": object()}
        ok, detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=guild), resolved)
        assert ok and "unverified" in detail
        # Global authoritative list disables too.
        bot._config = SimpleNamespace(
            disabled_commands=lambda: _awaitable(["mod ping"]),
            guild=lambda g: _Scope())
        ok, detail = await bc.preview_resolved_path(
            bot, _preview_ctx(mod, guild=guild), resolved)
        assert not ok and detail == bc.GUILD_DISABLED_REASON

    async def _awaitable(value):
        return value

    asyncio.run(run())


def test_case_sensitive_resolution_matches_red():
    """Resolution follows each group's own case rule, exactly
    as Group.invoke looks the trigger up in that group's
    all_commands — not the bot-wide flag."""
    adverse = set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"}
    # Group declares no rule: the bot-flag fallback applies.
    # Default (sensitive): KICK is not kick; the group callback
    # runs, and Batch judges exactly that path.
    mod, _kick, _ping = _mod_group()
    resolved, error = bc.resolve_command_path(mod, ("KICK", "@user"))
    assert error is None and resolved.qualified_name == "mod"
    assert bc.classify_resolved(
        resolved.qualified_name, adverse=adverse) is None
    # Quoted wrong-case trigger is the parent fallback too
    # (quoted triggers never invoke a child; see B2 test).
    resolved, error = bc.resolve_command_path(mod, ('"KICK"',))
    assert error is None and resolved.qualified_name == "mod"
    # Fallback folding: KICK really runs mod kick, so the
    # adverse policy must see the leaf. Quoted still does not.
    resolved, error = bc.resolve_command_path(
        mod, ("KICK", "@user"), case_insensitive=True)
    assert error is None
    assert resolved.qualified_name == "mod kick"
    assert resolved.triggers == ("mod", "KICK")
    resolved, error = bc.resolve_command_path(
        mod, ('"KICK"', "@user"), case_insensitive=True)
    assert error is None and resolved.qualified_name == "mod"
    # Per-group rule wins over the bot flag, both ways.
    mod.case_insensitive = False
    resolved, error = bc.resolve_command_path(
        mod, ("KICK", "@user"), case_insensitive=True)
    assert error is None and resolved.qualified_name == "mod"
    mod.case_insensitive = True
    resolved, error = bc.resolve_command_path(
        mod, ("KICK", "@user"), case_insensitive=False)
    assert error is None
    assert resolved.qualified_name == "mod kick"
    # Alias case follows the group rule as well.
    resolved, error = bc.resolve_command_path(mod, ("K",))
    assert error is None
    assert resolved.qualified_name == "mod kick"
    mod.case_insensitive = False
    resolved, error = bc.resolve_command_path(mod, ("K",))
    assert error is None and resolved.qualified_name == "mod"
    # Nested groups each apply their own rule: outer folds,
    # inner does not, and vice versa.
    for outer_ci, inner_ci, tokens, expected in (
            (True, False, ("SB", "D"), "gg sub"),
            (True, False, ("SB", "d"), "gg sub deep"),
            (True, False, ("sb", "DEEP"), "gg sub"),
            (False, True, ("SB", "d"), "gg"),
            (False, True, ("sb", "DEEP"), "gg sub deep"),
            (False, True, ("sb", '"DEEP"'), "gg sub")):
        gg = _FakeCommand(
            "gg", invoke_without_command=True,
            case_insensitive=outer_ci)
        sub = gg.add_sub(
            _FakeCommand(
                "gg sub", invoke_without_command=True,
                case_insensitive=inner_ci), "sb")
        sub.add_sub(_FakeCommand("gg sub deep"), "d")
        # Bot flag deliberately opposite to both groups.
        resolved, error = bc.resolve_command_path(
            gg, tokens, case_insensitive=not outer_ci)
        assert error is None, (outer_ci, inner_ci, tokens)
        assert resolved.qualified_name == expected, (
            outer_ci, inner_ci, tokens)
    # Canonical mixed-case subcommand: exact case resolves,
    # wrong case is the group under a sensitive group, and
    # folds under an insensitive one.
    group = _FakeCommand(
        "g", invoke_without_command=False, case_insensitive=False)
    group.add_sub(_FakeCommand("g Kick"))
    resolved, error = bc.resolve_command_path(group, ("Kick",))
    assert error is None and resolved.qualified_name == "g kick"
    resolved, error = bc.resolve_command_path(group, ("kick",))
    assert error is None and resolved.qualified_name == "g"
    group.case_insensitive = True
    resolved, error = bc.resolve_command_path(group, ("kick",))
    assert error is None and resolved.qualified_name == "g kick"

def test_external_cancellation_no_false_completion():
    """EDI: external cancellation of the caller must not emit
    command_completion even when the callback consumes the
    cancellation and returns normally — with a timeout set and
    with it disabled. Reproduced 3/3 before the fix."""
    class Consuming(_FakeCommand):
        async def invoke(self, ctx):
            self.invoked = True
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return  # consume: framework looks successful

    async def run():
        for timeout in (60, 0):
            for _ in range(3):
                bot = _FakeBot()
                cmd = Consuming("stall")
                state = bc.LineExecutionState()

                async def line():
                    return await bc.dispatch_line(
                        bot, _FakeCtx(cmd),
                        make_check_failure=RuntimeError,
                        command_error_types=(ValueError,),
                        execution_state=state)

                task = asyncio.ensure_future(bc.run_with_timeout(
                    line(), timeout, execution_state=state))
                await asyncio.sleep(0.02)
                task.cancel()
                try:
                    await task
                    raise AssertionError("expected cancellation")
                except asyncio.CancelledError:
                    pass
                assert state.cancelled and not state.timed_out
                assert "command_completion" not in bot.events
                assert "command_completion" not in state.events
                assert "command_error" in state.events
                assert cmd.error_dispatched
        # Preview: a check consuming external cancellation must
        # not produce a passing preview.
        mod, _kick, ping = _mod_group()
        resolved, _ = bc.resolve_command_path(mod, ("p",))

        async def consuming_can_run(ctx):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return True

        ping.can_run = consuming_can_run
        state = bc.LineExecutionState()
        task = asyncio.ensure_future(bc.run_with_timeout(
            bc.preview_resolved_path(
                _FakeBot(), _preview_ctx(mod), resolved,
                execution_state=state),
            0, execution_state=state))
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert state.cancelled

    asyncio.run(run())

    # Cog level: cancelling the batch task mid-line emits no
    # completion for the consumed-cancellation line, later
    # lines do not run, and the in-flight guard is released.
    class ConsumingCog(_FakeCommand):
        async def invoke(self, ctx):
            self.invoked = True
            self.invoke_count += 1
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return

    stall = ConsumingCog("stall")
    pong = _FakeCommand("pong")
    _module, cog, bot = _make_cog({"stall": stall, "pong": pong})

    async def cog_run():
        ctx = _CogFakeCtx()
        task = asyncio.ensure_future(
            cog.batch(ctx, body="stall\npong"))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert "command_completion" not in bot.events
        assert pong.invoke_count == 0
        assert cog._in_flight == set()

    asyncio.run(cog_run())



def test_command_failed_absorbed_cancellation_never_success():
    """N4: discord.py's hooked callback wrapper absorbs a
    callback CancelledError, sets ctx.command_failed and
    returns normally. That line must count as failed, emit no
    command_completion, and dispatch the error exactly once —
    with timeout/external reasons preserved when they apply."""
    class Absorbing(_FakeCommand):
        """Invoke like the framework wrapper around a callback
        that raises / awaits a cancelled future."""
        def __init__(self, qualified, mode="raise"):
            super().__init__(qualified)
            self.mode = mode
            self.entered = False
            self.finished = False

        async def invoke(self, ctx):
            self.invoked = True
            self.invoke_count += 1
            try:
                self.entered = True
                if self.mode == "raise":
                    raise asyncio.CancelledError()
                if self.mode == "cancelled-future":
                    future = asyncio.get_running_loop() \
                        .create_future()
                    future.cancel()
                    await future
                if self.mode == "stall":
                    await asyncio.sleep(60)
                self.finished = True
            except asyncio.CancelledError:
                ctx.command_failed = True
                return  # framework absorption: normal return

    async def run():
        # Normal return, command_failed clear: success.
        bot = _FakeBot()
        cmd = _FakeCommand("sample")
        ctx = _FakeCtx(cmd)
        ok, detail = await bc.dispatch_line(
            bot, ctx, make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert ok and detail == "" and not ctx.command_failed
        assert bot.events == ["command", "command_completion"]
        assert cmd.error_dispatch_count == 0

        # Directly raised and already-cancelled-future callback
        # cancellations, absorbed by the framework: failure,
        # no completion, exactly one error dispatch.
        for mode in ("raise", "cancelled-future"):
            bot = _FakeBot()
            cmd = Absorbing("sample", mode=mode)
            ctx = _FakeCtx(cmd)
            state = bc.LineExecutionState()
            ok, detail = await bc.dispatch_line(
                bot, ctx, make_check_failure=RuntimeError,
                command_error_types=(ValueError,),
                execution_state=state)
            assert cmd.entered and not cmd.finished
            assert ctx.command_failed
            assert not ok and detail == bc.CANCELLED_REASON
            assert bot.events == ["command"]
            assert state.events == ["command", "command_error"]
            assert cmd.error_dispatch_count == 1
            assert isinstance(
                cmd.dispatched_errors[0], asyncio.CancelledError)
        # Same without an execution_state.
        bot = _FakeBot()
        cmd = Absorbing("sample")
        ok, detail = await bc.dispatch_line(
            bot, _FakeCtx(cmd), make_check_failure=RuntimeError,
            command_error_types=(ValueError,))
        assert not ok and detail == bc.CANCELLED_REASON
        assert bot.events == ["command"]
        assert cmd.error_dispatch_count == 1

        # Cancellation propagating out of invoke (not absorbed)
        # keeps parent-cancellation semantics: it raises, no
        # completion, no dispatch_error from Batch.
        class Propagating(_FakeCommand):
            async def invoke(self, ctx):
                self.invoked = True
                raise asyncio.CancelledError()

        bot = _FakeBot()
        cmd = Propagating("sample")
        state = bc.LineExecutionState()
        try:
            await bc.dispatch_line(
                bot, _FakeCtx(cmd),
                make_check_failure=RuntimeError,
                command_error_types=(ValueError,),
                execution_state=state)
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert state.cancelled
        assert bot.events == ["command"]
        assert cmd.error_dispatch_count == 0

        # Timeout + command_failed: timeout reason preserved,
        # error dispatched once, no duplicate.
        bot = _FakeBot()
        cmd = Absorbing("sample", mode="stall")
        ctx = _FakeCtx(cmd)
        state = bc.LineExecutionState()

        async def line():
            return await bc.dispatch_line(
                bot, ctx, make_check_failure=RuntimeError,
                command_error_types=(ValueError,),
                execution_state=state)

        try:
            await bc.run_with_timeout(
                line(), 0.01, execution_state=state)
            raise AssertionError("expected timeout")
        except bc.BatchLineTimeout:
            pass
        assert state.timed_out and ctx.command_failed
        assert bot.events == ["command"]
        assert state.events.count("command_error") == 1
        assert cmd.error_dispatch_count == 1
        assert isinstance(
            cmd.dispatched_errors[0], bc.BatchLineTimeout)

        # External cancellation + command_failed: cancellation
        # propagates, error dispatched once, no completion.
        bot = _FakeBot()
        cmd = Absorbing("sample", mode="stall")
        ctx = _FakeCtx(cmd)
        state = bc.LineExecutionState()

        async def line2():
            return await bc.dispatch_line(
                bot, ctx, make_check_failure=RuntimeError,
                command_error_types=(ValueError,),
                execution_state=state)

        task = asyncio.ensure_future(bc.run_with_timeout(
            line2(), 60, execution_state=state))
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert state.cancelled and ctx.command_failed
        assert bot.events == ["command"]
        assert state.events.count("command_error") == 1
        assert cmd.error_dispatch_count == 1

    asyncio.run(run())

    # Cog level: the absorbed-cancellation line counts as a
    # failure in the summary; the next line still succeeds.
    class AbsorbingCog(_FakeCommand):
        async def invoke(self, ctx):
            self.invoked = True
            self.invoke_count += 1
            ctx.command_failed = True
            return

    sample = AbsorbingCog("sample")
    pong = _FakeCommand("pong")
    _module, cog, bot = _make_cog(
        {"sample": sample, "pong": pong})
    ctx = _CogFakeCtx()
    asyncio.run(cog.batch(ctx, body="sample\npong"))
    text, _mentions = ctx.sent[0]
    assert "❌ 1. `sample`" in text and "cancelled" in text
    assert "✅ 2. `pong`" in text and "1/2 succeeded." in text
    assert bot.events.count("command_completion") == 1
    assert sample.error_dispatch_count == 1


def test_cog_quoted_adverse_trigger_runs_parent_only():
    """B2 at cog level: m "kick" is judged and run as the
    parent group (the framework fallback), while m k is the
    adverse child and blocked. No bypass: the child callback
    is never reached by the quoted line."""
    for invoke_without in (False, True):
        mod, kick, _ping = _mod_group()
        mod.invoke_without_command = invoke_without
        adverse = sorted(
            set(bc.DEFAULT_ADVERSE_COMMANDS) | {"mod kick"})
        _module, cog, bot = _make_cog(
            {"m": mod}, adverse=adverse)
        ctx = _CogFakeCtx()
        asyncio.run(cog.batch(
            ctx, body='m "kick" @user\nm k @user'))
        text, _mentions = ctx.sent[0]
        assert "✅ 1. `mod`" in text, text
        assert "❌ 2. `mod kick`" in text and "adverse" in text
        assert mod.invoke_count == 1  # quoted parent fallback
        assert kick.invoke_count == 0
        assert bot.events == ["command", "command_completion"]
        # Dry run judges the same parent path.
        ctx = _CogFakeCtx()
        asyncio.run(cog.batch(
            ctx, body='--dry-run\nm "kick" @user'))
        text, _mentions = ctx.sent[0]
        assert "⚠️ 1. `mod`" in text and "unverified" in text
        assert mod.invoke_count == 1


def test_preview_check_state_matches_runtime_modes():
    """Preflight context state: invoked_parents are typed
    trigger strings, invoked_subcommand/subcommand_passed
    follow each group mode, aliases preserved, and the
    original context state is restored."""
    def build(invoke_without, autohelp=False):
        gg = _FakeCommand(
            "gg", invoke_without_command=invoke_without,
            autohelp=autohelp)
        sub = gg.add_sub(
            _FakeCommand(
                "gg sub", invoke_without_command=invoke_without,
                autohelp=autohelp), "sb")
        deep = sub.add_sub(_FakeCommand("gg sub deep"), "d")
        return gg, sub, deep

    async def preview(gg, tokens):
        resolved, error = bc.resolve_command_path(gg, tokens)
        assert error is None
        ctx = _FakeCtx(gg, invoked_with="g")
        ctx.invoked_parents = ["orig"]
        ctx.subcommand_passed = "orig"
        ok, detail = await bc.preview_resolved_path(
            _FakeBot(), ctx, resolved)
        assert ok and "unverified" in detail
        # Original state restored, not preview state leaked.
        assert ctx.command is gg
        assert ctx.invoked_parents == ["orig"]
        assert ctx.invoked_subcommand is None
        assert ctx.invoked_with == "g"
        assert ctx.subcommand_passed == "orig"
        return resolved

    async def run():
        # Nested aliases, invoke_without_command=False: group
        # checks run before the trigger is read.
        gg, sub, deep = build(False)
        resolved = await preview(gg, ("sb", "d", "x"))
        assert resolved.triggers == ("gg", "sb", "d")
        assert gg.can_run_states == [
            ("gg", [], None, "g", None)]
        assert sub.can_run_states == [
            ("gg sub", ["g"], None, "sb", None)]
        assert deep.can_run_states == [
            ("gg sub deep", ["g", "sb"], "gg sub deep",
             "d", "d")]
        # invoke_without_command=True: Red checks each parent
        # with invoked_subcommand set to the child it is about
        # to invoke; parents are ancestor triggers only.
        gg, sub, deep = build(True)
        await preview(gg, ("sb", "d", "x"))
        assert gg.can_run_states == [
            ("gg", [], "gg sub", "g", "sb")]
        assert sub.can_run_states == [
            ("gg sub", ["g"], "gg sub deep", "sb", "d")]
        assert deep.can_run_states == [
            ("gg sub deep", ["g", "sb"], "gg sub deep",
             "d", "d")]
        # Quoted fallback at the leaf group, both modes.
        gg, sub, deep = build(True)
        resolved = await preview(gg, ("sb", '"d"', "x"))
        assert resolved.qualified_name == "gg sub"
        assert gg.can_run_states == [
            ("gg", [], "gg sub", "g", "sb")]
        assert sub.can_run_states == [
            ("gg sub", ["g", "sb"], None, "sb", '"d"')]
        assert deep.can_run_states == []
        gg, sub, deep = build(False, autohelp=True)
        await preview(gg, ("sb", '"d"', "x"))
        assert sub.can_run_states == [
            ("gg sub", ["g"], None, "sb", '"d"')]
        gg, sub, deep = build(False, autohelp=False)
        await preview(gg, ("sb", '"d"', "x"))
        assert sub.can_run_states == [
            ("gg sub", ["g"], None, "sb", None)]
        # Top-level leaf: no parents, no invoked subcommand.
        ping = _FakeCommand("ping")
        resolved, error = bc.resolve_command_path(ping, ("x",))
        assert error is None
        ok, _detail = await bc.preview_resolved_path(
            _FakeBot(), _FakeCtx(ping), resolved)
        assert ok
        assert ping.can_run_states == [
            ("ping", [], None, "ping", None)]

    asyncio.run(run())

if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"[PASS] {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"[FAIL] {name}: {exc!r}")
    sys.exit(1 if failures else 0)
