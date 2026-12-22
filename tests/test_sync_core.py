import asyncio
import inspect
import logging
import subprocess
import sys
import types
from pathlib import Path

import importlib.util
_spec = importlib.util.spec_from_file_location(
    "sync_core", Path(__file__).resolve().parents[1] / "autosync" / "sync_core.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)


class FakeType:
    """Stand-in for discord.AppCommandType members: Red compares
    by identity, so tests assert the exact object is passed."""
    def __init__(self, name, value):
        self.name = name
        self.value = value


CHAT = FakeType("chat_input", 1)
USER = FakeType("user", 2)
MESSAGE = FakeType("message", 3)


class Cmd:
    def __init__(self, name, app=None, type=CHAT, description="",
                 parameters=None, commands=None, extras=None, **attrs):
        self.name = name
        self.app_command = app
        self.type = type
        self.description = description
        if parameters is not None:
            self.parameters = parameters
        if commands is not None:
            self.commands = commands
        if extras is not None:
            self.extras = extras
        for key, value in attrs.items():
            setattr(self, key, value)


class Param:
    def __init__(self, name, type=3, required=False, choices=None,
                 description="", **attrs):
        self.name = name
        self.type = type
        self.required = required
        self.choices = choices or []
        self.description = description
        for key, value in attrs.items():
            setattr(self, key, value)


class Choice:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class Cog:
    def __init__(self, app=(), hybrid=(), module="foo.foo"):
        self._app = list(app)
        self._hybrid = [Cmd(n, Cmd(n)) for n in hybrid]
        self.__module__ = module

    def get_app_commands(self):
        return self._app

    def get_commands(self):
        return self._hybrid


def run(coro):
    return asyncio.run(coro)


# --- stamp / selection / parsing -------------------------------------

def test_stamp_and_should_sync():
    a = sc.make_stamp("1", "abc", ["b", "a"])
    assert a == "1+abc|a,b"
    full = sc.make_stamp("1", "abc", ["b", "a"], definitions="deadbeef",
                         enable_new=True, allow_reenable=False)
    assert full == "1+abc|a,b|def:deadbeef|pol:en1re0", full
    # Policy flip alone changes the stamp (applies next restart).
    assert sc.make_stamp("1", "abc", ["a"], definitions="d",
                         enable_new=False, allow_reenable=False) != \
        sc.make_stamp("1", "abc", ["a"], definitions="d",
                      enable_new=True, allow_reenable=False)
    assert sc.should_sync(a, a, 0, 100)[0] is False
    assert sc.should_sync("", a, 0, 100) == (True, "first_run")
    assert sc.should_sync("old", a, 100, 200) == (False, "rate_limited")
    # Clock rollback: last_at in the future defers by at most one
    # interval; retry delay is clamped, never negative/absurd.
    assert sc.should_sync("old", a, 5000, 1000) == (False, "rate_limited")
    assert sc.retry_delay(5000, 1000) == sc.MIN_SYNC_INTERVAL
    assert sc.retry_delay(100, 200) == sc.MIN_SYNC_INTERVAL - 100
    assert sc.retry_delay(100, 100 + sc.MIN_SYNC_INTERVAL) == 0
    assert sc.retry_delay(0, 100) == 0
    assert sc.should_sync("old", a, 100, 100 + sc.MIN_SYNC_INTERVAL)[0]


def test_select_packages():
    assert sc.select_packages(["x.foo", "bar", "autosync"]) == ["bar", "foo"]
    assert sc.select_packages(["foo", "bar"], include=["foo"]) == ["foo"]
    assert sc.select_packages(["sec_a", "bar"], prefixes=["sec_"]) == ["sec_a"]
    assert sc.select_packages(["foo", "bar"], exclude=["bar"]) == ["foo"]


def test_parse_package_filter():
    assert sc.parse_package_filter("", allow_prefix=True) == ([], [])
    assert sc.parse_package_filter(" foo, bar*  baz ", allow_prefix=True) == \
        (["foo", "baz"], ["bar"])
    assert sc.parse_package_filter("foo foo", allow_prefix=False) == \
        (["foo"], [])
    for bad, allow in [("foo*", False), ("*", True), ("foo**", True),
                       ("fo o!", True), ("-foo", True), ("a" * 65, True)]:
        try:
            sc.parse_package_filter(bad, allow_prefix=allow)
            raise AssertionError(f"should reject {bad!r}")
        except ValueError:
            pass
    # Empty/show displays (changes nothing); only explicit clear
    # clears; reserved tokens cannot be mixed with packages.
    assert sc.parse_filter_command("", allow_prefix=True) == \
        ("show", None, None)
    assert sc.parse_filter_command(" show ", allow_prefix=False) == \
        ("show", None, None)
    assert sc.parse_filter_command("clear", allow_prefix=True) == \
        ("clear", [], [])
    assert sc.parse_filter_command("foo bar*", allow_prefix=True) == \
        ("set", ["foo"], ["bar"])
    for bad in ("clear foo", "foo show", "clear clear"):
        try:
            sc.parse_filter_command(bad, allow_prefix=True)
            raise AssertionError(f"should reject {bad!r}")
        except ValueError:
            pass
    assert sc.parse_bool("TRUE") is True
    assert sc.parse_bool("off") is False
    try:
        sc.parse_bool("maybe")
        raise AssertionError("should reject")
    except ValueError:
        pass


def test_group_cogs_by_package_retains_all_instances():
    a, b, c = (Cog(module="pkg.one"), Cog(module="pkg.two"),
               Cog(module="other.other"))
    grouped = sc.group_cogs_by_package([a, b, c])
    assert grouped == {"pkg": [a, b], "other": [c]}
    # Both instances in one package contribute roots.
    a._hybrid = [Cmd("a", Cmd("a"))]
    b._hybrid = [Cmd("b", Cmd("b"))]
    roots = sc.enumerate_app_roots(sc.flatten_cogs(grouped))
    assert [r.name for r in roots] == ["a", "b"]


def test_hybrid_enumeration_dedupe():
    roots = sc.enumerate_app_roots([Cog(app=[Cmd("a")], hybrid=["b", "a"])])
    assert [r.name for r in roots] == ["a", "b"]


# --- definition hash --------------------------------------------------

def test_definitions_hash():
    base = Cmd("root", description="d", parameters=[
        Param("opt", required=True, choices=[Choice("x", 1)])])
    same = Cmd("root", description="d", parameters=[
        Param("opt", required=True, choices=[Choice("x", 1)])])
    assert sc.definitions_hash([base]) == sc.definitions_hash([same])
    # Root order does not churn the hash.
    other = Cmd("zzz")
    assert sc.definitions_hash([base, other]) == \
        sc.definitions_hash([other, base])
    variants = [
        Cmd("renamed", description="d", parameters=base.parameters),
        Cmd("root", type=USER, description="d",
            parameters=base.parameters),
        Cmd("root", description="changed", parameters=base.parameters),
        Cmd("root", description="d", parameters=[
            Param("opt", required=False, choices=[Choice("x", 1)])]),
        Cmd("root", description="d", parameters=[
            Param("opt", required=True, choices=[Choice("x", 2)])]),
        Cmd("root", description="d", parameters=[
            Param("opt", required=True, choices=[Choice("x", 1)]),
            Param("new")]),
    ]
    for variant in variants:
        assert sc.definitions_hash([variant]) != \
            sc.definitions_hash([base]), variant.name
    # Option rename, zero bounds, and every payload-shaping
    # attribute hash differently (0/False are values, not absent).
    rich = Cmd("root", description="d", guild_only=False,
               dm_permission=True, default_permissions=0, nsfw=False,
               contexts={"guild": True}, integration_types=[0],
               parameters=[Param("opt", min_value=0, max_value=0,
                                 min_length=0, autocomplete=False,
                                 channel_types=[1])])
    rich_variants = [
        Cmd("root", description="d", guild_only=True,
            dm_permission=True, default_permissions=0, nsfw=False,
            contexts={"guild": True}, integration_types=[0],
            parameters=rich.parameters),
        Cmd("root", description="d", guild_only=False,
            dm_permission=False, default_permissions=0, nsfw=False,
            contexts={"guild": True}, integration_types=[0],
            parameters=rich.parameters),
        Cmd("root", description="d", guild_only=False,
            dm_permission=True, default_permissions=None, nsfw=False,
            contexts={"guild": True}, integration_types=[0],
            parameters=rich.parameters),
        Cmd("root", description="d", guild_only=False,
            dm_permission=True, default_permissions=0, nsfw=True,
            contexts={"guild": True}, integration_types=[0],
            parameters=rich.parameters),
        Cmd("root", description="d", guild_only=False,
            dm_permission=True, default_permissions=0, nsfw=False,
            contexts={"guild": False}, integration_types=[0],
            parameters=rich.parameters),
        Cmd("root", description="d", guild_only=False,
            dm_permission=True, default_permissions=0, nsfw=False,
            contexts={"guild": True}, integration_types=[1],
            parameters=rich.parameters),
    ]
    for attr, value in [("name", "renamed_opt"), ("min_value", None),
                        ("min_value", 1), ("max_value", None),
                        ("min_length", 1), ("autocomplete", True),
                        ("channel_types", [2])]:
        params = [Param("opt", min_value=0, max_value=0, min_length=0,
                        autocomplete=False, channel_types=[1])]
        setattr(params[0], attr, value)
        rich_variants.append(Cmd(
            "root", description="d", guild_only=False,
            dm_permission=True, default_permissions=0, nsfw=False,
            contexts={"guild": True}, integration_types=[0],
            parameters=params))
    for variant in rich_variants:
        assert sc.definitions_hash([variant]) != \
            sc.definitions_hash([rich])
    # Full payload wins when exposed: to_dict(), to_dict(tree),
    # and a payload attribute all feed the hash.
    payload_a = Cmd("root", to_dict=lambda: {"name": "root",
                                            "options": [{"name": "a"}]})
    payload_b = Cmd("root", to_dict=lambda: {"name": "root",
                                            "options": [{"name": "b"}]})
    assert sc.definitions_hash([payload_a]) != \
        sc.definitions_hash([payload_b])
    tree_payload = Cmd("root", to_dict=lambda tree: {"name": "root",
                                                     "x": 1})
    tree_payload2 = Cmd("root", to_dict=lambda tree: {"name": "root",
                                                      "x": 2})
    assert sc.definitions_hash([tree_payload]) != \
        sc.definitions_hash([tree_payload2])
    attr_payload = Cmd("root", payload={"name": "root", "x": 1})
    attr_payload2 = Cmd("root", payload={"name": "root", "x": 2})
    assert sc.definitions_hash([attr_payload]) != \
        sc.definitions_hash([attr_payload2])
    # Subcommand option changes are hashed recursively.
    group = Cmd("g", commands=[Cmd("sub", parameters=[Param("a")])])
    group2 = Cmd("g", commands=[Cmd("sub", parameters=[Param("b")])])
    assert sc.definitions_hash([group]) != sc.definitions_hash([group2])
    group3 = Cmd("g", commands=[Cmd("renamed", parameters=[Param("a")])])
    assert sc.definitions_hash([group]) != sc.definitions_hash([group3])


# --- enable policy ----------------------------------------------------

def test_plan_enable_policy():
    roots = [Cmd("on"), Cmd("off"), Cmd("new"),
             Cmd("forced", extras={"red_force_enable": True})]
    enabled = {(1, "on")}
    known = {(1, "on"), (1, "off"), (1, "forced")}
    plan = sc.plan_enable(roots, enabled, known)
    assert [c.name for c in plan["already_enabled"]] == ["on", "forced"]
    assert [c.name for c in plan["preserved_disabled"]] == ["off"]
    assert [c.name for c in plan["proposed_new"]] == ["new"]
    assert plan["to_enable"] == []
    # Opt-ins flip exactly their own category.
    plan = sc.plan_enable(roots, enabled, known, enable_new=True)
    assert [c.name for c in plan["to_enable"]] == ["new"]
    assert [c.name for c in plan["preserved_disabled"]] == ["off"]
    plan = sc.plan_enable(roots, enabled, known, allow_reenable=True)
    assert [c.name for c in plan["to_enable"]] == ["off"]
    assert [c.name for c in plan["proposed_new"]] == ["new"]
    # First run: no baseline, everything not enabled is proposed,
    # even if a stale known set is passed.
    plan = sc.plan_enable(roots, enabled, known,
                          baseline_established=False)
    assert [c.name for c in plan["proposed_new"]] == ["off", "new"]
    assert plan["preserved_disabled"] == []
    # First run is a preview even with opt-ins already set:
    # switches flipped before the first sync cannot bypass it.
    plan = sc.plan_enable(roots, enabled, known, enable_new=True,
                          allow_reenable=True,
                          baseline_established=False)
    assert plan["to_enable"] == []
    assert [c.name for c in plan["proposed_new"]] == ["off", "new"]
    # Proposed (persisted) vs owner-disabled stay distinct:
    # allow_reenable alone never enables a proposed command,
    # enable_new does; preserved needs allow_reenable.
    plan = sc.plan_enable(roots, enabled, known,
                          allow_reenable=True,
                          proposed_keys={(1, "new")})
    assert [c.name for c in plan["to_enable"]] == ["off"]
    assert [c.name for c in plan["proposed_new"]] == ["new"]
    plan = sc.plan_enable(roots, enabled, known, enable_new=True,
                          proposed_keys={(1, "new")})
    assert [c.name for c in plan["to_enable"]] == ["new"]
    assert [c.name for c in plan["preserved_disabled"]] == ["off"]


def test_enabled_keys_from_listing():
    listing = {"slash": {"a": 1, "b": None}, "user": ["Inspect"],
               "message": {"Report": 5}}
    assert sc.enabled_keys_from_listing(listing) == \
        {(1, "a"), (1, "b"), (2, "Inspect"), (3, "Report")}
    assert sc.enabled_keys_from_listing(None) == set()
    assert sc.key_from_str(sc.key_to_str((2, "Inspect User"))) == \
        (2, "Inspect User")


# --- execute_sync -----------------------------------------------------

class FakeTree:
    def __init__(self, enabled=(), synced=None, remote=None,
                 fetch_fail=False):
        self._enabled = list(enabled)
        self._synced = list(enabled if synced is None else synced)
        self._remote = None if remote is None else list(remote)
        self._fetch_fail = fetch_fail
        self.red_checks = 0
        self.sync_calls = 0
        # fetch_commands exists only when a remote set (or a
        # fetch failure) is modelled, mirroring discord.py
        # where it always exists; absent = guard covers
        # config-known commands only.
        if remote is not None or fetch_fail:
            self.fetch_commands = self._fetch_commands

    async def _fetch_commands(self):
        if self._fetch_fail:
            raise RuntimeError("fetch exploded")
        return list(self._remote or [])

    def get_commands(self):
        return list(self._enabled)

    async def red_check_enabled(self):
        self.red_checks += 1

    async def sync(self):
        self.sync_calls += 1
        return list(self._synced)


class FakeBot:
    def __init__(self, tree, listing=None):
        self.tree = tree
        self._listing = listing
        self.enable_calls = []
        self.disable_calls = []
        self.enable_fail = set()
        self.disable_fail = set()
        self.cogs = {}
        self.owner_ids = []
        self.users = {}

    def _bucket(self, args):
        type_value = getattr(args[0], "value", 1) if args else 1
        return {1: "slash", 2: "user", 3: "message"}[type_value]

    async def enable_app_command(self, name, *args):
        self.enable_calls.append((name, args))
        if name in self.enable_fail:
            raise RuntimeError(f"enable {name} exploded")
        # Model Red: enable updates the enabled config listing.
        if self._listing is not None:
            self._listing.setdefault(
                self._bucket(args), {})[name] = None

    async def disable_app_command(self, name, *args):
        self.disable_calls.append((name, args))
        if name in self.disable_fail:
            raise RuntimeError(f"disable {name} exploded")
        if self._listing is not None:
            bucket = self._listing.get(self._bucket(args)) or {}
            bucket.pop(name, None)

    async def list_enabled_app_commands(self):
        return self._listing or {}

    def get_user(self, oid):
        return self.users.get(oid)

    async def fetch_user(self, oid):
        return self.users[oid]


def test_execute_sync_verify_before_stamp():
    saved = []
    tree = FakeTree(enabled=[Cmd("a"), Cmd("b")])
    bot = FakeBot(tree, {"slash": {"a": 1, "b": 2}})

    async def save(stamp, result, known, proposed):
        saved.append((stamp, known, proposed))

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
        stamp="s", save_record=save))
    assert saved == [("s", ["1:a", "1:b"], [])] and "2 published globally" in out
    assert bot.enable_calls == []  # already enabled: no re-enable


def test_execute_sync_preserves_disabled_and_proposes_new():
    saved = []
    # "off" known+disabled (preserved), "new" unseen (proposed),
    # neither may be enabled nor required in tree/sync results.
    tree = FakeTree(enabled=[Cmd("on")])
    bot = FakeBot(tree, {"slash": {"on": 1}})

    async def save(stamp, result, known, proposed):
        saved.append((stamp, result, known, proposed))

    out = run(sc.execute_sync(
        bot=bot,
        cogs_by_package={"x": Cog(hybrid=["on", "off", "new"])},
        stamp="s", save_record=save, known_keys=[(1, "on"), (1, "off")]))
    assert bot.enable_calls == []
    assert "Preserved disabled" in out and "off" in out
    assert "enable_new is off" in out and "new" in out
    assert saved[0][2] == ["1:new", "1:off", "1:on"]  # baseline grows
    # Proposed persisted separately from known/preserved.
    assert saved[0][3] == ["1:new"]


def test_execute_sync_first_run_preview_and_opt_in():
    saved = []
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")])
    bot = FakeBot(tree, {"slash": {"on": 1}})

    async def save(stamp, result, known, proposed):
        saved.append((stamp, known, proposed))

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["on", "a"])},
        stamp="s", save_record=save, baseline_established=False))
    assert bot.enable_calls == []
    assert "First run preview" in out and "a" in out
    assert saved == [("s", ["1:a", "1:on"], ["1:a"])]

    # Opt-in set BEFORE the first sync must not bypass the
    # preview: nothing enables, and the preview stamp is marked
    # so the next restart/manual sync applies the opt-in.
    saved.clear()
    bot.enable_calls.clear()
    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["on", "a"])},
        stamp="s", save_record=save, enable_new=True,
        baseline_established=False))
    assert bot.enable_calls == []
    assert "First run preview" in out and "preview comes first" in out
    assert saved[0][0] == "s" + sc.PREVIEW_STAMP_SUFFIX
    assert saved[0][2] == ["1:a"]

    # After the preview (baseline + proposed persisted), the
    # opt-in enables proposed + context-menu commands, with
    # their own type enum passed through by identity.
    tree2 = FakeTree(enabled=[Cmd("a"), Cmd("Inspect", type=USER),
                               Cmd("Report", type=MESSAGE)])
    bot2 = FakeBot(tree2, {})

    async def save2(stamp, result, known, proposed):
        pass

    run(sc.execute_sync(
        bot=bot2,
        cogs_by_package={"x": Cog(app=[Cmd("Inspect", type=USER),
                                       Cmd("Report", type=MESSAGE)],
                                  hybrid=["a"])},
        stamp="s", save_record=save2, enable_new=True,
        known_keys=[(1, "a"), (2, "Inspect"), (3, "Report")],
        proposed_keys=[(1, "a"), (2, "Inspect"), (3, "Report")],
        baseline_established=True))
    calls = dict(bot2.enable_calls)
    assert calls["Inspect"][0] is USER
    assert calls["Report"][0] is MESSAGE
    assert calls["a"][0] is CHAT


def test_execute_sync_proposed_survives_allow_reenable():
    # A proposed command stays proposed (not preserved, not
    # enabled) under allow_reenable alone, across syncs.
    saved = []
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")])
    bot = FakeBot(tree, {"slash": {"on": 1}})

    async def save(stamp, result, known, proposed):
        saved.append((stamp, known, proposed))

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["on", "new"])},
        stamp="s", save_record=save, allow_reenable=True,
        known_keys=[(1, "on"), (1, "new")],
        proposed_keys=[(1, "new")], baseline_established=True))
    assert bot.enable_calls == []
    assert "Proposed" in out and "Preserved" not in out
    assert saved[0][2] == ["1:new"]  # still proposed next time


def test_execute_sync_missing_type_uses_default():
    no_type = Cmd("plain")
    del no_type.type
    tree = FakeTree(enabled=[Cmd("plain")])
    bot = FakeBot(tree, {})

    async def save(stamp, result, known, proposed):
        pass

    run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(app=[no_type])},
        stamp="s", save_record=save, enable_new=True,
        baseline_established=True))
    # Single-arg call: Red's default command_type=chat_input.
    assert bot.enable_calls == [("plain", ())]


def test_execute_sync_failure_no_stamp():
    saved, failures = [], []
    tree = FakeTree(enabled=[], synced=[])
    bot = FakeBot(tree, {"slash": {"a": 1}})

    async def save(stamp, result, known, proposed):
        saved.append(stamp)

    async def save_failure(message):
        failures.append(message)

    try:
        run(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a"])},
            stamp="s", save_record=save, save_failure=save_failure))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert saved == []
        # Last error recorded (shell persists it without
        # advancing the stamp); nothing was newly enabled.
        assert len(failures) == 1 and "missing expected" in failures[0]
        assert "nothing to roll back" in str(exc)


def test_execute_sync_rollback_on_partial_failure():
    # "b" enables, "c" explodes mid-enable: both are rollback
    # candidates (c may have partially applied), newest first;
    # pre-enabled "a" is untouched, no stamp saved.
    saved, failures = [], []
    tree = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot = FakeBot(tree, {"slash": {"a": 1}})
    bot.enable_fail = {"c"}

    async def save(stamp, result, known, proposed):
        saved.append(stamp)

    async def save_failure(message):
        failures.append(message)

    try:
        run(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b", "c"])},
            stamp="s", save_record=save, save_failure=save_failure,
            enable_new=True, known_keys=[(1, "a")],
            baseline_established=True))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert saved == []
        assert [n for n, _ in bot.disable_calls] == ["c", "b"]
        assert "Rollback: disabled newly enabled" in str(exc)
        assert "b" in failures[0]

    # Verification failure after enabling also rolls back.
    tree2 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot2 = FakeBot(tree2, {"slash": {"a": 1}})
    try:
        run(sc.execute_sync(
            bot=bot2, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
            stamp="s", save_record=save, enable_new=True,
            known_keys=[(1, "a")], baseline_established=True))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert [n for n, _ in bot2.disable_calls] == ["b"]
        assert "Rollback" in str(exc)

    # No disable_app_command: report that rollback is
    # unavailable instead of pretending.
    tree3 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot3 = FakeBot(tree3, {"slash": {"a": 1}})
    bot3.disable_app_command = None
    bot3.enable_fail = {"c"}
    try:
        run(sc.execute_sync(
            bot=bot3, cogs_by_package={"x": Cog(hybrid=["a", "b", "c"])},
            stamp="s", save_record=save, enable_new=True,
            known_keys=[(1, "a")], baseline_established=True))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "rollback unavailable" in str(exc) and "b" in str(exc)

    # A failing disable is reported, not swallowed.
    tree4 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot4 = FakeBot(tree4, {"slash": {"a": 1}})
    bot4.enable_fail = {"c"}
    bot4.disable_fail = {"b"}
    try:
        run(sc.execute_sync(
            bot=bot4, cogs_by_package={"x": Cog(hybrid=["a", "b", "c"])},
            stamp="s", save_record=save, enable_new=True,
            known_keys=[(1, "a")], baseline_established=True))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "FAILED to disable: b" in str(exc)


def test_execute_sync_outside_filter_published_reported():
    # Filters constrain enablement/verification, not global
    # publication: already-enabled outside commands are listed
    # with a warning, never disabled, never required.
    async def save(stamp, result, known, proposed):
        pass

    tree = FakeTree(enabled=[Cmd("a"), Cmd("outside")],
                    synced=[Cmd("a"), Cmd("outside"), Cmd("stray")])
    bot = FakeBot(tree, {"slash": {"a": 1, "outside": 2}})
    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, known_keys=[(1, "a")],
        outside_roots=[Cmd("outside"), Cmd("dormant")],
        baseline_established=True))
    assert "2 already-enabled command(s) outside the package " \
        "filter remain published" in out
    assert "outside" in out and "stray" in out
    assert "dormant" not in out  # outside but not enabled
    assert bot.disable_calls == [] and bot.enable_calls == []

    # Outside command enabled in config but absent from the
    # tree: a global sync would REMOVE it from Discord, so the
    # sync is refused (see removal-guard test) unless the
    # owner opted in, in which case it is reported.
    tree2 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot2 = FakeBot(tree2, {"slash": {"a": 1, "outside": 2}})
    try:
        run(sc.execute_sync(
            bot=bot2, cogs_by_package={"x": Cog(hybrid=["a"])},
            stamp="s", save_record=save, known_keys=[(1, "a")],
            outside_roots=[Cmd("outside")],
            baseline_established=True))
        raise AssertionError("should refuse removal")
    except RuntimeError as exc:
        assert "Global sync refused — nothing published" \
            in str(exc)
        assert "1 enabled command(s) missing from the tree" \
            in str(exc)
        assert "Next step:" in str(exc)
        assert "outside" in str(exc)
    assert tree2.sync_calls == 0
    out2 = run(sc.execute_sync(
        bot=bot2, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, known_keys=[(1, "a")],
        outside_roots=[Cmd("outside")],
        baseline_established=True, allow_global_removal=True))
    # WC-2: enabled outside the filter but absent from the
    # sync result is NOT published after that sync — never
    # "remain published" from config state alone.
    assert "outside" in out2
    assert "not published after this sync" in out2
    assert "remain published" not in out2
    # Helper: publication needs sync-result evidence;
    # context-menu names disambiguated by type.
    assert sc.outside_published(
        {(2, "Inspect")}, [Cmd("a")],
        [Cmd("Inspect", type=USER)]) == []
    assert sc.outside_published(
        {(2, "Inspect")}, [Cmd("a")],
        [Cmd("Inspect", type=USER)],
        [Cmd("a"), Cmd("Inspect", type=USER)]) == \
        ["Inspect (type 2)"]
    assert sc.outside_enabled_not_published(
        {(2, "Inspect")}, [Cmd("a")],
        [Cmd("Inspect", type=USER)], [Cmd("a")]) == \
        ["Inspect (type 2)"]


def test_format_truncation_and_status_completeness():
    # Full result: every name in every section, never capped
    # or shrunk; delivery paginates it in full.
    long_names = [f"command_{i:03d}_with_a_long_name" for i in range(200)]
    result = sc.format_sync_result(
        stamp="s" * 100, enabled=1, synced=1, cogs=["x"],
        proposed=long_names, preserved=long_names,
        outside_published=long_names)
    assert "outside the package filter remain published" in result
    assert "**Warnings**" in result and "**Notes**" in result
    assert "Preserved disabled — not re-enabled" in result
    assert "Proposed new command(s) left disabled" in result
    for name in long_names:
        # Once per section: outside, proposed, preserved.
        assert result.count(name) == 3, name
    pages = sc.paginate_message(result)
    assert all(len(page) <= 1900 for page in pages)
    joined = "\n".join(pages)
    for name in long_names:
        assert joined.count(name) == 3, name
    for page in pages:
        assert page.count("||") % 2 == 0
        assert page.count("`") % 2 == 0
        assert page.count("**") % 2 == 0
    # Decision/counts/next step precede the name lists.
    assert result.index("Next step:") < result.index("**Warnings**")
    # A huge stamp alone paginates with the spoiler closed on
    # every page and no stamp characters lost.
    huge = sc.format_sync_result(
        stamp="s" * 5000, enabled=1, synced=1, cogs=["x"],
        preserved=["offcmd"], proposed=["newcmd"],
        outside_published=["outsidecmd"])
    assert "**Notes**" in huge and "offcmd" in huge
    huge_pages = sc.paginate_message(huge)
    assert all(len(page) <= 1900 for page in huge_pages)
    assert sum(page.count("s") for page in huge_pages) >= 5000
    for page in huge_pages:
        assert page.count("||") % 2 == 0
        assert page.count("`") % 2 == 0
    already_pages = sc.paginate_message(
        sc.format_already_synced("s" * 5000))
    assert all(len(page) <= 1900 for page in already_pages)
    assert sum(page.count("s") for page in already_pages) >= 5000
    for page in already_pages:
        assert page.count("||") % 2 == 0
        assert page.count("`") % 2 == 0
    # truncate_message still closes spoiler/code span at the
    # cut (safety net only; delivery paginates).
    cut = sc.truncate_message("||Stamp: `" + "x" * 5000 + "`||")
    assert len(cut) <= 1900 and cut.endswith("`||")
    cut2 = sc.truncate_message("run `autosync " + "y" * 5000)
    assert len(cut2) <= 1900 and cut2.count("`") % 2 == 0

    status = "\n".join(sc.format_sync_status_pages(
        current_stamp="cur", last_stamp="last", last_at=123,
        last_result="done", last_error="RuntimeError: boom",
        enable_new=True, allow_reenable=False, notify_owner=False,
        include_packages=["foo"], include_prefixes=["bar_"],
        exclude_packages=["baz"], proposed=["newcmd"],
        preserved=["offcmd"], to_enable=["sooncmd"],
        outside_published=["outsidecmd"]))
    for needle in ("cur", "last", "done", "Last error: RuntimeError: boom",
                   "enable_new: true", "allow_reenable: false",
                   "notify_owner: false", "include=['foo']",
                   "prefixes=['bar_']", "exclude=['baz']",
                   "Proposed (awaiting enable_new): newcmd",
                   "Preserved disabled — not re-enabled "
                   "(you disabled these): offcmd",
                   "Will enable on next sync: sooncmd",
                   "Published outside filter: 1 already enabled",
                   "outsidecmd",
                   "clear"):
        assert needle in status, needle
    # Empty states are explicit, not omitted.
    empty = "\n".join(sc.format_sync_status_pages(
        current_stamp="c", last_stamp="", last_at=None, last_result=""))
    for needle in ("Last error: none", "notify_owner: true",
                   "Proposed (awaiting enable_new): none",
                   "Will enable on next sync: none",
                   "Preserved disabled — not re-enabled "
                   "(you disabled these): none",
                   "Published outside filter (verified in fetched "
                   "set): 0 (none)"):
        assert needle in empty, needle


# --- cog shell: registration + lock (mock Red; no discord.py) --------

def _load_autosync_cog():
    """Import autosync/__init__.py with minimal fake redbot modules
    (discord.py/Red are not installed in the test env). The fakes
    record hybrid registrations so parameter shapes can be
    asserted exactly as discord.py would see them."""
    commands_mod = types.ModuleType("redbot.core.commands")

    class FakeCommand:
        def __init__(self, callback, name, description=""):
            self.callback = callback
            self.name = name
            self.description = description

    class FakeGroup(FakeCommand):
        def __init__(self, callback, name, description=""):
            super().__init__(callback, name, description)
            self.subcommands = {}

        def command(self, name=None, description="", **kwargs):
            def decorator(fn):
                cmd = FakeCommand(fn, name or fn.__name__, description)
                self.subcommands[cmd.name] = cmd
                return cmd
            return decorator

    class Cog:
        def get_app_commands(self):
            return []

        def get_commands(self):
            return []

    def hybrid_group(name=None, description="", **kwargs):
        def decorator(fn):
            return FakeGroup(fn, name or fn.__name__, description)
        return decorator

    def is_owner():
        return lambda fn: fn

    commands_mod.Cog = Cog
    commands_mod.hybrid_group = hybrid_group
    commands_mod.is_owner = is_owner

    class FakeValue:
        def __init__(self, store, key, sets):
            self._store, self._key, self._sets = store, key, sets

        async def __call__(self):
            return self._store.get(self._key)

        async def set(self, value):
            self._sets.append((self._key, value))
            self._store[self._key] = value

    class FakeConfig:
        def __init__(self):
            self.store = {}
            self.sets = []

        @classmethod
        def get_conf(cls, cog, identifier=None, force_registration=False):
            return cls()

        def register_global(self, **defaults):
            for key, value in defaults.items():
                self.store.setdefault(key, value)

        def __getattr__(self, key):
            return FakeValue(self.store, key, self.sets)

    core_mod = types.ModuleType("redbot.core")
    core_mod.Config = FakeConfig
    core_mod.commands = commands_mod
    discord_mod = types.ModuleType("discord")

    class _AppCommandType:
        chat_input = CHAT
        user = USER
        message = MESSAGE

    discord_mod.AppCommandType = _AppCommandType

    class _Embed:
        def __init__(self, description="", color=None):
            self.description = description
            self.color = color

        def __str__(self):
            return self.description

    discord_mod.Embed = _Embed
    redbot_mod = types.ModuleType("redbot")
    redbot_mod.core = core_mod
    saved = {k: sys.modules.get(k)
             for k in ("redbot", "redbot.core",
                       "redbot.core.commands", "discord")}
    sys.modules.update({"redbot": redbot_mod, "redbot.core": core_mod,
                        "redbot.core.commands": commands_mod,
                        "discord": discord_mod})
    try:
        pkg_dir = Path(__file__).resolve().parents[1] / "autosync"
        spec = importlib.util.spec_from_file_location(
            "autosync_pkg", pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)])
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["autosync_pkg"] = pkg
        spec.loader.exec_module(pkg)
        return pkg.AutoSync
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_cog_registration_no_var_positional():
    AutoSync = _load_autosync_cog()
    group = AutoSync.autosync
    assert group.name == "autosync"
    assert set(group.subcommands) == \
        {"status", "now", "include", "exclude", "set"}
    callbacks = [group.callback] + \
        [c.callback for c in group.subcommands.values()]
    for callback in callbacks:
        for param in inspect.signature(callback).parameters.values():
            assert param.kind is not inspect.Parameter.VAR_POSITIONAL, \
                (callback.__name__, param.name)
    # include/exclude: exactly one string argument (plus self/ctx).
    for name in ("include", "exclude"):
        params = list(inspect.signature(
            group.subcommands[name].callback).parameters.values())
        assert [p.name for p in params] == ["self", "ctx", "packages"]
        assert params[2].annotation is str
        assert params[2].default == ""
    # Safe defaults registered; notify_owner on by default.
    cog = AutoSync(types.SimpleNamespace(cogs={}))
    assert cog.config.store["enable_new"] is False
    assert cog.config.store["allow_reenable"] is False
    assert cog.config.store["notify_owner"] is True
    assert cog.config.store["allow_global_removal"] is False
    assert AutoSync.__init__.__globals__["__version__"] == "1.5.5"
    # Docstrings document show-vs-clear and preview behavior.
    include_doc = group.subcommands["include"].callback.__doc__
    exclude_doc = group.subcommands["exclude"].callback.__doc__
    for doc in (include_doc, exclude_doc):
        assert "changes nothing" in doc and "`clear` clears" in doc


def test_manual_auto_overlap_lock_coalesces():
    AutoSync = _load_autosync_cog()

    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()

        class BlockingTree(FakeTree):
            async def sync(self):
                self.sync_calls += 1
                entered.set()
                await release.wait()
                return [Cmd("a")]

        tree = BlockingTree(enabled=[Cmd("a")])
        bot = FakeBot(tree, {"slash": {"a": 1}})
        bot.cogs = {"Foo": Cog(hybrid=["a"], module="foo.foo")}
        bot.owner_ids = []
        cog = AutoSync(bot)
        # Baseline already established; "a" already enabled.
        cog.config.store["sync_record"] = {
            "stamp": "old", "at": 0, "result": "", "known": ["1:a"]}

        auto = asyncio.create_task(cog._run_sync())
        await entered.wait()
        manual = asyncio.create_task(cog._run_sync(force=True))
        await asyncio.sleep(0.05)
        assert not manual.done()  # serialized behind the lock
        release.set()
        auto_result, manual_result = await asyncio.gather(auto, manual)
        # One actual sync, one result record persisted; the manual
        # request that overlapped it is satisfied, not re-synced.
        assert tree.sync_calls == 1
        assert manual_result.startswith(sc.ALREADY_SYNCED_PREFIX)
        record_sets = [s for s in cog.config.sets
                       if s[0] == "sync_record"]
        # Journal prepared/published writes precede the final
        # success record, which clears the journal.
        assert any((s[1].get("journal") or {}).get("phase")
                   == "prepared" for s in record_sets)
        final = record_sets[-1][1]
        assert "journal" not in final
        assert final["known"] == ["1:a"]
        assert final["proposed"] == []
        assert final["last_error"] == ""
        # Stored result is the bounded summary; structured
        # details reconstruct the full delivered result.
        assert final["result"] != auto_result
        assert "Full names/warnings in the structured" \
            in final["result"]
        assert sc.format_result_details(
            final["result_details"]) == auto_result
        # A later, non-overlapping manual force syncs again.
        again = await cog._run_sync(force=True)
        assert tree.sync_calls == 2
        assert not again.startswith(sc.ALREADY_SYNCED_PREFIX)

    run(scenario())


class Forbidden(Exception):
    """Stand-in for discord.Forbidden (closed DMs)."""
    status = 403


class FakeUser:
    def __init__(self, fail=False):
        self.sent = []
        # (content, embed_description) pairs, so embed-only
        # delivery (content=None) cannot hide behind `sent`.
        self.raw = []
        self.fail = fail

    async def send(self, text=None, embed=None):
        if self.fail:
            raise Forbidden("Cannot send messages to this user")
        self.raw.append(
            (text, embed.description if embed is not None
             else None))
        self.sent.append(
            embed.description if embed is not None else text)


class FakeCtx:
    def __init__(self, author=None, interaction=None):
        self.author = author or FakeUser()
        self.interaction = interaction
        self.sent = []
        self.raw = []

    async def send(self, text=None, ephemeral=False, embed=None):
        self.raw.append(
            (text, embed.description if embed is not None
             else None, ephemeral))
        self.sent.append((
            embed.description if embed is not None else text,
            ephemeral))

    async def defer(self, ephemeral=False):
        pass


def _callback(AutoSync, name):
    return AutoSync.autosync.subcommands[name].callback


def test_shell_git_cwd_and_stderr():
    AutoSync = _load_autosync_cog()
    cog = AutoSync(FakeBot(FakeTree()))
    captured = {}
    real = subprocess.check_output

    def fake_check_output(argv, **kwargs):
        captured.update(argv=argv, kwargs=kwargs)
        return "abc123\n"

    subprocess.check_output = fake_check_output
    try:
        assert run(cog._git_commit()) == "abc123"
    finally:
        subprocess.check_output = real
    # Pinned to the cog's own directory, stderr silenced.
    assert captured["kwargs"]["cwd"] == str(
        Path(__file__).resolve().parents[1] / "autosync")
    assert captured["kwargs"]["stderr"] is subprocess.DEVNULL


def test_shell_include_exclude_show_set_clear():
    AutoSync = _load_autosync_cog()
    cog = AutoSync(FakeBot(FakeTree()))
    cog.config.store["include_packages"] = ["foo"]
    cog.config.store["include_prefixes"] = ["bar_"]
    cog.config.store["exclude_packages"] = ["baz"]

    async def scenario():
        ctx = FakeCtx()
        # Empty displays current, changes nothing.
        await _callback(AutoSync, "include")(cog, ctx, packages="")
        assert "Current include" in ctx.author.sent[-1]
        assert "foo" in ctx.author.sent[-1]
        assert cog.config.store["include_packages"] == ["foo"]
        await _callback(AutoSync, "exclude")(cog, ctx, packages="")
        assert "Current exclude" in ctx.author.sent[-1]
        assert cog.config.store["exclude_packages"] == ["baz"]
        # Set replaces; clear is the only way to empty.
        await _callback(AutoSync, "include")(
            cog, ctx, packages="qux zap*")
        # Single-key atomic write; legacy keys untouched.
        assert cog.config.store["include_filter"] == {
            "packages": ["qux"], "prefixes": ["zap"]}
        assert cog.config.store["include_packages"] == ["foo"]
        await _callback(AutoSync, "include")(cog, ctx, packages="clear")
        assert cog.config.store["include_filter"] == {
            "packages": [], "prefixes": []}
        assert "cleared" in ctx.author.sent[-1]
        await _callback(AutoSync, "exclude")(cog, ctx, packages="clear")
        assert cog.config.store["exclude_packages"] == []
        # Invalid input changes nothing.
        cog.config.store["exclude_packages"] = ["keep"]
        await _callback(AutoSync, "exclude")(
            cog, ctx, packages="clear keep")
        assert "Nothing changed" in ctx.author.sent[-1]
        assert cog.config.store["exclude_packages"] == ["keep"]

    run(scenario())


def test_shell_set_notify_owner_and_dm_failures():
    AutoSync = _load_autosync_cog()
    bot = FakeBot(FakeTree())
    cog = AutoSync(bot)
    records = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    module_log = AutoSync.__init__.__globals__["log"]
    handler = ListHandler()
    module_log.addHandler(handler)
    try:
        async def scenario():
            ctx = FakeCtx()
            # notify_owner toggle via set, both ways.
            await _callback(AutoSync, "set")(
                cog, ctx, "notify_owner", "false")
            assert cog.config.store["notify_owner"] is False
            assert "notify_owner = false" in ctx.author.sent[-1]
            bot.owner_ids = [1, 2]
            bot.users = {1: FakeUser(), 2: FakeUser()}
            await cog._dm_owner("hello")
            assert bot.users[1].sent == []  # suppressed
            await _callback(AutoSync, "set")(
                cog, ctx, "notify_owner", "true")
            assert cog.config.store["notify_owner"] is True
            # One owner's Forbidden is logged, the other still
            # gets the DM.
            bot.users = {1: FakeUser(fail=True), 2: FakeUser()}
            await cog._dm_owner("hello")
            assert bot.users[2].sent == ["hello"]
            # Unknown setting / bad value change nothing.
            await _callback(AutoSync, "set")(cog, ctx, "nope", "true")
            assert "Unknown setting" in ctx.author.sent[-1]
            await _callback(AutoSync, "set")(
                cog, ctx, "enable_new", "maybe")
            assert cog.config.store["enable_new"] is False

        run(scenario())
    finally:
        module_log.removeHandler(handler)
    # Host logs: phase + error class only, no exception text.
    assert any("phase=dm_owner" in r and "error=Forbidden" in r
               for r in records)
    assert not any("Cannot send messages" in r for r in records)


def test_shell_reply_forbidden_fallback():
    AutoSync = _load_autosync_cog()
    cog = AutoSync(FakeBot(FakeTree()))
    records = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    module_log = AutoSync.__init__.__globals__["log"]
    handler = ListHandler()
    module_log.addHandler(handler)
    try:
        async def scenario():
            # Prefix ctx, closed DMs: channel fallback without
            # leaking the owner-only text.
            ctx = FakeCtx(author=FakeUser(fail=True))
            await cog._reply(ctx, "SECRET STATUS TEXT")
            assert len(ctx.sent) == 1
            assert "couldn't DM you" in ctx.sent[0][0]
            assert "SECRET" not in ctx.sent[0][0]
            # Interaction ctx: ephemeral pages, paginated in
            # full — nothing truncated away.
            ctx2 = FakeCtx(interaction=object())
            await cog._reply(ctx2, "x" * 5000)
            assert len(ctx2.sent) > 1
            assert all(len(page) <= 1900
                       for page, _eph in ctx2.sent)
            assert sum(page.count("x")
                       for page, _eph in ctx2.sent) == 5000
            assert all(eph is True for _page, eph in ctx2.sent)
            assert "(page 1/" in ctx2.sent[0][0]

        run(scenario())
    finally:
        module_log.removeHandler(handler)
    assert any("phase=reply_dm" in r and "error=Forbidden" in r
               for r in records)
    assert not any("Cannot send messages" in r for r in records)


def test_shell_config_changes_wait_for_sync_lock():
    AutoSync = _load_autosync_cog()

    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()

        class BlockingTree(FakeTree):
            async def sync(self):
                self.sync_calls += 1
                entered.set()
                await release.wait()
                return [Cmd("a")]

        tree = BlockingTree(enabled=[Cmd("a")])
        bot = FakeBot(tree, {"slash": {"a": 1}})
        bot.cogs = {"Foo": Cog(hybrid=["a"], module="foo.foo")}
        cog = AutoSync(bot)
        cog.config.store["sync_record"] = {
            "stamp": "old", "at": 0, "result": "", "known": ["1:a"],
            "proposed": []}
        sync_task = asyncio.create_task(cog._run_sync())
        await entered.wait()
        ctx = FakeCtx()
        config_tasks = [
            asyncio.create_task(_callback(AutoSync, "include")(
                cog, ctx, packages="foo")),
            asyncio.create_task(_callback(AutoSync, "exclude")(
                cog, ctx, packages="bar")),
            asyncio.create_task(_callback(AutoSync, "set")(
                cog, ctx, "notify_owner", "false")),
        ]
        await asyncio.sleep(0.05)
        # None applied while the sync holds the lock.
        assert not any(t.done() for t in config_tasks)
        assert cog.config.store["include_filter"] == {}
        assert cog.config.store["notify_owner"] is True
        release.set()
        await sync_task
        await asyncio.gather(*config_tasks)
        assert cog.config.store["include_filter"] == {
            "packages": ["foo"], "prefixes": []}
        assert cog.config.store["exclude_packages"] == ["bar"]
        assert cog.config.store["notify_owner"] is False

    run(scenario())


def test_shell_first_run_preview_despite_preset_opt_in():
    AutoSync = _load_autosync_cog()
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")])
    bot = FakeBot(tree, {"slash": {"on": 1}})
    bot.cogs = {"Foo": Cog(hybrid=["on", "new"], module="foo.foo")}
    cog = AutoSync(bot)
    # Owner flipped enable_new before any sync ever ran.
    cog.config.store["enable_new"] = True

    async def scenario():
        result = await cog._run_sync()
        assert bot.enable_calls == []  # preview, not bypassed
        assert "First run preview" in result
        record = cog.config.store["sync_record"]
        assert record["proposed"] == ["1:new"]
        assert record["stamp"].endswith(sc.PREVIEW_STAMP_SUFFIX)
        # Next sync (baseline established) applies the opt-in.
        tree._enabled = [Cmd("on"), Cmd("new")]
        tree._synced = [Cmd("on"), Cmd("new")]
        bot._listing = {"slash": {"on": 1}}
        await cog._run_sync()
        assert [n for n, _ in bot.enable_calls] == ["new"]
        record = cog.config.store["sync_record"]
        assert record["proposed"] == []
        assert not record["stamp"].endswith(sc.PREVIEW_STAMP_SUFFIX)

    run(scenario())


def test_shell_failure_records_last_error_and_status():
    AutoSync = _load_autosync_cog()
    tree = FakeTree(enabled=[], synced=[])
    bot = FakeBot(tree, {"slash": {"a": 1, "outside": 2}})
    bot.cogs = {
        "Foo": Cog(hybrid=["a"], module="foo.foo"),
        "Bar": Cog(hybrid=["outside"], module="bar.bar"),
    }
    cog = AutoSync(bot)
    cog.config.store["include_packages"] = ["foo"]
    cog.config.store["sync_record"] = {
        "stamp": "oldstamp", "at": 111, "result": "prev",
        "known": ["1:a"], "proposed": []}

    async def scenario():
        try:
            await cog._run_sync(force=True)
            raise AssertionError("should raise")
        except RuntimeError:
            pass
        record = cog.config.store["sync_record"]
        # Stamp/baseline/result preserved; only last error moved.
        assert record["stamp"] == "oldstamp"
        assert record["at"] == 111 and record["result"] == "prev"
        assert record["known"] == ["1:a"]
        assert "missing expected" in record["last_error"]
        # Status is complete: filters, notify, proposed/
        # preserved, outside-filter state, last error. No
        # remote fetch surface here, so the enabled
        # outside-filter command is not verified — never
        # claimed published (WC-2).
        status = "\n".join(await cog._status_pages())
        for needle in ("include=['foo']", "notify_owner: true",
                       "Proposed (awaiting enable_new):",
                       "Preserved disabled",
                       "Enabled outside filter, publication not "
                       "verified: 1: outside",
                       "Last error:", "missing expected"):
            assert needle in status, needle
        # A later success clears the last error.
        tree._enabled = [Cmd("a"), Cmd("outside")]
        tree._synced = [Cmd("a"), Cmd("outside")]
        result = await cog._run_sync(force=True)
        assert "outside the package filter remain published" in result
        assert cog.config.store["sync_record"]["last_error"] == ""

    run(scenario())



def test_status_long_last_error_keeps_policy_fields():
    pages = sc.format_sync_status_pages(
        current_stamp="cur", last_stamp="last", last_at=123,
        last_result="x" * 1800, last_error="y" * 1800,
        enable_new=True, include_packages=["foo"],
        outside_published=["outsidecmd"])
    assert all(len(page) <= 1900 for page in pages)
    status = "\n".join(pages)
    for needle in ("enable_new: true", "Filters:",
                   "Published outside filter (verified in fetched "
                   "set): 1: outsidecmd",
                   "Proposed (awaiting enable_new):"):
        assert needle in status, needle


def test_cog_unload_awaits_task_cleanup():
    AutoSync = _load_autosync_cog()
    cog = AutoSync(types.SimpleNamespace(cogs={}))

    async def scenario():
        cleaned = []

        async def worker():
            try:
                await asyncio.sleep(3600)
            finally:
                cleaned.append(True)

        cog._sync_task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        await cog.cog_unload()
        assert cleaned == [True]
        assert cog._sync_task is None
        await cog.cog_unload()  # idempotent

    run(scenario())


def test_definitions_hash_option_rename_display_name():
    # discord.py @app_commands.rename() changes display_name
    # (published name) while .name stays the callback param.
    base = Cmd("root", description="d", parameters=[
        Param("opt", display_name="opt")])
    renamed = Cmd("root", description="d", parameters=[
        Param("opt", display_name="renamed")])
    assert sc.definitions_hash([base]) != \
        sc.definitions_hash([renamed])
    # Locale names hash too, at option and command level.
    locale = Cmd("root", description="d", parameters=[
        Param("opt", display_name="opt", locale_name="opt_fr")])
    assert sc.definitions_hash([base]) != \
        sc.definitions_hash([locale])
    # Even when a payload is exposed, the walk still catches it.
    payload_base = Cmd(
        "root", to_dict=lambda: {"name": "root", "options": []},
        parameters=[Param("opt", display_name="opt")])
    payload_renamed = Cmd(
        "root", to_dict=lambda: {"name": "root", "options": []},
        parameters=[Param("opt", display_name="renamed")])
    assert sc.definitions_hash([payload_base]) != \
        sc.definitions_hash([payload_renamed])


def test_sanitized_structured_error_records():
    secret = "SECRET-MARKER-7f3a9"
    exc = RuntimeError(
        f"failed at /home/jack/bot/config.json token={secret} "
        f"https://example.com/x?t={secret} user 123456789012345678 "
        f"<@123456789012345678> mail a@b.example "
        + "A" * 40)
    record = sc.make_error_record(
        exc, phase="publish", at=123.0,
        rollback="disabled newly enabled command(s): b",
        journal_phase="needs_reconcile")
    blob = str(record)
    assert secret not in blob
    assert "/home/jack" not in blob
    assert "123456789012345678" not in blob
    assert "example.com" not in blob
    assert record["phase"] == "publish"
    assert record["error_type"] == "RuntimeError"
    assert record["journal_phase"] == "needs_reconcile"
    formatted = sc.format_error_record(record)
    assert secret not in formatted and "phase: publish" in formatted
    assert sc.ERROR_HISTORY_LIMIT == 5


def test_execute_sync_journal_and_save_failure_reconcile():
    # tree.sync publishes, then save_record fails: newly
    # enabled commands are rolled back AND the reconciled set
    # is republished, journal cleared, no stamp saved.
    journals = []
    tree = FakeTree(enabled=[Cmd("a"), Cmd("b")],
                    synced=[Cmd("a"), Cmd("b")])
    bot = FakeBot(tree, {"slash": {"a": 1}})

    async def save(stamp, result, known, proposed):
        raise RuntimeError("config write exploded /home/x/y")

    async def save_journal(journal):
        journals.append(
            None if journal is None else dict(journal))

    failures = []

    async def save_failure(message, record):
        failures.append((message, record))

    try:
        run(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
            stamp="s", save_record=save, save_failure=save_failure,
            save_journal=save_journal, enable_new=True,
            known_keys=[(1, "a")], baseline_established=True))
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "save_record" in str(exc)
        assert "/home/x" not in str(exc)
    assert [n for n, _ in bot.disable_calls] == ["b"]
    # Publish + repair republish.
    assert tree.sync_calls == 2
    phases = [j["phase"] if j else None for j in journals]
    assert phases[0] == "prepared" and "published" in phases
    assert phases[-1] is None  # reconciled, journal cleared
    assert failures[0][1]["phase"] == "save_record"
    assert "/home/x" not in failures[0][0]


def test_execute_sync_pending_journal_reconciled_first():
    # Crash left a published journal: b was newly enabled and
    # published, record never saved. Next sync disables b,
    # republishes, clears journal, then runs normally.
    journals = []
    tree = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot = FakeBot(tree, {"slash": {"a": 1, "b": 2}})
    journal = sc.make_journal(
        phase="published", stamp="old",
        enabled_before={(1, "a")}, to_enable=[Cmd("b")],
        expected=[Cmd("a"), Cmd("b")], at=1.0)

    async def save(stamp, result, known, proposed):
        pass

    async def save_journal(j):
        journals.append(None if j is None else dict(j))

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, save_journal=save_journal,
        pending_journal=journal, known_keys=[(1, "a")],
        baseline_established=True,
        app_command_types={1: CHAT, 2: USER, 3: MESSAGE}))
    assert "synced" in out
    assert [n for n, args in bot.disable_calls] == ["b"]
    assert bot.disable_calls[0][1][0] is CHAT
    assert tree.sync_calls == 2  # reconcile republish + sync
    assert journals[0] is None  # journal cleared by reconcile

    # Prepared journal with nothing still enabled: cleared
    # without a repair sync.
    tree2 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")])
    bot2 = FakeBot(tree2, {"slash": {"a": 1}})
    journals.clear()
    run(sc.execute_sync(
        bot=bot2, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, save_journal=save_journal,
        pending_journal=dict(journal, phase="prepared"),
        known_keys=[(1, "a")], baseline_established=True))
    assert bot2.disable_calls == []
    assert tree2.sync_calls == 1


def test_execute_sync_cancellation_cleanup():
    # Cancellation during publish: cleanup is shielded, newly
    # enabled rolled back, reconciled set republished, journal
    # cleared, CancelledError propagates.
    async def scenario():
        entered = asyncio.Event()

        class HangingTree(FakeTree):
            async def sync(self):
                self.sync_calls += 1
                if self.sync_calls == 1:
                    entered.set()
                    await asyncio.sleep(3600)
                return [Cmd("a")]

        tree = HangingTree(enabled=[Cmd("a"), Cmd("b")],
                           synced=[Cmd("a")])
        bot = FakeBot(tree, {"slash": {"a": 1}})
        journals = []

        async def save(stamp, result, known, proposed):
            raise AssertionError("must not save")

        async def save_journal(j):
            journals.append(None if j is None else dict(j))

        task = asyncio.ensure_future(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
            stamp="s", save_record=save, save_journal=save_journal,
            enable_new=True, known_keys=[(1, "a")],
            baseline_established=True))
        await entered.wait()
        task.cancel()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert [n for n, _ in bot.disable_calls] == ["b"]
        assert tree.sync_calls == 2  # repair republish ran
        assert journals[-1] is None

    run(scenario())


def test_shell_error_history_capped_and_sanitized():
    AutoSync = _load_autosync_cog()
    tree = FakeTree(enabled=[], synced=[])
    bot = FakeBot(tree, {"slash": {"a": 1}})
    bot.cogs = {"Foo": Cog(hybrid=["a"], module="foo.foo")}
    cog = AutoSync(bot)
    cog.config.store["sync_record"] = {
        "stamp": "old", "at": 1, "result": "prev",
        "known": ["1:a"], "proposed": [],
        "error_history": [
            {"at": i, "phase": "x", "error_type": "E",
             "message": f"old {i}", "rollback": "",
             "journal_phase": ""} for i in range(5)]}

    async def scenario():
        for _ in range(3):
            try:
                await cog._run_sync(force=True)
            except RuntimeError:
                pass
        record = cog.config.store["sync_record"]
        assert len(record["error_history"]) == \
            sc.ERROR_HISTORY_LIMIT
        assert record["last_error_record"]["phase"] == "verify"
        assert "missing expected" in record["last_error"]
        assert record["stamp"] == "old"
        status = "\n".join(await cog._status_pages())
        assert "Sync journal: none" in status
        assert "allow_global_removal: false" in status

    run(scenario())


def test_remote_only_global_removal_guard():
    """EDI High: a command existing only on Discord (no config
    entry, no loaded root) must not be silently deleted by a
    global sync; unknown remote set fails closed."""
    async def save(stamp, result, known, proposed):
        pass

    # "stray" is Discord-only; "dormant" is a loaded but
    # disabled root (owner's intended removal, not protected);
    # "Inspect" is a Discord-only context menu.
    tree = FakeTree(
        enabled=[Cmd("a")], synced=[Cmd("a")],
        remote=[Cmd("a"), Cmd("stray"), Cmd("dormant"),
                Cmd("Inspect", type=USER)])
    bot = FakeBot(tree, {"slash": {"a": 1}})
    try:
        run(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a"])},
            stamp="s", save_record=save, known_keys=[(1, "a")],
            outside_roots=[Cmd("dormant")],
            baseline_established=True))
        raise AssertionError("should refuse Discord-only removal")
    except RuntimeError as exc:
        assert "existing only on Discord" in str(exc)
        assert "stray" in str(exc)
        assert "Inspect (type 2)" in str(exc)
        assert "dormant" not in str(exc)
    assert tree.sync_calls == 0  # nothing published/removed

    # Opt-in: sync proceeds and the result warns what was
    # removed; the intended dormant removal is not warned as
    # Discord-only.
    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, known_keys=[(1, "a")],
        outside_roots=[Cmd("dormant")],
        baseline_established=True, allow_global_removal=True))
    assert "existed only on Discord were removed" in out
    assert "stray" in out and "dormant" not in out

    # Fetch failure: remote set unknown -> refuse, no publish.
    tree2 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")],
                     fetch_fail=True)
    bot2 = FakeBot(tree2, {"slash": {"a": 1}})
    try:
        run(sc.execute_sync(
            bot=bot2, cogs_by_package={"x": Cog(hybrid=["a"])},
            stamp="s", save_record=save, known_keys=[(1, "a")],
            baseline_established=True))
        raise AssertionError("should refuse unknown remote set")
    except RuntimeError as exc:
        assert "Could not fetch" in str(exc)
    assert tree2.sync_calls == 0
    # ...unless the owner opted into global removal.
    out2 = run(sc.execute_sync(
        bot=bot2, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, known_keys=[(1, "a")],
        baseline_established=True, allow_global_removal=True))
    assert "synced" in out2

    # Remote set exactly matching tree + loaded roots: clean.
    tree3 = FakeTree(enabled=[Cmd("a")], synced=[Cmd("a")],
                     remote=[Cmd("a"), Cmd("dormant")])
    bot3 = FakeBot(tree3, {"slash": {"a": 1}})
    out3 = run(sc.execute_sync(
        bot=bot3, cogs_by_package={"x": Cog(hybrid=["a"])},
        stamp="s", save_record=save, known_keys=[(1, "a")],
        outside_roots=[Cmd("dormant")],
        baseline_established=True))
    assert "synced" in out3 and "Discord were removed" not in out3


def test_cleanup_failure_after_recorded_success_no_rollback():
    """A5: there is no post-commit cleanup write at all — the
    success record + journal clear are one atomic write and
    nothing is awaited after it, so no failure/cancellation
    can land after commit and roll back a recorded success."""
    journals = []
    tree = FakeTree(enabled=[Cmd("a"), Cmd("b")],
                    synced=[Cmd("a"), Cmd("b")])
    bot = FakeBot(tree, {"slash": {"a": 1}})
    saved = []

    async def save(stamp, result, known, proposed):
        saved.append(stamp)

    async def save_journal(journal):
        journals.append(
            None if journal is None else dict(journal))
        if journal is None and saved:
            raise AssertionError(
                "post-commit journal-clear write must not exist")

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
        stamp="s", save_record=save, save_journal=save_journal,
        enable_new=True, known_keys=[(1, "a")],
        baseline_established=True))
    assert "synced" in out and saved == ["s"]
    assert bot.disable_calls == []  # no rollback of a success
    assert "b" in bot._listing["slash"]  # still enabled
    # Journal writes are prepared -> published only; the
    # atomic success record clears it, with no extra write.
    assert [j["phase"] for j in journals] == \
        ["prepared", "published"]

    # Leftover published journal matching the recorded stamp:
    # cleared as recorded success, not rolled back, and the
    # sync re-verifies without disabling anything.
    journal = sc.make_journal(
        phase="published", stamp="s",
        enabled_before={(1, "a")}, to_enable=[Cmd("b")],
        expected=[Cmd("a"), Cmd("b")], at=1.0)
    journals.clear()
    saved.clear()
    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
        stamp="s", save_record=save, save_journal=save_journal,
        pending_journal=journal, record_stamp="s",
        known_keys=[(1, "a"), (1, "b")],
        baseline_established=True))
    assert "synced" in out
    assert bot.disable_calls == []
    assert journals[0] is None  # journal cleared first

    # needs_reconcile journal matching the recorded stamp:
    # rollback already happened under that stamp, so the sync
    # force-re-enables instead of reading b as owner-disabled.
    tree2 = FakeTree(enabled=[Cmd("a"), Cmd("b")],
                     synced=[Cmd("a"), Cmd("b")])
    bot2 = FakeBot(tree2, {"slash": {"a": 1}})  # b rolled back
    journal2 = dict(journal, phase="needs_reconcile")
    out = run(sc.execute_sync(
        bot=bot2, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
        stamp="s", save_record=save, pending_journal=journal2,
        record_stamp="s", known_keys=[(1, "a"), (1, "b")],
        proposed_keys=[], baseline_established=True,
        enable_new=False, allow_reenable=False))
    assert "synced" in out
    assert [n for n, _ in bot2.enable_calls] == ["b"]


def test_shell_ambiguous_save_invalidates_stamp():
    """A5 at cog level: (a) no write follows the recorded
    success — sync stands, stamp true, next run
    already-synced; (b) success save persists then raises
    (ambiguous commit) — the durable record is re-read, the
    verified commit stands with no rollback, and the next run
    is honestly already-synced."""
    AutoSync = _load_autosync_cog()

    class WrapValue:
        """sync_record value with injectable write failures."""
        def __init__(self, cog):
            self.cog = cog
            self.fail_next = False
            self.ambiguous = False
            self._failed = False

        async def __call__(self):
            return self.cog.config.store.get("sync_record")

        async def set(self, value):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("cleanup write exploded")
            self.cog.config.sets.append(("sync_record", value))
            self.cog.config.store["sync_record"] = value
            is_success = value.get("stamp") not in (None, "old") \
                and bool(value.get("result")) \
                and value.get("result") != "prev" \
                and value.get("known") == ["1:a", "1:b"]
            if is_success and self.ambiguous and not self._failed:
                self._failed = True
                raise RuntimeError("persisted then exploded")
            if is_success and not self.ambiguous:
                # Arm failure for any write after the recorded
                # success: there must be none (A5).
                self.fail_next = True

    def make_cog(ambiguous):
        tree = FakeTree(enabled=[Cmd("a"), Cmd("b")],
                        synced=[Cmd("a"), Cmd("b")])
        bot = FakeBot(tree, {"slash": {"a": 1}})
        bot.cogs = {"Foo": Cog(hybrid=["a", "b"],
                               module="foo.foo")}
        bot.owner_ids = []
        cog = AutoSync(bot)
        cog.config.store["sync_record"] = {
            "stamp": "old", "at": 1, "result": "prev",
            "known": ["1:a", "1:b"], "proposed": ["1:b"]}
        cog.config.store["enable_new"] = True
        wrap = WrapValue(cog)
        wrap.ambiguous = ambiguous
        cog.config.sync_record = wrap
        return cog, bot, tree

    async def scenario():
        # (a) No post-commit write after recorded success.
        cog, bot, tree = make_cog(ambiguous=False)
        result = await cog._run_sync(force=True)
        assert "synced" in result
        record = cog.config.store["sync_record"]
        assert record["stamp"] != "old" and "journal" not in record
        assert bot.disable_calls == []
        assert "b" in bot._listing["slash"]
        calls = tree.sync_calls
        again = await cog._run_sync()
        assert again.startswith(sc.ALREADY_SYNCED_PREFIX)
        assert tree.sync_calls == calls  # stamp honestly true

        # (b) Ambiguous save: persisted, then raised. The
        # durable re-read verifies the commit, so it stands:
        # no rollback, no invalidation, stamp honestly true.
        cog, bot, tree = make_cog(ambiguous=True)
        result = await cog._run_sync(force=True)
        assert "synced" in result
        record = cog.config.store["sync_record"]
        assert record["stamp"] != "old"
        assert record["known"] == ["1:a", "1:b"]
        assert record["proposed"] == []
        assert "journal" not in record
        assert bot.disable_calls == []
        assert "b" in bot._listing["slash"]
        calls = tree.sync_calls
        again = await cog._run_sync()
        assert again.startswith(sc.ALREADY_SYNCED_PREFIX)
        assert tree.sync_calls == calls

    run(scenario())


def test_sanitized_error_fragments():
    """EDI Medium: sanitized records must not retain sensitive
    fragments — quoted names, webhook paths, bearer/JWT/dotted
    tokens, provider keys, UNC/home paths, IPs, key fragments."""
    secrets = [
        "Secret Guild Name", "private-staff",
        "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
        "abcDEF1234567890abcDEF1234567890",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA", "Gabcde",
        "ghp_1234567890abcdefghij", "AKIAIOSFODNN7EXAMPLE",
        "correct horse battery staple", "hunter2hunter2",
        "shhh-secret-value", "203.0.113.7",
        "deadbeefcafebabe1234567890", "Ab3dEf7Gh9Jk2Mn5",
        "s3cretpass", "db.internal",
    ]
    exc = RuntimeError(
        "guild 'Secret Guild Name' channel \"private-staff\" "
        "webhook discord.com/api/webhooks/123456789/"
        "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789 "
        "Bearer abcDEF1234567890abcDEF1234567890 "
        "jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123456 "
        "token MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.Gabcde."
        "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789ab "
        "ghp_1234567890abcdefghij AKIAIOSFODNN7EXAMPLE "
        "password='correct horse battery staple' "
        "api_key: hunter2hunter2 "
        "client_secret=\"shhh-secret-value\" "
        "ip 203.0.113.7:8443 "
        "hex deadbeefcafebabe1234567890 "
        "fragment Ab3dEf7Gh9Jk2Mn5 "
        "postgres://user:s3cretpass@db.internal:5432/prod "
        "path \\\\server\\share\\secret.txt ~/bot/.env")
    record = sc.make_error_record(exc, phase="publish", at=1.0)
    blob = str(record) + sc.format_error_record(record)
    for secret in secrets:
        assert secret not in blob, secret
    assert "server" not in blob and ".env" not in blob
    # Ordinary diagnostic text survives intact.
    plain = sc.sanitize_error_text(
        "enabled tree is missing expected command(s): "
        "outside (type 1); don't panic, it's reconciliation")
    assert "missing expected command(s): outside (type 1)" in plain
    assert "don't panic" in plain


def test_status_completeness_remote_and_counts():
    """EDI Low: status shows selected packages, enabled count,
    baseline, error history, and Discord-only state — even
    with a verbose last error."""
    pages = sc.format_sync_status_pages(
        current_stamp="cur", last_stamp="last", last_at=123,
        last_result="x" * 1800, last_error="y" * 1800,
        enable_new=True, selected_packages=["foo", "autosync"],
        enabled_count=7, baseline_established=False,
        error_history_count=3, remote_only=["stray"],
        outside_published=["outsidecmd"])
    assert all(len(page) <= 1900 for page in pages)
    # Warnings/recovery first: removal warnings are on page 1
    # even with a verbose last error/result.
    for needle in ("Discord-only commands: 1 published",
                   "stray", "sync refuses",
                   "Published outside filter: 1 already",
                   "outsidecmd"):
        assert needle in pages[0], needle
    # Details paginate in full instead of truncating away.
    status = "\n".join(pages)
    for needle in ("Sync journal:",
                   "Selected packages: foo, autosync",
                   "enabled commands: 7",
                   "baseline: not established",
                   "Error history: 3 recorded",
                   "enable_new: true", "Filters:"):
        assert needle in status, needle
    unknown = "\n".join(sc.format_sync_status_pages(
        current_stamp="c", last_stamp="", last_at=None,
        last_result="",
        remote_status="unknown: fetch failed (RuntimeError)"))
    assert "Discord-only commands: unknown" in unknown
    checked = "\n".join(sc.format_sync_status_pages(
        current_stamp="c", last_stamp="", last_at=None,
        last_result="", remote_status="checked"))
    assert "Discord-only commands: 0 (none; checked Discord)" \
        in checked


def test_human_readable_summary_and_prefix():
    """Summary first, stamps collapsed, real prefix, no [p]."""
    stamp = ("1.5.5+unknown|autosync,batch,core|"
             "def:c3911480cd57|pol:en1re0")
    result = sc.format_sync_result(
        stamp=stamp, enabled=19, synced=19, newly_enabled=1,
        cogs=["autosync", "batch"], preserved=["autosync"],
        proposed=["newcmd"], prefix="!!")
    assert result.startswith("✅ **Slash commands synced**")
    assert "19 published globally" in result
    assert "19 enabled in selected packages" in result
    assert "||Stamp:" in result and "[p]" not in result
    assert "`!!autosync set enable_new true`" in result
    pages = sc.format_sync_status_pages(
        current_stamp=stamp, last_stamp=stamp, last_at=1797788381,
        last_result=result, enable_new=True,
        selected_packages=["autosync", "batch"], enabled_count=19,
        preserved=["autosync"], remote_status="checked",
        missing_published=[], enabled_missing_tree=[],
        tree_not_enabled=[], published_disabled=[],
        prefix="!!")
    assert "✅ **Up to date**" in pages[0]
    assert "No warnings" in pages[0]
    assert "Auto-enable new commands: **on**" in pages[0]
    assert stamp not in pages[0]  # full stamp only in details
    assert any(stamp in page for page in pages[1:])
    assert all("[p]" not in page for page in pages)
    assert sc.short_stamp(stamp) == \
        "1.5.5+unknown · 3 packages · def c3911480 · en1re0"


# --- A5: cancellation at every await --------------------------------

def test_cancellation_injected_at_each_await():
    """A5 High: inject cancellation before and after every
    awaited operation in execute_sync (red_check, enabled
    listing, journal writes, enable, remote fetch, publish,
    success-record commit). After each injection the state is
    either a verified commit matching enabled+published, or a
    retryable restored state whose stamp does not claim
    success — never a false stamp over rolled-back state.
    A recovery sync then converges in every case."""
    import copy as _copy

    class Harness:
        def __init__(self, cancel_at=None, cancel_before=False):
            self.ops = []
            self.cancel_at = cancel_at
            self.cancel_before = cancel_before
            self.record = {"stamp": "old", "result": "prev",
                           "known": ["1:a", "1:b"],
                           "proposed": ["1:b"]}
            self.pre_record = _copy.deepcopy(self.record)
            self.listing = {"slash": {"a": 1}}
            self.published = {(1, "a")}
            self.failures = []
            self.disable_calls = []
            harness = self

            class Tree:
                def get_commands(self):
                    return [Cmd(n) for n in
                            sorted(harness.listing["slash"])]

                async def red_check_enabled(self):
                    await harness._op("red_check", lambda: None)

                async def fetch_commands(self):
                    return await harness._op(
                        "fetch_remote",
                        lambda: [Cmd(n) for _t, n in
                                 sorted(harness.published)])

                async def sync(self):
                    def publish():
                        harness.published = {
                            (1, n) for n in
                            harness.listing["slash"]}
                        return [Cmd(n) for n in
                                sorted(harness.listing["slash"])]
                    return await harness._op("publish", publish)

            class Bot:
                def __init__(self):
                    self.tree = Tree()

                async def list_enabled_app_commands(self):
                    return await harness._op(
                        "list_enabled",
                        lambda: _copy.deepcopy(harness.listing))

                async def enable_app_command(self, name, *args):
                    await harness._op(
                        "enable",
                        lambda: harness.listing["slash"].update(
                            {name: None}))

                async def disable_app_command(self, name, *args):
                    harness.disable_calls.append(name)
                    harness.listing["slash"].pop(name, None)

            self.bot = Bot()

        async def _op(self, label, effect):
            index = len(self.ops)
            self.ops.append(label)
            if index == self.cancel_at and self.cancel_before:
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            result = effect()
            if index == self.cancel_at and not self.cancel_before:
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            return result

        async def save_journal(self, journal):
            def write():
                if journal is None:
                    self.record.pop("journal", None)
                else:
                    self.record["journal"] = dict(journal)
            await self._op("save_journal", write)

        async def save_record(self, stamp, result, known,
                              proposed):
            def write():
                self.record = {"stamp": stamp, "result": result,
                               "known": list(known),
                               "proposed": list(proposed)}
            await self._op("save_record", write)

        async def save_failure(self, message, record):
            self.failures.append(record)
            if record.get("invalidate_stamp"):
                restored = _copy.deepcopy(self.pre_record)
                restored["last_error"] = message
                self.record = restored
            else:
                self.record["last_error"] = message

        async def read_record(self):
            return _copy.deepcopy(self.record)

        def kwargs(self):
            return dict(
                bot=self.bot,
                cogs_by_package={"x": Cog(hybrid=["a", "b"])},
                stamp="s", save_record=self.save_record,
                save_failure=self.save_failure,
                save_journal=self.save_journal,
                read_record=self.read_record,
                enable_new=True, known_keys=[(1, "a"), (1, "b")],
                proposed_keys=[(1, "b")],
                baseline_established=True,
                pending_journal=self.record.get("journal"),
                record_stamp=self.record.get("stamp", ""))

        @property
        def enabled(self):
            return {(1, n) for n in self.listing["slash"]}

    async def scenario():
        clean = Harness()
        await sc.execute_sync(**clean.kwargs())
        labels = list(clean.ops)
        # Every awaited phase is represented in the matrix.
        for phase in ("red_check", "list_enabled", "save_journal",
                      "enable", "fetch_remote", "publish",
                      "save_record"):
            assert phase in labels, labels
        assert clean.record["stamp"] == "s"
        assert clean.enabled == clean.published == {(1, "a"),
                                                    (1, "b")}
        for index, label in enumerate(labels):
            for before in (False, True):
                h = Harness(cancel_at=index, cancel_before=before)
                task = asyncio.ensure_future(
                    sc.execute_sync(**h.kwargs()))
                try:
                    await task
                    raise AssertionError(
                        f"expected cancellation at {index} {label} "
                        f"before={before}")
                except asyncio.CancelledError:
                    pass
                committed = h.record.get("stamp") == "s" \
                    and "journal" not in h.record
                if committed:
                    # Verified commit: no rollback, no failure
                    # record, stamp matches enabled+published.
                    assert h.enabled == {(1, "a"), (1, "b")}, \
                        (index, label, before, h.enabled)
                    assert h.published == {(1, "a"), (1, "b")}
                    assert h.disable_calls == []
                    assert h.failures == []
                else:
                    # Retryable: stamp never claims the sync,
                    # and state is restored or journaled.
                    assert h.record.get("stamp") == "old", \
                        (index, label, before, h.record)
                    restored = h.enabled == {(1, "a")} \
                        and h.published == {(1, "a")}
                    assert restored or sc.journal_pending(
                        h.record.get("journal")), \
                        (index, label, before, h.enabled,
                         h.published, h.record)
                # Recovery/reload converges either way and
                # never disables the committed command.
                h.cancel_at = None
                out = await sc.execute_sync(**h.kwargs())
                assert "synced" in out
                assert h.record["stamp"] == "s"
                assert "journal" not in h.record
                assert h.enabled == h.published == \
                    {(1, "a"), (1, "b")}

    run(scenario())


def test_ambiguous_commit_reread_decides():
    """A5: save_record raising is ambiguous. Verified durable
    commit stands (ordinary error returns the result);
    non-commit and unreadable durable state roll back and
    invalidate."""
    async def scenario():
        for mode in ("committed", "not_committed", "unreadable"):
            tree = FakeTree(enabled=[Cmd("a"), Cmd("b")],
                            synced=[Cmd("a"), Cmd("b")],
                            remote=[Cmd("a")])
            bot = FakeBot(tree, {"slash": {"a": 1}})
            durable = {"stamp": "old", "result": "prev",
                       "known": ["1:a", "1:b"],
                       "proposed": ["1:b"]}
            failures = []

            async def save(stamp, result, known, proposed):
                if mode == "committed":
                    durable.update(stamp=stamp, result=result,
                                   known=list(known),
                                   proposed=list(proposed))
                    durable.pop("journal", None)
                raise RuntimeError("persist outcome unknown")

            async def read_record():
                if mode == "unreadable":
                    raise RuntimeError("config unreadable")
                return dict(durable)

            async def save_failure(message, record):
                failures.append((message, record))

            async def save_journal(journal):
                if journal is None:
                    durable.pop("journal", None)
                else:
                    durable["journal"] = dict(journal)

            kwargs = dict(
                bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
                stamp="s", save_record=save,
                save_failure=save_failure,
                save_journal=save_journal, read_record=read_record,
                enable_new=True, known_keys=[(1, "a"), (1, "b")],
                proposed_keys=[(1, "b")],
                baseline_established=True)
            if mode == "committed":
                out = await sc.execute_sync(**kwargs)
                assert "synced" in out
                assert bot.disable_calls == []
                assert failures == []
                assert "b" in bot._listing["slash"]
            else:
                try:
                    await sc.execute_sync(**kwargs)
                    raise AssertionError("should raise")
                except RuntimeError as exc:
                    if mode == "unreadable":
                        assert "commit state unknown" in str(exc)
                    else:
                        assert "did not commit" in str(exc)
                assert [n for n, _ in bot.disable_calls] == ["b"]
                assert failures[0][1]["invalidate_stamp"] is True

    run(scenario())


def test_second_cancellation_during_cleanup_still_reconciles():
    """Cancelling again while shielded cleanup republishes
    does not abandon reconciliation."""
    async def scenario():
        entered_publish = asyncio.Event()
        entered_repair = asyncio.Event()
        release_repair = asyncio.Event()

        class Tree(FakeTree):
            async def sync(self):
                self.sync_calls += 1
                if self.sync_calls == 1:
                    entered_publish.set()
                    await asyncio.sleep(3600)
                entered_repair.set()
                await release_repair.wait()
                return [Cmd("a")]

        tree = Tree(enabled=[Cmd("a"), Cmd("b")],
                    synced=[Cmd("a")])
        bot = FakeBot(tree, {"slash": {"a": 1}})
        journals = []

        async def save(stamp, result, known, proposed):
            raise AssertionError("must not save")

        async def save_journal(journal):
            journals.append(
                None if journal is None else dict(journal))

        task = asyncio.ensure_future(sc.execute_sync(
            bot=bot, cogs_by_package={"x": Cog(hybrid=["a", "b"])},
            stamp="s", save_record=save, save_journal=save_journal,
            enable_new=True, known_keys=[(1, "a"), (1, "b")],
            proposed_keys=[(1, "b")], baseline_established=True))
        await entered_publish.wait()
        task.cancel()
        await entered_repair.wait()
        task.cancel()  # second cancel during shielded cleanup
        release_repair.set()
        try:
            await task
            raise AssertionError("expected cancellation")
        except asyncio.CancelledError:
            pass
        assert [n for n, _ in bot.disable_calls] == ["b"]
        assert journals[-1] is None

    run(scenario())


# --- A4: first-run removal preview/confirm ---------------------------

def test_first_run_removal_preview_confirm():
    """A4: fresh config cannot silently remove a published
    loaded-but-disabled command. Exact remote-minus-outgoing
    set previewed, refusal before any write, confirmation via
    allow_global_removal; restored/intentional disable, type
    collisions and empty sets covered."""
    def attempt(*, roots, enabled, tree_cmds, remote,
                baseline=False, known=(), allow=False,
                fetch_fail=False):
        tree = FakeTree(enabled=tree_cmds, synced=tree_cmds,
                        remote=remote, fetch_fail=fetch_fail)
        bot = FakeBot(tree, {"slash": {n: 1 for n in enabled}})
        writes = {"journal": [], "saved": [], "failures": []}

        async def save(stamp, result, known_strs, proposed):
            writes["saved"].append((stamp, known_strs, proposed))

        async def save_journal(journal):
            writes["journal"].append(journal)

        async def save_failure(message, record):
            writes["failures"].append(message)

        try:
            out = run(sc.execute_sync(
                bot=bot, cogs_by_package={"x": Cog(app=roots)},
                stamp="s", save_record=save,
                save_failure=save_failure,
                save_journal=save_journal,
                known_keys=list(known),
                baseline_established=baseline,
                allow_global_removal=allow))
            return out, bot, tree, writes, None
        except Exception as exc:
            return None, bot, tree, writes, exc

    # Fresh: remote demo + loaded disabled demo -> preview
    # refusal, exact set, zero writes of any kind.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=[Cmd("on"), Cmd("demo")])
    assert isinstance(exc, sc.RemovalPreviewRequired)
    assert exc.removals == ((1, "demo"),)
    assert exc.before_write is True
    assert "First-run removal preview" in str(exc)
    assert "demo" in str(exc)
    assert writes == {"journal": [], "saved": [], "failures": []}
    assert bot.enable_calls == [] and bot.disable_calls == []
    assert tree.sync_calls == 0

    # Confirmed via allow_global_removal: syncs, exact set
    # warned in the result, baseline recorded.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=[Cmd("on"), Cmd("demo")],
        allow=True)
    assert exc is None and "synced" in out
    assert "exact remote-minus-outgoing set" in out
    assert "demo" in out
    assert writes["saved"][0][1] == ["1:demo", "1:on"]

    # Restored settings / intentional disable: baseline
    # established, demo known-but-disabled -> removal proceeds
    # with no confirmation.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=[Cmd("on"), Cmd("demo")],
        baseline=True, known=[(1, "on"), (1, "demo")])
    assert exc is None and "synced" in out
    assert "Preserved disabled" in out

    # Type collision: remote user-command demo is not covered
    # by a loaded chat-input demo, and vice versa the exact
    # set carries types.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")],
        remote=[Cmd("on"), Cmd("demo", type=USER)])
    assert isinstance(exc, sc.RemovalPreviewRequired)
    assert exc.removals == ((2, "demo"),)
    assert "demo (type 2)" in str(exc)
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")],
        remote=[Cmd("on"), Cmd("demo"), Cmd("demo", type=USER)])
    assert exc.removals == ((1, "demo"), (2, "demo"))

    # Empty outgoing set: nothing enabled, remote demo would
    # be removed -> refusal. Empty remote set: no removal,
    # first-run preview proceeds and proposes demo.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("demo")], enabled=[], tree_cmds=[],
        remote=[Cmd("demo")])
    assert isinstance(exc, sc.RemovalPreviewRequired)
    assert exc.removals == ((1, "demo"),)
    assert tree.sync_calls == 0 and writes["saved"] == []
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=[])
    assert exc is None and "First run preview" in out

    # Fresh + unfetchable remote: removal set unknown, not
    # empty -> refusal before any write; confirmation proceeds.
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=None, fetch_fail=True)
    assert isinstance(exc, sc.RemovalPreviewRequired)
    assert exc.removals is None
    assert "unknown" in str(exc)
    assert writes == {"journal": [], "saved": [], "failures": []}
    assert tree.sync_calls == 0
    out, bot, tree, writes, exc = attempt(
        roots=[Cmd("on"), Cmd("demo")], enabled=["on"],
        tree_cmds=[Cmd("on")], remote=None, fetch_fail=True,
        allow=True)
    assert exc is None and "synced" in out


def test_shell_first_run_removal_preview_no_writes():
    """A4 at cog level: preview refusal writes nothing to
    config; status shows the preview; confirming syncs."""
    AutoSync = _load_autosync_cog()
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")],
                    remote=[Cmd("on"), Cmd("demo")])
    bot = FakeBot(tree, {"slash": {"on": 1}})
    bot.cogs = {"Foo": Cog(hybrid=["on", "demo"],
                           module="foo.foo")}
    cog = AutoSync(bot)

    async def scenario():
        try:
            await cog._run_sync()
            raise AssertionError("should preview-refuse")
        except Exception as exc:
            # Shell loads its own sync_core module instance.
            assert type(exc).__name__ == "RemovalPreviewRequired"
            assert exc.removals == ((1, "demo"),)
        assert cog.config.sets == []  # before the first write
        assert tree.sync_calls == 0
        pages = await cog._status_pages()
        assert "first-run removal preview" in pages[0]
        assert "demo" in pages[0]
        assert "allow_global_removal" in pages[0]
        cog.config.store["allow_global_removal"] = True
        result = await cog._run_sync()
        assert "exact remote-minus-outgoing set" in result
        assert "demo" in result
        assert cog.config.store["sync_record"]["known"] == \
            ["1:demo", "1:on"]

    run(scenario())


# --- A7: status warnings first / paginate / unknown / defer ----------

def test_status_warnings_first_paginate_unknown():
    """A7: 50 long package names cannot hide removal warnings;
    details paginate in full; unreadable plan inputs render
    unknown, never empty."""
    packages = [f"package_{i:02d}_" + "x" * 32 for i in range(50)]
    assert all(43 <= len(p) <= 44 for p in packages)
    journal = sc.make_journal(
        phase="needs_reconcile", stamp="s",
        enabled_before=set(), to_enable=[Cmd("b")],
        expected=[Cmd("b")], at=1.0)
    pages = sc.format_sync_status_pages(
        current_stamp="cur", last_stamp="last", last_at=123,
        last_result="done", selected_packages=packages,
        enabled_count=None, baseline_established=False,
        journal=journal, remote_only=["stray"],
        first_run_removals=["demo", "Inspect (type 2)"],
        unknown_inputs=["enabled commands"],
        proposed=None, to_enable=None, preserved=None,
        outside_published=None)
    assert len(pages) > 1
    assert all(len(page) <= 1900 for page in pages)
    first = pages[0]
    for needle in ("Sync journal: needs_reconcile",
                   "a journaled sync needs reconciliation",
                   "unknown input(s): enabled commands",
                   "first-run removal preview: 2 command(s)",
                   "demo", "Inspect (type 2)",
                   "Discord-only commands: 1 published",
                   "Outside filter: unknown"):
        assert needle in first, needle
    joined = "\n".join(pages)
    for package in packages:  # paginated, not truncated away
        assert package in joined, package
    for needle in ("Proposed (awaiting enable_new): unknown",
                   "Will enable on next sync: unknown",
                   "Preserved disabled — not re-enabled "
                   "(you disabled these): unknown",
                   "enabled commands: unknown"):
        assert needle in joined, needle
    assert "Proposed (awaiting enable_new): none" not in joined


def test_shell_status_unknown_inputs_and_defer():
    """A7 at cog level: unreadable enabled list is unknown;
    status interaction defers before a delayed remote fetch;
    include defers before waiting on the sync lock."""
    AutoSync = _load_autosync_cog()
    secret = "SECRET-MARKER-status"
    records = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    module_log = AutoSync.__init__.__globals__["log"]
    handler = ListHandler()
    module_log.addHandler(handler)
    try:
        async def scenario():
            # Unreadable enabled list + fetch failure.
            tree = FakeTree(enabled=[Cmd("a")], fetch_fail=True)
            bot = FakeBot(tree, {"slash": {"a": 1}})
            bot.cogs = {"Foo": Cog(hybrid=["a"],
                                   module="foo.foo")}

            async def broken_listing():
                raise RuntimeError(f"listing exploded {secret}")

            bot.list_enabled_app_commands = broken_listing
            cog = AutoSync(bot)
            cog.config.store["sync_record"] = {
                "stamp": "old", "at": 1, "result": "prev",
                "known": ["1:a"], "proposed": []}
            pages = await cog._status_pages()
            joined = "\n".join(pages)
            assert "unknown input(s): enabled commands" in \
                pages[0]
            assert "Discord published commands" in pages[0]
            assert "Discord-only commands: unknown" in pages[0]
            assert "Proposed (awaiting enable_new): unknown" \
                in joined
            assert "enabled commands: unknown" in joined
            assert secret not in joined

            # Delayed fetch: defer lands first.
            release = asyncio.Event()
            entered_fetch = asyncio.Event()

            class SlowTree(FakeTree):
                async def _fetch_commands(self):
                    entered_fetch.set()
                    await release.wait()
                    return [Cmd("a"), Cmd("stray")]

            tree2 = SlowTree(enabled=[Cmd("a")],
                             remote=[Cmd("a")])
            bot2 = FakeBot(tree2, {"slash": {"a": 1}})
            bot2.cogs = {"Foo": Cog(hybrid=["a"],
                                    module="foo.foo")}
            cog2 = AutoSync(bot2)
            cog2.config.store["sync_record"] = {
                "stamp": "old", "at": 1, "result": "prev",
                "known": ["1:a"], "proposed": []}
            events = []

            class RecordingCtx(FakeCtx):
                async def defer(self, ephemeral=False):
                    events.append(("defer", ephemeral))

                async def send(self, text=None, ephemeral=False,
                               embed=None):
                    events.append(("send", ephemeral))
                    self.sent.append((
                        embed.description if embed is not None
                        else text, ephemeral))

            ctx = RecordingCtx(interaction=object())
            task = asyncio.ensure_future(
                _callback(AutoSync, "status")(cog2, ctx))
            await entered_fetch.wait()
            # Acknowledged ephemerally while fetch still slow;
            # no reply attempted yet.
            assert events == [("defer", True)]
            release.set()
            await task
            assert events[0] == ("defer", True)
            assert all(ephemeral for kind, ephemeral in events
                       if kind == "send")
            assert "stray" in ctx.sent[0][0]

            # Include defers before waiting on the sync lock.
            await cog2._sync_lock.acquire()
            try:
                events.clear()
                ctx2 = RecordingCtx(interaction=object())
                task2 = asyncio.ensure_future(
                    _callback(AutoSync, "include")(
                        cog2, ctx2, packages="foo"))
                await asyncio.sleep(0.05)
                assert events == [("defer", True)]
                assert not task2.done()
            finally:
                cog2._sync_lock.release()
            await task2

        run(scenario())
    finally:
        module_log.removeHandler(handler)
    assert any("phase=status_enabled" in r for r in records)
    assert any("phase=status_remote" in r for r in records)
    assert not any(secret in r for r in records)


# --- N2: host logs phase/class only ----------------------------------

def test_host_logs_phase_class_only():
    """N2: nested/chained secret-bearing exceptions never reach
    host logs, stored history or owner replies; host logs carry
    phase + error class only."""
    AutoSync = _load_autosync_cog()
    secret = "SECRET-MARKER-hostlog"
    records = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    module_log = AutoSync.__init__.__globals__["log"]
    handler = ListHandler()
    module_log.addHandler(handler)
    try:
        async def scenario():
            tree = FakeTree(enabled=[Cmd("a")], fetch_fail=True)
            bot = FakeBot(tree, {"slash": {"a": 1}})
            bot.cogs = {"Foo": Cog(hybrid=["a"],
                                   module="foo.foo")}
            bot.owner_ids = [1]
            bot.users = {1: FakeUser()}
            cog = AutoSync(bot)

            class ExplodingUser:
                async def send(self, text=None, embed=None):
                    try:
                        raise ValueError(
                            f"inner Authorization: Bearer {secret}")
                    except ValueError as inner:
                        raise RuntimeError(
                            f"outer token={secret}") from inner

            bot.users = {1: ExplodingUser()}
            await cog._dm_owner("result text")
            ctx = FakeCtx(author=ExplodingUser())
            await cog._reply(ctx, "status text")
            assert ctx.sent  # channel fallback, no leak
            assert secret not in ctx.sent[0][0]

            async def broken_listing():
                raise RuntimeError(f"listing {secret}")

            bot.list_enabled_app_commands = broken_listing
            cog.config.store["sync_record"] = {
                "stamp": "old", "at": 1, "result": "prev",
                "known": ["1:a"], "proposed": []}
            pages = await cog._status_pages()
            assert secret not in "\n".join(pages)

            async def broken_ready():
                try:
                    raise ValueError(secret)
                except ValueError as inner:
                    raise RuntimeError(
                        f"startup {secret}") from inner

            bot.wait_until_ready = broken_ready
            bot.users = {1: FakeUser()}
            await cog._startup_auto_sync()
            assert bot.users[1].sent
            assert secret not in bot.users[1].sent[0]

        run(scenario())
    finally:
        module_log.removeHandler(handler)
    assert records, "expected host log records"
    for record in records:
        assert secret not in record, record
        assert "Bearer" not in record, record
        assert "phase=" in record, record
    for phase in ("dm_owner", "reply_dm", "status_enabled",
                  "status_remote", "startup_sync"):
        assert any(f"phase={phase}" in r and "error=" in r
                   for r in records), phase
    # No traceback logging anywhere in the shell.
    source = (Path(__file__).resolve().parents[1] / "autosync"
              / "autosync.py").read_text(encoding="utf-8")
    assert "log.exception" not in source
    # Stored history / formatted record: chained secret absent.
    try:
        try:
            raise ValueError(f"Authorization: Bearer {secret}")
        except ValueError as inner:
            raise RuntimeError(f"token={secret}") from inner
    except RuntimeError as exc:
        record = sc.make_error_record(exc, phase="publish",
                                      at=1.0)
    assert secret not in str(record)
    assert secret not in sc.format_error_record(record)


# --- 1.5.2/1.5.3 review fixes ----------------------------------------------

def test_status_not_checked_is_not_clean():
    """Unchecked Discord published set must read not checked,
    never Up to date / No warnings / no Discord-only."""
    stamp = "1.5.5+unknown|autosync|def:abc|pol:en0re0"
    for kwargs in ({"remote_status": "not checked"}, {}):
        pages = sc.format_sync_status_pages(
            current_stamp=stamp, last_stamp=stamp, last_at=123,
            last_result="done", selected_packages=["autosync"],
            enabled_count=1, **kwargs)
        assert "Discord-only commands: not checked" in pages[0]
        assert "Needs attention" in pages[0]
        assert "Up to date" not in pages[0]
        assert "No warnings" not in pages[0]
        assert "no Discord-only or outside-filter" \
            not in pages[0]
        assert "Discord-only commands: not checked" \
            in "\n".join(pages)
    # Checked-and-empty is the only clean Discord-only state,
    # and only with publication drift verified empty (WC-1).
    pages = sc.format_sync_status_pages(
        current_stamp=stamp, last_stamp=stamp, last_at=123,
        last_result="done", selected_packages=["autosync"],
        enabled_count=1, remote_status="checked",
        missing_published=[], enabled_missing_tree=[],
        tree_not_enabled=[], published_disabled=[])
    assert "✅ **Up to date**" in pages[0]
    assert "No warnings" in pages[0]
    # Unreadable plan inputs (None) are not clean either.
    pages = sc.format_sync_status_pages(
        current_stamp=stamp, last_stamp=stamp, last_at=123,
        last_result="done", remote_status="checked",
        preserved=None, proposed=None, to_enable=None)
    assert "Next-sync plan: unknown" in pages[0]
    assert "No warnings" not in pages[0]
    assert "Up to date" not in pages[0]

    # Shell: tree without get_commands, and tree without a
    # fetch surface (remote None), both stay not checked.
    AutoSync = _load_autosync_cog()

    async def scenario():
        for mutate in ("no_get_commands", "no_fetch"):
            tree = FakeTree(enabled=[Cmd("a")],
                            remote=[Cmd("a")]
                            if mutate == "no_get_commands"
                            else None)
            if mutate == "no_get_commands":
                tree.get_commands = None
            bot = FakeBot(tree, {"slash": {"a": 1}})
            bot.cogs = {"Foo": Cog(hybrid=["a"],
                                   module="foo.foo")}
            cog = AutoSync(bot)
            cog.config.store["sync_record"] = {
                "stamp": "old", "at": 1, "result": "prev",
                "known": ["1:a"], "proposed": []}
            pages = await cog._status_pages()
            assert "Discord-only commands: not checked" \
                in pages[0], mutate
            assert "No warnings" not in pages[0], mutate

    run(scenario())


def test_display_prefix_and_plain_summary():
    """Red prefix order is not a primary guarantee (server
    prefixes stored sorted reverse; mentions appended when
    mentionable): display choice is shortest textual."""
    assert sc.display_prefix(
        ["??", "!", "<@123> ", "<@!123> "]) == "!"
    assert sc.display_prefix(["!!", "!"]) == "!"
    # Equal length: list order kept; either is valid.
    assert sc.display_prefix(["?", "!"]) == "?"
    assert sc.display_prefix(["<@123> "]) == "<@123> "
    assert sc.display_prefix(["<@123>"]) == "<@123> "
    assert sc.display_prefix([]) == "!"
    assert sc.display_prefix(None) == "!"
    summary = sc.plain_summary(
        "✅ **Slash commands synced**\n"
        "19 published globally · 19 enabled in selected packages\n\n**Notes**\n"
        "🔒 Preserved disabled — not re-enabled: offcmd")
    assert "\n" not in summary and "**" not in summary
    assert summary.startswith("✅ Slash commands synced — 19")
    assert len(sc.plain_summary("x" * 5000)) <= 240
    assert sc.plain_summary("") == \
        "AutoSync update (details in embed)."


def test_shell_embed_content_fallback_and_clean_prefix():
    """Delivery is never embed-only (DMs and replies carry a
    plain one-line content summary); instruction prefixes use
    clean_prefix, never raw ctx.prefix, and startup/slash
    resolution does not assume prefixes[0] is primary."""
    AutoSync = _load_autosync_cog()
    bot = FakeBot(FakeTree())
    bot.owner_ids = [1]
    bot.users = {1: FakeUser()}
    cog = AutoSync(bot)
    result = ("✅ **Slash commands synced**\n"
              "3 published globally · 3 enabled in selected packages\n\n"
              "**Notes**\n🔒 Preserved disabled — not "
              "re-enabled (you disabled these): offcmd")

    async def scenario():
        await cog._dm_owner(result)
        content, embed_desc = bot.users[1].raw[-1]
        assert content and "\n" not in content
        assert "Slash commands synced" in content
        assert "3 published globally" in content
        assert embed_desc == result
        # Interaction reply: ephemeral, content + embed.
        ctx = FakeCtx(interaction=object())
        await cog._reply(ctx, result, embed=True)
        content, embed_desc, ephemeral = ctx.raw[-1]
        assert content and "Slash commands synced" in content
        assert embed_desc == result and ephemeral is True
        # Prefix-invocation DM reply: content + embed too.
        ctx_dm = FakeCtx()
        await cog._reply(ctx_dm, result, embed=True)
        content, embed_desc = ctx_dm.author.raw[-1]
        assert content and embed_desc == result
        # Mention invocation: clean_prefix, never raw <@id>.
        ctx_mention = FakeCtx()
        ctx_mention.prefix = "<@999> "
        ctx_mention.clean_prefix = "@SecUnit "
        await _callback(AutoSync, "set")(
            cog, ctx_mention, "enable_new", "true")
        assert "`@SecUnit autosync now`" in \
            ctx_mention.author.sent[-1]
        assert "<@999>" not in ctx_mention.author.sent[-1]
        # Slash ctx (no clean prefix): shortest textual valid
        # prefix, not prefixes[0] ("??" sorts first in Red's
        # stored order but is not primary).
        async def valid_prefixes():
            return ["??", "!", "<@999> ", "<@!999> "]

        bot.get_valid_prefixes = valid_prefixes
        ctx_slash = FakeCtx(interaction=object())
        ctx_slash.prefix = None
        ctx_slash.clean_prefix = ""
        await _callback(AutoSync, "set")(
            cog, ctx_slash, "enable_new", "false")
        assert "`!autosync now`" in ctx_slash.sent[-1][0]
        assert await cog._resolve_prefix() == "!"
        assert await cog._resolve_prefix(ctx_mention) == \
            "@SecUnit "

    run(scenario())
    source = (Path(__file__).resolve().parents[1] / "autosync"
              / "autosync.py").read_text(encoding="utf-8")
    assert "getattr(ctx, 'prefix'" not in source
    assert 'getattr(ctx, "prefix"' not in source
    assert "= prefixes[0]" not in source
    assert "clean_prefix" in source



# --- 1.5.3: pagination preserves everything (W1/J3/J4/J5/J7/J8) ---

def _names65(tag):
    # 65 distinct 32-char command names (Discord's max length),
    # the exact W1 stress shape.
    names = [f"{tag}_{i:02d}_" + "x" * (32 - len(tag) - 4)
             for i in range(65)]
    assert all(len(n) == 32 for n in names)
    return names


def _assert_pages_complete(pages, names):
    assert pages and all(len(page) <= 1900 for page in pages)
    joined = "\n".join(pages)
    for name in names:
        assert name in joined, name
    if len(pages) > 1:
        for index, page in enumerate(pages):
            assert page.endswith(
                f"(page {index + 1}/{len(pages)})"), page[-40:]
    for page in pages:
        assert page.count("||") % 2 == 0
        assert page.count("`") % 2 == 0
        assert page.count("**") % 2 == 0
    return joined


def test_removal_preview_pagination_65_names():
    names = _names65("gone")
    message = sc._removal_preview_message(
        [(1, n) for n in names], prefix="?")
    # Decision/count/no-write/next step/why all precede names.
    assert message.index("nothing was written") \
        < message.index("65 command(s)") \
        < message.index("Next step:") \
        < message.index("cannot be told apart") \
        < message.index("Exact remote-minus-outgoing") \
        < message.index(names[0])
    assert "`?autosync set allow_global_removal true`" in message
    assert "`?autosync status`" in message
    pages = sc.paginate_message(message)
    assert len(pages) > 1
    joined = _assert_pages_complete(pages, names)
    assert "allow_global_removal" in joined
    # 0/1-name previews stay one unmarked page.
    for removals in ([], [(1, "demo")]):
        single = sc.paginate_message(
            sc._removal_preview_message(removals, prefix="!"))
        assert len(single) == 1 and "(page" not in single[0]
    # Unknown remote set: count unknown, no-write, next step.
    unknown = sc._removal_preview_message(
        None, "RuntimeError", prefix="!")
    assert "Removal count: unknown" in unknown
    assert "nothing was written" in unknown
    assert unknown.index("Next step:") \
        < unknown.index("cannot be told apart")


def test_result_structured_history_65_names():
    removed = _names65("gone")
    outside = _names65("out")
    proposed = _names65("new")
    preserved = _names65("off")
    details = sc.make_result_details(
        stamp="1.5.3+abc|autosync|def:0123456789|pol:en0re0",
        enabled=1, synced=66, cogs=["x"],
        first_run_removed=removed, outside_published=outside,
        proposed=proposed, preserved=preserved,
        first_run=True)
    result = sc.format_result_details(details, prefix="?")
    # Scoped headline + next step before every name list.
    assert "66 published globally" in result
    assert "1 enabled in selected packages" in result
    assert result.index("Next step:") < result.index(removed[0])
    assert "`?autosync set enable_new true`" in result
    assert "Preserved disabled — not re-enabled" in result
    assert "cannot be told apart" in result  # first-run why
    all_names = removed + outside + proposed + preserved
    _assert_pages_complete(sc.paginate_message(result),
                           all_names)
    # Bounded stored display: counts only, no names; the
    # structured details beside it reconstruct everything.
    bounded = sc.bounded_result_summary(details)
    assert len(bounded) <= 600
    assert not any(n in bounded for n in all_names)
    assert "65 first-run removed" in bounded
    assert "65 preserved disabled — not re-enabled" in bounded
    status_pages = sc.format_sync_status_pages(
        current_stamp=details["stamp"],
        last_stamp=details["stamp"], last_at=123,
        last_result=bounded, last_result_details=details,
        selected_packages=["x"], enabled_count=1,
        remote_status="checked", prefix="?")
    joined = _assert_pages_complete(status_pages, all_names)
    assert "structured history, full" in joined
    # format_sync_result is the same full text, uncapped.
    assert sc.format_sync_result(
        stamp=details["stamp"], enabled=1, synced=66,
        cogs=["x"], first_run_removed=removed,
        outside_published=outside, proposed=proposed,
        preserved=preserved, first_run=True,
        prefix="?") == result


def test_execute_sync_structured_result_and_refusal_65():
    names = _names65("gone")
    saved = {}
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")],
                    remote=[Cmd("on")] + [Cmd(n) for n in names])
    bot = FakeBot(tree, {"slash": {"on": 1}})

    async def save(stamp, result, known, proposed,
                   result_details=None):
        saved.update(stamp=stamp, result=result,
                     result_details=result_details)

    out = run(sc.execute_sync(
        bot=bot, cogs_by_package={"x": Cog(app=[Cmd("on")])},
        stamp="s", save_record=save,
        baseline_established=False, allow_global_removal=True))
    _assert_pages_complete(sc.paginate_message(out), names)
    assert saved["result_details"]["first_run_removed"] == names
    assert not any(n in saved["result"] for n in names)
    assert sc.format_result_details(
        saved["result_details"]) == out

    # Global refusal: full names in the delivered message and
    # in the structured error record, decision first.
    failures = []
    tree2 = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")],
                     remote=[Cmd("on")])
    listing = {"slash": {"on": 1}}
    listing["slash"].update({n: 1 for n in names})
    bot2 = FakeBot(tree2, listing)

    async def save_failure(message, record):
        failures.append((message, record))

    try:
        run(sc.execute_sync(
            bot=bot2,
            cogs_by_package={"x": Cog(app=[Cmd("on")])},
            stamp="s", save_record=save,
            save_failure=save_failure,
            known_keys=[(1, "on")],
            baseline_established=True))
        raise AssertionError("should refuse")
    except RuntimeError as exc:
        message = str(exc)
    assert message.index("nothing published") \
        < message.index("65 enabled command(s)") \
        < message.index("Next step:") \
        < message.index(names[0])
    _assert_pages_complete(sc.paginate_message(message), names)
    record = failures[0][1]
    assert record["removal_risk"]["config"] == names
    status = "\n".join(sc.format_sync_status_pages(
        current_stamp="c", last_stamp="l", last_at=1,
        last_result="prev", last_error_record=record,
        remote_status="checked"))
    for name in names:
        assert name in status, name


def test_senders_paginate_65_names_and_fallback_once():
    AutoSync = _load_autosync_cog()
    names = _names65("gone")
    preview = sc._removal_preview_message(
        [(1, n) for n in names], prefix="?")
    result = sc.format_sync_result(
        stamp="s", enabled=1, synced=66, cogs=["x"],
        first_run_removed=names, preserved=_names65("off"),
        proposed=_names65("new"),
        outside_published=_names65("out"), prefix="?")
    bot = FakeBot(FakeTree())
    cog = AutoSync(bot)

    class CountingFailUser(FakeUser):
        def __init__(self, fail_after=None):
            super().__init__()
            self.attempts = 0
            self.fail_after = fail_after

        async def send(self, text=None, embed=None):
            self.attempts += 1
            if self.fail_after is not None and \
                    self.attempts > self.fail_after:
                raise Forbidden("Cannot send messages")
            await super().send(text, embed=embed)

    async def scenario():
        # Owner DMs: closed-DM owner stops after one attempt,
        # the other owner receives every page/name.
        bot.owner_ids = [1, 2]
        bot.users = {1: CountingFailUser(fail_after=0),
                     2: FakeUser()}
        await cog._dm_owner(preview)
        assert bot.users[1].attempts == 1
        dm_pages = [desc for _content, desc in bot.users[2].raw]
        _assert_pages_complete(dm_pages, names)
        contents = [c for c, _desc in bot.users[2].raw]
        assert all("First-run removal preview" in c
                   for c in contents)
        assert "(page 1/" in contents[0]
        # Owner DM failing on a later page: remaining pages to
        # that owner are not attempted; next owner complete.
        bot.users = {1: CountingFailUser(fail_after=1),
                     2: FakeUser()}
        await cog._dm_owner(result)
        assert bot.users[1].attempts == 2
        assert len(bot.users[1].raw) == 1
        _assert_pages_complete(
            [desc for _c, desc in bot.users[2].raw],
            names + _names65("off"))
        # Interaction reply: ephemeral pages, headline content
        # with global page labels, embeds complete.
        ctx = FakeCtx(interaction=object())
        assert await cog._reply(ctx, result, embed=True)
        _assert_pages_complete(
            [desc for _c, desc, _e in ctx.raw],
            names + _names65("new"))
        assert all(eph is True for _c, _d, eph in ctx.raw)
        assert all("Slash commands synced" in c
                   for c, _d, _e in ctx.raw)
        assert "(page 1/" in ctx.raw[0][0]
        # Prefix DM reply: same completeness via DM.
        ctx_dm = FakeCtx()
        assert await cog._reply(ctx_dm, preview, embed=True)
        _assert_pages_complete(
            [desc for _c, desc in ctx_dm.author.raw], names)
        # Closed DMs across many status pages: ONE public
        # fallback total, one DM attempt, no leaked names.
        pages = sc.format_sync_status_pages(
            current_stamp="c", last_stamp="l", last_at=1,
            last_result="x " * 2000, remote_status="checked",
            first_run_removals=names,
            baseline_established=False)
        assert len(pages) > 2
        closed = CountingFailUser(fail_after=0)
        ctx_closed = FakeCtx(author=closed)
        assert not await cog._reply_pages(ctx_closed, pages)
        assert closed.attempts == 1
        assert len(ctx_closed.sent) == 1
        assert "couldn't DM you" in ctx_closed.sent[0][0]
        assert not any(n in ctx_closed.sent[0][0]
                       for n in names)
        # DM dies mid-delivery: one fallback, no more attempts.
        flaky = CountingFailUser(fail_after=1)
        ctx_flaky = FakeCtx(author=flaky)
        assert not await cog._reply(
            ctx_flaky, preview, embed=True)
        assert flaky.attempts == 2
        assert len(ctx_flaky.sent) == 1
        assert "full AutoSync reply" in ctx_flaky.sent[0][0]
        # Interaction page failure propagates after the pages
        # already delivered; nothing silently truncates.
        class FlakyCtx(FakeCtx):
            async def send(self, text=None, ephemeral=False,
                           embed=None):
                if self.sent:
                    raise RuntimeError("interaction died")
                await super().send(text, ephemeral=ephemeral,
                                   embed=embed)

        ctx_dead = FlakyCtx(interaction=object())
        try:
            await cog._reply(ctx_dead, result, embed=True)
            raise AssertionError("should propagate")
        except RuntimeError as exc:
            assert "interaction died" in str(exc)
        assert len(ctx_dead.sent) == 1

    run(scenario())


def test_status_rationale_short_stamp_and_markers():
    # J5: first-run rationale in summary even with no removal
    # set; outside-filter warning in the summary, not only
    # details.
    pages = sc.format_sync_status_pages(
        current_stamp="c", last_stamp="", last_at=None,
        last_result="", baseline_established=False,
        remote_status="checked",
        outside_published=["outsidecmd"], enabled_count=3,
        selected_packages=["x"])
    assert "cannot be told apart" in pages[0]
    assert "Published outside filter: 1 already" in pages[0]
    assert "outsidecmd" in pages[0]
    assert "commands enabled (all packages)" in pages[0]
    assert "1 selected package(s)" in pages[0]
    assert "details on the next page" not in "\n".join(pages)
    assert "technical details follow after the summary" \
        in "\n".join(pages)
    # J8: preview suffix is a label, singular package.
    assert sc.short_stamp(
        "1.5.3+abc|autosync|def:0123456789|pol:en1re0|preview"
    ) == ("1.5.3+abc · 1 package · def 01234567 · en1re0 · "
          "first-run preview")
    # Global markers across summary+details, never restarting.
    many = sc.format_sync_status_pages(
        current_stamp="c", last_stamp="l", last_at=1,
        last_result="word " * 2000,
        selected_packages=[f"package_{i:02d}_" + "x" * 32
                           for i in range(50)],
        remote_status="checked")
    assert len(many) > 2
    for index, page in enumerate(many):
        assert page.endswith(f"(page {index + 1}/{len(many)})")


def test_shell_now_global_refusal_paginates_65_names():
    """Manual `now` must deliver the full global-removal
    refusal paginated, not a sanitized 300-char failure line."""
    AutoSync = _load_autosync_cog()
    names = _names65("gone")
    tree = FakeTree(enabled=[Cmd("on")], synced=[Cmd("on")],
                    remote=[Cmd("on")])
    listing = {"slash": {"on": 1}}
    listing["slash"].update({n: 1 for n in names})
    bot = FakeBot(tree, listing)
    bot.cogs = {"Foo": Cog(hybrid=["on"], module="foo.foo")}
    cog = AutoSync(bot)
    cog.config.store["sync_record"] = {
        "stamp": "old", "at": 1, "result": "prev",
        "known": ["1:on"], "proposed": []}

    async def scenario():
        ctx = FakeCtx(interaction=object())
        ctx.prefix = None
        ctx.clean_prefix = ""
        await _callback(AutoSync, "now")(cog, ctx)
        pages = [desc for _c, desc, _e in ctx.raw]
        joined = _assert_pages_complete(pages, names)
        assert "Global sync refused — nothing published" \
            in joined
        assert "Next step:" in joined
        assert "allow_global_removal" in joined
        # Structured risk set persisted in the error record.
        record = cog.config.store["sync_record"]
        assert record["last_error_record"]["removal_risk"][
            "config"] == names
        # Status reconstructs the refusal names in full.
        status = "\n".join(await cog._status_pages())
        for name in names:
            assert name in status, name

    run(scenario())

# --- WC-1: publication drift vs unchanged stamp (1.5.4) --------------

def test_publication_drift_sets():
    """Three-way set comparison partitions every mismatch;
    unknown inputs yield None fields, never empty sets."""
    roots = [Cmd("example"), Cmd("off"),
             Cmd("forced", extras={"red_force_enable": True})]
    # Clean: enabled + force-enabled == tree == published.
    drift = sc.publication_drift(
        {(1, "example")}, [Cmd("example"), Cmd("forced")],
        {(1, "example"), (1, "forced")}, roots)
    assert drift == {"enabled_missing_tree": [],
                     "tree_not_enabled": [],
                     "missing_published": [],
                     "published_disabled": []}, drift
    roots = roots[:2]  # drop the force-enabled root below
    # WC-1 core: enabled/in-tree, remote fetch succeeds empty.
    drift = sc.publication_drift(
        {(1, "example")}, [Cmd("example")], set(), roots)
    assert drift["missing_published"] == [(1, "example")]
    assert drift["enabled_missing_tree"] == []
    # Enabled but missing from tree, still published: removal
    # risk, not missing-from-Discord.
    drift = sc.publication_drift(
        {(1, "example"), (1, "ghost")}, [Cmd("example")],
        {(1, "example"), (1, "ghost")}, roots)
    assert drift["enabled_missing_tree"] == [(1, "ghost")]
    assert drift["missing_published"] == []
    assert drift["published_disabled"] == []
    # In-tree but not enabled; loaded-but-disabled still
    # published; Discord-only stays remote_only's category.
    drift = sc.publication_drift(
        {(1, "example")}, [Cmd("example"), Cmd("stray_tree")],
        {(1, "example"), (1, "off"), (1, "discord_only")},
        roots)
    assert drift["tree_not_enabled"] == [(1, "stray_tree")]
    assert drift["published_disabled"] == [(1, "off")]
    assert drift["missing_published"] == [(1, "stray_tree")]
    # Type is identity: a user command does not cover slash.
    drift = sc.publication_drift(
        {(1, "inspect")}, [Cmd("inspect")],
        {(2, "inspect")}, [Cmd("inspect")])
    assert drift["missing_published"] == [(1, "inspect")]
    # Unknown inputs: fields needing them are None; fields
    # computable without the remote set still compute.
    drift = sc.publication_drift(
        {(1, "ghost")}, [], None, roots)
    assert drift["enabled_missing_tree"] == [(1, "ghost")]
    assert drift["tree_not_enabled"] == []
    assert drift["missing_published"] is None
    assert drift["published_disabled"] is None
    drift = sc.publication_drift(None, [Cmd("example")],
                                 {(1, "example")}, roots)
    assert all(value is None for value in drift.values())
    drift = sc.publication_drift({(1, "example")}, None,
                                 {(1, "example")}, roots)
    assert all(value is None for value in drift.values())


def test_status_drift_not_up_to_date():
    """Formatter: same stamp + any drift (or unverified drift)
    is Needs attention/build-unchanged, never Up to date; only
    verified-empty drift is clean. Names paginate in full."""
    stamp = "1.5.5+unknown|autosync|def:abc|pol:en0re0"
    base = dict(current_stamp=stamp, last_stamp=stamp,
                last_at=123, last_result="done",
                selected_packages=["autosync"], enabled_count=1,
                remote_status="checked", missing_published=[],
                enabled_missing_tree=[], tree_not_enabled=[],
                published_disabled=[])
    pages = sc.format_sync_status_pages(**base)
    assert "✅ **Up to date**" in pages[0]
    assert "enabled, local-tree and Discord-published sets " \
        "match" in pages[0]
    cases = [
        ({"missing_published": ["example"]},
         "Missing from Discord: 1", "example"),
        ({"enabled_missing_tree": ["ghost"]},
         "Enabled but missing from local tree: 1", "ghost"),
        ({"tree_not_enabled": ["stray"]},
         "In local tree but not enabled: 1", "stray"),
        ({"published_disabled": ["off"]},
         "Published but disabled: 1", "off"),
        ({"missing_published": None},
         "Publication drift: not verified", "does not prove"),
    ]
    for override, needle, name in cases:
        pages = sc.format_sync_status_pages(
            **{**base, **override})
        assert "Needs attention" in pages[0], override
        assert "build unchanged" in pages[0], override
        assert needle in pages[0], override
        assert name in pages[0], override
        assert "Up to date" not in pages[0], override
        assert "No warnings" not in pages[0], override
    # Missing + enabled-missing-tree: guidance resolves the
    # tree problem before republishing, never blind `now`.
    pages = sc.format_sync_status_pages(**{
        **base, "missing_published": ["ghost"],
        "enabled_missing_tree": ["ghost"]})
    assert "resolve that first" in pages[0]
    assert "Load their cog(s)" in pages[0]
    # First run: published-disabled guidance must not promise
    # `now` removes them — the first sync preview-refuses.
    pages = sc.format_sync_status_pages(**{
        **base, "published_disabled": ["off"],
        "baseline_established": False,
        "first_run_removals": ["off"]})
    assert "first sync previews this removal set" in pages[0]
    assert "removes them without re-enabling" not in pages[0]
    # Details distinguish verified-empty from unknown.
    joined = "\n".join(sc.format_sync_status_pages(**base))
    assert "Missing from Discord (enabled/in-tree, not " \
        "published): 0 (none; verified)" in joined
    joined = "\n".join(sc.format_sync_status_pages(
        **{**base, "missing_published": None}))
    assert "not published): unknown (not verified; not none)" \
        in joined
    # 65 missing names paginate in full, none truncated away.
    names = _names65("missing")
    pages = sc.format_sync_status_pages(
        **{**base, "missing_published": names})
    assert all(len(page) <= 1900 for page in pages)
    joined = "\n".join(pages)
    for name in names:
        assert name in joined, name


def test_shell_status_publication_drift_wc1():
    """WC-1 at cog level: unchanged stamp + empty remote fetch
    warns (review repro); fully matching sets stay Up to date;
    enabled-but-tree-missing and published-disabled warn;
    unreadable tree is unknown, not a crash or clean. Status
    never syncs to repair drift."""
    AutoSync = _load_autosync_cog()

    async def scenario():
        async def status_for(*, listing, tree_cmds, remote,
                             roots, known):
            tree = FakeTree(enabled=tree_cmds, remote=remote)
            bot = FakeBot(tree, listing)
            bot.cogs = {"Foo": Cog(hybrid=roots,
                                   module="foo.foo")}
            cog = AutoSync(bot)
            selected, _outside, _filters = \
                await cog._filter_snapshot()
            stamp = await cog._stamp_for(selected, False, False)
            cog.config.store["sync_record"] = {
                "stamp": stamp, "at": 123, "result": "done",
                "known": known, "proposed": []}
            pages = await cog._status_pages()
            assert tree.sync_calls == 0  # read-only
            return pages

        # Review repro: 1 enabled, stamp unchanged, remote [].
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")], remote=[],
            roots=["example"], known=["1:example"])
        assert "Needs attention" in pages[0]
        assert "build unchanged" in pages[0]
        assert "Missing from Discord: 1" in pages[0]
        assert "example" in pages[0]
        assert "`!autosync now`" in pages[0]
        assert "Up to date" not in pages[0]
        assert "No warnings" not in pages[0]

        # Clean fully matching: the only Up to date.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example")],
            roots=["example"], known=["1:example"])
        assert "✅ **Up to date**" in pages[0]
        assert "No warnings" in pages[0]

        # Enabled-but-tree-missing, still published.
        pages = await status_for(
            listing={"slash": {"example": 1, "ghost": 2}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("ghost")],
            roots=["example"], known=["1:example", "1:ghost"])
        assert "Enabled but missing from local tree: 1" \
            in pages[0]
        assert "ghost" in pages[0]
        assert "Missing from Discord" not in pages[0]
        assert "Up to date" not in pages[0]

        # Enabled-but-tree-missing AND missing from Discord.
        pages = await status_for(
            listing={"slash": {"example": 1, "ghost": 2}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example")],
            roots=["example"], known=["1:example", "1:ghost"])
        assert "Missing from Discord: 1" in pages[0]
        assert "Enabled but missing from local tree: 1" \
            in pages[0]
        assert "Up to date" not in pages[0]

        # Loaded-but-disabled still published.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            roots=["example", "off"],
            known=["1:example", "1:off"])
        assert "Published but disabled: 1" in pages[0]
        assert "off" in pages[0]
        assert "Discord-only commands: 1" not in pages[0]
        assert "Up to date" not in pages[0]

        # Unreadable local tree: unknown, no crash, not clean.
        class BrokenTree(FakeTree):
            def get_commands(self):
                raise RuntimeError("tree exploded")

        tree = BrokenTree(enabled=[Cmd("example")],
                          remote=[Cmd("example")])
        bot = FakeBot(tree, {"slash": {"example": 1}})
        bot.cogs = {"Foo": Cog(hybrid=["example"],
                               module="foo.foo")}
        cog = AutoSync(bot)
        selected, _outside, _filters = \
            await cog._filter_snapshot()
        stamp = await cog._stamp_for(selected, False, False)
        cog.config.store["sync_record"] = {
            "stamp": stamp, "at": 123, "result": "done",
            "known": ["1:example"], "proposed": []}
        pages = await cog._status_pages()
        assert "unknown input(s): local command tree" in pages[0]
        assert "Discord-only commands: unknown" in pages[0]
        assert "Up to date" not in pages[0]
        assert "No warnings" not in pages[0]
        assert tree.sync_calls == 0

    run(scenario())



# --- WC-2: status guidance vs verified publication / plan (1.5.5) ----

def test_outside_filter_status_partition():
    """Enabled/intended outside-filter roots partition by the
    fetched remote set: published / missing / unknown are
    disjoint; force-enabled counts as intended, dormant and
    also-selected keys do not; unreadable enabled is None."""
    selected = [Cmd("a"), Cmd("dup")]
    outside = [Cmd("pub"), Cmd("miss"), Cmd("dormant"),
               Cmd("dup"),
               Cmd("forced",
                   extras={"red_force_enable": True}),
               Cmd("Inspect", type=USER)]
    enabled = {(1, "a"), (1, "pub"), (1, "miss"),
               (1, "dup"), (2, "Inspect")}
    remote = {(1, "a"), (1, "pub"), (1, "forced"),
              (2, "Inspect")}
    status = sc.outside_filter_status(
        enabled, selected, outside, remote)
    assert status["published"] == \
        ["forced", "pub", "Inspect (type 2)"], status
    assert status["missing"] == ["miss"], status
    assert status["unknown"] == [], status
    assert status["enabled"] == \
        ["forced", "miss", "pub", "Inspect (type 2)"], status
    assert not (set(status["published"])
                & set(status["missing"]))
    # No fetched set: intended, but publication not verified
    # either way — never published, never missing.
    status = sc.outside_filter_status(
        enabled, selected, outside, None)
    assert status["published"] == []
    assert status["missing"] == []
    assert status["unknown"] == status["enabled"]
    # Unreadable enabled list: every field unknown.
    status = sc.outside_filter_status(
        None, selected, outside, remote)
    assert all(value is None for value in status.values())


def test_status_guidance_from_plan_wc2():
    """Published-but-disabled guidance follows the typed
    next-sync plan: re-enable on/off, proposed-new on/off,
    not-planned, typed identity, first-run preview override,
    and a blocking removal guard."""
    stamp = "1.5.5+unknown|autosync|def:abc|pol:en0re0"
    base = dict(current_stamp=stamp, last_stamp=stamp,
                last_at=123, last_result="done",
                selected_packages=["autosync"],
                enabled_count=1, remote_status="checked",
                missing_published=[],
                enabled_missing_tree=[],
                tree_not_enabled=[],
                published_disabled=[])

    def page0(**override):
        return sc.format_sync_status_pages(
            **{**base, **override})[0]

    # Review repro 1: allow_reenable on, known disabled root
    # still published — plan says Will enable, so guidance
    # must not say sync removes it without re-enabling.
    first = page0(published_disabled=["off"],
                  to_enable=["off"], allow_reenable=True)
    assert "Will enable on next sync: off" in first
    assert "will enable and keep/republish them" in first
    assert "does not remove them" in first
    assert "removes them without re-enabling" not in first
    # Mixed plan: each subset gets its own instruction.
    first = page0(published_disabled=["off", "keepoff"],
                  to_enable=["off"],
                  preserved=["keepoff"],
                  allow_reenable=True)
    assert "will enable and keep/republish them" in first
    assert "removes them without re-enabling them " \
        "(preserved disabled" in first
    # Re-enable off: preserved, removal without re-enabling.
    first = page0(published_disabled=["off"],
                  preserved=["off"], allow_reenable=False)
    assert "Preserved disabled — not re-enabled" in first
    assert "removes them without re-enabling them " \
        "(preserved disabled" in first
    assert "will enable and keep/republish" not in first
    # Proposed-new, enable_new off: removed, not enabled.
    first = page0(published_disabled=["new"],
                  proposed=["new"], enable_new=False)
    assert "removes them without enabling them " \
        "(proposed, awaiting the enable_new opt-in)" in first
    # Proposed-new, enable_new on: plan enables it.
    first = page0(published_disabled=["new"],
                  to_enable=["new"], enable_new=True)
    assert "will enable and keep/republish them" in first
    assert "removes them without" not in first
    # Not planned (outside filter): removal, with the way to
    # keep it named.
    first = page0(published_disabled=["outsideoff"])
    assert "not in AutoSync's enable plan" in first
    assert "removes them without enabling them" in first
    assert "include their package" in first
    # Typed identity: chat-input demo in will-enable must not
    # cover the published user demo (type 2), which is
    # preserved.
    first = page0(published_disabled=["demo (type 2)"],
                  to_enable=["demo"],
                  preserved=["demo (type 2)"])
    assert "will enable and keep/republish" not in first
    assert "removes them without re-enabling them " \
        "(preserved disabled" in first
    assert "demo (type 2)" in first
    # First run overrides both opt-ins: preview + refusal,
    # neither removal nor re-enable promised yet.
    first = page0(published_disabled=["off"],
                  proposed=["off"], enable_new=True,
                  allow_reenable=True,
                  baseline_established=False,
                  first_run_removals=["off"])
    assert "previews this removal set and refuses" in first
    assert "neither removes nor re-enables them yet" in first
    assert "will enable and keep/republish" not in first
    # First run confirmed: removal happens, nothing enabled.
    first = page0(published_disabled=["off"],
                  proposed=["off"], enable_new=True,
                  allow_reenable=True,
                  baseline_established=False,
                  first_run_removals=["off"],
                  allow_global_removal=True)
    assert "first sync will remove them and enable " \
        "nothing new" in first
    # First run, remote set unverified: refusal, no promise.
    first = page0(published_disabled=["off"],
                  proposed=["off"],
                  baseline_established=False,
                  remote_status="unknown: fetch failed "
                                "(RuntimeError)",
                  missing_published=None)
    assert "exact removal set is not verified" in first
    assert "will enable" not in first.split(
        "Published but disabled")[1].split("**Settings**")[0]
    # Blocking removal guard is stated, not papered over by
    # the will-enable instruction.
    first = page0(published_disabled=["off"],
                  to_enable=["off"], allow_reenable=True,
                  remote_only=["stray"])
    assert "will enable and keep/republish them" in first
    assert "removal guard currently blocks sync" in first
    assert "refuses (rolling back" in first
    # allow_global_removal on: enabled-missing-tree guidance
    # says the sync proceeds, not that it refuses.
    first = page0(enabled_missing_tree=["ghost"],
                  allow_global_removal=True)
    assert "allow_global_removal is on: the next sync " \
        "will proceed" in first
    assert "sync refuses unless" not in first


def test_status_outside_filter_partitions_wc2():
    """Outside-filter status: verified published, verified
    missing and not verified are distinct statements; no
    command is missing and published at once; matching
    inventories still read Up to date."""
    stamp = "1.5.5+unknown|autosync|def:abc|pol:en0re0"
    base = dict(current_stamp=stamp, last_stamp=stamp,
                last_at=123, last_result="done",
                selected_packages=["autosync"],
                enabled_count=2, remote_status="checked",
                missing_published=[],
                enabled_missing_tree=[],
                tree_not_enabled=[],
                published_disabled=[])
    # Review repro 2: enabled outside-filter root absent
    # from the fetched set — missing, never published.
    pages = sc.format_sync_status_pages(**{
        **base, "missing_published": ["outside"],
        "outside_enabled_missing": ["outside"]})
    first = pages[0]
    assert "Missing from Discord: 1" in first
    assert "Enabled outside filter but missing from " \
        "Discord: 1" in first
    assert "verified absent" in first
    assert "not published globally" in first
    assert "already enabled and verified published" \
        not in first
    assert "republishes the local tree, which includes " \
        "them" in first
    assert "Up to date" not in first
    joined = "\n".join(pages)
    assert "Published outside filter (verified in " \
        "fetched set): 0 (none)" in joined
    assert "Enabled outside filter but missing from " \
        "Discord (verified absent): 1: outside" in joined
    # Missing from Discord AND from the tree: no republish
    # promise; the guard refusal is the guidance.
    pages = sc.format_sync_status_pages(**{
        **base, "missing_published": ["outside"],
        "enabled_missing_tree": ["outside"],
        "outside_enabled_missing": ["outside"]})
    first = pages[0]
    assert "no sync can publish them until their " \
        "cog/tree entry is back" in first
    assert "which includes them" not in first
    # Verified present: published, not missing.
    pages = sc.format_sync_status_pages(**{
        **base, "outside_published": ["outside"]})
    first = pages[0]
    assert "Published outside filter: 1 already enabled " \
        "and verified published globally" in first
    assert "Missing from Discord" not in first
    assert "Enabled outside filter but missing" not in first
    # Not verified: neither published nor missing claimed.
    pages = sc.format_sync_status_pages(**{
        **base,
        "remote_status": "unknown: fetch failed "
                         "(RuntimeError)",
        "missing_published": None,
        "published_disabled": None,
        "outside_enabled_unknown": ["outside"]})
    first = pages[0]
    assert "Enabled outside filter, publication not " \
        "verified: 1" in first
    assert "not claimed published or missing" in first
    assert "already enabled and verified published" \
        not in first
    assert "Up to date" not in first
    # Matching inventories: the only clean state, with all
    # three outside partitions verified empty in details.
    pages = sc.format_sync_status_pages(**base)
    assert "✅ **Up to date**" in pages[0]
    joined = "\n".join(pages)
    assert "Published outside filter (verified in " \
        "fetched set): 0 (none)" in joined
    assert "Enabled outside filter but missing from " \
        "Discord (verified absent): 0 (none)" in joined
    assert "Enabled outside filter, publication not " \
        "verified: 0 (none)" in joined
    # Long guidance warnings paginate in full, never truncate.
    names = _names65("guidance")
    pages = sc.format_sync_status_pages(**{
        **base, "published_disabled": names,
        "to_enable": names, "allow_reenable": True,
        "missing_published": names,
        "outside_enabled_missing": names})
    assert all(len(page) <= 1900 for page in pages)
    joined = "\n".join(pages)
    for name in names:
        assert name in joined, name


def test_shell_status_wc2_repro_cases():
    """WC-2 at cog level: both review repros plus proposed
    on/off, outside present/absent/unknown, first-run,
    typed plan, journal force-enable and clean matching
    inventories. Status never syncs."""
    AutoSync = _load_autosync_cog()

    async def scenario():
        async def status_for(*, listing, tree_cmds, remote,
                             foo_roots, bar_roots=(),
                             known=(), proposed=(),
                             enable_new=False,
                             allow_reenable=False,
                             allow_global_removal=False,
                             baseline=True, journal=None,
                             fetch_fail=False, foo_app=()):
            tree = FakeTree(enabled=tree_cmds, remote=remote,
                            fetch_fail=fetch_fail)
            bot = FakeBot(tree, listing)
            bot.cogs = {
                "Foo": Cog(app=foo_app, hybrid=foo_roots,
                           module="foo.foo"),
                "Bar": Cog(hybrid=bar_roots,
                           module="bar.bar"),
            }
            cog = AutoSync(bot)
            cog.config.store["include_packages"] = ["foo"]
            cog.config.store["enable_new"] = enable_new
            cog.config.store["allow_reenable"] = \
                allow_reenable
            cog.config.store["allow_global_removal"] = \
                allow_global_removal
            selected, _outside, _filters = \
                await cog._filter_snapshot()
            stamp = await cog._stamp_for(
                selected, enable_new, allow_reenable)
            if baseline:
                record = {"stamp": stamp, "at": 123,
                          "result": "done",
                          "known": list(known),
                          "proposed": list(proposed)}
                if journal is not None:
                    record["journal"] = dict(
                        journal, stamp=stamp)
                cog.config.store["sync_record"] = record
            pages = await cog._status_pages()
            assert tree.sync_calls == 0  # read-only
            return pages

        known_both = ["1:example", "1:off"]
        # Repro 1, allow_reenable on: Will enable + guidance
        # agrees (enable/keep, not remove).
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            foo_roots=["example", "off"], known=known_both,
            allow_reenable=True)
        assert "Will enable on next sync: off" in pages[0]
        assert "will enable and keep/republish them" \
            in pages[0]
        assert "removes them without re-enabling" \
            not in pages[0]
        assert "Up to date" not in pages[0]
        # Re-enable off: preserved + removal guidance.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            foo_roots=["example", "off"], known=known_both,
            allow_reenable=False)
        assert "Will enable on next sync: none" in pages[0]
        assert "removes them without re-enabling them " \
            "(preserved disabled" in pages[0]
        # Proposed-new published, enable_new off/on.
        for enable_new, needle, absent in (
                (False, "removes them without enabling them "
                        "(proposed, awaiting the "
                        "enable_new opt-in)",
                 "will enable and keep/republish"),
                (True, "will enable and keep/republish them",
                 "removes them without")):
            pages = await status_for(
                listing={"slash": {"example": 1}},
                tree_cmds=[Cmd("example")],
                remote=[Cmd("example"), Cmd("new")],
                foo_roots=["example", "new"],
                known=["1:example"], proposed=["1:new"],
                enable_new=enable_new)
            assert needle in pages[0], (enable_new, pages[0])
            assert absent not in pages[0], enable_new
        # Repro 2: enabled outside-filter root missing from
        # the fetched set — missing, never published.
        pages = await status_for(
            listing={"slash": {"example": 1, "outside": 2}},
            tree_cmds=[Cmd("example"), Cmd("outside")],
            remote=[Cmd("example")],
            foo_roots=["example"], bar_roots=["outside"],
            known=["1:example"])
        assert "Missing from Discord: 1" in pages[0]
        assert "Enabled outside filter but missing from " \
            "Discord: 1" in pages[0]
        assert "already enabled and verified published" \
            not in pages[0]
        assert "Up to date" not in pages[0]
        joined = "\n".join(pages)
        assert "Published outside filter (verified in " \
            "fetched set): 0 (none)" in joined
        # Outside present in the fetched set: verified
        # published, not missing.
        pages = await status_for(
            listing={"slash": {"example": 1, "outside": 2}},
            tree_cmds=[Cmd("example"), Cmd("outside")],
            remote=[Cmd("example"), Cmd("outside")],
            foo_roots=["example"], bar_roots=["outside"],
            known=["1:example"])
        assert "already enabled and verified published " \
            "globally" in pages[0]
        assert "Missing from Discord" not in pages[0]
        assert "Enabled outside filter but missing" \
            not in pages[0]
        # Outside unknown: no fetch surface, then fetch
        # failure — not verified either way, never clean.
        for remote, fetch_fail in ((None, False),
                                   (None, True)):
            pages = await status_for(
                listing={"slash": {"example": 1,
                                   "outside": 2}},
                tree_cmds=[Cmd("example"), Cmd("outside")],
                remote=remote, fetch_fail=fetch_fail,
                foo_roots=["example"],
                bar_roots=["outside"],
                known=["1:example"])
            assert "Enabled outside filter, publication " \
                "not verified: 1" in pages[0], pages[0]
            assert "already enabled and verified " \
                "published" not in pages[0]
            assert "Up to date" not in pages[0]
        # First run with both opt-ins preset: preview
        # refuses; confirmed first run removes, enables
        # nothing new.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            foo_roots=["example", "off"], baseline=False,
            enable_new=True, allow_reenable=True)
        assert "Will enable on next sync: none" in pages[0]
        assert "neither removes nor re-enables them yet" \
            in pages[0]
        assert "will enable and keep/republish" \
            not in pages[0]
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            foo_roots=["example", "off"], baseline=False,
            enable_new=True, allow_reenable=True,
            allow_global_removal=True)
        assert "first sync will remove them and enable " \
            "nothing new" in pages[0]
        # Typed plan: user demo preserved/published-disabled
        # is not covered by chat-input demo.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("demo", type=USER)],
            foo_roots=["example"],
            foo_app=[Cmd("demo"), Cmd("demo", type=USER)],
            known=["1:example", "1:demo", "2:demo"])
        assert "demo (type 2)" in pages[0]
        assert "removes them without re-enabling them " \
            "(preserved disabled" in pages[0]
        assert "will enable and keep/republish" \
            not in pages[0]
        # Journal force-enable is part of the actual plan:
        # rolled back under the recorded stamp, so status
        # shows Will enable despite allow_reenable off.
        journal = sc.make_journal(
            phase="needs_reconcile", stamp="placeholder",
            enabled_before={(1, "example")},
            to_enable=[Cmd("off")],
            expected=[Cmd("example"), Cmd("off")], at=1.0)
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example"), Cmd("off")],
            foo_roots=["example", "off"], known=known_both,
            allow_reenable=False, journal=journal)
        assert "Will enable on next sync: off" in pages[0]
        assert "will enable and keep/republish them" \
            in pages[0]
        assert "removes them without re-enabling" \
            not in pages[0]
        # Clean matching inventories (dormant outside-filter
        # root neither enabled nor published): Up to date.
        pages = await status_for(
            listing={"slash": {"example": 1}},
            tree_cmds=[Cmd("example")],
            remote=[Cmd("example")],
            foo_roots=["example"], bar_roots=["dormant"],
            known=["1:example"])
        assert "✅ **Up to date**" in pages[0]
        assert "No warnings" in pages[0]

    run(scenario())

if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
