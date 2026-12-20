"""Real-framework integration tests (discord.py + Red).

These run against the actual installed frameworks, not mocks:
definition hashing of real app commands (option rename via
@app_commands.rename, min_value=0, guild_only), Batch timeout
false-success with a real discord.py command whose callback
consumes cancellation (timeout and external cancellation),
case-sensitive subcommand resolution against a real group,
Discord-only remote-command detection, Red's authoritative
is_enabled guild
check, and cog package import/registration under Red.

Locally, when discord.py/Red are not installed, this suite
skips (exit 0). CI sets WARREN_REQUIRE_REAL_FRAMEWORK=1 and
installs Red-DiscordBot==3.5.26 on Python 3.11 (Red 3.5.x
requires <3.12), where a missing framework is a failure.
"""
import asyncio
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
REQUIRE = os.environ.get("WARREN_REQUIRE_REAL_FRAMEWORK") == "1"

try:
    import discord
    from discord import app_commands
    from discord.ext import commands
    import redbot
    from redbot.core import commands as red_commands
except Exception as exc:  # noqa: BLE001
    if REQUIRE:
        print(f"[FAIL] real framework required but unavailable: "
              f"{type(exc).__name__}: {exc}")
        sys.exit(1)
    print(f"[SKIP] real framework not installed "
          f"({type(exc).__name__}); CI installs Red 3.5.26")
    sys.exit(0)


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sc = _load("sync_core_real", "autosync/sync_core.py")
bc = _load("batch_core_real", "batch/batch_core.py")


def _red_bot(events):
    """Fake bot surface Red command invoke/can_run consults."""
    async def can_run(ctx, call_once=False):
        return True

    async def is_owner(user):
        return True

    async def verify_permissions_hooks(ctx):
        return None

    return SimpleNamespace(
        dispatch=lambda name, ctx, *a: events.append(name),
        can_run=can_run, is_owner=is_owner,
        verify_permissions_hooks=verify_permissions_hooks,
        _before_invoke=None, _after_invoke=None)


def _red_ctx(bot, command, invoked_with, view_text, calls=None):
    from discord.ext.commands.view import StringView
    from redbot.core.commands.requires import PermState

    async def send_help(*args, **kwargs):
        if calls is not None:
            calls.append(("send_help",))

    return SimpleNamespace(
        command=command, invoked_with=invoked_with,
        invoked_parents=[], invoked_subcommand=None,
        subcommand_passed=None, view=StringView(view_text),
        prefix="!", bot=bot, args=[], kwargs={},
        message=SimpleNamespace(attachments=[]),
        author=SimpleNamespace(id=1), guild=None, channel=None,
        me=None, command_failed=False,
        permission_state=PermState.NORMAL, cog=None,
        bot_permissions=discord.Permissions.all(),
        permissions=discord.Permissions.all(),
        send_help=send_help)


def _ready(*root_commands):
    """Mark Red requires ready so can_run does not wait."""
    for root in root_commands:
        root.requires.ready_event.set()
        walk = getattr(root, "walk_commands", None)
        if walk is not None:
            for sub in walk():
                sub.requires.ready_event.set()


def test_real_definition_hash():
    @app_commands.command(name="root", description="d")
    async def plain(interaction: discord.Interaction,
                    opt: int = 0):
        pass

    @app_commands.command(name="root", description="d")
    @app_commands.rename(opt="renamed")
    async def renamed(interaction: discord.Interaction,
                      opt: int = 0):
        pass

    @app_commands.command(name="root", description="d")
    async def ranged(interaction: discord.Interaction,
                     opt: app_commands.Range[int, 0, 10] = 0):
        pass

    @app_commands.command(name="root", description="d")
    @app_commands.guild_only()
    async def guild_only(interaction: discord.Interaction,
                         opt: int = 0):
        pass

    base = sc.definitions_hash([plain])
    assert sc.definitions_hash([renamed]) != base, "option rename"
    assert sc.definitions_hash([ranged]) != base, "min_value=0"
    assert sc.definitions_hash([guild_only]) != base, "guild_only"

    # Hybrid roots: enumeration + rename hashing.
    class Cog(commands.Cog):
        @commands.hybrid_command(name="hyb")
        async def hyb(self, ctx, opt: int = 0):
            pass

        @commands.hybrid_command(name="hyb")
        @app_commands.rename(opt="renamed")
        async def hyb_renamed(self, ctx, opt: int = 0):
            pass

    cog = Cog()
    roots = sc.enumerate_app_roots([cog])
    assert roots, "hybrid root enumerated"
    hashes = {sc.definitions_hash([r]) for r in roots}
    assert len(hashes) == len(roots)


def test_real_batch_timeout_consumed_cancellation():
    async def run():
        events = []

        @commands.command(name="stall")
        async def stall(ctx):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                events.append("consumed")
                return  # consume: framework looks successful

        bot = SimpleNamespace(
            dispatch=lambda name, ctx: events.append(name),
            _before_invoke=None, _after_invoke=None)

        async def can_run(ctx, call_once=True):
            return True

        bot.can_run = can_run
        from discord.ext.commands.view import StringView
        ctx = SimpleNamespace(
            command=stall, invoked_parents=[],
            invoked_subcommand=None, view=StringView(""),
            prefix="!", bot=bot,
            message=SimpleNamespace(attachments=[]),
            author=SimpleNamespace(id=1), guild=None,
            channel=None, me=None)
        state = bc.LineExecutionState()

        async def line():
            return await bc.dispatch_line(
                bot, ctx,
                make_check_failure=commands.CheckFailure,
                command_error_types=(commands.CommandError,),
                execution_state=state)

        try:
            await bc.run_with_timeout(
                line(), 0.05, execution_state=state)
            raise AssertionError("expected timeout")
        except bc.BatchLineTimeout:
            pass
        assert state.timed_out
        assert "command_completion" not in events
        assert "command_error" in state.events

    asyncio.run(run())


def test_real_red_guild_disabled_is_enabled():
    async def run():
        @red_commands.command(name="ping")
        async def ping(ctx):
            pass

        guild = SimpleNamespace(id=42)
        resolved, error = bc.resolve_command_path(ping, ())
        assert error is None
        bot = SimpleNamespace()
        ctx = SimpleNamespace(
            command=ping, guild=guild, me=None, channel=None,
            invoked_parents=[], invoked_subcommand=None)
        disabled, verified = await bc.guild_command_disabled(
            bot, ctx, resolved)
        assert not disabled and verified
        ping.disable_in(discord.Object(id=42))
        disabled, verified = await bc.guild_command_disabled(
            bot, ctx, resolved)
        assert disabled and verified
        ping.enable_in(discord.Object(id=42))
        disabled, _verified = await bc.guild_command_disabled(
            bot, ctx, resolved)
        assert not disabled

    asyncio.run(run())


def test_real_cog_packages_import():
    # Both cog packages import under real Red/discord.py and
    # expose setup(); registration parameter shapes are valid
    # hybrid signatures (no VAR_POSITIONAL).
    for package in ("autosync", "batch"):
        pkg_dir = ROOT / package
        spec = importlib.util.spec_from_file_location(
            f"{package}_real_pkg", pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{package}_real_pkg"] = module
        spec.loader.exec_module(module)
        assert callable(module.setup), package


def test_real_batch_external_cancellation():
    async def run():
        events = []

        @commands.command(name="stall")
        async def stall(ctx):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                events.append("consumed")
                return

        bot = SimpleNamespace(
            dispatch=lambda name, ctx: events.append(name),
            _before_invoke=None, _after_invoke=None)

        async def can_run(ctx, call_once=True):
            return True

        bot.can_run = can_run
        from discord.ext.commands.view import StringView
        ctx = SimpleNamespace(
            command=stall, invoked_parents=[],
            invoked_subcommand=None, view=StringView(""),
            prefix="!", bot=bot,
            message=SimpleNamespace(attachments=[]),
            author=SimpleNamespace(id=1), guild=None,
            channel=None, me=None)
        for timeout in (60, 0):
            events.clear()
            state = bc.LineExecutionState()

            async def line():
                return await bc.dispatch_line(
                    bot, ctx,
                    make_check_failure=commands.CheckFailure,
                    command_error_types=(commands.CommandError,),
                    execution_state=state)

            task = asyncio.ensure_future(bc.run_with_timeout(
                line(), timeout, execution_state=state))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
                raise AssertionError("expected cancellation")
            except asyncio.CancelledError:
                pass
            assert state.cancelled
            assert "command_completion" not in events
            assert "command_error" in state.events

    asyncio.run(run())


def test_real_case_sensitive_group_resolution():
    # Per-group case rule: the group's own case_insensitive
    # governs its children, not the bot-wide fallback flag.
    @commands.group(name="mod", case_insensitive=False)
    async def mod(ctx):
        pass

    @mod.command(name="kick")
    async def kick(ctx):
        pass

    resolved, error = bc.resolve_command_path(mod, ("kick",))
    assert error is None
    assert resolved.qualified_name == "mod kick"
    # Case-sensitive group: KICK falls back to the parent,
    # even with a case_insensitive bot fallback.
    resolved, error = bc.resolve_command_path(
        mod, ("KICK",), case_insensitive=True)
    assert error is None
    assert resolved.qualified_name == "mod"
    # Quoted trigger is the parent fallback in any case rule.
    resolved, error = bc.resolve_command_path(mod, ('"kick"',))
    assert error is None
    assert resolved.qualified_name == "mod"
    assert resolved.remaining_tokens == ('"kick"',)

    @commands.group(name="fold", case_insensitive=True)
    async def fold(ctx):
        pass

    @fold.command(name="kick")
    async def fold_kick(ctx):
        pass

    # Case-insensitive group folds even when the bot fallback
    # is sensitive; quoted still does not invoke the child.
    resolved, error = bc.resolve_command_path(
        fold, ("KICK",), case_insensitive=False)
    assert error is None
    assert resolved.qualified_name == "fold kick"
    resolved, error = bc.resolve_command_path(
        fold, ('"KICK"',), case_insensitive=False)
    assert error is None
    assert resolved.qualified_name == "fold"

def test_real_remote_only_keys():
    @app_commands.command(name="a", description="d")
    async def a(interaction: discord.Interaction):
        pass

    @app_commands.command(name="stray", description="d")
    async def stray(interaction: discord.Interaction):
        pass

    remote = {sc.command_key(a), sc.command_key(stray)}
    assert sc.remote_only_keys(remote, [a], []) == [(1, "stray")]
    # A loaded-but-disabled root is an intended removal.
    assert sc.remote_only_keys(remote, [a], [stray]) == []



def test_real_batch_command_failed_absorbed_cancellation():
    """N4 with a real Red command: callback cancellation is
    absorbed by the framework wrapper, command_failed is set,
    and Batch must count failure with one error event and no
    completion."""
    async def run():
        for mode in ("raise", "cancelled-future", "ok"):
            events = []
            calls = []

            @red_commands.command(name="sample")
            async def sample(ctx):
                calls.append("entered")
                if mode == "raise":
                    raise asyncio.CancelledError()
                if mode == "cancelled-future":
                    future = asyncio.get_running_loop() \
                        .create_future()
                    future.cancel()
                    await future
                calls.append("finished")

            _ready(sample)
            bot = _red_bot(events)
            ctx = _red_ctx(bot, sample, "sample", "")
            state = bc.LineExecutionState()
            ok, detail = await bc.dispatch_line(
                bot, ctx,
                make_check_failure=red_commands.CheckFailure,
                command_error_types=(red_commands.CommandError,),
                execution_state=state)
            if mode == "ok":
                assert ok and detail == ""
                assert calls == ["entered", "finished"]
                assert not ctx.command_failed
                assert events == ["command", "command_completion"]
                assert state.events == [
                    "command", "command_completion"]
            else:
                assert calls == ["entered"], mode
                assert ctx.command_failed, mode
                assert not ok and detail == bc.CANCELLED_REASON
                # Exactly one error event, no completion.
                assert events == ["command", "command_error"], \
                    (mode, events)
                assert state.events == [
                    "command", "command_error"]

    asyncio.run(run())


def _build_red_group(calls, check_states, invoke_without,
                     outer_ci, inner_ci):
    def record(ctx):
        sub = ctx.invoked_subcommand
        check_states.append((
            ctx.command.qualified_name,
            tuple(ctx.invoked_parents),
            sub.qualified_name if sub is not None else None,
            ctx.invoked_with, ctx.subcommand_passed))
        return True

    @red_commands.group(
        name="gg", aliases=["g"],
        invoke_without_command=invoke_without,
        case_insensitive=outer_ci)
    @red_commands.check(record)
    async def gg(ctx):
        calls.append(("gg", ()))

    @gg.command(name="show", aliases=["s"])
    @red_commands.check(record)
    async def show(ctx, *args):
        calls.append(("gg show", args))

    @gg.group(
        name="sub", aliases=["sb"],
        invoke_without_command=invoke_without,
        case_insensitive=inner_ci)
    @red_commands.check(record)
    async def sub(ctx):
        calls.append(("gg sub", ()))

    @sub.command(name="deep", aliases=["d"])
    @red_commands.check(record)
    async def deep(ctx, *args):
        calls.append(("gg sub deep", args))

    _ready(gg)
    return gg


def test_real_group_routing_matches_resolver():
    """B2 differential: resolver path vs the callback Red
    actually invokes, over aliases, nesting, quoted triggers,
    per-group case rules and both group modes."""
    async def run():
        for invoke_without in (False, True):
            for outer_ci, inner_ci in ((False, True),
                                       (True, False)):
                calls, check_states = [], []
                gg = _build_red_group(
                    calls, check_states, invoke_without,
                    outer_ci, inner_ci)
                cases = [
                    "s hello", "SHOW hello", '"show" hello',
                    '"s" hello', "nope", "",
                    "sb d x", "SB D x", "sub DEEP x",
                    'sb "d" x', 'sb "deep" x',
                ]
                for text in cases:
                    calls.clear()
                    check_states.clear()
                    events = []
                    bot = _red_bot(events)
                    ctx = _red_ctx(bot, gg, "g", text, calls)
                    await gg.invoke(ctx)
                    actual = [call[0] for call in calls
                              if call[0] != "send_help"]
                    assert actual, (invoke_without, text)
                    remaining = bc.remaining_tokens(
                        f"g {text}", gg,
                        view=SimpleNamespace(
                            buffer=f"!g {text}", index=3))
                    resolved, error = bc.resolve_command_path(
                        gg, remaining,
                        # Bot fallback deliberately opposite:
                        # per-group rules must win.
                        case_insensitive=not outer_ci)
                    assert error is None, (
                        invoke_without, outer_ci, inner_ci, text)
                    assert resolved.qualified_name == actual[-1], (
                        invoke_without, outer_ci, inner_ci, text,
                        resolved.qualified_name, actual)
                    # Quoted trigger never reaches the child.
                    if text.startswith('"'):
                        assert actual[-1] == "gg", text
                    if '"d"' in text or '"deep"' in text:
                        assert "gg sub deep" not in actual, text

    asyncio.run(run())


def test_real_preview_state_matches_runtime():
    """Preflight check states are states runtime checks
    actually see (Red pre-checks included), for nested
    aliases and quoted fallback in both group modes."""
    async def run():
        for invoke_without in (False, True):
            for text in ("sb d x", 'sb "d" x'):
                calls, runtime_states = [], []
                gg = _build_red_group(
                    calls, runtime_states, invoke_without,
                    False, False)
                bot = _red_bot([])
                ctx = _red_ctx(bot, gg, "g", text, calls)
                await gg.invoke(ctx)
                assert runtime_states
                remaining = bc.remaining_tokens(
                    f"g {text}", gg,
                    view=SimpleNamespace(
                        buffer=f"!g {text}", index=3))
                resolved, error = bc.resolve_command_path(
                    gg, remaining)
                assert error is None
                preview_states = []
                # Rebuild with the preview recorder: same tree
                # shape, checks record into preview_states.
                gg2 = _build_red_group(
                    [], preview_states, invoke_without,
                    False, False)
                resolved2, error = bc.resolve_command_path(
                    gg2, remaining)
                assert error is None
                assert resolved2.qualified_name == \
                    resolved.qualified_name
                ctx2 = _red_ctx(_red_bot([]), gg2, "g", text)
                ok, detail = await bc.preview_resolved_path(
                    ctx2.bot, ctx2, resolved2,
                    command_error_types=(
                        red_commands.CommandError,))
                assert ok, (invoke_without, text, detail)
                assert preview_states
                for state in preview_states:
                    assert state in runtime_states, (
                        invoke_without, text, state,
                        runtime_states)
                # invoked_parents are trigger strings, never
                # command objects.
                for _cmd, parents, _sub, _with, _passed in \
                        preview_states:
                    assert all(
                        isinstance(parent, str)
                        for parent in parents)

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
