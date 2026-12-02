"""Which commits get re-dated: the chunk the user asked for.

The base set is the commits reachable from the branch tip that are not on any
remote (``git rev-list --reverse --topo-order <tip> --not --remotes``), oldest
first. Everything is selected from that set:

* ``--skip N`` drops the newest N of the base set first;
* ``--last N`` keeps the newest N of what remains;
* ``--from``/``--to`` (or ``--range A..B``) bound it by commit or by original
  author date, inclusive at both ends.

A bound that is not an unpushed commit is refused - the user probably meant a
pushed commit - unless ``--force`` is given, which widens the selection to the
branch history and requires a force-push afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone, tzinfo

from . import git
from .errors import RedateError, SafetyError

DATE_ONLY_LENGTH = 10
END_OF_DAY = time(23, 59, 59, 999999)


@dataclass(frozen=True)
class SelectionOptions:
    """The selection part of a rewrite request."""

    from_value: str | None = None
    to_value: str | None = None
    range_spec: str | None = None
    last: int | None = None
    skip: int | None = None
    tz: tzinfo = timezone.utc
    force: bool = False


@dataclass(frozen=True)
class Bound:
    """One resolved ``--from``/``--to`` value."""

    value: str
    kind: str
    label: str
    sha: str | None = None
    epoch: int | None = None
    published: bool = False


@dataclass(frozen=True)
class Selection:
    """The chosen commits plus the context the plan needs."""

    shas: tuple[str, ...]
    graph: tuple[git.GraphCommit, ...]
    base: tuple[str, ...]
    history: tuple[str, ...]
    remote_shas: frozenset[str]
    description: str
    from_bound: Bound | None
    to_bound: Bound | None
    forced_beyond_base: bool


def select(repo: str, tip: str, branch: str, options: SelectionOptions) -> Selection:
    """Resolve the chunk of commits to re-date, oldest first."""

    graph = git.log_graph(repo, tip)
    if not graph:
        raise SafetyError(f"the branch {branch!r} has no commits")
    history = tuple(node.sha for node in graph)
    remote_shas = git.rev_list_remotes(repo)
    base = tuple(sha for sha in history if sha not in remote_shas)

    history_index = {sha: index for index, sha in enumerate(history)}
    base_index = {sha: index for index, sha in enumerate(base)}
    author_epoch = {node.sha: node.author_epoch for node in graph}

    from_value, to_value, range_label = _bounds_from_options(options)
    from_bound = (
        _resolve_bound(repo, from_value, options.tz, history_index, base_index, upper=False)
        if from_value is not None
        else None
    )
    to_bound = (
        _resolve_bound(repo, to_value, options.tz, history_index, base_index, upper=True)
        if to_value is not None
        else None
    )

    widening = _require_unpushed_bounds(repo, from_bound, to_bound, options, len(base))
    if not base and not widening:
        raise SafetyError(
            f"no unpushed commits on {branch!r}: every commit reachable from it is already on "
            "a remote. Name a pushed commit with --from/--to and add --force to rewrite it."
        )
    if widening and (options.skip is not None or options.last is not None):
        raise RedateError(
            "--skip/--last select from the unpushed commits only; combining them with a "
            "pushed commit named by --from/--to is ambiguous. Use one or the other."
        )

    pool = list(base)
    if options.skip is not None:
        if options.skip < 0:
            raise RedateError("--skip must be zero or a positive integer")
        if options.skip >= len(pool):
            raise SafetyError(
                f"--skip {options.skip} would skip all {len(pool)} unpushed commits; "
                "nothing would be left to re-date."
            )
        if options.skip:
            pool = pool[: len(pool) - options.skip]
    if options.last is not None:
        if options.last <= 0:
            raise RedateError("--last must be a positive integer")
        pool = pool[-options.last :]

    index_of = history_index if widening else base_index
    _require_ordered_bounds(from_bound, to_bound, index_of)

    candidates = list(history) if widening else pool
    if from_bound is not None:
        if from_bound.kind == "rev":
            assert from_bound.sha is not None
            lower = index_of[from_bound.sha]
            candidates = [sha for sha in candidates if index_of[sha] >= lower]
        else:
            assert from_bound.epoch is not None
            candidates = [sha for sha in candidates if author_epoch[sha] >= from_bound.epoch]
    if to_bound is not None:
        if to_bound.kind == "rev":
            assert to_bound.sha is not None
            upper = index_of[to_bound.sha]
            candidates = [sha for sha in candidates if index_of[sha] <= upper]
        else:
            assert to_bound.epoch is not None
            candidates = [sha for sha in candidates if author_epoch[sha] <= to_bound.epoch]

    if not candidates:
        origin = _origin_label(options, from_bound, to_bound, range_label)
        raise SafetyError(
            f"empty selection: {origin} matched no commits among the {len(base)} unpushed "
            "commits. Widen the bounds, or drop --skip/--last."
        )

    description = _describe(candidates, base, options, from_bound, to_bound, range_label, widening)
    return Selection(
        shas=tuple(candidates),
        graph=graph,
        base=base,
        history=history,
        remote_shas=remote_shas,
        description=description,
        from_bound=from_bound,
        to_bound=to_bound,
        forced_beyond_base=widening,
    )


def _bounds_from_options(
    options: SelectionOptions,
) -> tuple[str | None, str | None, str | None]:
    if options.range_spec is not None:
        if options.from_value is not None or options.to_value is not None:
            raise RedateError(
                "--range already names both bounds; do not combine it with --from/--to"
            )
        left, right = _split_range(options.range_spec)
        return left, right, options.range_spec
    return options.from_value, options.to_value, None


def _split_range(spec: str) -> tuple[str | None, str | None]:
    text = spec.strip()
    if text.count("..") != 1:
        raise RedateError(
            f"--range must look like A..B (or A.. / ..B), got {spec!r}; "
            "use --from/--to for a single bound"
        )
    left, _, right = text.partition("..")
    if not left and not right:
        raise RedateError(f"--range {spec!r} names no bound at all")
    return (left or None), (right or None)


def _resolve_bound(
    repo: str,
    value: str,
    tz: tzinfo,
    history_index: dict[str, int],
    base_index: dict[str, int],
    *,
    upper: bool,
) -> Bound:
    if value.startswith("-"):
        raise RedateError(
            f"bound {value!r} starts with '-', which git would read as an option. "
            "Pass a commit or an ISO-8601 date."
        )
    sha = git.rev_parse_commit(repo, value)
    if sha is not None:
        if sha not in history_index:
            raise SafetyError(
                f"{value!r} resolves to commit {sha[:12]}, which is not in the history of this "
                "branch."
            )
        return Bound(
            value=value,
            kind="rev",
            label=value,
            sha=sha,
            published=sha not in base_index,
        )

    moment = _try_parse_date(value, tz, upper=upper)
    if moment is None:
        raise RedateError(
            f"cannot resolve {value!r}: `git rev-parse --verify {value}^{{commit}}` did not "
            "find a commit, and it is not an ISO-8601 date (2026-11-10 or 2026-11-10T14:00)."
        )
    return Bound(value=value, kind="date", label=value, epoch=int(moment.timestamp()))


def _try_parse_date(value: str, tz: tzinfo, *, upper: bool) -> datetime | None:
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    else:
        moment = moment.astimezone(tz)
    # A bare date means the whole day: `--to 2026-11-10` includes the commits
    # made that afternoon, `--from 2026-11-10` starts at midnight.
    if upper and _is_date_only(text):
        moment = datetime.combine(moment.date(), END_OF_DAY, tzinfo=moment.tzinfo)
    return moment


def _is_date_only(text: str) -> bool:
    return len(text) == DATE_ONLY_LENGTH and text[4] == "-" and text[7] == "-"


def _require_unpushed_bounds(
    repo: str,
    from_bound: Bound | None,
    to_bound: Bound | None,
    options: SelectionOptions,
    base_count: int,
) -> bool:
    widening = False
    for flag, bound in (("--from", from_bound), ("--to", to_bound)):
        if bound is None or bound.kind != "rev" or not bound.published:
            continue
        assert bound.sha is not None
        if not options.force:
            branches = git.refs_containing(repo, bound.sha)
            where = ", ".join(branches) if branches else "a remote-tracking ref"
            raise SafetyError(
                f"{flag} {bound.value!r} is commit {bound.sha[:12]}, which is already on a "
                f"remote ({where}) and so is not among the {base_count} unpushed commits. "
                "Rewriting pushed history needs --force (and a force-push afterwards)."
            )
        widening = True
    return widening


def _require_ordered_bounds(
    from_bound: Bound | None, to_bound: Bound | None, index_of: dict[str, int]
) -> None:
    if from_bound is None or to_bound is None:
        return
    if from_bound.kind == "rev" and to_bound.kind == "rev":
        assert from_bound.sha is not None and to_bound.sha is not None
        if index_of[from_bound.sha] > index_of[to_bound.sha]:
            raise RedateError(
                f"--from {from_bound.value!r} is newer than --to {to_bound.value!r}: "
                "the chunk would be empty"
            )
    elif from_bound.kind == "date" and to_bound.kind == "date":
        assert from_bound.epoch is not None and to_bound.epoch is not None
        if from_bound.epoch > to_bound.epoch:
            raise RedateError(
                f"--from {from_bound.value!r} is later than --to {to_bound.value!r}: "
                "the chunk would be empty"
            )


def _origin_label(
    options: SelectionOptions,
    from_bound: Bound | None,
    to_bound: Bound | None,
    range_label: str | None,
) -> str:
    positional = _positional_label(options)
    origin = ""
    if range_label is not None:
        origin = f"{range_label} (revs)"
    elif from_bound is not None or to_bound is not None:
        kinds = {bound.kind for bound in (from_bound, to_bound) if bound is not None}
        kind = "revs" if kinds == {"rev"} else ("dates" if kinds == {"date"} else "mixed")
        left = from_bound.label if from_bound is not None else "oldest unpushed"
        right = to_bound.label if to_bound is not None else "tip"
        origin = f"{left}..{right} ({kind})"
    if positional and origin:
        return f"{origin} after {positional}"
    return origin or positional or "all unpushed commits"


def _positional_label(options: SelectionOptions) -> str:
    parts = []
    if options.skip is not None:
        parts.append(f"--skip {options.skip}")
    if options.last is not None:
        parts.append(f"--last {options.last}")
    return " ".join(parts)


def _describe(
    selected: list[str],
    base: tuple[str, ...],
    options: SelectionOptions,
    from_bound: Bound | None,
    to_bound: Bound | None,
    range_label: str | None,
    widening: bool,
) -> str:
    origin = _origin_label(options, from_bound, to_bound, range_label)
    if origin == "all unpushed commits" and not widening:
        return f"all {len(base)} unpushed commits"
    if widening:
        base_set = set(base)
        unpushed_selected = sum(1 for sha in selected if sha in base_set)
        pushed = len(selected) - unpushed_selected
        return (
            f"{origin} -> {len(selected)} commits ({pushed} pushed, included by --force; "
            f"{unpushed_selected} unpushed)"
        )
    return f"{origin} -> {len(selected)} of {len(base)} unpushed commits"


__all__ = [
    "Bound",
    "Selection",
    "SelectionOptions",
    "select",
]
