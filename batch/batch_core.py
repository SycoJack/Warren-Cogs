"""Batch-command parsing/classification — pure, no discord/Red imports.

One command per line after ``[p]batch``. Lines may optionally start
with the bot prefix (stripped); blank lines and ``#`` comment lines
are ignored; at most ``max_commands`` lines run (default 10, hard
maximum 25).

Adverse mod actions are excluded from batch by default: they often
run confirmation flows, and batch must never steamroll those. Run
them one at a time so each gets its own confirmation. The exclusion
list is owner-configurable (canonical qualified command names, e.g.
``ban`` or ``mod kick``); see DEFAULT_ADVERSE_COMMANDS.

Policy is applied only after the *complete canonical command path*
has been resolved through groups and aliases (``m k`` -> ``mod
kick``). If the complete path cannot be determined unambiguously,
the line is declined rather than invoked on a guess. Resolution
mirrors Red/discord.py ``Group.invoke`` word semantics: the
subcommand trigger is read with ``StringView.get_word`` (a plain
whitespace-delimited word, quotes literal), so a quoted trigger
(``mod "kick"``) does *not* invoke the child — the framework
falls back to the parent group with the quoted word as its
argument, and Batch judges exactly that parent path. There is no
bypass in allowing it: actual execution is the parent too.
Trigger case rules are per group (each group's own
``case_insensitive``), not bot-wide. A callback cancellation
absorbed by the framework (``ctx.command_failed`` set on a normal
return) is a failed line, never a success.

Summaries and batch logs never echo line arguments: a result is
``(line_number, canonical_command_name, ok, sanitized_detail)`` and
error detail is a fixed, sanitized outcome phrase, never the raw
exception message (which can embed the argument that failed).
That guarantee is scoped to Batch's own summaries and logs only:
lines run through Red's full pipeline exactly as if typed alone,
so Red core, other cogs, command callbacks, check predicates and
error handlers may themselves log or echo the line and its
arguments. Batch cannot control that; audit those components if
argument privacy in logs matters.
"""

import asyncio
import inspect
import math
import re
from typing import NamedTuple

DEFAULT_MAX_COMMANDS = 10
MAX_COMMANDS_LIMIT = 25
DEFAULT_COOLDOWN_SECONDS = 30.0
MAX_COOLDOWN_SECONDS = 3600.0
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 3600.0
SUMMARY_PAGE_LIMIT = 2000  # Discord's message length limit.
# Settings/list pages stay comfortably under Discord's limit.
LIST_PAGE_LIMIT = 1900
# Cooldown pruning is amortized and chunked: expired entries
# are swept in bounded chunks (never a full-table scan on the
# hot path), so cost per check stays flat no matter how large
# the table grows. The querying user's own entry is always
# checked exactly, so correctness never depends on the sweep.
COOLDOWN_PRUNE_THRESHOLD = 1024
COOLDOWN_PRUNE_INTERVAL = 128
COOLDOWN_PRUNE_CHUNK = 128

# Qualified command names excluded from batch by default: Red core
# adverse mod actions and common variants. ``kick`` is included
# because in a stock Red install top-level ``kick`` IS the mod kick.
# If your bot repurposes ``kick`` as a harmless/playful action and
# the real mod kick lives elsewhere (e.g. ``mod kick``), remove
# ``kick`` from the list and add the qualified mod name instead:
# ``[p]batchset adverse remove kick`` then
# ``[p]batchset adverse add mod kick``.
DEFAULT_ADVERSE_COMMANDS = frozenset({
    "ban", "hackban", "softban", "unban", "massban", "tempban",
    "kick", "modkick",
    "mute", "unmute",
    "warn",
    "voiceban", "voicemute", "voiceunmute",
    # Bulk/destructive housekeeping with confirmation flows.
    # ``cleanup`` as a group prefix also excludes everything
    # nested under it (cleanup messages, cleanup user, ...).
    "purge", "clean", "cleanup", "massrole", "slowmode", "nuke",
    # Common qualified variants, for installs where the adverse
    # action lives under a mod/admin group instead of top level.
    "mod ban", "mod hackban", "mod softban", "mod unban",
    "mod massban", "mod tempban", "mod kick", "mod mute",
    "mod unmute", "mod warn", "mod voiceban", "mod voicemute",
    "mod voiceunmute", "mod purge", "mod clean", "mod cleanup",
    "mod massrole", "mod slowmode", "mod nuke",
})

NESTED = "batch"

ADVERSE_REASON = (
    "adverse mod actions can't batch — run it alone so the "
    "confirm flow applies"
)
NESTED_REASON = "nested batch is not allowed"
UNKNOWN_REASON = "unknown command"
AMBIGUOUS_REASON = (
    "could not resolve the complete command path — run it alone"
)
GENERIC_ERROR = "command failed — error logged"
DRY_RUN_DETAIL = (
    "unverified: checks passed; arguments, cooldowns, hooks and "
    "execution were not evaluated"
)
TIMEOUT_REASON = (
    "timed out — cancellation was requested, but the command may "
    "still complete in the background; check before retrying"
)
CANCELLED_REASON = (
    "cancelled — the command did not complete; work it already "
    "handed off may still finish in the background"
)


class BatchLineTimeout(TimeoutError):
    """A batch line exceeded its per-line timeout.

    Raised by run_with_timeout even when the command's callback
    (or a framework wrapper around it) consumes the cancellation
    and returns normally: a normal return after the deadline is
    not success, and must never be reported as one."""


class LineExecutionState:
    """Shared outcome state for one batch line.

    The timeout wrapper marks ``timed_out`` *before* cancelling
    the line task, and marks ``cancelled`` *before* cancelling
    it for an external cancellation of the caller;
    dispatch/preview check both after the command returns.
    That closes the false-success hole where a callback
    catches CancelledError and returns normally — the framework
    then looks successful (and would emit command_completion),
    but the deadline was exceeded or the caller cancelled, so
    the line is a failure either way. ``events`` records the
    completion/error events Batch itself dispatched for the
    line, so a completion event is only ever recorded for a
    line that finished inside its deadline, uncancelled, with
    ``ctx.command_failed`` clear (dispatch_line checks that
    third signal too: a callback cancellation absorbed inside
    the framework sets it without either flag here)."""

    def __init__(self):
        self.timed_out = False
        self.cancelled = False
        self.cancel_requested = False
        self.started = False
        self.finished = False
        self.events = []

    def mark_timeout(self):
        self.timed_out = True
        self.cancel_requested = True

    def mark_cancelled(self):
        self.cancelled = True
        self.cancel_requested = True
GUILD_DISABLED_REASON = "command disabled in this guild"
PREVIEW_UNVERIFIED_REASON = "checks could not be verified"

_EVERYONE_MENTION = re.compile(
    r"(?<![\w@\\])@(everyone|here)(?![\w-])")
_CODE_SPAN = re.compile(r"```.*?```|`[^`]*`", re.DOTALL)


def contains_everyone_mention(line):
    """True if a line carries a real @everyone/@here mention.

    Code spans and escaped mentions do not count, nor do
    embedded forms (``foo@everyone``, ``@everyoneXYZ``) that
    Discord would not turn into a mass mention. Permission to
    mention everyone is the caller's check (discord.py's
    Message.mention_everyone also requires it)."""
    text = _CODE_SPAN.sub(" ", str(line or ""))
    text = text.replace("\\@everyone", " ").replace(
        "\\@here", " ")
    return bool(_EVERYONE_MENTION.search(text))


def normalize_adverse(entries):
    """Config entries -> frozenset of lowercase qualified names."""
    out = set()
    for entry in entries or ():
        name = " ".join(str(entry).strip().lower().split())
        if name:
            out.add(name)
    return frozenset(out)


_ADVERSE_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
MAX_ADVERSE_NAME_LENGTH = 200
MAX_ADVERSE_TOKENS = 8
MAX_ADVERSE_TOKEN_LENGTH = 64


def validate_adverse_name(raw):
    """Owner-typed qualified name -> normalized name or None.

    Bounds length and character set so a settings echo can never
    smuggle mentions, code-span breakouts, or a wall of text into
    the exclusion list (echoes are escaped as well; this is the
    input-side half)."""
    if any(ord(char) < 32 for char in str(raw or "")):
        return None
    name = " ".join(str(raw or "").strip().lower().split())
    tokens = name.split()
    if not tokens or len(tokens) > MAX_ADVERSE_TOKENS:
        return None
    if len(name) > MAX_ADVERSE_NAME_LENGTH:
        return None
    if any(len(t) > MAX_ADVERSE_TOKEN_LENGTH
           or not _ADVERSE_TOKEN.match(t) for t in tokens):
        return None
    return name


def escape_echo(text, limit=200):
    """Text safe to echo inside a code span in a settings reply.

    Backticks (span breakout), mention syntax, and @everyone /
    @here are defanged and the result is length-capped. Callers
    still send with mentions suppressed; this keeps the visible
    text honest even if a name was hand-edited into config."""
    out = str(text or "").replace("`", "'")
    out = _MENTION_ECHO.sub("(mention)", out)
    out = out.replace("@everyone", "@\u200beveryone")
    out = out.replace("@here", "@\u200bhere")
    out = " ".join(out.split())
    if len(out) > limit:
        out = out[: limit - 1] + "…"
    return out


_MENTION_ECHO = re.compile(r"<@[!&]?\d+>|<#\d+>")


def normalize_timeout(value):
    """Config per-line timeout -> seconds clamped to 0..3600.

    0 disables the timeout. Invalid/non-finite values fall back
    to the default rather than silently disabling the guard."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(seconds):
        return DEFAULT_TIMEOUT_SECONDS
    return min(MAX_TIMEOUT_SECONDS, max(0.0, seconds))


def _adverse_set(adverse):
    if adverse is None:
        return DEFAULT_ADVERSE_COMMANDS
    return normalize_adverse(adverse)


def _matches_adverse(tokens, adverse):
    """True if token list starts with an adverse qualified name.

    Matching by prefix means listing a group (``mod``) excludes
    everything under it, and listing ``mod kick`` excludes exactly
    that subcommand (and anything nested below it)."""
    for entry in adverse:
        entry_tokens = entry.split()
        if tokens[:len(entry_tokens)] == entry_tokens:
            return True
    return False


def normalize_line(raw, prefix="!"):
    """One raw line -> command text, or None if blank/comment."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if prefix and line.startswith(prefix):
        line = line[len(prefix):].lstrip()
    if not line:
        return None
    return line


def parse_batch(text, max_commands=DEFAULT_MAX_COMMANDS, prefix="!"):
    """Split batch body into (commands, error).

    ``commands`` is the list of normalized command lines. Over-cap
    is an error and nothing runs. ``error`` is a user-facing string
    or None. The cap is clamped to 1..MAX_COMMANDS_LIMIT even if
    config was edited by hand."""
    try:
        cap = int(max_commands)
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_COMMANDS
    cap = min(MAX_COMMANDS_LIMIT, max(1, cap))
    commands = []
    for raw in (text or "").splitlines():
        line = normalize_line(raw, prefix=prefix)
        if line is not None:
            commands.append(line)
    if not commands:
        return [], (
            "Nothing to run. Usage: `[p]batch` then one command per "
            "line, e.g.\n```\n[p]batch\nping\n"
            "remind 2h check the load\n```"
        )
    if len(commands) > cap:
        return [], (
            f"Batch capped at {cap} commands — "
            f"you gave {len(commands)}. Nothing ran; split it up."
        )
    return commands, None


DRY_RUN_FLAG = "--dry-run"


def split_dry_run(body):
    """(is_dry_run, remaining_body) for a batch body.

    Syntax: ``[p]batch --dry-run`` on the first line, then one
    command per line. A command may share the flag line
    (``[p]batch --dry-run ping``). The flag anywhere else is just
    a (probably unknown) command line, not a mode switch."""
    text = body or ""
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == DRY_RUN_FLAG:
            return True, "\n".join(lines[idx + 1:])
        if line.startswith(DRY_RUN_FLAG + " "):
            rest = line[len(DRY_RUN_FLAG):].strip()
            return True, "\n".join([rest] + lines[idx + 1:])
        return False, text
    return False, text


def classify_resolved(qualified_name, adverse=None):
    """Rejection reason for a *fully resolved canonical path*.

    Callers must resolve groups/aliases to the complete canonical
    qualified name first (see resolve_command_path); applying this
    to the typed text or to a root group alone would let a nested
    alias (``m k`` for ``mod kick``) slip past the policy."""
    tokens = str(qualified_name or "").lower().split()
    if not tokens:
        return UNKNOWN_REASON
    if tokens[0] == NESTED:
        return NESTED_REASON
    if _matches_adverse(tokens, _adverse_set(adverse)):
        return ADVERSE_REASON
    return None


class ResolvedCommandPath(NamedTuple):
    """A resolved command chain, root first, leaf last.

    ``qualified_name`` is the canonical path (aliases replaced by
    canonical names). ``remaining_tokens`` are the argument tokens
    after the path, quoted arguments preserved verbatim; they are
    never echoed in summaries or logs. ``triggers`` aligns with
    ``commands``: the trigger string as typed for each resolved
    level (alias and case preserved), used to reconstruct
    ``ctx.invoked_parents`` (a list of trigger strings) in
    preview. The first entry is the canonical root name when the
    resolver was not given the root trigger; preview overrides it
    with ``ctx.invoked_with``."""
    commands: tuple
    qualified_name: str
    remaining_tokens: tuple = ()
    triggers: tuple = ()

    @property
    def leaf(self):
        return self.commands[-1] if self.commands else None


# Quote pairs discord.py's StringView.get_quoted_word recognizes
# when a callback argument is parsed, plus the ASCII single
# quote. Group.invoke does NOT use get_quoted_word for the
# subcommand trigger — it uses get_word, so quotes are literal
# there and a quoted trigger never matches a plain subcommand
# name. The tokenizer below only needs these pairs to keep a
# quoted *argument* (``"hello world"``) as one preserved token.
_QUOTE_PAIRS = {
    '"': '"', "'": "'",
    "‘": "’", "‚": "‛", "“": "”", "„": "‟",
    "⹂": "⹃", "「": "」", "『": "』", "〝": "〞",
    "﹁": "﹄", "﹃": "﹄", "＂": "＂", "｢": "｣",
    "«": "»", "‹": "›", "〈": "〉", "《": "》",
}


def _parse_quoted_word(text, start=0):
    """Parse one quoted word at ``text[start]``.

    Returns ``(value, end_index)`` where end_index is just past
    the closing quote, or ``(None, start)`` if the quote is
    unclosed. Backslash escapes the closing quote and itself,
    matching StringView. Caller checks what follows end_index."""
    opening = text[start]
    closing = _QUOTE_PAIRS[opening]
    out = []
    i = start + 1
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text) \
                and text[i + 1] in (closing, "\\"):
            out.append(text[i + 1])
            i += 2
            continue
        if char == closing:
            return "".join(out), i + 1
        out.append(char)
        i += 1
    return None, start


def _framework_word(token):
    """The trigger word Group.invoke would read from ``token``.

    ``StringView.get_word`` is a plain whitespace-delimited read
    with quotes literal: ``"kick"`` stays ``"kick"`` (and so
    matches no plain subcommand name — the parent fallback runs
    with it as an argument), ``"kick user"`` reads as ``"kick``,
    and ``"kick"x`` stays whole. The tokenizer may hold a quoted
    phrase as one token; the framework word is its first
    whitespace-delimited chunk."""
    parts = str(token or "").split()
    return parts[0] if parts else ""


def _tokenize_remaining(text):
    """Split remaining text into trigger/argument tokens.

    Quoted words stay one token with quotes preserved, so
    ``"kick" @user`` -> ``('"kick"', "@user")`` and a quoted
    argument ``"hello world"`` is preserved verbatim. The
    resolver reads the trigger position with framework
    get_word semantics (see _framework_word), so a quoted
    token there is the parent group's argument, never a
    subcommand trigger. An unclosed quote is returned as the
    raw remainder and junk glued to a closing quote as the raw
    chunk; either way the framework word matches no plain
    subcommand name and the parent path is judged, exactly as
    execution would run it (argument parsing may then fail in
    the parent callback, which is reported as that line's
    error, not guessed at here)."""
    text = str(text or "")
    tokens = []
    i = 0
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        if text[i] in _QUOTE_PAIRS:
            value, end = _parse_quoted_word(text, i)
            if value is None:
                tokens.append(text[i:])
                break
            if end < len(text) and not text[end].isspace():
                # e.g. "kick"x — keep the raw chunk; its
                # framework word matches no subcommand name.
                j = end
                while j < len(text) and not text[j].isspace():
                    j += 1
                tokens.append(text[i:j])
                i = j
                continue
            tokens.append(text[i:end])
            i = end
            continue
        j = i
        while j < len(text) and not text[j].isspace():
            j += 1
        tokens.append(text[i:j])
        i = j
    return tuple(tokens)


def _subcommand_map(command):
    """(alias_map_or_None, complete_bool) for a command.

    ``None`` means the command is not a group (no subcommands to
    resolve). ``complete`` is False when subcommands exist but
    their aliases cannot be enumerated, so a non-matching token
    might still be an alias of a subcommand we cannot see."""
    all_commands = getattr(command, "all_commands", None)
    if isinstance(all_commands, dict):
        if not all_commands:
            return None, True
        mapping = {}
        for alias, sub in all_commands.items():
            if not isinstance(alias, str) or sub is None:
                return {}, False
            mapping[alias] = sub
        return mapping, True
    if all_commands is not None:
        # A group-like attribute we cannot read as a mapping.
        return {}, False
    subs = getattr(command, "commands", None)
    if subs:
        try:
            subs = list(subs)
        except TypeError:
            return {}, False
        if not subs:
            return None, True
        mapping = {}
        complete = True
        for sub in subs:
            name = getattr(sub, "name", None)
            if not name:
                return {}, False
            mapping[name] = sub
            aliases = getattr(sub, "aliases", None)
            if aliases is None:
                complete = False
            else:
                for alias in aliases:
                    mapping[str(alias)] = sub
        return mapping, complete
    if getattr(command, "invoke_without_command", None) is not None:
        # It declares itself a group but exposes no subcommands:
        # a following token might be a subcommand we cannot see.
        return {}, False
    return None, True


def _has_callback_params(command):
    """True if the command callback takes user arguments.

    For a group with ``invoke_without_command=False`` discord.py
    parses the group callback's arguments *before* looking up the
    subcommand trigger, so argument tokens can be consumed ahead
    of (or instead of) the subcommand name. Without running the
    converters, the complete path is then ambiguous."""
    clean = getattr(command, "clean_params", None)
    if clean is not None:
        try:
            return len(clean) > 0
        except TypeError:
            return True
    params = getattr(command, "params", None)
    if isinstance(params, dict):
        return bool(set(params) - {"self", "ctx", "context"})
    return False


def _group_case_insensitive(command, fallback=False):
    """Effective trigger case rule for one group.

    Case sensitivity is per group in discord.py/Red: each
    ``Group`` carries its own ``case_insensitive`` (its
    ``all_commands`` is a case-insensitive dict only then),
    independent of the bot-wide flag, which governs only the
    top-level trigger ``get_context`` already resolved. A group
    that declares the attribute wins; ``fallback`` (the bot
    flag) applies only to command objects that do not declare
    it at all."""
    value = getattr(command, "case_insensitive", None)
    if value is None:
        return bool(fallback)
    return bool(value)


def _lookup_subcommand(mapping, token, case_insensitive=False):
    """(subcommand_or_None, ambiguous_bool) for one trigger word.

    ``token`` is the raw framework word (quotes literal), so a
    quoted trigger matches only a subcommand literally named
    with those quotes — in practice never; the parent fallback
    is the path. Case follows the *group's* rule (see
    _group_case_insensitive): exact match by default, so
    ``mod KICK`` is not ``mod kick`` under a case-sensitive
    group even on a case_insensitive bot — the framework runs
    the group callback, and Batch must judge that same path.
    Under a case_insensitive group the framework folds case, so
    a unique case-folded match resolves and a collision between
    distinct subcommands is ambiguous."""
    if token in mapping:
        return mapping[token], False
    if not case_insensitive:
        return None, False
    folded = token.casefold()
    matches = {id(sub): sub for alias, sub in mapping.items()
               if alias.casefold() == folded}
    if len(matches) == 1:
        return next(iter(matches.values())), False
    if len(matches) > 1:
        return None, True
    return None, False


def resolve_command_path(command, remaining_tokens=(),
                         case_insensitive=False):
    """Resolve the complete canonical path for one batch line.

    ``command`` is the root command from ``get_context`` (or, if a
    framework resolves deeper, the deepest command it found, with
    ``remaining_tokens`` after that command's trigger).
    ``case_insensitive`` is only a fallback for groups that do
    not declare their own rule; each group's own
    ``case_insensitive`` governs its children's triggers,
    exactly as ``Group.invoke`` looks them up. The trigger at
    each level is the raw framework word (``get_word``: quotes
    literal), so a quoted trigger resolves to the parent
    fallback path the framework would actually run, with the
    quoted token preserved as a remaining argument token.
    Returns ``(resolved_or_partial_or_None, error_or_None)``.
    On ambiguity the partial path (canonical prefix only, never
    the unresolved token, which may be a sensitive argument) is
    returned with AMBIGUOUS_REASON and the caller must decline
    the line."""
    if command is None:
        return None, UNKNOWN_REASON
    qualified = (getattr(command, "qualified_name", None)
                 or getattr(command, "name", None))
    if not qualified or not str(qualified).split():
        return None, AMBIGUOUS_REASON
    path_tokens = str(qualified).lower().split()
    parents = getattr(command, "parents", None) or []
    try:
        chain = list(reversed(list(parents))) + [command]
    except TypeError:
        return None, AMBIGUOUS_REASON
    if len(chain) != len(path_tokens):
        # The framework handed us a command whose ancestry does
        # not match its qualified name; do not guess the path.
        # (A root group has no parents and a one-token name.)
        if parents:
            return None, AMBIGUOUS_REASON
        chain = [command]
    # Trigger strings as typed, aligned with chain. The initial
    # chain's triggers are not known to the resolver (the root
    # trigger is ctx.invoked_with; preview substitutes it), so
    # canonical names stand in for those levels.
    triggers = [
        str(getattr(seen, "name", None) or token)
        for seen, token in zip(chain, path_tokens)
    ]
    tokens = [str(t) for t in (remaining_tokens or ())]
    current = command
    while True:
        mapping, complete = _subcommand_map(current)
        partial = ResolvedCommandPath(
            tuple(chain), " ".join(path_tokens), tuple(tokens),
            tuple(triggers))
        if mapping is None:
            return partial, None
        if not tokens:
            return partial, None
        if not complete and not mapping:
            return partial, AMBIGUOUS_REASON
        invoke_without = getattr(
            current, "invoke_without_command", False)
        if not invoke_without and _has_callback_params(current):
            # Group arguments are parsed before the subcommand
            # trigger is read, so the next token may be an
            # argument and a later token the real subcommand.
            # This holds for a quoted first token too: it is
            # consumed as an argument, after which a plain word
            # could still invoke a child.
            return partial, AMBIGUOUS_REASON
        # Framework word semantics: Group.invoke reads the
        # trigger with get_word (quotes literal), never
        # get_quoted_word. mod "kick" therefore does not invoke
        # mod kick in either group mode; the parent fallback
        # runs with "kick" as its argument. Judging the parent
        # path is not a bypass, because execution is the parent
        # too — the adverse child is never reached.
        trigger = _framework_word(tokens[0])
        if not trigger:
            return partial, None
        sub, ambiguous = _lookup_subcommand(
            mapping, trigger,
            case_insensitive=_group_case_insensitive(
                current, fallback=case_insensitive))
        if ambiguous:
            return partial, AMBIGUOUS_REASON
        if sub is None:
            if not complete:
                # The word might be an alias we cannot enumerate.
                return partial, AMBIGUOUS_REASON
            # No such subcommand: the framework runs the group
            # callback itself (help / its own arguments). The
            # complete path is the group; the token is an
            # argument, preserved verbatim in remaining_tokens
            # and never echoed.
            return partial, None
        sub_name = getattr(sub, "name", None)
        if not sub_name or len(str(sub_name).split()) != 1:
            return partial, AMBIGUOUS_REASON
        expected = path_tokens + [str(sub_name).lower()]
        sub_qualified = getattr(sub, "qualified_name", None)
        if (sub_qualified
                and str(sub_qualified).lower().split() != expected):
            return partial, AMBIGUOUS_REASON
        if any(sub is seen for seen in chain):
            return partial, AMBIGUOUS_REASON
        chain.append(sub)
        triggers.append(trigger)
        path_tokens = expected
        tokens = tokens[1:]
        current = sub

def remaining_tokens(line, command, view=None):
    """Argument/trigger tokens after the resolved root trigger.

    Prefers the context view (authoritative: its index sits just
    past the trigger ``get_context`` consumed). Falls back to
    dropping as many leading tokens as the command's qualified
    name has parts, which covers frameworks that resolve straight
    to a nested leaf."""
    buffer = getattr(view, "buffer", None)
    index = getattr(view, "index", None)
    if isinstance(buffer, str) and isinstance(index, int):
        if 0 <= index <= len(buffer):
            return _tokenize_remaining(buffer[index:])
    tokens = _tokenize_remaining(line)
    qualified = (getattr(command, "qualified_name", None)
                 or getattr(command, "name", None) or "")
    parts = len(str(qualified).split()) or 1
    return tuple(tokens[parts:])


# Error classes whose *category* is safe to report. The raw
# message is never used: converter/check messages routinely embed
# the offending argument (a member name, a token, a path), and
# summaries/logs must not repeat line arguments. Name-based to
# stay discord/Red-free. First match in MRO order wins, so
# specific subclasses map before their bases.
_USER_ERROR_OUTCOMES = (
    ("MissingRequiredArgument", "missing required argument"),
    ("TooManyArguments", "too many arguments"),
    ("CommandOnCooldown", "on cooldown"),
    ("MaxConcurrencyReached", "too many concurrent runs"),
    ("DisabledCommand", "command disabled"),
    ("NoPrivateMessage", "not usable in DMs"),
    ("PrivateMessageOnly", "DM only"),
    ("NSFWChannelRequired", "NSFW channel required"),
    ("NotOwner", "owner only"),
    ("MissingPermissions", "missing permissions"),
    ("BotMissingPermissions", "bot missing permissions"),
    ("MissingRole", "missing required role"),
    ("MissingAnyRole", "missing required role"),
    ("BotMissingRole", "bot missing required role"),
    ("BotMissingAnyRole", "bot missing required role"),
    ("MemberNotFound", "member not found"),
    ("UserNotFound", "user not found"),
    ("RoleNotFound", "role not found"),
    ("ChannelNotFound", "channel not found"),
    ("GuildNotFound", "guild not found"),
    ("EmojiNotFound", "emoji not found"),
    ("ObjectNotFound", "not found"),
    ("CheckAnyFailure", "checks failed"),
    ("CheckFailure", "checks failed"),
    ("BadArgument", "bad argument — run it alone for detail"),
    ("UserInputError", "bad argument — run it alone for detail"),
)
_USER_ERROR_NAMES = {name for name, _ in _USER_ERROR_OUTCOMES} | {
    "BadUnionArgument", "ArgumentParsingError",
    "UnexpectedQuoteError", "InvalidEndOfQuotedStringError",
    "ExpectedClosingQuoteError", "TransformerError",
    "ConversionError", "PartialEmojiConversionFailure",
    "BadColourArgument", "BadColorArgument", "BadInviteArgument",
    "BadBoolArgument", "BadLiteralArgument", "RangeError",
}


def _is_user_error(error):
    return bool({cls.__name__ for cls in type(error).__mro__}
                & _USER_ERROR_NAMES)


def describe_error(error):
    """Sanitized public outcome for a command error.

    Unwraps invoke errors. User-facing error *categories* get a
    fixed phrase; the exception message itself is never returned,
    because it can embed line arguments. Unexpected internal
    errors collapse to GENERIC_ERROR."""
    original = getattr(error, "original", None)
    target = original if original is not None else error
    if _is_user_error(target):
        mro_names = [cls.__name__ for cls in type(target).__mro__]
        for name, outcome in _USER_ERROR_OUTCOMES:
            if name in mro_names:
                if name == "CommandOnCooldown":
                    retry = getattr(target, "retry_after", None)
                    if isinstance(retry, (int, float)) \
                            and math.isfinite(retry) and retry > 0:
                        return f"on cooldown — retry in {retry:.0f}s"
                return outcome
        return "bad argument — run it alone for detail"
    return GENERIC_ERROR


_MENTION = re.compile(r"<@[!&]?\d+>|<#\d+>")


def _is_command_token(token):
    return bool(token) and token[0].isalnum() and all(
        char.isalnum() or char in "-_" for char in token)


def sanitize_command_name(name, limit=60):
    """Canonical command name safe for a summary/log line.

    Anything that is not a plain command-name token (an unresolved
    typed token could be a sensitive argument) collapses to
    ``(unresolved)``."""
    if name in ("(unknown)", "(unresolved)"):
        return name
    tokens = str(name or "").split()
    if not tokens or not all(_is_command_token(t) for t in tokens):
        return "(unresolved)"
    return truncate(" ".join(tokens), limit)


def sanitize_detail(detail, limit=140):
    """Fixed outcome phrase, defanged and capped for display.

    Callers pass only fixed reasons / describe_error output; this
    is defence in depth (mentions, code-span breakouts, length),
    not a licence to pass raw exception text."""
    text = _MENTION.sub("(mention)", str(detail or ""))
    text = text.replace("@everyone", "@\u200beveryone")
    text = text.replace("@here", "@\u200bhere")
    return truncate(text, limit)


def log_line_error(logger, line_number, command_name, error):
    """Log a failed line without arguments or exception text.

    ``logger.exception``/``exc_info`` would write the exception
    message, which can embed the line's arguments, so only the
    line number, canonical command name, and error class go to
    the log."""
    if logger is None:
        return
    logger.error(
        "batch line %s command=%s failed error=%s",
        line_number if line_number is not None else "?",
        sanitize_command_name(command_name),
        type(error).__name__,
    )


async def dispatch_line(bot, line_ctx, *, make_check_failure,
                        command_error_types, adverse=None,
                        logger=None, resolved_path=None,
                        remaining=None, line_number=None,
                        execution_state=None,
                        case_insensitive=False):
    """Invoke one resolved line context; return (ok, detail).

    Outcome comes from the invocation itself, NOT from
    command_completion/command_error listeners: discord.py's
    ``bot.dispatch`` schedules listeners as tasks, so a summary
    checked right after dispatch returns can see "no event yet"
    and report lines as not-run even though they executed.

    Pipeline preserved: caller runs Red's
    ``message_eligible_as_command`` gate first (ignore lists,
    allow/block); here ``bot.can_run(call_once=True)`` runs the
    global once-checks exactly as ``Bot.invoke`` does, and
    ``command.invoke`` runs command/cog/parent checks (including
    Red's disabled-command and permissions rules), cooldowns,
    converters, and before/after hooks. ``command`` /
    ``command_completion`` events are dispatched and errors go
    through ``command.dispatch_error`` so metrics listeners and
    Red's error handler see batch lines like typed commands.

    The complete canonical path must be resolved before policy:
    pass ``resolved_path`` (from resolve_command_path) or
    ``remaining`` tokens to resolve here. A group invoked with
    neither is declined as ambiguous — its subcommand, and
    therefore the adverse policy, cannot be verified.

    Success requires all of: normal return, no timeout, no
    external cancellation, and ``line_ctx.command_failed`` clear.
    discord.py's hooked callback wrapper absorbs a callback
    ``CancelledError``, sets ``command_failed`` and returns
    normally; that line did not complete, so it counts as a
    failure, emits no ``command_completion``, and goes through
    the error path exactly once. Timeout/external-cancellation
    reasons take precedence over the bare command_failed
    reason, and the unified failure branch dispatches the error
    once even when several of those signals coincide."""
    command = line_ctx.command
    if command is None:
        return False, UNKNOWN_REASON
    if resolved_path is None:
        if remaining is None:
            mapping, _complete = _subcommand_map(command)
            if mapping:
                return False, AMBIGUOUS_REASON
            remaining = ()
        resolved_path, error = resolve_command_path(
            command, remaining,
            case_insensitive=case_insensitive)
        if error is not None:
            return False, error
    if not any(command is seen for seen in resolved_path.commands):
        return False, AMBIGUOUS_REASON
    rejection = classify_resolved(
        resolved_path.qualified_name, adverse=adverse)
    if rejection is not None:
        return False, rejection
    state = execution_state
    if state is not None:
        state.started = True
    bot.dispatch("command", line_ctx)
    if state is not None:
        state.events.append("command")
    try:
        if not await bot.can_run(line_ctx, call_once=True):
            raise make_check_failure(
                "The global checks for this command failed.")
        await command.invoke(line_ctx)
    except asyncio.CancelledError:
        # Cancellation propagated out of the command: the line
        # did not complete. Record the error event, never a
        # completion event, and let cancellation propagate.
        if state is not None:
            state.mark_cancelled()
            state.finished = True
            state.events.append("command_error")
        raise
    except command_error_types as error:
        if state is not None:
            state.finished = True
            state.events.append("command_error")
        if describe_error(error) == GENERIC_ERROR:
            log_line_error(
                logger, line_number,
                resolved_path.qualified_name, error)
        await command.dispatch_error(line_ctx, error)
        return False, describe_error(error)
    if state is not None:
        state.finished = True
    timed_out = bool(state is not None and state.timed_out)
    cancelled = bool(state is not None and state.cancelled)
    # N4: a callback cancellation absorbed inside the framework
    # returns normally with command_failed set and neither
    # shared-state flag raised (no deadline, no caller
    # cancellation — e.g. the callback awaited a cancelled
    # dependency). That is a failure, never success.
    command_failed = bool(
        getattr(line_ctx, "command_failed", False))
    if timed_out or cancelled or command_failed:
        # The deadline passed, the caller cancelled, or the
        # framework reports the command failed, and the
        # invocation returned normally anyway. No
        # command_completion event; the error path runs exactly
        # once, so metrics/error handlers and the summary all
        # agree the line did not complete. The more specific
        # timeout reason wins over cancellation, which wins
        # over the bare command_failed signal.
        if timed_out:
            reason = TIMEOUT_REASON
            error = BatchLineTimeout(reason)
        else:
            reason = CANCELLED_REASON
            error = asyncio.CancelledError(reason)
        if state is not None:
            state.events.append("command_error")
        log_line_error(
            logger, line_number, resolved_path.qualified_name,
            error)
        try:
            await command.dispatch_error(line_ctx, error)
        except Exception:
            # Error handlers expect framework error types; a
            # handler that cannot take a timeout/cancellation
            # must not turn the line back into a success or
            # kill the batch. dispatch_error itself dispatches
            # the single command_error event before any handler
            # failure can propagate.
            pass
        return False, reason
    bot.dispatch("command_completion", line_ctx)
    if state is not None:
        state.events.append("command_completion")
    return True, ""


def _disabled_entry_matches(entry, qualified_name):
    """True if a disabled-list entry covers a qualified name.

    Entries may be qualified names, ancestor group names (``mod``
    disables ``mod kick``), or command objects. A bare leaf name
    only matches a top-level command of that name, so ``kick`` in
    a list does not falsely disable an unrelated ``fun kick``."""
    if entry is None:
        return False
    name = getattr(entry, "qualified_name", None)
    if name is None and not isinstance(entry, str):
        name = getattr(entry, "name", None)
    if name is None:
        name = entry
    tokens = str(name).strip().lower().split()
    qualified = str(qualified_name or "").lower().split()
    if not tokens or not qualified:
        return False
    return qualified[:len(tokens)] == tokens


def _is_guild_id(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and value.isdigit()


def _is_name_entry(entry):
    """A disabled-list entry: command-name string or command."""
    if isinstance(entry, str):
        tokens = entry.strip().lower().split()
        return bool(tokens) and all(
            _ADVERSE_TOKEN.match(t) for t in tokens)
    name = getattr(entry, "qualified_name", None)
    if name is None:
        name = getattr(entry, "name", None)
    return isinstance(name, str) and bool(name.strip())


def _is_entries(value):
    if value is None:
        return True
    if isinstance(value, (str, bytes)) or _is_name_entry(value):
        return _is_name_entry(value)
    if isinstance(value, dict):
        return False
    try:
        items = list(value)
    except TypeError:
        return False
    return all(_is_name_entry(item) for item in items)


def _is_guild_ids(value):
    if _is_guild_id(value):
        return True
    if isinstance(getattr(value, "id", None), int):
        return True
    if isinstance(value, (str, bytes, dict)):
        return False
    try:
        items = list(value)
    except TypeError:
        return False
    return all(
        _is_guild_id(item)
        or isinstance(getattr(item, "id", None), int)
        for item in items)


def _entries_cover(entries, qualified_names):
    """(matched, recognized) for one disabled-list container.

    Recognized only if every entry is a command name/command;
    an unrecognized shape reports recognized=False so preview
    fails labelled instead of claiming a verified pass."""
    if entries is None:
        return False, True
    if not _is_entries(entries):
        return False, False
    if isinstance(entries, (str, bytes)) or _is_name_entry(entries):
        entries = [entries]
    for entry in entries:
        if any(_disabled_entry_matches(entry, q)
               for q in qualified_names):
            return True, True
    return False, True


def _container_lookup(container, guild, qualified_names):
    """(matched, recognized) for dict/list disabled containers.

    Supported shapes: a flat iterable of names/commands; a dict
    keyed by guild id (or guild object) to such an iterable; a
    dict keyed by command name to an iterable of guild ids.
    Every key/value must fit one of those shapes — a non-empty
    dict matching neither is unrecognized, never a verified
    "not disabled" (BA-NEW-03)."""
    if container is None:
        return False, True
    if isinstance(container, dict):
        guild_id = getattr(guild, "id", None)
        for key in (guild_id, str(guild_id) if guild_id is not None
                    else None, guild):
            if key is None:
                continue
            try:
                present = key in container
            except TypeError:
                continue
            if present:
                return _entries_cover(
                    container[key], qualified_names)
        recognized = True
        matched = False
        for key, value in container.items():
            if _is_guild_id(key) or (
                    isinstance(getattr(key, "id", None), int)
                    and not _is_name_entry(key)):
                # Another guild's disabled list.
                if not _is_entries(value):
                    recognized = False
                continue
            if _is_name_entry(key):
                if not _is_guild_ids(value):
                    recognized = False
                    continue
                if any(_disabled_entry_matches(key, q)
                       for q in qualified_names):
                    ids = [value] if (
                        _is_guild_id(value)
                        or isinstance(
                            getattr(value, "id", None), int)
                    ) else list(value)
                    if guild_id in ids or str(guild_id) in [
                            str(getattr(i, "id", i))
                            for i in ids]:
                        matched = True
                continue
            recognized = False
        return matched, recognized
    return _entries_cover(container, qualified_names)


_DISABLED_ATTRS = (
    "disabled_commands", "_disabled_commands",
    "guild_disabled_commands", "_guild_disabled_commands",
    "disabled_commands_by_guild", "_disabled_commands_by_guild",
)
_DISABLED_METHODS = (
    "command_disabled_in_guild", "is_command_disabled_in_guild",
    "command_disabled", "is_disabled_in_guild",
    "disabled_in_guild", "guild_command_disabled",
)


async def guild_command_disabled(bot, ctx, resolved_path):
    """(disabled, verified) for a resolved path in ctx's guild.

    Red rejects guild-disabled commands at invoke time, which a
    dry-run preview never reaches, so the preview must consult
    the disabled lists itself. Red versions/forks expose those
    lists in several shapes; this checks, in order: per-command
    ``enabled`` / disabled-guild attributes, bot helper methods,
    bot/guild disabled-command containers (flat, guild-keyed, or
    name-keyed), and Red-style config
    (``config.guild(guild).disabled_commands()`` and the
    ``guild_from_id`` variant). ``verified`` is False when a
    present-but-unreadable shape was seen, so callers can fail
    labelled instead of reporting a pass they cannot back."""
    if resolved_path is None or not resolved_path.commands:
        return False, False
    guild = getattr(ctx, "guild", None)
    qualified_names = []
    tokens = resolved_path.qualified_name.lower().split()
    for i in range(1, len(tokens) + 1):
        qualified_names.append(" ".join(tokens[:i]))
    leaf = resolved_path.leaf
    verified = True
    # Authoritative Red check first: Command.is_enabled(guild)
    # is exactly what Red's prepare() consults at invoke time
    # (global enabled flag + per-guild disable_in state), for
    # every command on the resolved path, parent and leaf.
    authoritative = False
    for command in resolved_path.commands:
        is_enabled = getattr(command, "is_enabled", None)
        if not callable(is_enabled):
            continue
        try:
            enabled = is_enabled(guild) if guild is not None \
                else is_enabled()
        except TypeError:
            try:
                enabled = is_enabled()
            except Exception:
                verified = False
                continue
        except Exception:
            verified = False
            continue
        if isinstance(enabled, bool):
            authoritative = True
            if not enabled:
                return True, True
        else:
            verified = False
    # Authoritative Red config: bot._config.disabled_commands()
    # (global) and bot._config.guild(guild).disabled_commands()
    # (per-guild), the lists [p]command disable maintains. When
    # both are readable they settle the question together with
    # is_enabled above; heuristic shapes below are only for
    # forks/versions without them.
    config = getattr(bot, "_config", None)
    if config is not None:
        config_readable = True
        config_disabled = False
        scopes = [config]
        if guild is not None:
            guild_fn = getattr(config, "guild", None)
            if callable(guild_fn):
                try:
                    scopes.append(guild_fn(guild))
                except Exception:
                    config_readable = False
            else:
                config_readable = False
        for scope in scopes:
            value = getattr(scope, "disabled_commands", None)
            if value is None:
                config_readable = False
                continue
            try:
                entries = value() if callable(value) else value
                if inspect.isawaitable(entries):
                    entries = await entries
            except Exception:
                config_readable = False
                continue
            matched, recognized = _entries_cover(
                entries, qualified_names)
            if matched:
                config_disabled = True
            if not recognized:
                config_readable = False
        if config_disabled:
            return True, True
        if config_readable and authoritative:
            return False, True
        if config_readable and guild is None:
            return False, True
    for command in resolved_path.commands:
        if getattr(command, "enabled", True) is False:
            return True, True
        # Red's in-memory per-guild state: SnowflakeList with
        # .has(guild_id), maintained by disable_in/enable_in.
        disabled_in = getattr(command, "_disabled_in", None)
        if disabled_in is not None and guild is not None:
            has = getattr(disabled_in, "has", None)
            guild_id = getattr(guild, "id", None)
            if callable(has) and guild_id is not None:
                try:
                    if has(guild_id):
                        return True, True
                except Exception:
                    verified = False
            else:
                try:
                    ids = list(disabled_in)
                except TypeError:
                    verified = False
                else:
                    if guild_id in ids or guild in ids:
                        return True, True
        for attr in ("disabled_in_guilds", "disabled_guilds",
                     "_disabled_guilds"):
            guilds = getattr(command, attr, None)
            if guilds is None or guild is None:
                continue
            try:
                ids = list(guilds)
            except TypeError:
                verified = False
                continue
            if getattr(guild, "id", None) in ids or guild in ids:
                return True, True
    if guild is None:
        return False, verified
    # Bot helper methods, either argument order.
    for attr in _DISABLED_METHODS:
        method = getattr(bot, attr, None)
        if not callable(method):
            continue
        for args in ((leaf, guild), (guild, leaf),
                     (ctx, leaf), (leaf, ctx)):
            try:
                result = method(*args)
                if inspect.isawaitable(result):
                    result = await result
            except TypeError:
                continue
            except Exception:
                verified = False
                break
            if isinstance(result, bool):
                if result:
                    return True, True
                break
            verified = False
            break
    # Containers on bot and guild.
    for owner in (bot, guild):
        for attr in _DISABLED_ATTRS:
            if not hasattr(owner, attr):
                continue
            container = getattr(owner, attr)
            if callable(container):
                continue
            matched, recognized = _container_lookup(
                container, guild, qualified_names)
            if matched:
                return True, True
            if not recognized:
                verified = False
    # Red-style config: config.guild(guild).disabled_commands()
    for config in (getattr(bot, "_config", None),
                   getattr(bot, "config", None)):
        if config is None:
            continue
        scopes = []
        guild_fn = getattr(config, "guild", None)
        if callable(guild_fn):
            try:
                scopes.append(guild_fn(guild))
            except Exception:
                verified = False
        from_id = getattr(config, "guild_from_id", None)
        if callable(from_id) and getattr(guild, "id", None) \
                is not None:
            try:
                scopes.append(from_id(guild.id))
            except Exception:
                verified = False
        for scope in scopes:
            value = getattr(scope, "disabled_commands", None)
            if value is None:
                continue
            try:
                entries = value() if callable(value) else value
                if inspect.isawaitable(entries):
                    entries = await entries
            except Exception:
                verified = False
                continue
            matched, recognized = _entries_cover(
                entries, qualified_names)
            if matched:
                return True, True
            if not recognized:
                verified = False
    return False, verified


def bot_missing_permissions(ctx, resolved_path):
    """Best-effort declared bot-permission check for preview.

    ``can_run`` predicates (e.g. bot_has_permissions) are the
    authoritative permission gate and preview already runs them;
    this additionally honours permissions *declared* on the
    command object (``bot_permissions`` and friends, as an int
    bitfield, name iterable, or name->bool mapping) against the
    bot member's channel/guild permissions when those are
    readable. Returns True only on a definite shortfall; unknown
    shapes are ignored rather than guessed."""
    guild = getattr(ctx, "guild", None)
    if guild is None or resolved_path is None:
        return False
    me = getattr(ctx, "me", None) or getattr(guild, "me", None)
    if me is None:
        return False
    channel = getattr(ctx, "channel", None)
    held = None
    perms_for = getattr(channel, "permissions_for", None)
    if callable(perms_for):
        try:
            held = perms_for(me)
        except Exception:
            held = None
    if held is None:
        held = getattr(me, "guild_permissions", None)
    if held is None:
        return False
    held_value = getattr(held, "value", held)
    for command in resolved_path.commands:
        for attr in ("bot_permissions", "required_bot_permissions",
                     "bot_required_permissions"):
            required = getattr(command, attr, None)
            if required is None:
                continue
            value = getattr(required, "value", required)
            if isinstance(value, int) and isinstance(
                    held_value, int):
                if value & ~held_value:
                    return True
                continue
            if isinstance(required, dict):
                names = [k for k, v in required.items() if v]
            elif isinstance(required, (list, tuple, set,
                                       frozenset)):
                names = list(required)
            else:
                continue
            for name in names:
                if not getattr(held, str(name), True):
                    return True
    return False


TIMEOUT_GRACE_SECONDS = 2.0


async def _wait_task_grace(task, grace):
    """Wait up to grace for a cancelled line task, shielded so
    a further external cancellation is reported to the caller
    without abandoning the wait silently. Returns True when
    the task finished. Raises CancelledError if the caller is
    cancelled again during the grace wait."""
    if task.done():
        return True
    if grace <= 0:
        return False
    try:
        done, _pending = await asyncio.wait(
            {task}, timeout=grace)
    except asyncio.CancelledError:
        task.add_done_callback(_retrieve_task_result)
        raise
    return task in done


async def run_with_timeout(coro, timeout, execution_state=None,
                           grace_seconds=TIMEOUT_GRACE_SECONDS):
    """Await ``coro`` under a per-line timeout (0/None = none).

    Deadline semantics are enforced by task state, not by
    trusting the coroutine to propagate cancellation: if the
    task is not done when the deadline passes, the shared
    ``execution_state`` is marked timed out *before* cancelling,
    and BatchLineTimeout is raised even if the callback or a
    framework wrapper consumes CancelledError and returns a
    success value during the grace wait. A task that ignores
    cancellation past the grace period is abandoned (its result
    is retrieved by a done-callback so it cannot log an
    unretrieved exception) rather than stalling the batch;
    work it handed off may still complete, which TIMEOUT_REASON
    states plainly.

    External cancellation of the caller likewise marks the
    state cancelled *before* cancelling the line task and
    waits out the grace period, so a callback consuming that
    cancellation still cannot emit command_completion or be
    reported as success; CancelledError then propagates to
    the caller. This holds with the timeout disabled too: the
    line always runs as its own task watched via asyncio.wait,
    because awaiting it directly would let the caller's
    cancellation reach the callback before any state could be
    marked."""
    seconds = normalize_timeout(timeout) \
        if timeout is not None else 0.0
    task = asyncio.ensure_future(coro)
    grace = max(0.0, float(grace_seconds or 0.0))
    try:
        if seconds > 0:
            done, _pending = await asyncio.wait(
                {task}, timeout=seconds)
        else:
            done, _pending = await asyncio.wait({task})
    except asyncio.CancelledError:
        # External cancellation: mark before cancelling so
        # dispatch/preview can never report (or emit
        # completion for) a consumed cancellation, then give
        # the line the grace period to observe it.
        if execution_state is not None:
            execution_state.mark_cancelled()
        task.cancel()
        if await _wait_task_grace(task, grace):
            _retrieve_task_result(task)
        else:
            task.add_done_callback(_retrieve_task_result)
        raise
    if task in done:
        return task.result()
    # Deadline passed with the line still running: record the
    # timeout before cancelling so dispatch/preview can never
    # report (or emit completion for) a consumed cancellation.
    if execution_state is not None:
        execution_state.mark_timeout()
    task.cancel()
    try:
        finished = await _wait_task_grace(task, grace)
    except asyncio.CancelledError:
        # Caller cancelled during the timeout grace wait: the
        # line is both timed out and cancelled; either way it
        # cannot complete, and cancellation propagates.
        if execution_state is not None:
            execution_state.mark_cancelled()
        raise
    if finished:
        # Retrieve whatever it produced (success value, error,
        # or cancellation) and discard it: the line timed out.
        _retrieve_task_result(task)
    else:
        task.add_done_callback(_retrieve_task_result)
    raise BatchLineTimeout(TIMEOUT_REASON)


def _retrieve_task_result(task):
    try:
        task.result()
    except BaseException:
        pass


def _preview_triggers(line_ctx, chain, resolved_path):
    """Trigger strings as typed, aligned with the chain.

    ``ctx.invoked_parents`` is a list of trigger *strings* (the
    alias/case actually typed), never command objects. The root
    trigger comes from ``ctx.invoked_with`` (what get_context
    consumed); deeper triggers were recorded by the resolver.
    Canonical names stand in only where neither is known."""
    recorded = list(getattr(resolved_path, "triggers", ()) or ())
    triggers = []
    for index, command in enumerate(chain):
        trigger = recorded[index] if index < len(recorded) else None
        if index == 0:
            trigger = getattr(line_ctx, "invoked_with", None) \
                or trigger
        if not isinstance(trigger, str) or not trigger:
            trigger = getattr(command, "name", None) or "command"
        triggers.append(trigger)
    return triggers


def _preview_check_state(chain, triggers, resolved_path, index):
    """(invoked_parents, invoked_subcommand, invoked_with,
    subcommand_passed) a check for chain[index] sees at runtime.

    Reconstructed from Red Group.invoke + discord.py
    Group/Command.invoke, per group mode:

    - Intermediate group, invoke_without_command=False: its
      prepare/checks run before the trigger is read, so parents
      are the ancestor trigger strings, invoked_subcommand is
      None and subcommand_passed is None.
    - Intermediate group, invoke_without_command=True: Red
      checks the parent before invoking the child, with
      invoked_subcommand set to that child and subcommand_passed
      the child's typed trigger; parents are ancestors only
      (the group's own trigger is appended afterwards).
    - Leaf group (fallback, incl. a quoted trigger): no child
      is invoked. With invoke_without_command=True the prepare
      state has the group's own trigger already in
      invoked_parents and subcommand_passed the raw fallback
      word. With False, Red's autohelp pre-check sees ancestor
      parents and subcommand_passed the fallback word (without
      autohelp, prepare sees subcommand_passed None).
    - Leaf command nested under groups: parents are the
      ancestor group triggers, invoked_subcommand is the leaf
      itself and subcommand_passed its typed trigger, exactly
      as its prepare sees them. A top-level leaf has no parents
      and no invoked subcommand.
    """
    command = chain[index]
    is_leaf = index == len(chain) - 1
    mapping, _complete = _subcommand_map(command)
    is_group = mapping is not None or getattr(
        command, "invoke_without_command", None) is not None
    invoke_without = bool(getattr(
        command, "invoke_without_command", False))
    ancestors = triggers[:index]
    invoked_with = triggers[index]
    if not is_leaf:
        if invoke_without:
            return (list(ancestors), chain[index + 1],
                    invoked_with, triggers[index + 1])
        return list(ancestors), None, invoked_with, None
    if is_group:
        remaining = getattr(
            resolved_path, "remaining_tokens", ()) or ()
        passed = _framework_word(remaining[0]) if remaining \
            else None
        if invoke_without:
            return (triggers[:index + 1], None, invoked_with,
                    passed or None)
        if getattr(command, "autohelp", False):
            return list(ancestors), None, invoked_with, \
                passed or None
        return list(ancestors), None, invoked_with, None
    if index == 0:
        return [], None, invoked_with, None
    return list(ancestors), command, invoked_with, invoked_with


async def preview_resolved_path(bot, line_ctx, resolved_path, *,
                                command_error_types=(),
                                execution_state=None):
    """Dry-run checks for a resolved path; return (ok, detail).

    Evaluates, without invoking anything: the global checks with
    ``call_once=True`` — the same call real dispatch makes, so
    once-checks are not silently skipped in the preview — then
    ``can_run`` for every command on the resolved path, parent
    first, so a permitted parent cannot mask a denied child (or
    vice versa). ``prepare`` is never called, so cooldowns,
    max-concurrency, hooks, converters, and the callback itself
    are not evaluated or consumed. Check predicates themselves do
    run, exactly as they would for a real invocation, and each
    one sees the context state runtime would give it:
    ``invoked_parents`` as typed trigger strings (aliases/case
    preserved), ``invoked_subcommand`` / ``subcommand_passed`` /
    ``invoked_with`` per group mode (see _preview_check_state).
    The context's original state is restored afterwards.

    Guild-disabled lists are checked explicitly (see
    guild_command_disabled): Red enforces them at invoke time,
    which preview never reaches, so without this a preview could
    pass a line execution would reject. Declared bot permissions
    are checked best-effort on top of the can_run predicates,
    which remain the authoritative permission gate. Limits:
    permission/role state can change between preview and run,
    argument-dependent checks are not evaluated, and a disabled
    list in a shape guild_command_disabled cannot read fails the
    preview as unverified rather than passing it.

    A pass is therefore *unverified*, and is labelled as such:
    arguments, cooldowns, hooks, and execution can still fail
    when the line runs for real."""
    if resolved_path is None or not resolved_path.commands:
        return False, AMBIGUOUS_REASON
    chain = resolved_path.commands
    triggers = _preview_triggers(line_ctx, chain, resolved_path)
    saved = (
        getattr(line_ctx, "command", None),
        getattr(line_ctx, "invoked_parents", None),
        getattr(line_ctx, "invoked_subcommand", None),
        getattr(line_ctx, "invoked_with", None),
        getattr(line_ctx, "subcommand_passed", None),
    )
    try:
        # Global checks see the root command, exactly as in real
        # dispatch (Bot.invoke / dispatch_line): no parents yet,
        # no subcommand read.
        line_ctx.command = chain[0]
        line_ctx.invoked_parents = []
        line_ctx.invoked_subcommand = None
        line_ctx.invoked_with = triggers[0]
        line_ctx.subcommand_passed = None
        can_run = getattr(bot, "can_run", None)
        if can_run is None:
            return False, "checks could not be verified"
        try:
            global_ok = await can_run(line_ctx, call_once=True)
        except command_error_types as error:
            return False, describe_error(error)
        if not global_ok:
            return False, "global checks would fail"
        disabled, verified = await guild_command_disabled(
            bot, line_ctx, resolved_path)
        if disabled:
            return False, GUILD_DISABLED_REASON
        if not verified:
            return False, (
                PREVIEW_UNVERIFIED_REASON
                + " (guild disabled list unreadable)")
        if bot_missing_permissions(line_ctx, resolved_path):
            return False, "bot missing permissions"
        for index, command in enumerate(chain):
            if getattr(command, "enabled", True) is False:
                return False, "command disabled"
            check = getattr(command, "can_run", None)
            if check is None:
                return False, "checks could not be verified"
            (parents, subcommand, invoked_with,
             passed) = _preview_check_state(
                chain, triggers, resolved_path, index)
            line_ctx.command = command
            line_ctx.invoked_parents = parents
            line_ctx.invoked_subcommand = subcommand
            line_ctx.invoked_with = invoked_with
            line_ctx.subcommand_passed = passed
            try:
                ok = await check(line_ctx)
            except command_error_types as error:
                return False, describe_error(error)
            if not ok:
                name = sanitize_command_name(
                    getattr(command, "qualified_name", None)
                    or getattr(command, "name", None))
                return False, f"checks would fail for {name}"
        if execution_state is not None \
                and execution_state.timed_out:
            # A check consumed the timeout cancellation and
            # returned normally; the preview still timed out.
            return False, TIMEOUT_REASON
        if execution_state is not None \
                and execution_state.cancelled:
            return False, CANCELLED_REASON
        return True, DRY_RUN_DETAIL
    except asyncio.CancelledError:
        if execution_state is not None:
            execution_state.mark_cancelled()
        raise
    finally:
        (line_ctx.command, line_ctx.invoked_parents,
         line_ctx.invoked_subcommand, line_ctx.invoked_with,
         line_ctx.subcommand_passed) = saved

def normalize_cooldown(value):
    """Config cooldown -> finite seconds clamped to 0..3600."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SECONDS
    if not math.isfinite(seconds):
        return DEFAULT_COOLDOWN_SECONDS
    return min(MAX_COOLDOWN_SECONDS, max(0.0, seconds))


def prune_cooldowns(last_batch, now, cooldown):
    """Drop expired cooldown timestamps in place.

    Bounds the in-memory dict to users inside the current
    cooldown window; with cooldown disabled nothing is kept."""
    if cooldown <= 0:
        last_batch.clear()
        return
    expired = [
        user_id for user_id, stamp in list(last_batch.items())
        if not isinstance(stamp, (int, float))
        or not math.isfinite(stamp)
        or now - stamp >= cooldown
    ]
    for user_id in expired:
        del last_batch[user_id]


def cooldown_remaining(last_batch, user_id, now, cooldown,
                       prune_state=None):
    """Seconds left on a user's batch cooldown.

    The querying user's entry is always judged exactly (and
    dropped if expired/invalid). Pruning *other* expired entries
    is amortized and chunked (see _prune_cooldowns_amortized):
    bounded work per check at any table size, no full-table
    scan cliff above the threshold. Stale entries between sweep
    chunks cost memory only; they never extend anyone's
    cooldown."""
    if cooldown <= 0:
        if last_batch:
            last_batch.clear()
        return 0.0
    stamp = last_batch.get(user_id)
    remaining = 0.0
    if stamp is not None:
        if not isinstance(stamp, (int, float)) \
                or not math.isfinite(stamp) \
                or now - stamp >= cooldown:
            del last_batch[user_id]
        else:
            remaining = max(0.0, cooldown - (now - stamp))
    _prune_cooldowns_amortized(
        last_batch, now, cooldown, prune_state)
    return remaining


def _prune_cooldowns_amortized(last_batch, now, cooldown,
                               prune_state):
    """Sweep expired entries in bounded chunks.

    The previous design ran a full scan on *every* check once
    the table passed the threshold — a performance cliff where
    the optimization vanished exactly when the table was large.
    Now: a sweep queue (snapshot of keys) is taken at most once
    per COOLDOWN_PRUNE_INTERVAL checks (or immediately when the
    table is oversized and no sweep is in progress), and each
    check processes at most COOLDOWN_PRUNE_CHUNK queued keys.
    Per-check work is O(chunk) regardless of table size; stale
    entries cost memory only and never extend a cooldown (the
    querying user is always judged exactly). Without a
    prune_state the caller opted out of amortization state, so
    a single bounded chunk is swept per oversized check."""
    if prune_state is None:
        if len(last_batch) > COOLDOWN_PRUNE_THRESHOLD:
            _prune_chunk(
                last_batch, list(last_batch)[:COOLDOWN_PRUNE_CHUNK],
                now, cooldown)
        return
    calls = prune_state.get("calls", 0) + 1
    prune_state["calls"] = calls
    queue = prune_state.get("queue")
    if not queue:
        # A new sweep starts at most once per interval, even
        # when the table stays oversized: restarting sweeps
        # back-to-back would reintroduce the cliff in chunked
        # form. The first oversized check sweeps immediately.
        last_sweep = prune_state.get("last_sweep_call")
        due = last_sweep is None or \
            calls - last_sweep >= COOLDOWN_PRUNE_INTERVAL
        oversized = len(last_batch) > COOLDOWN_PRUNE_THRESHOLD
        if not due or (not oversized
                       and calls % COOLDOWN_PRUNE_INTERVAL != 0):
            return
        # Snapshot keys only (no items() scan of values); the
        # chunk sweep below reads each stamp exactly once.
        queue = list(last_batch)
        prune_state["queue"] = queue
        prune_state["sweeps"] = prune_state.get("sweeps", 0) + 1
        prune_state["last_sweep_call"] = calls
    chunk = queue[:COOLDOWN_PRUNE_CHUNK]
    del queue[:COOLDOWN_PRUNE_CHUNK]
    _prune_chunk(last_batch, chunk, now, cooldown)


def _prune_chunk(last_batch, keys, now, cooldown):
    for user_id in keys:
        stamp = last_batch.get(user_id)
        if stamp is None:
            continue
        if not isinstance(stamp, (int, float)) \
                or not math.isfinite(stamp) \
                or now - stamp >= cooldown:
            del last_batch[user_id]


def truncate(text, limit=80):
    # Text is echoed inside `code spans` in the summary; a
    # backtick must not break out of the span.
    text = " ".join(str(text).replace("`", "'").split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _result_entry(result, dry_run):
    line_number, command_name, ok, detail = result
    if dry_run:
        mark = "⚠️" if ok else "❌"
    else:
        mark = "✅" if ok else "❌"
    entry = (f"{mark} {line_number}. "
             f"`{sanitize_command_name(command_name)}`")
    detail = sanitize_detail(detail)
    if detail:
        entry += f" — {detail}"
    return entry


def paginate_summary(results, dry_run=False,
                     limit=SUMMARY_PAGE_LIMIT):
    """Summary pages, each at most ``limit`` characters.

    ``results`` is a list of ``(line_number, command_name, ok,
    detail)`` — command names and sanitized outcomes only, never
    line arguments. Pages split on whole result lines; the
    caller must send every page with mentions suppressed."""
    limit = max(200, int(limit))
    if dry_run:
        header = (
            "**Batch dry run — unverified**\n"
            "Nothing was executed. Checks were evaluated for the "
            "resolved command path; arguments, cooldowns, hooks "
            "and execution were not, so a line can still fail "
            "when run for real.")
        continued = "**Batch dry run — unverified (continued)**"
    else:
        header = "**Batch results**"
        continued = "**Batch results (continued)**"
    ok_count = sum(1 for _n, _c, ok, _d in results if ok)
    footer = (
        f"{ok_count}/{len(results)} passed checks (unverified)."
        if dry_run else f"{ok_count}/{len(results)} succeeded.")
    # Reserve room for the longest header and the footer on every
    # page so the footer always fits on the last page.
    reserve = max(len(header), len(continued)) + len(footer) + 2
    entry_limit = max(40, limit - reserve)
    entries = []
    for result in results:
        entry = _result_entry(result, dry_run)
        if len(entry) > entry_limit:
            # Name/detail are already sanitized (no backticks of
            # their own), so a plain cut cannot break the code
            # span around the command name.
            entry = entry[:entry_limit - 1] + "…"
        entries.append(entry)
    pages = []
    current = [header]
    current_len = len(header)
    for entry in entries:
        if current_len + 1 + len(entry) + 1 + len(footer) > limit \
                and len(current) > 1:
            pages.append("\n".join(current))
            current = [continued]
            current_len = len(continued)
        current.append(entry)
        current_len += 1 + len(entry)
    current.append(footer)
    pages.append("\n".join(current))
    return pages


def paginate_name_list(names, header, limit=LIST_PAGE_LIMIT):
    """Settings list pages, each at most ``limit`` characters.

    Names are escaped (escape_echo) and split on whole names, so
    a large exclusion list can never produce an over-limit or
    mention-carrying message. Caller sends with mentions
    suppressed regardless."""
    limit = max(200, min(int(limit), LIST_PAGE_LIMIT))
    header = escape_echo(header, limit=limit - 20) \
        if "`" in str(header) else str(header)
    continued = header + " (continued)"
    entries = [escape_echo(name) for name in sorted(
        {str(n) for n in (names or ()) if str(n).strip()})]
    if not entries:
        return [f"{header} (none)"]
    pages = []
    current = header
    for entry in entries:
        piece = entry if current == header \
            or current == continued else ", " + entry
        if len(current) + 1 + len(piece) > limit \
                and current not in (header, continued):
            pages.append(current)
            current = continued
            piece = entry
        if len(current) + 1 + len(piece) > limit:
            piece = piece[: max(0, limit - len(current) - 2)] + "…"
        current = current + " " + piece \
            if current in (header, continued) else current + piece
    pages.append(current)
    return pages


def format_summary(results):
    """Single-string summary (may exceed Discord's limit).

    Sending code must use paginate_summary; this remains for
    small results and tests."""
    return "\n".join(paginate_summary(results))


def format_dry_run_summary(results):
    """Single-string dry-run summary; see format_summary."""
    return "\n".join(paginate_summary(results, dry_run=True))
