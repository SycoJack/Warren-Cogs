"""Startup slash auto-sync logic.

No Discord/Red imports: stamp comparison, cog selection, rate-limit
guard, root enumeration, enable planning, tree verification and
formatting are unit-testable offline with faithful fakes. The cog
shell supplies the real bot/config; enable/sync go through Red's
bot.enable_app_command(), bot.disable_app_command() (rollback),
bot.list_enabled_app_commands(), bot.tree.red_check_enabled() and
bot.tree.sync().

Why: loaded cogs and enabled-slash state persist across restarts;
the only recurring Discord deploy step was `!slash sync` after
slash-surface changes. Auto-sync on startup when the version stamp
changed since the last verified sync removes that step without RPC
or token handling. Failure never updates the stamp, so the next
restart retries; the failure itself is recorded separately (last
error) without advancing the stamp or the known/proposed baseline,
and any commands enabled by a sync that then fails are rolled back
(disabled again) when the bot supports it.

Stamp: build version + git commit + selected package set + a hash
of the selected command *definitions* (the full Discord payload
when the command exposes one, otherwise an exhaustive attribute
walk, recursively) + the enable policy. A definition change (new
or renamed option, changed bounds/choices/permissions/contexts,
renamed subcommand) therefore triggers a resync even when version,
commit and package set are unchanged, and flipping the enable
policy takes effect on the next restart without a manual sync.

Enable policy (safe by default). Red records only which app
commands are enabled; "deliberately disabled by the owner" and
"never enabled" look identical from the outside. AutoSync keeps
its own baseline of command keys it has seen in a completed sync
(`known`) plus, separately, the keys it has only ever *proposed*
(`proposed`), so the three states can be told apart:

- currently enabled (or force-enabled by its cog): kept, synced.
- proposed in an earlier sync and still not enabled: still
  proposed. It is enabled only when the owner opts in with
  `enable_new`; `allow_reenable` alone never enables it, because
  the owner never disabled it — AutoSync merely suggested it.
- known from a previous sync, not proposed, not enabled now: the
  owner disabled it. It is preserved — never re-enabled — unless
  the owner sets `allow_reenable` true.
- never seen before: a new command, treated like a proposed one.

First run (no baseline yet, including upgrades from versions that
did not track one) is always a preview, *regardless of policy
switches set before that first sync*: already-enabled commands
still sync, everything not enabled is listed as proposed, nothing
new is enabled, and the baseline + proposed list are recorded. If
an enable opt-in was already on, the preview is recorded under a
preview-marked stamp so the next restart (or a manual
`[p]autosync now`, after the owner has seen the preview) applies
the opt-in to the proposed list instead of the unchanged stamp
suppressing it forever. Otherwise the owner opts in once with
`[p]autosync set enable_new true` (then `[p]autosync now`, or
just restart — the policy is part of the stamp). `[p]autosync
now` forces sync *timing*, not enable policy.

Package filters constrain what AutoSync *enables and verifies*;
they cannot constrain global publication. Red's tree is global:
`tree.sync()` publishes every enabled command, including
already-enabled commands from packages outside the filter.
AutoSync never disables owner-enabled commands to enforce a
filter, so plan/status/result explicitly list such
published-but-not-selected commands as a warning; disabling them
is the owner's call via Red's own slash settings. Verification
only ever requires the selected commands this sync is
responsible for.

Journal/reconciliation and the global-removal guard: a sync
journals before mutating, reconciles local/remote state after
partial failure or cancellation (rollback + republish, journal
kept as needs_reconcile when repair cannot finish, reconciled
first on the next sync), and refuses a global sync that would
remove enabled commands absent from the tree unless the owner
set allow_global_removal. Persisted errors are structured and
sanitized, history capped at ERROR_HISTORY_LIMIT.

First run / fresh config (no baseline): a loaded-but-disabled
root that is still published on Discord is ambiguous — the
owner may have disabled it, or the local enablement record may
simply be missing (fresh/restored config). Before the first
write of the first sync, AutoSync therefore previews the exact
remote-minus-outgoing removal set and refuses (writing nothing)
until the owner confirms with allow_global_removal, enables the
command(s) via Red, or removes them from Discord. Once a
baseline exists, a known-but-disabled root is an intentional
disable and its removal needs no confirmation.

Commit boundary: the success record + journal clear are one
atomic write, and there is no awaited cleanup after it. Once
that write has committed, cancellation propagates with no
rollback and no failure record. If the write's outcome is
ambiguous (it raised or was cancelled, but may have persisted),
the durable record is re-read before deciding: a verified
commit stands; anything else rolls back and invalidates.

Hybrid roots are NOT returned by cog.get_app_commands() on Red
3.5.26 (hybrid roots appear via get_commands() only), so
enumeration walks both surfaces, dedupes by (type, name), and
verifies the expected set against the enabled tree / synced
result before the stamp is saved — otherwise a fresh install
could stamp success with nothing enabled. The expected set is
the commands this sync is responsible for (already enabled +
newly enabled, selected packages only); preserved, proposed and
outside-filter commands are deliberately excluded from
verification.
"""
import asyncio
import hashlib
import json
import re
import time

# Minimum seconds between auto-syncs. Discord rate-limits global
# app-command bulk overwrites; a crash-looping bot must not burn
# the quota. Manual sync bypasses this guard.
MIN_SYNC_INTERVAL = 900

# Default: all loaded cog packages except this cog itself
# (the shell re-adds it so /autosync is in the selected set; the
# enable policy still decides whether it gets enabled). Owner can
# restrict with include packages/prefixes or exclude packages.
DEFAULT_EXCLUDE = frozenset({"autosync"})

# discord.AppCommandType values. Red's enable/disable_app_command
# compare the type by identity against the real enum, so the
# shell/core must pass the command's own .type object through
# untouched; these ints are only for keys, hashes and listings.
TYPE_CHAT_INPUT = 1
TYPE_USER = 2
TYPE_MESSAGE = 3
_TYPE_NAMES = {"chat_input": TYPE_CHAT_INPUT, "user": TYPE_USER,
               "message": TYPE_MESSAGE}
# bot.list_enabled_app_commands() bucket name -> type value.
_LISTING_BUCKETS = {"slash": TYPE_CHAT_INPUT, "user": TYPE_USER,
                    "message": TYPE_MESSAGE}

ALREADY_SYNCED_PREFIX = "Slash auto-sync: already synced"

# Suffix recorded instead of the plain stamp after a first-run
# preview when an enable opt-in was already on, so the next
# startup sync is not suppressed by an "unchanged" stamp before
# the opt-in has ever been applied to the proposed list.
PREVIEW_STAMP_SUFFIX = "|preview"


def make_stamp(version, git_commit, packages=None, definitions=None,
               enable_new=None, allow_reenable=None):
    """Version stamp compared across restarts. The selected
    package set, the definition hash and the enable policy are
    part of the stamp: loading a new cog, changing a command
    definition, or flipping a policy switch each trigger a resync
    even when the build itself did not change."""
    stamp = f"{version}+{git_commit or 'unknown'}"
    if packages is not None:
        stamp += "|" + ",".join(sorted(set(packages)))
    if definitions is not None:
        stamp += f"|def:{definitions}"
    if enable_new is not None or allow_reenable is not None:
        stamp += (f"|pol:en{1 if enable_new else 0}"
                  f"re{1 if allow_reenable else 0}")
    return stamp


def _elapsed(last_at, now):
    """Seconds since last_at, clamped to >= 0. A last_at in the
    future means the clock rolled back (or the stored value is
    bogus); elapsed time is then unknown, so treat it as 0 —
    the rate guard defers by at most one interval instead of
    computing a negative elapsed / absurd retry delay."""
    if not last_at or last_at < 0:
        return None
    return max(0, now - last_at)


def should_sync(last_stamp, current_stamp, last_at, now,
                min_interval=MIN_SYNC_INTERVAL):
    """(sync?, reason). No sync when stamp unchanged; rate-limit
    guard defers (stamp retained, next restart retries). Clock
    rollback (last_at in the future) counts as just-synced for
    the guard, never as a negative or unbounded wait."""
    if last_stamp and last_stamp == current_stamp:
        return False, "unchanged"
    elapsed = _elapsed(last_at, now)
    if elapsed is not None and elapsed < min_interval:
        return False, "rate_limited"
    return True, "changed" if last_stamp else "first_run"


def retry_delay(last_at, now, min_interval=MIN_SYNC_INTERVAL):
    """Seconds until a rate-limited sync may run (0 = now).
    Always within [0, min_interval], even under clock rollback."""
    elapsed = _elapsed(last_at, now)
    if elapsed is None:
        return 0
    return max(0, min(min_interval, min_interval - elapsed))


def select_packages(package_names, include=None, prefixes=None, exclude=None):
    """Filter loaded cog packages. Default all except this cog;
    include/prefixes restrict when configured; exclude wins.
    This constrains enablement/verification only — see the module
    docstring on global publication."""
    inc = {str(x).rsplit(".", 1)[-1] for x in include or []}
    pre = tuple(prefixes or [])
    exc = {str(x).rsplit(".", 1)[-1] for x in exclude or []} | set(DEFAULT_EXCLUDE)
    out = []
    for name in package_names or []:
        pkg = str(name).rsplit(".", 1)[-1]
        if not pkg or pkg in exc:
            continue
        if (inc or pre) and pkg not in inc and not pkg.startswith(pre):
            continue
        out.append(pkg)
    return sorted(set(out))


_PACKAGE_TOKEN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")

# Reserved sole tokens for the include/exclude commands. Empty
# input (or "show") displays the current filter and changes
# nothing; only the explicit "clear" token clears it, so an
# accidental empty invocation can never wipe a filter.
FILTER_SHOW_TOKENS = frozenset({"", "show"})
FILTER_CLEAR_TOKEN = "clear"


def parse_package_filter(text, *, allow_prefix):
    """Parse the single string argument of include/exclude.

    Hybrid commands cannot take *args (discord.py has no
    VAR_POSITIONAL app-command option), so the owner passes one
    string: whitespace/comma separated package names, with a
    trailing ``*`` marking a prefix when allow_prefix (include
    only). This low-level parser returns ([], []) for empty
    input; the command layer interprets empty as "show current"
    and the sole token ``clear`` as "clear the filter" (see
    parse_filter_command). Returns (packages, prefixes), deduped
    in order. Raises ValueError with an owner-readable message on
    any invalid token; nothing is partially applied by callers
    on error."""
    packages, prefixes = [], []
    tokens = [t for t in re.split(r"[\s,]+", (text or "").strip()) if t]
    if len(tokens) > 50:
        raise ValueError("Too many entries (max 50).")
    for token in tokens:
        is_prefix = token.endswith("*")
        name = token[:-1] if is_prefix else token
        if is_prefix and not allow_prefix:
            raise ValueError(
                f"`{token}`: prefixes (`*`) are only allowed for "
                "include, not exclude.")
        if "*" in name or not _PACKAGE_TOKEN.match(name or "") \
                or len(name) > 64:
            raise ValueError(
                f"`{token}` is not a valid package name"
                + (" or prefix." if allow_prefix else "."))
        target = prefixes if is_prefix else packages
        if name not in target:
            target.append(name)
    return packages, prefixes


def parse_filter_command(text, *, allow_prefix):
    """Interpret one include/exclude invocation.

    Returns (action, packages, prefixes) where action is:
    - "show": empty input or the sole token ``show`` — display
      the current filter, change nothing;
    - "clear": the sole token ``clear`` — clear the filter
      (packages/prefixes are empty lists to store);
    - "set": replace the filter with the parsed lists.
    ``clear``/``show`` mixed with other tokens is an error (they
    are reserved), as is any invalid package token."""
    tokens = [t for t in re.split(r"[\s,]+", (text or "").strip()) if t]
    lowered = [t.lower() for t in tokens]
    if not tokens or lowered == ["show"]:
        return "show", None, None
    if lowered == [FILTER_CLEAR_TOKEN]:
        return "clear", [], []
    if FILTER_CLEAR_TOKEN in lowered or "show" in lowered:
        raise ValueError(
            "`clear` and `show` are reserved and must be used on "
            "their own (empty input also shows the current filter).")
    packages, prefixes = parse_package_filter(
        text, allow_prefix=allow_prefix)
    return "set", packages, prefixes


def parse_bool(text):
    """Owner-typed boolean for `autosync set`. Raises ValueError."""
    value = str(text or "").strip().lower()
    if value in ("true", "yes", "on", "1"):
        return True
    if value in ("false", "no", "off", "0"):
        return False
    raise ValueError(f"`{text}` is not a boolean (use true/false).")


def package_of_module(module):
    """Cog package name from a cog class's __module__:
    'autosync.autosync' -> 'autosync', 'a.b.c' -> 'b' (the
    submodule that defines the cog), '' -> ''."""
    pkg = (module or "").rsplit(".", 1)[0]
    return pkg.rsplit(".", 1)[-1] if pkg else ""


def group_cogs_by_package(cogs):
    """{package: [cog, ...]} retaining *every* cog instance.

    Several cogs can live in one package; keying a dict by package
    and overwriting would silently drop all but the last one's
    commands from enumeration, the definition hash and the sync."""
    by_pkg = {}
    for cog in cogs or []:
        pkg = package_of_module(getattr(cog, "__module__", ""))
        if pkg:
            by_pkg.setdefault(pkg, []).append(cog)
    return by_pkg


def flatten_cogs(cogs_by_package):
    """All cog instances from {package: cog-or-[cogs]}."""
    flat = []
    for value in (cogs_by_package or {}).values():
        if isinstance(value, (list, tuple)):
            flat.extend(value)
        elif value is not None:
            flat.append(value)
    return flat


def _type_key(cmd):
    """Normalize an app-command type to its int value across
    discord.py enums (AppCommandType.chat_input etc.), synced
    AppCommand objects and test fakes. Missing type = chat
    input (1)."""
    t = getattr(cmd, "type", None)
    if t is None:
        return TYPE_CHAT_INPUT
    if isinstance(t, bool):
        return int(t)
    if isinstance(t, int):
        return t
    value = getattr(t, "value", None)
    if isinstance(value, int):
        return value
    name = getattr(t, "name", None)
    if name in _TYPE_NAMES:
        return _TYPE_NAMES[name]
    return _TYPE_NAMES.get(str(t), t)


def command_key(cmd):
    """(type, name) identity of an app-command root."""
    return (_type_key(cmd), str(getattr(cmd, "name", "")))


def key_to_str(key):
    """Persistable 'type:name' form (context-menu names may
    contain spaces; split on the first colon only)."""
    return f"{key[0]}:{key[1]}"


def key_from_str(text):
    type_text, _, name = str(text).partition(":")
    try:
        return int(type_text), name
    except ValueError:
        return type_text, name


def enumerate_app_roots(cogs):
    """All app-command roots exposed by loaded cogs, deduped by
    (type, name), first occurrence wins.

    Both surfaces are walked: cog.get_app_commands() (pure app
    commands / context menus) AND cog.get_commands() hybrid
    roots via their .app_command — on Red 3.5.26 the hybrid
    roots appear only in the second list. Prefix-only commands
    (app_command is None) are skipped."""
    roots = []
    seen = set()
    for cog in cogs or []:
        candidates = []
        get_app = getattr(cog, "get_app_commands", None)
        if callable(get_app):
            candidates.extend(get_app() or [])
        get_cmds = getattr(cog, "get_commands", None)
        if callable(get_cmds):
            for cmd in get_cmds() or []:
                app_cmd = getattr(cmd, "app_command", None)
                if app_cmd is not None:
                    candidates.append(app_cmd)
        for cmd in candidates:
            key = command_key(cmd)
            if key[1] and key not in seen:
                seen.add(key)
                roots.append(cmd)
    return roots


def missing_commands(expected_roots, present_cmds):
    """Sorted (type, name) keys expected but absent from present
    (enabled tree contents or the tree.sync() result)."""
    present = {command_key(c) for c in present_cmds or []}
    return sorted({command_key(c) for c in expected_roots or []}
                  - present)


def enabled_keys_from_listing(listing):
    """(type, name) keys from bot.list_enabled_app_commands():
    {'slash': {...}|[...], 'user': ..., 'message': ...}. Bucket
    values may be dicts (name -> id) or plain name collections."""
    keys = set()
    for bucket, type_value in _LISTING_BUCKETS.items():
        names = (listing or {}).get(bucket) or []
        for name in names:
            keys.add((type_value, str(name)))
    return keys


def _is_force_enabled(cmd):
    extras = getattr(cmd, "extras", None) or {}
    try:
        return bool(extras.get("red_force_enable", False))
    except AttributeError:
        return False


def plan_enable(roots, enabled_keys, known_keys, *, enable_new=False,
                allow_reenable=False, baseline_established=True,
                proposed_keys=()):
    """Classify roots under the enable policy (module docstring).

    Returns dict of root lists: already_enabled (enabled now or
    force-enabled), to_enable, preserved_disabled (known, not
    proposed, disabled — owner intent wins), proposed_new (never
    seen, or proposed in an earlier sync and still not enabled,
    with enable_new off). With no baseline established this is a
    first-run preview: everything not enabled is proposed_new
    regardless of enable_new/allow_reenable, so switches set
    before the first sync cannot bypass the preview."""
    enabled = set(enabled_keys or [])
    known = set(known_keys or [])
    proposed = set(proposed_keys or [])
    plan = {"already_enabled": [], "to_enable": [],
            "preserved_disabled": [], "proposed_new": []}
    for cmd in roots or []:
        key = command_key(cmd)
        if key in enabled or _is_force_enabled(cmd):
            plan["already_enabled"].append(cmd)
        elif not baseline_established:
            # First-run preview, unconditionally.
            plan["proposed_new"].append(cmd)
        elif key in proposed:
            # Only ever proposed, never owner-disabled:
            # allow_reenable must not enable it.
            target = "to_enable" if enable_new else "proposed_new"
            plan[target].append(cmd)
        elif key in known:
            target = "to_enable" if allow_reenable \
                else "preserved_disabled"
            plan[target].append(cmd)
        elif enable_new:
            plan["to_enable"].append(cmd)
        else:
            plan["proposed_new"].append(cmd)
    return plan


def _display_key(key):
    type_value, name = key
    return name if type_value == TYPE_CHAT_INPUT \
        else f"{name} (type {type_value})"


# Public alias for the shell's status rendering.
display_key = _display_key


def outside_published(enabled_keys, selected_roots,
                      outside_roots=None, synced_cmds=None):
    """Sorted display names of commands that are (or will be)
    published globally despite being outside the package filter:
    enabled roots from non-selected packages, plus anything in
    the tree.sync() result that is not a selected root. Filters
    cannot unpublish these (module docstring); they are reported
    so the owner can disable them via Red if unwanted."""
    selected = {command_key(c) for c in selected_roots or []}
    outside = set()
    if outside_roots is not None:
        outside |= set(enabled_keys or []) & \
            {command_key(c) for c in outside_roots}
    if synced_cmds is not None:
        outside |= {command_key(c) for c in synced_cmds} - selected
    return [_display_key(k) for k in sorted(
        outside, key=lambda k: (str(k[0]), k[1]))]


_MISSING = object()


def _jsonable(value):
    """Stable JSON-able form of a definition attribute: enums and
    Permissions-like objects to their value, flag containers
    (contexts/install types) to their bit value, sets sorted,
    dict keys normalized, plain objects to their public state,
    anything else to str. Never id()/repr of objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (set, frozenset, list, tuple)):
        items = [_jsonable(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True)) \
            if isinstance(value, (set, frozenset)) else items
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = getattr(k, "value", k)
            out[str(key)] = _jsonable(v)
        return {k: out[k] for k in sorted(out)}
    inner = getattr(value, "value", _MISSING)
    if isinstance(inner, (bool, int, float, str)):
        return inner
    inner = getattr(value, "_value", _MISSING)
    if isinstance(inner, (bool, int, float, str)):
        return inner
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return _jsonable(payload)
    state = getattr(value, "__dict__", None)
    if isinstance(state, dict) and state:
        return {str(k): _jsonable(v) for k, v in sorted(state.items())
                if not str(k).startswith("_") and not callable(v)}
    return str(value)


def _payload_of(obj):
    """The object's own Discord payload dict, if it exposes one:
    a ``payload`` dict attribute, or ``to_dict()`` /
    ``to_dict(tree)`` (discord.py app commands take the tree;
    None is tried when a tree is required — if that fails, the
    caller falls back to the exhaustive attribute walk)."""
    payload = getattr(obj, "payload", None)
    if isinstance(payload, dict) and payload:
        return payload
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        for args in ((), (None,)):
            try:
                payload = to_dict(*args)
            except Exception:
                continue
            if isinstance(payload, dict) and payload:
                return payload
    return None


# Exhaustive fallback attributes. Presence is what matters: a
# present False/0/None/empty value is hashed as-is, so e.g.
# min_value=0, default_permissions=0, guild_only=False and
# autocomplete=False all differ from the attribute being absent
# or set to another value.
_COMMAND_ATTRS = (
    "guild_only", "contexts", "allowed_contexts", "dm_permission",
    "default_permissions", "default_member_permissions", "nsfw",
    "integration_types", "allowed_installs", "guild_ids",
    "name_localizations", "description_localizations",
)
_OPTION_ATTRS = (
    "autocomplete", "min_value", "max_value", "min_length",
    "max_length", "channel_types", "name_localizations",
    "description_localizations",
    # discord.py Parameter: @app_commands.rename() changes
    # display_name (the name Discord actually publishes) while
    # .name stays the callback parameter name, and root
    # to_dict() needs a real tree, so the fallback walk must
    # hash display/locale names itself or a rename is missed.
    "display_name", "locale_name", "locale_description",
)


def _option_definition(opt):
    """One option/parameter/subcommand-option, recursively: the
    option's own payload when available, else an exhaustive
    attribute walk (name included, so renames hash differently;
    bounds included even when 0)."""
    payload = _payload_of(opt)
    if payload is not None:
        definition = {"name": str(getattr(opt, "name", "")),
                      "payload": _jsonable(payload)}
        # A payload can omit the published (display) name in
        # some framework shapes; hash it explicitly regardless.
        for attr in ("display_name", "locale_name",
                     "locale_description"):
            value = getattr(opt, attr, _MISSING)
            if value is not _MISSING:
                definition[attr] = _jsonable(value)
        return definition
    definition = {
        "name": str(getattr(opt, "name", "")),
        "type": _jsonable(getattr(opt, "type", None)),
        "required": bool(getattr(opt, "required", False)),
        "description": str(getattr(opt, "description", "") or ""),
        "choices": [
            {"name": str(getattr(c, "name", "")),
             "value": _jsonable(getattr(c, "value", None)),
             "locale_name": _jsonable(
                 getattr(c, "locale_name", None)),
             "name_localizations": _jsonable(
                 getattr(c, "name_localizations", None))}
            for c in getattr(opt, "choices", None) or []],
    }
    for attr in _OPTION_ATTRS:
        value = getattr(opt, attr, _MISSING)
        if value is not _MISSING:
            definition[attr] = _jsonable(value)
    sub_options = getattr(opt, "options", None) or []
    if sub_options:
        definition["options"] = [_option_definition(o)
                                 for o in sub_options]
    return definition


def command_definition(cmd):
    """Canonical definition of one root: its full Discord payload
    when the command exposes one (to_dict()/payload — options,
    subcommands, permissions, contexts and all), else name, type,
    description and an exhaustive attribute walk with
    options/subcommands recursively. Declared order of options
    and subcommands is preserved (it is part of the Discord
    payload); everything else is normalized so the hash is
    stable across restarts."""
    definition = {
        "name": str(getattr(cmd, "name", "")),
        "type": _type_key(cmd),
    }
    # Payload *and* attribute walk, never either/or: a root
    # app command's to_dict() needs a real tree (so no payload
    # is available here), while a subcommand payload can omit
    # display/locale names the walk catches. Hashing both
    # means an option rename is detected in every shape.
    payload = _payload_of(cmd)
    if payload is not None:
        definition["payload"] = _jsonable(payload)
    for attr in ("display_name", "locale_name",
                 "locale_description"):
        value = getattr(cmd, attr, _MISSING)
        if value is not _MISSING:
            definition[attr] = _jsonable(value)
    definition["description"] = str(
        getattr(cmd, "description", "") or "")
    if _is_force_enabled(cmd):
        definition["force_enable"] = True
    for attr in _COMMAND_ATTRS:
        value = getattr(cmd, attr, _MISSING)
        if value is not _MISSING:
            definition[attr] = _jsonable(value)
    children = getattr(cmd, "commands", None) or []
    if children:
        definition["commands"] = [command_definition(c)
                                  for c in children]
    options = getattr(cmd, "parameters", None)
    if options is None:
        options = getattr(cmd, "options", None) or []
    if options:
        definition["options"] = [_option_definition(o)
                                 for o in options]
    return definition


def definitions_hash(roots):
    """Short hash of the selected roots' definitions. Root order
    is sorted away (cog load order must not churn the stamp);
    any payload/definition change changes the hash."""
    definitions = sorted(
        (command_definition(c) for c in roots or []),
        key=lambda d: (str(d["type"]), d["name"]))
    payload = json.dumps(definitions, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


async def enabled_keys(bot):
    """Currently-enabled (type, name) keys: Red's public listing
    when available, else the (refreshed) tree contents."""
    listing = getattr(bot, "list_enabled_app_commands", None)
    if callable(listing):
        return enabled_keys_from_listing(await listing())
    get_tree = getattr(bot.tree, "get_commands", None)
    if callable(get_tree):
        return {command_key(c) for c in get_tree() or []}
    return set()


# --- structured, sanitized error records -----------------------
#
# Raw exception text can carry filesystem paths, URLs, tokens,
# guild/user IDs and other environment detail. Persisted error
# records therefore store only: timestamp, phase, error class,
# a sanitized one-line message, rollback outcome (command names
# + error classes only) and journal phase. Retention: the shell
# keeps the most recent ERROR_HISTORY_LIMIT records; older ones
# are dropped. Nothing here is end-user data.
ERROR_HISTORY_LIMIT = 5

_SANITIZE_PATTERNS = (
    # Private-key blocks and well-known credential shapes first,
    # before generic patterns can leave recognizable fragments.
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                re.DOTALL), "(redacted)"),
    # JWTs and dotted token shapes (Discord tokens are three
    # dot-separated fragments; the short middle fragment must
    # not survive on its own).
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]{4,}){1,2}\b"),
     "(redacted)"),
    (re.compile(r"\b[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{16,}\b"),
     "(redacted)"),
    # Provider-prefixed keys.
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"
                r"|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[A-Za-z0-9_\-]{20,}"
                r"|sk-[A-Za-z0-9_\-]{16,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16})\b"),
     "(redacted)"),
    # Authorization schemes and webhook URLs (the path itself is
    # the credential), with or without a scheme.
    (re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._\-+/=]{8,}"),
     "(redacted)"),
    (re.compile(r"(?i)\b(?:[\w\-]+\.)?(?:discord(?:app)?\.com|discord\.gg)"
                r"/api/(?:v\d+/)?webhooks/\S+"), "(url)"),
    # URLs and connection strings (may carry tokens/passwords).
    (re.compile(r"\b[a-z][a-z0-9+\-]*://\S+", re.IGNORECASE), "(url)"),
    (re.compile(r"(?i)\bwww\.[^\s'\"]+"), "(url)"),
    # key=value / key: value secrets, quoted or bare. The value
    # may be quoted and contain spaces; consume the whole quote.
    (re.compile(r"(?i)\b(token|password|passwd|pwd|secret|api[_-]?key|"
                r"access[_-]?token|refresh[_-]?token|client[_-]?secret|"
                r"private[_-]?key|authorization|cookie|session|credential)"
                r"\s*[:=]\s*(?:'[^']*'|\"[^\"]*\"|\S+)"),
     r"\1=(redacted)"),
    # Paths: Windows, UNC, home-relative, and POSIX. Any
    # multi-segment absolute path is environment detail.
    (re.compile(r"[A-Za-z]:\\[^\s'\"]+"), "(path)"),
    (re.compile(r"\\\\[^\s'\"]+"), "(path)"),
    (re.compile(r"(?<![\w])~[/\\][^\s'\"]*"), "(path)"),
    (re.compile(r"(?<![\w])/(?:[\w.\-]+/)+[\w.\-]*"), "(path)"),
    # Quoted strings: exception messages quote names, values and
    # fragments (guild/channel/user names, partial secrets).
    # The quotes' contents are never needed to act on the error.
    (re.compile(r"(?<![\w])'[^'\n]{2,}?'(?![\w])"), "'(redacted)'"),
    (re.compile(r'(?<![\w])\"[^\"\n]{2,}?\"(?![\w])'),
     '"(redacted)"'),
    # Email addresses and IPv4 addresses.
    (re.compile(r"[\w.+-]+@[\w\-]+\.[\w.]+"), "(email)"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "(ip)"),
    # Discord mentions and long digit strings (snowflakes, IDs).
    (re.compile(r"<@[!&]?\d+>|<#\d+>"), "(mention)"),
    (re.compile(r"\b\d{6,}\b"), "(id)"),
    # Long hex / base64 / opaque token-like strings, and shorter
    # mixed alphanumeric fragments that look like key material
    # (letters+digits, at least 12 chars, not a plain word).
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "(redacted)"),
    (re.compile(r"\b[A-Za-z0-9+/]{24,}={1,2}\b"), "(redacted)"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "(redacted)"),
    (re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])"
                r"[A-Za-z0-9_\-]{12,}\b"), "(redacted)"),
    (re.compile(r"\b(?=[A-Za-z0-9_\-]*[A-Z])(?=[A-Za-z0-9_\-]*[a-z])"
                r"[A-Za-z0-9_\-]{20,}\b"), "(redacted)"),
)


def sanitize_error_text(text, limit=300):
    """One-line, environment-free form of an error message."""
    out = " ".join(str(text or "").split())
    for pattern, replacement in _SANITIZE_PATTERNS:
        out = pattern.sub(replacement, out)
    if len(out) > limit:
        out = out[:limit - 1].rstrip() + "…"
    return out


def make_error_record(exc, *, phase, at, rollback="",
                      journal_phase="", invalidate_stamp=False):
    """Structured error record safe to persist (see above).

    ``invalidate_stamp`` marks a failure after the success
    record save was attempted: the stored stamp may describe a
    sync that was then rolled back, so the shell must restore
    the pre-sync stamp/baseline instead of preserving it."""
    return {
        "at": at,
        "phase": str(phase or "sync"),
        "error_type": type(exc).__name__,
        "message": sanitize_error_text(exc),
        "rollback": sanitize_error_text(rollback, limit=400),
        "journal_phase": str(journal_phase or ""),
        "invalidate_stamp": bool(invalidate_stamp),
    }


def format_error_record(record):
    """Short owner-facing line for a structured error record."""
    if not record:
        return ""
    if isinstance(record, str):
        return sanitize_error_text(record)
    text = (f"{record.get('error_type', 'Error')}: "
            f"{record.get('message', '')} "
            f"(phase: {record.get('phase', 'sync')})")
    if record.get("rollback"):
        text += f" Rollback: {record['rollback']}."
    if record.get("journal_phase"):
        text += f" Journal: {record['journal_phase']}."
    return sanitize_error_text(text, limit=600)


# --- sync journal / reconciliation ------------------------------
#
# A sync mutates three places that cannot transact together:
# Red's enabled-command config, Discord's published global
# command set (tree.sync bulk-overwrites it), and AutoSync's
# own record. The journal is persisted *before* mutating and
# updated at each phase, so a failure or cancellation at any
# point leaves enough state to reconcile local and remote on
# the next sync/status instead of silently diverging:
#
#   prepared        journal written, enables may have applied,
#                   publication not confirmed
#   published       tree.sync() succeeded, record not yet saved
#   needs_reconcile rollback/repair could not finish; the next
#                   sync must reconcile before doing new work
#
# Reconciliation disables anything the journaled sync newly
# enabled (not in enabled_before) and re-syncs, republishing
# the pre-sync set, then clears the journal. A journal with no
# newly-enabled commands needs no remote repair: the next
# ordinary sync republishes current definitions.

JOURNAL_PHASES = ("prepared", "published", "needs_reconcile")


def make_journal(*, phase, stamp, enabled_before, to_enable,
                 expected, at):
    return {
        "phase": phase,
        "stamp": str(stamp or ""),
        "enabled_before": sorted(
            key_to_str(k) for k in enabled_before or []),
        "to_enable": sorted(
            key_to_str(command_key(c)) for c in to_enable or []),
        "expected": sorted(
            key_to_str(command_key(c)) for c in expected or []),
        "at": at,
    }


def journal_pending(journal):
    return bool(journal) and isinstance(journal, dict) \
        and journal.get("phase") in JOURNAL_PHASES


def journal_summary(journal):
    if not journal_pending(journal):
        return "none"
    return (
        f"{journal.get('phase')} (stamp "
        f"{sanitize_error_text(journal.get('stamp', ''), 120)}, "
        f"{len(journal.get('to_enable') or [])} newly enabled "
        "command(s) to reconcile; next sync reconciles first)")


async def _set_app_command(bot, method_name, cmd):
    """bot.enable_app_command/disable_app_command with the
    command's own type enum passed through untouched (Red
    compares by identity; context menus must not be treated as
    chat_input). No type attr: Red's default is chat_input."""
    method = getattr(bot, method_name)
    cmd_type = getattr(cmd, "type", None)
    if cmd_type is None:
        await method(cmd.name)
    else:
        await method(cmd.name, cmd_type)


async def _rollback_detailed(bot, attempted, enabled_before):
    """Disable commands this sync enabled (attempted and not
    enabled in the pre-sync snapshot), newest first. Returns
    (report, disabled_keys, failed_keys); never raises. The
    report carries command names and error classes only —
    never raw exception text."""
    candidates = []
    seen = set()
    for cmd in reversed(attempted or []):
        key = command_key(cmd)
        if key not in enabled_before and key not in seen:
            seen.add(key)
            candidates.append(cmd)
    if not candidates:
        return ("nothing to roll back (no commands were newly "
                "enabled)", [], [])
    names = [c.name for c in candidates]
    if not callable(getattr(bot, "disable_app_command", None)):
        return ("rollback unavailable (bot has no "
                "disable_app_command); newly enabled command(s) "
                "remain enabled: " + ", ".join(names),
                [], [command_key(c) for c in candidates])
    disabled, failed = [], []
    disabled_keys, failed_keys = [], []
    for cmd in candidates:
        try:
            await _set_app_command(bot, "disable_app_command", cmd)
            disabled.append(cmd.name)
            disabled_keys.append(command_key(cmd))
        except Exception as exc:
            failed.append(f"{cmd.name} ({type(exc).__name__})")
            failed_keys.append(command_key(cmd))
    if disabled:
        red_check = getattr(bot.tree, "red_check_enabled", None)
        if callable(red_check):
            try:
                await red_check()
            except Exception:
                pass
    report = []
    if disabled:
        report.append("disabled newly enabled command(s): "
                      + ", ".join(disabled))
    if failed:
        report.append("FAILED to disable: " + ", ".join(failed))
    return "; ".join(report), disabled_keys, failed_keys


async def _rollback(bot, attempted, enabled_before):
    report, _disabled, _failed = await _rollback_detailed(
        bot, attempted, enabled_before)
    return report


async def _call_save_failure(save_failure, message, record):
    """save_failure(message, record) with one-arg fallback."""
    if save_failure is None:
        return None
    try:
        await save_failure(message, record)
    except TypeError:
        await save_failure(message)
    return None


async def _save_journal(save_journal, journal):
    if save_journal is not None:
        await save_journal(journal)


async def remote_command_keys(bot):
    """(type, name) keys Discord currently has published
    globally, via tree.fetch_commands(). Returns None when the
    tree exposes no fetch (older/framework fakes: the guard
    then covers config-known commands only). Raises when fetch
    exists but fails — callers fail closed, because a sync
    whose remote set is unknown may silently delete commands
    that exist only on Discord (another instance, a deleted
    cog, a manual registration)."""
    fetch = getattr(getattr(bot, "tree", None),
                    "fetch_commands", None)
    if not callable(fetch):
        return None
    return {command_key(c) for c in await fetch() or []}


def remote_only_keys(remote_keys, tree_cmds, known_roots=()):
    """Published-on-Discord keys a global sync would remove:
    present remotely, absent from the tree that sync publishes,
    and not a loaded cog's root. A loaded-but-disabled root is
    excluded — removing it is the owner's intended disable.
    A Discord-only command has no local root at all, which is
    exactly the case the config-based guard cannot see."""
    if remote_keys is None:
        return []
    known = {command_key(c) for c in tree_cmds or []}
    known |= {command_key(c) for c in known_roots or []}
    return sorted(set(remote_keys) - known,
                  key=lambda k: (str(k[0]), k[1]))


async def _global_removal_risks(bot, tree_cmds, known_roots=()):
    """(config_risk, remote_risk, remote_error_name, remote).

    config_risk: enabled-in-config absent from tree.
    remote_risk: Discord-only commands sync would remove.
    remote_error_name: fetch_commands exists but failed, so
    the remote set is unknown (fail closed unless opted in).
    remote: the fetched remote key set (None when the tree
    exposes no fetch or the fetch failed), for exact
    remote-minus-outgoing removal computation."""
    config_risk = _removal_risk(await enabled_keys(bot), tree_cmds)
    try:
        remote = await remote_command_keys(bot)
    except Exception as exc:
        return config_risk, [], type(exc).__name__, None
    return config_risk, remote_only_keys(
        remote, tree_cmds, known_roots), None, remote


def _removal_risk(enabled_config, tree_cmds):
    """Enabled-in-config keys absent from the tree: a global
    tree.sync() bulk-overwrite would remove them from Discord.
    That is how an unloaded cog's commands vanish globally;
    AutoSync refuses unless the owner opted in."""
    tree_keys = {command_key(c) for c in tree_cmds or []}
    return sorted(set(enabled_config or []) - tree_keys,
                  key=lambda k: (str(k[0]), k[1]))


async def _reconcile_journal(bot, journal, *, save_journal,
                             allow_global_removal=False,
                             app_command_types=None,
                             known_roots=()):
    """Repair a journaled sync before new work. Returns a
    report string; raises (journal kept as needs_reconcile)
    when repair cannot complete."""
    enabled_before = {key_from_str(k) for k in
                      journal.get("enabled_before") or []}
    to_enable_keys = [key_from_str(k) for k in
                      journal.get("to_enable") or []]
    newly = [k for k in to_enable_keys if k not in enabled_before]
    red_check = getattr(bot.tree, "red_check_enabled", None)
    if callable(red_check):
        await red_check()
    currently = await enabled_keys(bot)
    still_enabled = [k for k in newly if k in currently]
    if not still_enabled and journal.get("phase") == "prepared":
        # Nothing this sync enabled is enabled now and
        # publication was never confirmed: nothing to repair
        # remotely; the ordinary sync below republishes.
        await _save_journal(save_journal, None)
        return "journal cleared (nothing to reconcile)"
    # Disable journal-newly-enabled commands still enabled.
    class _Stub:
        # Red compares command_type by identity against the
        # real enum, so resolve the journaled type int through
        # the shell-supplied mapping; chat_input with no mapping
        # omits the argument (Red's default). An unresolvable
        # context-menu type fails the disable, which keeps the
        # journal instead of guessing.
        def __init__(self, key):
            type_value, self.name = key
            resolved = (app_command_types or {}).get(type_value)
            if resolved is not None:
                self.type = resolved
            elif type_value != TYPE_CHAT_INPUT:
                self.type = type_value
    attempted = [_Stub(k) for k in still_enabled]
    # _rollback disables attempted not in enabled_before; pass
    # empty enabled_before since still_enabled is pre-filtered.
    report, _disabled, failed = await _rollback_detailed(
        bot, attempted, set())
    if failed:
        journal = dict(journal, phase="needs_reconcile")
        await _save_journal(save_journal, journal)
        raise RuntimeError(
            "reconciliation could not disable: "
            + ", ".join(_display_key(k) for k in failed)
            + "; journal kept for next sync")
    if callable(red_check):
        await red_check()
    # Republish the reconciled set so Discord matches local
    # enabled config again — unless that sync itself would
    # remove other commands: enabled-in-config missing from
    # the tree, or Discord-only commands with no local root.
    # An unknown remote set (fetch failed) also blocks repair.
    get_tree = getattr(bot.tree, "get_commands", None)
    if callable(get_tree) and not allow_global_removal:
        journal_roots = [_Stub(k) for k in to_enable_keys]
        config_risk, remote_risk, remote_error, _remote = \
            await _global_removal_risks(
                bot, get_tree(),
                list(known_roots or []) + journal_roots)
        risk = sorted(set(config_risk) | set(remote_risk),
                      key=lambda k: (str(k[0]), k[1]))
        if risk or remote_error:
            journal = dict(journal, phase="needs_reconcile")
            await _save_journal(save_journal, journal)
            detail = ""
            if risk:
                detail += ("would remove command(s) missing "
                           "from the tree or existing only on "
                           "Discord: " + ", ".join(
                               _display_key(k) for k in risk))
            if remote_error:
                detail += (("; " if detail else "")
                           + "could not fetch Discord's "
                           "published commands ("
                           + remote_error + ")")
            raise RuntimeError(
                "reconciliation sync " + detail
                + "; load their cog(s) or set "
                "allow_global_removal true; journal kept")
    await bot.tree.sync()
    await _save_journal(save_journal, None)
    return f"reconciled journaled sync ({report}); republished"


class RemovalPreviewRequired(RuntimeError):
    """First-run removal preview: the sync was refused before
    any write because publishing would remove the exact
    ``removals`` set (remote minus outgoing) and the owner has
    not confirmed. ``removals`` is a tuple of (type, name) keys,
    or None when the remote set could not be fetched and the
    removal set is therefore unknown. Raised only before the
    journal/enable/publish writes when ``before_write`` is true;
    the shell must not record it as a sync failure (that would
    itself be a write) — status re-derives the preview live."""

    def __init__(self, message, removals=(), before_write=True):
        super().__init__(message)
        self.removals = None if removals is None \
            else tuple(removals)
        self.before_write = bool(before_write)


def removal_keys(remote_keys, outgoing_keys):
    """Exact set a global sync would remove: published on
    Discord (remote) minus what the sync will publish
    (outgoing), sorted by (type, name). Type is part of the
    identity: a chat-input ``demo`` and a user ``demo`` are
    different commands and never cover for each other."""
    if remote_keys is None:
        return []
    return sorted(set(remote_keys) - set(outgoing_keys or []),
                  key=lambda k: (str(k[0]), k[1]))


def _removal_preview_message(removals, remote_error=None, prefix='!'):
    if removals is None:
        return (
            "First-run removal preview: could not fetch "
            "Discord's published commands ("
            + str(remote_error or "unknown error")
            + "), so what the first sync would remove is "
            "unknown. Nothing was written. Retry when Discord "
            f"is reachable, check `{prefix}autosync status`, or "
            "confirm removals with "
            f"`{prefix}autosync set allow_global_removal true` then "
            f"`{prefix}autosync now`.")
    names = ", ".join(_display_key(k) for k in removals)
    return (
        f"First-run removal preview: publishing now would "
        f"remove {len(removals)} command(s) from Discord "
        f"(exact remote-minus-outgoing set): {names}. With no "
        "local baseline, a loaded-but-disabled command cannot "
        "be told apart from a missing enablement record, so "
        "nothing was written. Enable the command(s) via Red's "
        "slash settings to keep them, remove them from "
        "Discord yourself, or confirm the removal with "
        f"`{prefix}autosync set allow_global_removal true` then "
        f"`{prefix}autosync now`. `{prefix}autosync status` shows the "
        "full paginated preview.")


async def execute_sync(*, bot, cogs_by_package, stamp, save_record,
                       known_keys=(), proposed_keys=(),
                       outside_roots=(), save_failure=None,
                       enable_new=False, allow_reenable=False,
                       baseline_established=True,
                       save_journal=None, pending_journal=None,
                       allow_global_removal=False, clock=time.time,
                       app_command_types=None, record_stamp="",
                       read_record=None, prefix='!'):
    """Plan under the enable policy, enable what the policy
    allows, verify, publish, and only then persist.

    Safety/journal model (see journal helpers above): a journal
    is persisted before any mutation and advanced to
    "published" after tree.sync() succeeds; the success record
    clears it. Any failure or cancellation — enable error,
    verification miss, sync error, record-save error after
    publication, task cancellation — rolls back newly enabled
    commands and, when publication happened or is unknown,
    re-syncs so Discord's global set matches local enabled
    config again. If repair cannot finish, the journal stays
    as needs_reconcile and the next sync reconciles before new
    work. A pending journal from an earlier crash is likewise
    reconciled first.

    Unintended global removal guard: tree.sync() bulk-
    overwrites Discord's global commands with the tree's
    contents, so an enabled-in-config command whose cog is not
    loaded (absent from the tree) would be removed globally —
    and so would a command that exists only on Discord (no
    local config entry, no loaded root: another instance, a
    deleted cog), which is why the guard also fetches
    Discord's published set and compares it. AutoSync refuses
    such a sync (listing the commands), and refuses when the
    published set cannot be fetched, unless
    allow_global_removal is set by the owner. A loaded but
    disabled root is not protected once a baseline exists:
    removing it is the owner's intended disable. On the first
    run (no baseline) that inference is unsafe — fresh config
    looks exactly like an intentional disable — so before the
    first write the exact remote-minus-outgoing set is
    previewed and the sync refuses (RemovalPreviewRequired,
    nothing written, no failure recorded) until the owner
    confirms with allow_global_removal or makes the set empty.
    An unfetchable remote set on the first run refuses the
    same way: the removal set is unknown, not empty.

    Stamp consistency / commit boundary: save_record must
    persist the success record and clear the journal in one
    atomic write (the cog shell does), and nothing is awaited
    after it — there is no post-commit cleanup write for a
    cancellation to land in. Once save_record has returned,
    the sync is committed: any later cancellation/exception
    propagates with no rollback and no failure record, so the
    stamp always matches the published/enabled state. If
    save_record itself raises or is cancelled, its outcome is
    ambiguous (it may have persisted first): when read_record
    is supplied, the durable record is re-read (shielded)
    before deciding. A durable record matching the saved
    stamp/result/known/proposed with no pending journal is a
    verified commit and stands (cancellation then propagates;
    an ordinary error returns the committed result). Anything
    else — including an unreadable durable record — rolls
    back, and the error record carries invalidate_stamp so
    the shell restores the pre-sync stamp/baseline: a
    rolled-back sync can never leave a stamp claiming it
    succeeded. A
    leftover "published" journal whose stamp matches
    record_stamp is that recorded success with cleanup
    outstanding: it is cleared, not rolled back, and the sync
    below re-verifies. A "needs_reconcile" journal matching
    record_stamp means rollback already happened under a saved
    stamp, so its newly enabled commands are force-re-enabled
    by the sync below instead of being read as owner-disabled.

    Errors are recorded as structured, sanitized records via
    save_failure(message, record); message is the formatted
    sanitized line. save_record is awaited exactly once, after
    verification and publication."""
    attempted = []
    enabled_before = set()
    phase = "plan"
    journal = None
    published = False
    publish_unknown = False
    record_save_attempted = False
    record_saved = False
    remote_removed = []
    first_run_removed = []
    force_enable_keys = set()
    roots = []
    # Commit payload, filled in before save_record is awaited
    # so an ambiguous outcome can be verified against the
    # durable record re-read in the cleanup path.
    commit = {}
    try:
        roots = enumerate_app_roots(flatten_cogs(cogs_by_package))
        if journal_pending(pending_journal):
            phase = "reconcile"
            if pending_journal.get("phase") == "published" \
                    and record_stamp \
                    and pending_journal.get("stamp") == record_stamp:
                # Recorded success, journal cleanup outstanding
                # (see docstring): clear, never roll back; the
                # sync below re-verifies the published set.
                await _save_journal(save_journal, None)
            else:
                if pending_journal.get("phase") == \
                        "needs_reconcile" and record_stamp \
                        and pending_journal.get("stamp") == \
                        record_stamp:
                    force_enable_keys = {
                        key_from_str(k) for k in
                        pending_journal.get("to_enable") or []
                    } - {key_from_str(k) for k in
                         pending_journal.get("enabled_before")
                         or []}
                await _reconcile_journal(
                    bot, pending_journal, save_journal=save_journal,
                    allow_global_removal=allow_global_removal,
                    app_command_types=app_command_types,
                    known_roots=list(roots)
                    + list(outside_roots or []))
        if cogs_by_package and not roots:
            raise RuntimeError(
                "no app-command roots enumerated from loaded cogs "
                f"({', '.join(sorted(cogs_by_package))}); refusing "
                "to stamp a sync that enabled nothing")
        red_check = getattr(bot.tree, "red_check_enabled", None)
        if callable(red_check):
            await red_check()
        enabled_before = await enabled_keys(bot)
        plan = plan_enable(
            roots, enabled_before, known_keys,
            enable_new=enable_new, allow_reenable=allow_reenable,
            baseline_established=baseline_established,
            proposed_keys=proposed_keys)
        if force_enable_keys:
            # Rolled back under a saved stamp (see docstring):
            # these read as known-but-disabled in the baseline,
            # but the owner never disabled them — this sync
            # must re-enable them to make the stamp true.
            for bucket in ("preserved_disabled", "proposed_new"):
                moved = [c for c in plan[bucket]
                         if command_key(c) in force_enable_keys]
                plan[bucket] = [c for c in plan[bucket]
                                if c not in moved]
                plan["to_enable"].extend(moved)
        expected = plan["already_enabled"] + plan["to_enable"]
        if not baseline_established:
            # Fresh config: preview the exact removal set and
            # require confirmation BEFORE the first write
            # (journal/enable/publish/record). Outgoing is what
            # publishing will contain: current tree contents
            # (outside-filter enabled commands included) plus
            # the expected set. Without a tree listing, fall
            # back to enabled config + expected. A tree with
            # no fetch_commands cannot preview (remote is
            # None); discord.py always exposes the fetch.
            phase = "removal_preview"
            get_tree_pre = getattr(bot.tree, "get_commands", None)
            if callable(get_tree_pre):
                outgoing = {command_key(c)
                            for c in get_tree_pre() or []}
            else:
                outgoing = set(enabled_before)
            outgoing |= {command_key(c) for c in expected}
            try:
                remote_pre = await remote_command_keys(bot)
            except Exception as fetch_exc:
                if not allow_global_removal:
                    raise RemovalPreviewRequired(
                        _removal_preview_message(
                            None, type(fetch_exc).__name__, prefix),
                        removals=None, before_write=True)
                remote_pre = None
            if remote_pre is not None:
                removals = removal_keys(remote_pre, outgoing)
                if removals and not allow_global_removal:
                    raise RemovalPreviewRequired(
                        _removal_preview_message(removals, prefix=prefix),
                        removals=removals, before_write=True)
                if removals:
                    # Confirmed: the result warns with the
                    # exact set that was removed.
                    first_run_removed = [_display_key(k)
                                         for k in removals]
        # Journal before mutating anything.
        phase = "journal"
        journal = make_journal(
            phase="prepared", stamp=stamp,
            enabled_before=enabled_before,
            to_enable=plan["to_enable"], expected=expected,
            at=clock())
        await _save_journal(save_journal, journal)
        phase = "enable"
        for cmd in plan["to_enable"]:
            attempted.append(cmd)
            await _set_app_command(bot, "enable_app_command", cmd)
        if callable(red_check):
            await red_check()
        phase = "verify"
        get_tree = getattr(bot.tree, "get_commands", None)
        tree_cmds = get_tree() if callable(get_tree) else None
        if tree_cmds is not None:
            missing = missing_commands(expected, tree_cmds)
            if missing:
                raise RuntimeError(
                    "enabled tree is missing expected command(s): "
                    + ", ".join(f"{name} (type {t})"
                                for t, name in missing))
            config_risk, remote_risk, remote_error, remote_now = \
                await _global_removal_risks(
                    bot, tree_cmds,
                    list(roots) + list(outside_roots or []))
            if remote_risk:
                remote_removed = [_display_key(k)
                                  for k in remote_risk]
            if not baseline_established and remote_now is not None:
                # Re-check the exact removal set against the
                # actual outgoing tree: the remote set may
                # have changed since the pre-write preview.
                removals_now = removal_keys(
                    remote_now,
                    {command_key(c) for c in tree_cmds})
                if removals_now and not allow_global_removal:
                    raise RemovalPreviewRequired(
                        _removal_preview_message(removals_now, prefix=prefix),
                        removals=removals_now,
                        before_write=False)
                if removals_now:
                    first_run_removed = [_display_key(k)
                                         for k in removals_now]
            if not allow_global_removal and (
                    config_risk or remote_risk or remote_error):
                parts = []
                if config_risk:
                    parts.append(
                        "enabled command(s) missing from the "
                        "tree would be removed from Discord: "
                        + ", ".join(_display_key(k)
                                    for k in config_risk))
                if remote_risk:
                    parts.append(
                        "command(s) existing only on Discord "
                        "would be removed: "
                        + ", ".join(remote_removed))
                if remote_error:
                    parts.append(
                        "could not fetch Discord's published "
                        "commands (" + remote_error + "), so "
                        "removal cannot be ruled out")
                raise RuntimeError(
                    "refusing global sync: " + "; ".join(parts)
                    + ". Load their cog(s), disable them via "
                    "Red's slash settings, or set "
                    "allow_global_removal true.")
        phase = "publish"
        publish_unknown = True
        synced = await bot.tree.sync()
        published = True
        publish_unknown = False
        journal = dict(journal, phase="published")
        await _save_journal(save_journal, journal)
        phase = "verify_published"
        missing = missing_commands(expected, synced)
        if missing:
            raise RuntimeError(
                "tree.sync() result is missing expected "
                "command(s): "
                + ", ".join(f"{name} (type {t})"
                            for t, name in missing))
        proposed = [c.name for c in plan["proposed_new"]]
        preview_opt_in = bool(
            not baseline_established and proposed
            and (enable_new or allow_reenable))
        result = format_sync_result(
            stamp=stamp, enabled=len(expected),
            newly_enabled=len(plan["to_enable"]),
            synced=len(synced),
            cogs=sorted(cogs_by_package),
            preserved=[c.name for c in plan["preserved_disabled"]],
            proposed=proposed,
            outside_published=outside_published(
                enabled_before, roots, outside_roots, synced),
            # The exact first-run set is a superset of the
            # Discord-only subset; warn once, with the exact set.
            remote_removed=remote_removed
            if allow_global_removal and not first_run_removed
            else (),
            first_run_removed=first_run_removed
            if allow_global_removal else (),
            first_run=not baseline_established,
            preview_opt_in=preview_opt_in, prefix=prefix)
        known = sorted({key_to_str(k) for k in known_keys or []}
                       | {key_to_str(command_key(c)) for c in roots})
        proposed_strs = sorted(
            key_to_str(command_key(c))
            for c in plan["proposed_new"])
        saved_stamp = stamp + PREVIEW_STAMP_SUFFIX \
            if preview_opt_in else stamp
        phase = "save_record"
        commit.update(stamp=saved_stamp, result=result,
                      known=list(known),
                      proposed=list(proposed_strs))
        record_save_attempted = True
        await save_record(saved_stamp, result, known, proposed_strs)
        record_saved = True
        # Committed. save_record persisted the record and
        # cleared the journal in one atomic write (contract
        # above); deliberately nothing is awaited after this
        # point, so no cancellation can land in a post-commit
        # cleanup write and trigger a rollback of a recorded
        # success (A5).
        return result
    except BaseException as exc:
        if record_saved:
            # Once committed, propagate exactly as raised —
            # cancellation included — with no rollback and no
            # failure record. The stamp matches the published
            # and enabled state; reversing either would make
            # it false.
            raise
        if isinstance(exc, RemovalPreviewRequired) \
                and exc.before_write and journal is None \
                and not attempted:
            # Read-only preview refusal: no journal, enable,
            # publish or failure-record write has happened or
            # may happen. Status re-derives the preview live.
            raise
        cancelled = isinstance(exc, asyncio.CancelledError)
        # Cleanup must run even when this task was cancelled:
        # shield it, or every await below re-raises instantly
        # and local/remote state is left diverged.
        async def _cleanup():
            # Ambiguous commit: save_record raised/was
            # cancelled but may have persisted first. Re-read
            # the durable record (this cleanup is shielded, so
            # the read runs even under cancellation) before
            # deciding between commit-stands and rollback. A
            # verified commit is never rolled back (A5).
            commit_note = ""
            if record_save_attempted and not record_saved \
                    and read_record is not None and commit:
                try:
                    durable = await read_record()
                except Exception as read_exc:
                    commit_note = (
                        "commit state unknown (durable re-read "
                        f"failed: {type(read_exc).__name__}); ")
                else:
                    if isinstance(durable, dict) \
                            and durable.get("stamp") == \
                            commit["stamp"] \
                            and durable.get("result") == \
                            commit["result"] \
                            and list(durable.get("known") or []) \
                            == commit["known"] \
                            and list(durable.get("proposed")
                                     or []) == commit["proposed"] \
                            and not journal_pending(
                                durable.get("journal")):
                        return "committed", commit["result"]
                    commit_note = (
                        "durable re-read shows the success "
                        "record did not commit; ")
            report, _disabled, failed = await _rollback_detailed(
                bot, attempted, enabled_before)
            if commit_note:
                report = commit_note + report
            journal_phase = ""
            needs_reconcile = bool(failed)
            if published or publish_unknown:
                # Discord may hold the new set while local
                # config was just rolled back: republish the
                # reconciled set so they agree again.
                try:
                    red_check = getattr(
                        bot.tree, "red_check_enabled", None)
                    if callable(red_check):
                        await red_check()
                    get_tree = getattr(
                        bot.tree, "get_commands", None)
                    if callable(get_tree) \
                            and not allow_global_removal:
                        config_risk, remote_risk, remote_error, \
                            _remote = await _global_removal_risks(
                                bot, get_tree(),
                                list(roots)
                                + list(outside_roots or []))
                        # Commands we just disabled are no
                        # longer enabled and are loaded roots,
                        # so risk here is other commands a
                        # repair sync would remove, Discord-only
                        # ones included; unknown remote blocks.
                        risk = sorted(
                            set(config_risk) | set(remote_risk),
                            key=lambda k: (str(k[0]), k[1]))
                        if risk or remote_error:
                            raise RuntimeError(
                                "repair sync would remove: "
                                + ", ".join(
                                    _display_key(k) for k in risk)
                                + (" (remote fetch failed: "
                                   + remote_error + ")"
                                   if remote_error else ""))
                    await bot.tree.sync()
                    report += ("; republished reconciled set "
                               "to Discord")
                except Exception as repair_exc:
                    needs_reconcile = True
                    report += (
                        "; FAILED to republish reconciled set "
                        f"({type(repair_exc).__name__})")
            # A failure after the success-record save was
            # attempted may have persisted that record before
            # raising; rollback then invalidates the stamp, or
            # the next startup would claim this rolled-back
            # sync already succeeded.
            invalidate = record_save_attempted and not record_saved
            journal_phase = "needs_reconcile" \
                if needs_reconcile else ""
            record = make_error_record(
                exc, phase=phase, at=clock(), rollback=report,
                journal_phase=journal_phase,
                invalidate_stamp=invalidate)
            message = format_error_record(record)
            if isinstance(exc, RemovalPreviewRequired):
                # The exact removal set is the point of the
                # preview; the sanitized one-line record would
                # truncate it. Command names/types only.
                message = str(exc)
            # Record the failure (and stamp invalidation)
            # BEFORE clearing the journal: if this write fails,
            # the journal must survive to force reconciliation
            # instead of leaving a false stamp unchallenged.
            failure_saved = save_failure is None
            try:
                await _call_save_failure(
                    save_failure, message, record)
                failure_saved = True
            except Exception as save_exc:
                message += (
                    " (Also failed to record the error: "
                    f"{type(save_exc).__name__}.)")
            if not failure_saved:
                needs_reconcile = True
            if journal is not None:
                if needs_reconcile:
                    await _save_journal(
                        save_journal,
                        dict(journal, phase="needs_reconcile"))
                else:
                    await _save_journal(save_journal, None)
            elif needs_reconcile and save_journal is not None:
                await _save_journal(save_journal, make_journal(
                    phase="needs_reconcile", stamp=stamp,
                    enabled_before=enabled_before,
                    to_enable=attempted, expected=attempted,
                    at=clock()))
            return "failed", message
        # Shielded cleanup runs to completion even if this
        # task is cancelled again while waiting: abandoning
        # reconciliation mid-repair is exactly the divergence
        # the journal exists to prevent. Repeated cancellation
        # is remembered and propagates once cleanup finishes.
        cleanup_task = asyncio.ensure_future(_cleanup())
        while True:
            try:
                outcome, message = await asyncio.shield(
                    cleanup_task)
                break
            except asyncio.CancelledError:
                if cleanup_task.done():
                    # Cleanup itself was cancelled/failed.
                    if cancelled:
                        raise
                    raise RuntimeError(
                        f"{type(exc).__name__}: "
                        f"{sanitize_error_text(exc)} "
                        "(cleanup also failed; journal retained "
                        "for reconciliation)") from exc
                cancelled = True
                continue
            except BaseException:
                # Cleanup itself failed; the journal (if
                # persisted) still drives next-sync reconcile.
                if cancelled:
                    raise
                raise RuntimeError(
                    f"{type(exc).__name__}: "
                    f"{sanitize_error_text(exc)} "
                    "(cleanup also failed; journal retained for "
                    "reconciliation)") from exc
        if outcome == "committed":
            # Verified commit stands. Cancellation still
            # propagates; an ordinary post-persist error
            # returns the committed result instead of
            # reporting a failure that did not happen.
            if cancelled:
                raise
            return message
        if cancelled:
            raise
        raise RuntimeError(message) from exc


async def startup_auto_sync(*, fetch_state, clock, sleep, do_sync,
                            min_interval=MIN_SYNC_INTERVAL,
                            max_waits=3):
    """Startup decision loop. fetch_state() -> (stamp, last_stamp,
    last_at) awaitable, re-read after every wait so a manual sync
    or package change during the wait is honored. A changed build
    inside the rate-limit interval sleeps out the remainder
    (capped at one interval, even under clock rollback) and
    retries in-process instead of waiting for the next restart.
    Returns ("synced", result) or ("skipped", reason); do_sync
    failures propagate."""
    waits = 0
    while True:
        stamp, last, last_at = await fetch_state()
        go, reason = should_sync(last, stamp, last_at, clock(),
                                 min_interval)
        if go:
            return "synced", await do_sync(stamp)
        if reason != "rate_limited" or waits >= max_waits:
            return "skipped", reason
        waits += 1
        await sleep(retry_delay(last_at, clock(), min_interval) + 1)


def _name_list(names, limit=20):
    names = sorted(names or [])
    shown = ", ".join(names[:limit])
    if len(names) > limit:
        shown += f", +{len(names) - limit} more"
    return shown


def short_stamp(stamp):
    """Human-short form of a build stamp: version, package
    count, definition-hash head, policy. Full stamp stays in
    technical details."""
    stamp = str(stamp or "")
    if not stamp:
        return "never synced"
    parts = stamp.split("|")
    bits = [parts[0]]
    for part in parts[1:]:
        if part.startswith("def:"):
            bits.append("def " + part[4:12])
        elif part.startswith("pol:"):
            bits.append(part[4:])
        elif part:
            bits.append(f"{len(part.split(','))} packages")
    return " · ".join(bits)


def _on_off(value):
    return "on" if value else "off"


def format_sync_result(*, stamp, enabled, synced, cogs,
                       newly_enabled=0, preserved=(), proposed=(),
                       outside_published=(), first_run=False,
                       preview_opt_in=False, remote_removed=(),
                       first_run_removed=(), prefix="!"):
    """Plain-language sync result: summary first, warnings
    grouped, full stamp collapsed in a spoiler at the end.
    Sent as an embed by the cog; also stored as last result."""
    lines = [
        "✅ **Slash commands synced**",
        f"{synced} command(s) synced · {enabled} enabled"
        + (f" ({newly_enabled} newly)" if newly_enabled else "")
        + f" · {len(cogs)} package(s)",
    ]
    if cogs:
        lines.append("Packages: " + _name_list(cogs, limit=14))
    warnings = []
    if first_run_removed:
        warnings.append(
            f"⚠️ {len(first_run_removed)} command(s) were removed "
            "from Discord by this first sync (exact "
            "remote-minus-outgoing set; allow_global_removal "
            "confirmed the removal): "
            + ", ".join(sorted(first_run_removed)))
    if remote_removed:
        warnings.append(
            f"⚠️ {len(remote_removed)} command(s) that existed "
            "only on Discord were removed by this sync "
            "(allow_global_removal "
            "is on): " + _name_list(remote_removed))
    if outside_published:
        warnings.append(
            f"⚠️ {len(outside_published)} already-enabled "
            "command(s) outside the package filter remain "
            "published "
            "(filters control what AutoSync enables/verifies, "
            "not global publication): "
            + _name_list(outside_published)
            + ". Disable via Red's slash settings if unwanted.")
    if warnings:
        lines += ["", "**Warnings**"] + warnings
    notes = []
    if first_run and proposed:
        notes.append(
            "👀 First run preview — nothing new was enabled. "
            "Proposed: " + _name_list(proposed))
        if preview_opt_in:
            notes.append(
                f"Opt-in is already on, but the preview comes "
                f"first; next restart or "
                f"`{prefix}autosync now` applies it.")
    elif proposed:
        notes.append(
            "👀 Proposed new command(s) left disabled "
            "(enable_new is off): " + _name_list(proposed))
    if proposed and not preview_opt_in:
        notes.append(
            f"To auto-enable: `{prefix}autosync set enable_new "
            f"true`, then `{prefix}autosync now`.")
    if preserved:
        notes.append(
            "🔒 Preserved disabled (you disabled these): "
            + _name_list(preserved)
            + f". To allow re-enabling: `{prefix}autosync set "
              "allow_reenable true`.")
    if notes:
        lines += ["", "**Notes**"] + notes
    lines += ["", f"||Stamp: `{stamp}`||"]
    return "\n".join(lines)[:1900]


def format_already_synced(stamp):
    return (f"{ALREADY_SYNCED_PREFIX} — nothing to do.\n"
            f"||Stamp: `{stamp}`||")


def _wrap_status_line(line, limit):
    """Wrap one status line to <= limit chunks, breaking on
    spaces where possible and hard-splitting over-long tokens,
    so pagination never drops detail."""
    line = str(line)
    if len(line) <= limit:
        return [line]
    chunks = []
    rest = line
    while len(rest) > limit:
        cut = rest.rfind(" ", 0, limit + 1)
        if cut < limit // 3:
            cut = limit
            chunks.append(rest[:cut])
            rest = rest[cut:]
        else:
            chunks.append(rest[:cut])
            rest = rest[cut + 1:]
    if rest:
        chunks.append(rest)
    return chunks


def _paginate_status(lines, limit=1900):
    """Pack lines into pages of <= limit chars. A page marker
    is appended when there is more than one page (space for it
    is reserved during packing)."""
    budget = limit - 24  # room for the "(page i/n)" marker
    pages = []
    current = []
    size = 0
    for line in lines:
        for chunk in _wrap_status_line(line, budget):
            extra = len(chunk) + (1 if current else 0)
            if current and size + extra > budget:
                pages.append("\n".join(current))
                current, size = [], 0
                extra = len(chunk)
            current.append(chunk)
            size += extra
    if current or not pages:
        pages.append("\n".join(current))
    if len(pages) > 1:
        pages = [page + f"\n(page {i + 1}/{len(pages)})"
                 for i, page in enumerate(pages)]
    return pages


def format_sync_status_pages(*, current_stamp, last_stamp, last_at,
                             last_result, enable_new=False,
                             allow_reenable=False,
                             notify_owner=True,
                             include_packages=(),
                             include_prefixes=(),
                             exclude_packages=(), preserved=(),
                             proposed=(), to_enable=(),
                             outside_published=(), last_error="",
                             journal=None,
                             allow_global_removal=False,
                             selected_packages=(),
                             enabled_count=None,
                             baseline_established=True,
                             error_history_count=0,
                             remote_only=(),
                             remote_status="not checked",
                             first_run_removals=(),
                             unknown_inputs=(), prefix="!"):
    """Status pages: page 1 is a plain summary (state, warnings
    that need action, settings, next-sync plan); technical
    details (full stamps, filters, journal, last result/error)
    follow on later pages, paginated in full. Zero/none noise
    is omitted from the summary but kept in details.
    ``proposed``/``to_enable``/``preserved``/
    ``outside_published`` may be None (unreadable input):
    rendered unknown, never empty."""
    def _full(names):
        return ", ".join(sorted(names or []))

    def _plan_line(label, names):
        if names is None:
            return (label + ": unknown (enabled-command list "
                    "unreadable; not empty)")
        return label + ": " + (_full(names) if names else "none")

    error_text = format_error_record(last_error) \
        if isinstance(last_error, dict) else str(last_error or "")

    # --- warnings that need action (summary) ---
    warnings = []
    if journal_pending(journal):
        warnings.append(
            f"⚠️ Sync journal: {journal_summary(journal)} — a "
            "journaled sync needs reconciliation; the next sync "
            "reconciles before new work.")
    if unknown_inputs:
        warnings.append(
            "⚠️ unknown input(s): " + ", ".join(unknown_inputs)
            + " unreadable — affected fields are unknown, not "
              "empty. Sync fails closed on unreadable enabled "
              "state.")
    if first_run_removals:
        warnings.append(
            f"⚠️ first-run removal preview: "
            f"{len(first_run_removals)} command(s) would be "
            "removed from Discord by the first sync (exact "
            "remote-minus-outgoing set): "
            + _full(first_run_removals)
            + ("; allow_global_removal is on, so the next sync "
               "will remove them." if allow_global_removal else
               "; the first sync refuses before any write until "
               "you enable them via Red, remove them from "
               "Discord, or confirm with "
               f"`{prefix}autosync set allow_global_removal "
               "true`."))
    if remote_only:
        warnings.append(
            f"⚠️ Discord-only commands: {len(remote_only)}: "
            + _full(remote_only)
            + " — published on Discord with no loaded cog; a "
              "global sync would remove them"
            + (" (allow_global_removal is on, so the next sync "
               "will)" if allow_global_removal else
               " (sync refuses until their cog is loaded or "
               "allow_global_removal is set)"))
    elif str(remote_status).startswith("unknown"):
        warnings.append(
            "⚠️ Discord-only commands: unknown ("
            + str(remote_status)
            + "; sync refuses until Discord's published set can "
              "be fetched, unless allow_global_removal)")
    if outside_published is None:
        warnings.append(
            "⚠️ Published outside filter: unknown "
            "(enabled-command list unreadable; not none)")
    elif outside_published:
        warnings.append(
            f"⚠️ Published outside filter: "
            f"{len(outside_published)}: "
            + _full(outside_published)
            + " — already enabled and published globally; "
              "disable via Red's slash settings if unwanted")
    if error_text:
        warnings.append(
            "❌ Last error: " + (error_text
                                 if len(error_text) <= 300
                                 else error_text[:300]
                                 + "… (full text in details)"))

    # --- summary page ---
    up_to_date = bool(last_stamp) and \
        current_stamp == last_stamp and not warnings
    if warnings:
        state = "⚠️ **Needs attention**"
    elif up_to_date:
        state = "✅ **Up to date**"
    elif not baseline_established:
        state = "👀 **First run pending** — next sync is a preview"
    else:
        state = "⏳ **Sync pending** — build changed since last sync"
    summary = ["🔄 **AutoSync status**", state]
    facts = []
    if enabled_count is not None:
        facts.append(f"**{enabled_count}** commands enabled")
    if selected_packages:
        facts.append(f"{len(selected_packages)} package(s)")
    if last_at:
        try:
            facts.append(f"last synced <t:{int(float(last_at))}:R>")
        except (TypeError, ValueError):
            facts.append(f"last synced {last_at}")
    else:
        facts.append("never synced")
    summary.append(" · ".join(facts))
    if selected_packages:
        summary.append("Packages: "
                       + _name_list(selected_packages, limit=14))
    if warnings:
        summary += ["", "**Warnings**"] + warnings
    else:
        summary += ["", "No warnings. Journal clear, no "
                        "Discord-only or outside-filter commands."]
    summary += [
        "",
        "**Settings**",
        f"Auto-enable new commands: **{_on_off(enable_new)}** · "
        f"Re-enable disabled: **{_on_off(allow_reenable)}**",
        f"Owner DMs: **{_on_off(notify_owner)}** · "
        f"Allow global removal: **{_on_off(allow_global_removal)}**",
        "",
        "**Next sync**",
        _plan_line("Proposed (awaiting enable_new)", proposed),
        _plan_line("Will enable on next sync", to_enable),
        _plan_line("Preserved disabled (you disabled these)",
                   preserved),
        "",
        f"`{prefix}autosync now` forces a sync · "
        f"`{prefix}autosync set <setting> true/false` changes "
        "settings · details on the next page(s).",
    ]

    # --- technical details (full, paginated) ---
    details = [
        "🛠️ **AutoSync technical details**",
        f"Current stamp: {current_stamp} "
        f"({short_stamp(current_stamp)})",
        f"Last synced stamp: {last_stamp or 'never'} "
        f"({short_stamp(last_stamp)})",
        f"Last sync at: {last_at or 'never'}",
        f"enable_new: {str(bool(enable_new)).lower()} · "
        f"allow_reenable: {str(bool(allow_reenable)).lower()} · "
        f"notify_owner: {str(bool(notify_owner)).lower()} · "
        f"allow_global_removal: "
        f"{str(bool(allow_global_removal)).lower()}",
        "Selected packages: "
        + (", ".join(selected_packages)
           if selected_packages else "all loaded cogs")
        + " · enabled commands: "
        + (str(enabled_count) if enabled_count is not None
           else "unknown")
        + " · baseline: "
        + ("established" if baseline_established
           else "not established (next sync is a preview)"),
        "Filters: include="
        f"{list(include_packages or [])} "
        f"prefixes={list(include_prefixes or [])} "
        f"exclude={list(exclude_packages or [])} "
        "(empty include = all loaded cogs; this cog is always "
        "selected; filters control what AutoSync enables/verifies, "
        "not global publication)",
        f"Sync journal: {journal_summary(journal)}",
        ("Discord-only commands: "
         + (f"{len(remote_only)}: " + _full(remote_only)
            if remote_only else
            "0 (none; checked Discord)"
            if remote_status == "checked" else
            "unknown (" + str(remote_status) + ")"
            if str(remote_status).startswith("unknown")
            else "not checked")),
        ("Published outside filter: unknown (enabled-command "
         "list unreadable; not none)"
         if outside_published is None else
         f"Published outside filter: {len(outside_published)}"
         + (": " + _full(outside_published)
            if outside_published else " (none)")),
        f"Last result: {last_result or 'none recorded'}",
        "Last error: " + (error_text or "none"),
        f"Error history: {error_history_count} recorded "
        f"(last {ERROR_HISTORY_LIMIT} kept, sanitized; host "
        "logs are separate and record phase/error class only)",
        f"`{prefix}autosync now` forces sync now (enable policy "
        f"still applies). `{prefix}autosync set enable_new true` "
        "opts in to auto-enabling proposed/new commands. "
        f"`{prefix}autosync include`/`exclude` with no argument "
        "shows the filter; `clear` clears it.",
    ]
    # Summary is its own page(s); details always start fresh so
    # the summary stays scannable.
    return _paginate_status(summary) + _paginate_status(details)


def format_sync_status(**kwargs):
    """Summary page only. Use format_sync_status_pages for the
    full status including technical details."""
    return format_sync_status_pages(**kwargs)[0]
