#!/usr/bin/env python3
"""Source-only code-graph traversal for Spyglass.

Lifecycle
---------

Prototype here. Upstream candidate: ``spyglass.utils.code_graph`` (or
``spyglass.cli.code_graph``) — Spyglass has no equivalent today. The
three subcommands shipped here (``describe`` / ``path`` /
``find-method``) form a self-contained CLI family. DB-resolved
variants (live ``Table.descendants()`` / ``dj.Diagram``) are out of
scope for this source-only tool — the user's analysis session is the
authoritative source for those. When upstream merges, retire the
local module and update the skill's references to route at
``python -m spyglass.code_graph``. The companion `_index.py` migrates
together; see its own Lifecycle paragraph.

Boundary
--------

This script is a source-evidence adapter, not a runtime DataJoint or
Spyglass reasoning engine. It never imports Spyglass or DataJoint and
never connects to a database. Its facts come from the checked-out source
tree: class declarations, literal ``definition`` strings, parsed FK
references, nested parts, and method bodies. Use ``db_graph.py`` for
runtime table existence, headings, keys, row counts, and user-specific
database state. Use source reads or project references for scientific
meaning, parameter consequences, and behavior that depends on code
inside ``make`` bodies or third-party packages.

Three subcommands, all consuming ``_index.py``:

* ``code_graph.py describe <Class>`` — node view (bases, methods,
  schema fields, FK edges).
* ``code_graph.py path (--to A B | --up CLASS | --down CLASS)`` — FK
  edge traversal. ``--to`` BFS bridges master-part containment in
  both directions; ``--up`` / ``--down`` walk the directional graph
  only.
* ``code_graph.py find-method <method-name>`` — reverse method index
  ("which classes define METHOD_NAME at body level?") plus mixin
  inherited-availability summary.

What ``path`` catches well
--------------------------

* The FK chain between two classes named explicitly. Walks the static
  parent map built from ``definition`` strings; bridges master-part
  containment so cascade chains through merge masters (LFPV1 →
  LFPOutput.LFPV1 → LFPOutput → LFPBandSelection → LFPBandV1) are
  findable rather than dead-ending at the master.
* Every hop carries ``file:line`` plus an ``evidence`` string (the
  source line that justified the hop) so the agent has a citation per
  edge, not a paraphrase.
* Multi-file class names ("BodyPart" — defined 6+ times in the position
  pipeline) surface as exit-3 ambiguity rather than silent first-match.

What ``path`` does NOT catch
----------------------------

1. **Mixin / base-class FKs.** ``SpyglassMixin``, ``_Merge``, etc. don't
   add FKs but DO add inherited methods. ``path`` only walks FKs, so
   mixin-only relationships are invisible. Read the base class file
   when method-availability matters; ``code_graph.py describe`` is the
   right tool.
2. **Cross-pipeline merges via dynamic part registration.** Static AST
   scan sees only what's in the source tree at scan time; runtime
   ``setattr``-style part registration (rare in Spyglass) is invisible.
3. **Runtime-overridden FKs.** A table whose ``key_source`` is overridden
   in Python rather than declared in ``definition`` won't be reflected.
4. **Path ambiguity.** When multiple FK paths exist between two classes,
   the script prints one shortest path and marks it as such. Read the
   source for full topology.
5. **Cross-class redesigns.** v0 ``Curation`` is not the same node as v1
   ``CurationV1``; the graph won't link them. Read both class declarations
   directly when comparing across versions.
6. **Inheritance in ``definition``.** Classes that inherit a parent's
   ``definition`` via Python class inheritance (rather than re-declaring
   FKs) are invisible — ``_extract_definition`` returns ``None``.
7. **Expression-form refs.** DataJoint resolves ``->`` ref-tables via
   Python ``eval()`` against the import namespace; static parse handles
   ``Name`` / ``Name.Name`` / ``Name.proj(...)`` only, plus names from a
   top-level ``from x import A as B``. Module-qualified refs are not
   resolved.
8. **Custom tables outside ``$SPYGLASS_SRC``.** Lab-member-defined or
   external-package-defined tables that subclass Spyglass tables (or
   register parts on Spyglass merge masters) are invisible to this
   tool. The scan only walks ``$SPYGLASS_SRC/spyglass/``; tables in a
   colleague's analysis repo, an institute fork, or a downstream pip
   package are not in the index. The DB graph (the user's live DataJoint
   session) is the authoritative source for these *when the user has
   imported their analysis repo in the current Python session* — DJ's
   ``Table.descendants()`` and ``dj.Diagram`` only know about classes
   that have been imported, so a table defined in code that hasn't
   been ``import``-ed in this session is invisible to the DB graph too.
   When the agent's question involves a custom table name and
   ``code_graph.py`` reports ``not_found``, the right fallback is
   "ask the user to import their custom-table module, then query
   ``Table.descendants()``." Don't conclude the table doesn't exist;
   conclude that this tool can't see it from source.

Exit codes are listed by ``--help`` (see ``EXIT_CODES``).

Requires Python 3.9+ and nothing outside the standard library.
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

# Co-located helper module; same directory as this script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _index  # noqa: E402

SCHEMA_VERSION = _index.SCHEMA_VERSION
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_AMBIGUOUS = 3
EXIT_NOT_FOUND = 4
# A traversal needed a heuristic to disambiguate a same-qualname collision
# (multiple records with the same qualname; same-package preference picked
# one). Distinct from EXIT_AMBIGUOUS (which is "user-supplied input
# ambiguous, please re-run with --file"). Only emitted when the user
# opts in via ``--fail-on-heuristic``; otherwise the heuristic resolution
# is reported in the payload's top-level ``warnings`` block instead.
EXIT_HEURISTIC = 5

# Single source for ``--help`` and ``info``.
EXIT_CODES = {
    "0": "ok (path found, no_path is also a well-formed answer).",
    "2": "usage error (argparse default), or no Spyglass source found.",
    "3": (
        "user-supplied input ambiguous — re-run with "
        "--from-file / --to-file / --file."
    ),
    "4": (
        "class or method not found in the index. Payload carries "
        "`suggestions` (close-name matches)."
    ),
    "5": (
        "traversal needed a heuristic to disambiguate a same-qualname "
        "collision; only emitted under --fail-on-heuristic. Otherwise "
        "the resolution(s) appear in the payload's top-level "
        "`warnings` block."
    ),
}

# Top-level provenance fields stamped on every JSON payload. ``graph``
# distinguishes this from a future DB-truth payload; ``authority`` is
# the agent-readable warning that this is source-only (not runtime/DB).
GRAPH_KIND = "code"
AUTHORITY = "source-only"


def _record_id(rec: _index.ClassRecord) -> str:
    """Stable identifier for a record across invocations.

    Format: ``<file>:<line>:<qualname>`` — the file+line uniquely
    identifies a class declaration, and including the qualname keeps
    the id self-describing for human readers and grep targets.
    """
    return f"{rec.file}:{rec.line}:{rec.qualname}"


# Enumeration of `node_kind` values the agent can branch on. Order
# is priority: a record matching multiple categories is labeled by
# the first match. ``info`` subcommand dumps this enum so consumers
# don't have to memorize the strings.
NODE_KIND_VALUES = (
    "merge_master",   # subclasses _Merge / Merge; lives at the top of a merge.
    "merge_part",     # nested part whose master is a merge_master.
    "nested_master",  # not a merge, but has nested parts (e.g. a Group).
    "nested_part",    # nested part whose master is NOT a merge.
    "lookup",         # dj.Lookup tier.
    "manual",         # dj.Manual tier.
    "computed",       # dj.Computed tier.
    "imported",       # dj.Imported tier.
    "table",          # has a `definition` but no recognizable tier or shape.
    "unknown",        # not derivable from index (placeholder / unscanned class).
)

# Enumeration of `kind` values on FKEdge / hop / walk-edge entries.
# Surfaced via `info --json` so the agent has a single source of truth.
FK_EDGE_KIND_VALUES = ("fk", "proj", "merge_part", "nested_part")

# Enumeration of `ownership_kind` values on `find-method` entries.
# Defined here so `cmd_info` and `_ownership_kind` share the same vocabulary.
OWNERSHIP_KIND_VALUES = ("body", "mixin", "inherits_mixin", "merge")


def _node_kind(idx: _index.ClassIndex, rec: _index.ClassRecord) -> str:
    """Classify a record for agent-readable routing.

    Lets the LLM branch on shape ("is this a merge master? a part?
    a lookup?") without re-deriving from `bases` / `master` / `tier`.
    The order matches NODE_KIND_VALUES (first match wins).
    """
    if _is_merge_master(rec):
        return "merge_master"
    if rec.master is not None:
        master_rec = _resolve_target_record(idx, rec.master, anchor_rec=rec)
        if master_rec is not None and _is_merge_master(master_rec):
            return "merge_part"
        return "nested_part"
    if _parts_of_master(idx, rec):
        return "nested_master"
    if rec.tier in ("Lookup", "Manual", "Computed", "Imported"):
        return rec.tier.lower()
    return "table"


class _HeuristicLog:
    """Accumulates same-qualname heuristic resolutions made during a
    single CLI invocation.

    ``_resolve_target_record`` calls ``record(...)`` whenever it picks
    one record from multiple candidates sharing a qualname (same-package
    preference). The log is then attached to the payload as a top-level
    ``warnings`` array so consumers (and ``--fail-on-heuristic``) can
    see exactly which calls used a heuristic.

    De-duplicated per ``(qualname, anchor_file, selected_id)`` tuple to
    keep the warnings array bounded for walks that traverse the same
    intermediate many times.
    """

    def __init__(self) -> None:
        self._seen: set[tuple[str, str, str]] = set()
        self.entries: list[dict] = []

    def record(
        self,
        qualname: str,
        anchor_rec: _index.ClassRecord,
        candidates: list[_index.ClassRecord],
        selected: _index.ClassRecord,
    ) -> None:
        key = (qualname, anchor_rec.file, _record_id(selected))
        if key in self._seen:
            return
        self._seen.add(key)
        self.entries.append({
            "kind": "heuristic_resolution",
            "qualname": qualname,
            "anchor": _record_id(anchor_rec),
            "candidates": [_record_id(c) for c in candidates],
            "selected": _record_id(selected),
            "reason": "same-package preference (longest shared file-path prefix to anchor)",
        })

    def __bool__(self) -> bool:
        return bool(self.entries)


def _emit(
    payload: dict,
    source_root: Path,
    idx: _index.ClassIndex,
    human_render: Callable[[dict], None],
    *,
    json_out: bool,
) -> None:
    """Print a payload as JSON or text, with the fields every payload has.

    ``skipped_files`` is there only when the scan could not parse a file. The
    text output names those files on stderr.
    """
    payload.update({
        "graph": GRAPH_KIND,
        "authority": AUTHORITY,
        "source_root": str(source_root),
    })
    if idx.skipped:
        payload["skipped_files"] = [skipped._asdict() for skipped in idx.skipped]
    if json_out:
        print(json.dumps(payload))
        return
    human_render(payload)
    if idx.skipped:
        print(
            "\nWARNING: these files could not be parsed, so their classes are "
            "missing from every answer:",
            file=sys.stderr,
        )
        for skipped in idx.skipped:
            print(f"  {skipped.file}  ({skipped.error})", file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    epilog = "exit codes:\n" + "\n".join(f"  {c}  {m}" for c, m in EXIT_CODES.items())
    src_help = (
        "Path to the directory containing the `spyglass/` package "
        "(overrides $SPYGLASS_SRC)."
    )
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    parser.add_argument("--src", default=None, help=src_help)
    # Every subcommand repeats --src so it works on either side of the
    # subcommand. SUPPRESS keeps an omitted one from overwriting the other.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--src", default=argparse.SUPPRESS, help=src_help)
    sub_kwargs = {
        "parents": [common],
        "formatter_class": argparse.RawDescriptionHelpFormatter,
        "epilog": epilog,
    }

    sub = parser.add_subparsers(dest="cmd", required=True)

    # path
    p_path = sub.add_parser(
        "path",
        **sub_kwargs,
        help="FK edge traversal: --to A B | --up CLASS | --down CLASS",
        description="FK path-finder. Walks `definition`-derived edges plus\n"
        "master-part containment so merge-master hops are surfaced\n"
        "explicitly rather than elided.",
    )
    g = p_path.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--to", nargs=2, metavar=("FROM", "TO"),
        help="Find FK path between two classes.",
    )
    g.add_argument("--up", metavar="CLASS", help="Enumerate all upstream ancestors.")
    g.add_argument("--down", metavar="CLASS", help="Enumerate all downstream descendants.")
    p_path.add_argument(
        "--from-file", default=None,
        help="Disambiguate FROM in --to mode (path relative to --src).",
    )
    p_path.add_argument(
        "--to-file", default=None,
        help="Disambiguate TO in --to mode (path relative to --src).",
    )
    p_path.add_argument(
        "--file", default=None,
        help="Disambiguate the single class in --up / --down mode.",
    )
    def _nonneg_int(s: str) -> int:
        n = int(s)
        if n < 0:
            raise argparse.ArgumentTypeError(
                f"--max-depth must be ≥ 0, got {n} "
                f"(0 = src must equal dst; 12 is the default)"
            )
        return n

    p_path.add_argument(
        "--max-depth", type=_nonneg_int, default=12,
        help="Cap path length / walk depth (default 12; longest known real "
        "Spyglass chain is ~8 hops). Must be ≥ 0; 0 means src must equal dst.",
    )
    p_path.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON instead of human-readable arrows / tree.",
    )
    p_path.add_argument(
        "--summary", action="store_true",
        help="With --up / --down: list the classes grouped by file, without the "
        "tree (text) or the nodes / edges / warnings arrays (JSON). Use it for "
        "widely used tables; the full JSON for Session is ~100 KB.",
    )
    p_path.add_argument(
        "--fail-on-heuristic", action="store_true",
        help="Exit %(prog)s with code 5 if any same-qualname collision was "
        "resolved by the same-package heuristic during traversal. Use this "
        "in validators or agents that should refuse to guess; rerun with "
        "--from-file/--to-file/--file to disambiguate explicitly. The "
        "resolution(s) are also reported in the JSON 'warnings' block.",
    )

    # describe — node view + structured fields + mixin resolution.
    p_describe = sub.add_parser(
        "describe",
        **sub_kwargs,
        help="Node view: tier, bases, structured PK / non-PK / FK / renames, "
        "body methods, methods inherited from registered Spyglass mixins.",
    )
    p_describe.add_argument("class_name", metavar="CLASS_NAME")
    p_describe.add_argument(
        "--file", default=None,
        help="Disambiguate ambiguous names (path relative to --src).",
    )
    p_describe.add_argument(
        "--no-inherited", action="store_true",
        help="Suppress inherited-methods sections.",
    )
    p_describe.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON.",
    )

    # find-method — reverse method index ("where is method Y defined?").
    p_find = sub.add_parser(
        "find-method",
        **sub_kwargs,
        help="Reverse method index: list every class that defines METHOD_NAME "
        "at body level, plus mixin inherited-availability summary.",
    )
    p_find.add_argument("method_name", metavar="METHOD_NAME")
    # No --include-private flag on any subcommand. The shared scan in
    # _index.py filters private methods (except `__lshift__` /
    # `__rshift__`, the DataJoint operator overloads kept by
    # `_KEPT_DUNDERS`) before they land in `ClassRecord.methods`. The
    # scan is `lru_cache`d, so a CLI flag that "re-scanned with
    # privates included" would invalidate the cached index for every
    # other consumer in the same process — a tradeoff with no
    # documented workflow on the other side. If a future need
    # genuinely requires private methods, change `_extract_methods` to
    # keep them and filter at the consumer site instead.
    p_find.add_argument(
        "--no-inherited", action="store_true",
        help="Suppress the inherited-via summary "
        "(default: shown when the owner is a registered mixin).",
    )
    p_find.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # info — machine-readable contract dump (subcommand purposes, exit
    # codes, enums). The agent can call this once to learn the tool's
    # contract instead of consulting prose docs.
    p_info = sub.add_parser(
        "info",
        **sub_kwargs,
        help="Dump tool contract: subcommand purposes, exit codes, "
        "node_kind / kind / ownership_kind enums, warnings vocabulary. "
        "Use this for machine-readable introspection.",
    )
    p_info.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    return parser


# ---------------------------------------------------------------------------
# Class resolution (multi-file disambiguation)
# ---------------------------------------------------------------------------


def _resolve_class(
    name: str,
    idx: _index.ClassIndex,
    file_hint: str | None = None,
) -> tuple[_index.ClassRecord | None, str | None, list[_index.ClassRecord]]:
    """Look up a class by short name, optionally narrowed by file hint.

    Returns ``(record, error_kind, candidates)``:

    * ``(record, None, [])`` — unique match.
    * ``(None, "not_found", [])`` — name not in the index.
    * ``(None, "ambiguous", candidates)`` — multiple matches; caller
      formats the candidate list for exit-3 output.

    The record may be a class without a schema, such as a mixin; check
    ``_index.is_placeholder`` where that matters.
    """
    # Accept dotted-qualname input (e.g., "LFPOutput.LFPV1",
    # "LFPBandSelection.LFPBandElectrode") by splitting on the last dot
    # and filtering the index by qualname. The index keys on short names
    # only, so a raw lookup of the dotted form returns nothing.
    if "." in name:
        short = name.rsplit(".", 1)[-1]
        raw = [r for r in idx.get(short, ()) if r.qualname == name]
    else:
        raw = list(idx.get(name, ()))
    if not raw:
        return None, "not_found", []
    # Filter out placeholder/shadow records (e.g. `common/custom_nwbfile.py`'s
    # `AnalysisNwbfile` shadow with a "managed by SpyglassAnalysis"
    # sentinel definition) before counting candidates. The schema-side
    # resolution does the same via `idx.schema_records`; without filtering
    # here the path/describe CLIs would surface a real-vs-shadow pair as
    # exit-3 ambiguous despite there being only one real record.
    raw = [r for r in raw if not _index.is_placeholder(r)] or raw
    if file_hint:
        narrowed = [
            r for r in raw
            if r.file == file_hint or r.file.endswith(file_hint.lstrip("/"))
        ]
        if len(narrowed) == 1:
            return narrowed[0], None, []
        if not narrowed:
            return None, "ambiguous", raw  # hint missed; show all candidates.
        return None, "ambiguous", narrowed
    if len(raw) == 1:
        return raw[0], None, []
    # For undotted names: prefer top-level (qualname == name) when uniquely
    # identified. For dotted names this is a no-op because the dotted-branch
    # filter already required `qualname == name`, so every candidate passes.
    top_level = [r for r in raw if r.qualname == name]
    if len(top_level) == 1:
        return top_level[0], None, []
    return None, "ambiguous", raw


# ---------------------------------------------------------------------------
# Graph construction (parent / child maps + master-part bridge for cascades)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Record-aware traversal helpers.
#
# Walks visit records, not qualnames: v0 and v1 classes can share a qualname,
# and merging them would mix their edges and cite the wrong file. FK target
# resolution uses same-package preference (longest shared file-path prefix),
# matching # DataJoint's runtime import-namespace semantics. The part→master bridge
# in `--down` carries a `skip_parts` flag so masters reached via the
# bridge don't fan out to siblings.
# ---------------------------------------------------------------------------


def _shared_path_components(file_a: str, file_b: str) -> int:
    """Count of shared leading path components.

    Used to score same-package preference: ``spyglass/lfp/analysis/v1/lfp_band.py``
    matches itself with score 5; against ``spyglass/common/common_ephys.py``
    the shared prefix is just ``("spyglass",)`` so score 1.
    """
    parts_a = file_a.split("/")
    parts_b = file_b.split("/")
    score = 0
    for a, b in zip(parts_a, parts_b):
        if a != b:
            break
        score += 1
    return score


def _resolve_target_record(
    idx: _index.ClassIndex,
    qualname: str,
    anchor_rec: _index.ClassRecord,
    log: _HeuristicLog | None = None,
    edge: _index.FKEdge | None = None,
) -> _index.ClassRecord | None:
    """Pick the record matching ``qualname`` with longest shared package
    prefix to ``anchor_rec.file``.

    DataJoint resolves ``-> Foo`` via Python's import namespace at
    runtime, so the actual binding depends on the FK-owner's imports.
    Same-package preference is the static heuristic that matches
    runtime resolution most reliably (lab-internal pipelines tend to
    import their own package's class, not a same-named one in a
    sibling package). Tiebreaker: alphabetical file path (deterministic).
    When the foreign key ``edge`` names an import alias, the module it was
    imported from decides instead, and nothing is guessed.

    When ``log`` is provided AND multiple candidates exist, the
    resolution is recorded so the caller can surface it as a top-level
    ``warnings`` entry. Single-candidate lookups don't log because
    they're not heuristic — there was nothing to disambiguate.
    """
    candidates = _records_for_qualname(idx, qualname)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    imported = _index.imported_record(candidates, edge) if edge is not None else None
    if imported is not None:
        return imported
    selected = max(
        candidates,
        key=lambda c: (_shared_path_components(c.file, anchor_rec.file), c.file),
    )
    if log is not None:
        log.record(qualname, anchor_rec, list(candidates), selected)
    return selected


def _is_merge_master(rec: _index.ClassRecord) -> bool:
    return any(b in _index.MERGE_BASE_NAMES for b in rec.bases)


# ---------------------------------------------------------------------------
# Reverse-direction precomputed maps (FK consumers, master→parts).
#
# Both ``_resolve_consumers(target)`` and ``_parts_of_master(master)`` need
# to find records pointing at a target qualname. A naive implementation
# scans ``idx.values()`` per call — fine for one lookup, but a ``--down``
# walk visits N records and calls these helpers O(N) times, making the
# total cost O(N · |idx|). That dominated walk runtime in profiling.
#
# We precompute both maps once per ClassIndex on first use:
#   * consumers_by_qualname: target_qualname → [(child_rec, edge), ...]
#   * parts_by_master_qualname: master_qualname → [part_rec, ...]
#
# ClassIndex is unhashable (Mapping field) so we can't ``functools.cache``.
# A module-level dict keyed on ``id(idx)`` is the cleanest option:
# ``_index.scan`` is ``lru_cache(maxsize=1)`` per process, so usually only
# one entry is live; tests that call ``cache_clear`` create a new ClassIndex
# with a new ``id``, so the stale cache entry just becomes orphaned and is
# GC'd along with the old index.
# ---------------------------------------------------------------------------

_DERIVED_INDEX_CACHE: dict[
    int,
    tuple[
        dict[str, tuple[tuple[_index.ClassRecord, _index.FKEdge], ...]],
        dict[str, tuple[_index.ClassRecord, ...]],
    ],
] = {}


def _derived_indices(
    idx: _index.ClassIndex,
) -> tuple[
    dict[str, tuple[tuple[_index.ClassRecord, _index.FKEdge], ...]],
    dict[str, tuple[_index.ClassRecord, ...]],
]:
    """Return ``(consumers_by_qualname, parts_by_master_qualname)``,
    computed once per ClassIndex via a single pass over ``idx.values()``.
    """
    cached = _DERIVED_INDEX_CACHE.get(id(idx))
    if cached is not None:
        return cached
    consumers_acc: dict[str, list[tuple[_index.ClassRecord, _index.FKEdge]]] = {}
    parts_acc: dict[str, list[_index.ClassRecord]] = {}
    for records in idx.values():
        for rec in records:
            for edge in rec.fk_edges:
                consumers_acc.setdefault(edge.qualname_target, []).append((rec, edge))
            if rec.master is not None:
                parts_acc.setdefault(rec.master, []).append(rec)
    consumers = {k: tuple(v) for k, v in consumers_acc.items()}
    parts = {k: tuple(v) for k, v in parts_acc.items()}
    _DERIVED_INDEX_CACHE[id(idx)] = (consumers, parts)
    return consumers, parts


def _master_record_of(
    idx: _index.ClassIndex,
    part_rec: _index.ClassRecord,
    log: _HeuristicLog | None = None,
) -> _index.ClassRecord | None:
    """Return the master record for ``part_rec`` (None if not a part)."""
    master_qualname = part_rec.master
    if master_qualname is None:
        return None
    return _resolve_target_record(idx, master_qualname, anchor_rec=part_rec, log=log)


def _parts_of_master(
    idx: _index.ClassIndex,
    master_rec: _index.ClassRecord,
    log: _HeuristicLog | None = None,
) -> list[_index.ClassRecord]:
    """Return the records whose ``.master`` resolves to ``master_rec``."""
    _, parts_index = _derived_indices(idx)
    candidates = parts_index.get(master_rec.qualname, ())
    out: list[_index.ClassRecord] = []
    for rec in candidates:
        # `rec.master == master_rec.qualname` is guaranteed by the index
        # bucket we just looked up; we still need the same-package
        # preference check to filter v0/v1 collisions on master qualname.
        resolved = _resolve_target_record(idx, master_rec.qualname, anchor_rec=rec, log=log)
        if resolved is not None and resolved == master_rec:
            out.append(rec)
    return out


def _resolve_consumers(
    idx: _index.ClassIndex,
    target_rec: _index.ClassRecord,
    log: _HeuristicLog | None = None,
) -> list[tuple[_index.ClassRecord, _index.FKEdge]]:
    """Records whose ``fk_edges`` resolve to ``target_rec``.

    A record's FK qualname-targets ``target_rec.qualname`` AND, when
    that qualname has multiple records, same-package preference picks
    ``target_rec`` (not a same-named sibling). Filters out the v0/v1
    leakage that merging both versions' consumers would cause.
    """
    consumers_index, _ = _derived_indices(idx)
    out: list[tuple[_index.ClassRecord, _index.FKEdge]] = []
    for child, edge in consumers_index.get(target_rec.qualname, ()):
        resolved = _resolve_target_record(
            idx, edge.qualname_target, anchor_rec=child, log=log, edge=edge,
        )
        if resolved is not None and resolved == target_rec:
            out.append((child, edge))
    return out


def _record_ancestors(
    idx: _index.ClassIndex,
    rec: _index.ClassRecord,
    log: _HeuristicLog | None = None,
) -> list[tuple[_index.ClassRecord, str, _index.FKEdge | None]]:
    """Yield ``(parent_rec, kind, edge)`` neighbors for ``--up``.

    ``edge`` is None for a part, which is containment and not a foreign key.

    Two sources of ancestor edges:

    1. Each FK edge in ``rec.fk_edges`` resolves to a parent record
       (same-package preference for v0/v1 disambiguation).
    2. Parts-as-upstream-contributors: if ``rec`` is itself a master
       (a record with parts), surface its parts as ancestors so
       ``--up Master`` reaches the upstream pipelines feeding into a
       merge master through its parts.
    """
    out: list[tuple[_index.ClassRecord, str, _index.FKEdge | None]] = []
    for edge in rec.fk_edges:
        parent_rec = _resolve_target_record(
            idx, edge.qualname_target, anchor_rec=rec, log=log, edge=edge,
        )
        if parent_rec is not None:
            out.append((parent_rec, edge.kind, edge))
    parts = _parts_of_master(idx, rec, log=log)
    if parts:
        kind = "merge_part" if _is_merge_master(rec) else "nested_part"
        for part_rec in parts:
            out.append((part_rec, kind, None))
    return out


def _record_descendants(
    idx: _index.ClassIndex,
    rec: _index.ClassRecord,
    skip_parts: bool,
    log: _HeuristicLog | None = None,
) -> list[tuple[_index.ClassRecord, str, str, bool]]:
    """Yield ``(child_rec, kind, evidence, next_skip_parts)`` neighbors
    for ``--down`` (FK-impact cascade).

    Three sources of descendant edges:

    1. FK consumers: records that FK to ``rec`` (resolved by same-
       package preference; filters v0/v1 leakage).
    2. Master containment: if ``rec`` is a master, parts are
       descendants — UNLESS we entered ``rec`` via a part-bridge,
       in which case we skip parts to avoid sibling-part fan-out.
    3. Part-bridge: if ``rec`` is a part, its master is a downstream
       impact (modifying the part changes the master's contents).
       The hop carries ``next_skip_parts=True`` so the master, when
       expanded, won't fan out to its siblings.
    """
    out: list[tuple[_index.ClassRecord, str, str, bool]] = []
    for child_rec, edge in _resolve_consumers(idx, rec, log=log):
        # When entered via part-bridge, suppress siblings: any consumer
        # that is itself a part of `rec` is a sibling we already filter
        # via the master-containment branch below; but FK consumers
        # whose master==rec are also siblings (rare — parts usually
        # don't have FK consumers, but be conservative).
        if skip_parts and child_rec.master == rec.qualname:
            continue
        out.append((child_rec, edge.kind, edge.evidence, False))
    if not skip_parts:
        parts = _parts_of_master(idx, rec, log=log)
        if parts:
            kind = "merge_part" if _is_merge_master(rec) else "nested_part"
            for part_rec in parts:
                out.append((part_rec, kind, "", False))
    master_rec = _master_record_of(idx, rec, log=log)
    if master_rec is not None:
        kind = "merge_part" if _is_merge_master(master_rec) else "nested_part"
        # Mark the next hop so the master, when expanded, skips its
        # siblings (the other parts) and only walks normal FK consumers.
        out.append((master_rec, kind, "", True))
    return out


def _bfs_walk_records(
    idx: _index.ClassIndex,
    root_rec: _index.ClassRecord,
    direction: str,  # "ancestors" or "descendants"
    max_depth: int,
    log: _HeuristicLog | None = None,
) -> tuple[
    list[tuple[_index.ClassRecord, int]],
    list[tuple[_index.ClassRecord, _index.ClassRecord, str, str]],
    bool,
]:
    """Record-keyed BFS for ``--up`` / ``--down`` walks.

    Returns ``(nodes, edges, truncated)``:

    * ``nodes`` is ``[(record, depth), ...]`` — the visited records
      in BFS order (root excluded; root is rendered separately).
    * ``edges`` is ``[(parent_rec, child_rec, kind, evidence), ...]``
      where the relationship is parent→child in graph terms (so for
      ``--up`` the "parent" is the one closer to root).
    * ``truncated`` is ``True`` if at least one node at ``max_depth``
      had unvisited neighbors that BFS refused to expand. The agent
      can rerun with a larger ``--max-depth`` to see them.

    The visited set keys on ``ClassRecord`` itself (frozen dataclass,
    hashable). ``skip_parts`` propagates through the queue so a master
    reached via the part-bridge in descendant mode doesn't fan out to
    its sibling parts.
    """
    is_ancestors = direction == "ancestors"
    nodes: list[tuple[_index.ClassRecord, int]] = []
    edges: list[tuple[_index.ClassRecord, _index.ClassRecord, str, str]] = []
    visited: set[_index.ClassRecord] = {root_rec}
    truncated = False
    # Queue: (rec, depth, skip_parts). skip_parts only meaningful for
    # descendants; ancestors always pass False through.
    queue: deque[tuple[_index.ClassRecord, int, bool]] = deque([(root_rec, 0, False)])
    while queue:
        rec, depth, skip_parts = queue.popleft()
        if depth >= max_depth:
            # Don't expand, but check whether expansion *would have*
            # added a new node — if so, the result is truncated. This
            # answers "is there more deeper?" honestly without paying
            # to walk it (the neighbor lookup is what we'd skip).
            if not truncated:
                if is_ancestors:
                    peek = [n for n, _, _ in _record_ancestors(idx, rec, log=None)]
                else:
                    peek = [
                        n for n, _, _, _ in _record_descendants(
                            idx, rec, skip_parts=skip_parts, log=None,
                        )
                    ]
                if any(n not in visited for n in peek):
                    truncated = True
            continue
        if is_ancestors:
            neighbors = [
                (n, k, e.evidence if e else "", False)
                for n, k, e in _record_ancestors(idx, rec, log=log)
            ]
        else:
            neighbors = _record_descendants(idx, rec, skip_parts=skip_parts, log=log)
        for nbr_rec, kind, evidence, next_skip in neighbors:
            if nbr_rec in visited:
                # Skip back-edges (renderer walks edges to build the
                # tree; back-edges produce cycle-shaped output even
                # though BFS terminates).
                continue
            visited.add(nbr_rec)
            nodes.append((nbr_rec, depth + 1))
            if is_ancestors:
                # In --up, the newly visited node is the PARENT in graph
                # terms (closer to root in walk = closer to leaf in graph).
                edges.append((nbr_rec, rec, kind, evidence))
            else:
                edges.append((rec, nbr_rec, kind, evidence))
            queue.append((nbr_rec, depth + 1, next_skip))
    return nodes, edges, truncated


def _record_path_to(
    idx: _index.ClassIndex,
    src_rec: _index.ClassRecord,
    dst_rec: _index.ClassRecord,
    max_depth: int,
    log: _HeuristicLog | None = None,
) -> tuple[
    list[tuple[_index.ClassRecord, str, _index.FKEdge | None]] | None,
    bool,
]:
    """Record-keyed BFS for ``--to``. Returns ``(hops, truncated)``.

    Walks upstream from ``dst_rec`` via :func:`_record_ancestors` until
    ``src_rec`` is reached, then reconstructs the forward (src → dst)
    path as a list of ``(record, kind, edge)`` hops where the first
    entry is ``(src_rec, "fk", None)`` and each subsequent
    entry's ``record`` is the destination of the hop (the class whose
    FK declaration carries the edge to the previous hop's record).

    Visited set keys on ``ClassRecord`` itself (frozen, hashable), NOT
    on qualname — so v0 and v1 classes that share a qualname (e.g.
    both ``LFPBandSelection``) are distinct nodes in the BFS.
    Same-qualname collisions across packages
    can't bleed into the rendered hop sequence, because every
    visited node is the actual record from ``--from-file`` /
    ``--to-file`` disambiguation (or its record-resolved ancestor).

    Heuristic-log scoping: the BFS explores side branches that are
    discarded once the path is found. Logging heuristics during
    exploration would attribute off-path same-package-preference
    resolutions to the returned payload — turning ``--fail-on-heuristic``
    from "the returned path required a heuristic" into "the search
    touched any heuristic anywhere" and confusing LLM consumers that
    see warnings for classes absent from ``hops``. We therefore run
    the BFS with ``log=None`` and then replay only the chosen path's
    edge resolutions with the caller's real log via
    :func:`_replay_on_path_heuristics`. Net: ``warnings`` is exactly
    the on-path heuristic set.

    Returns ``(None, truncated)`` when no path is found within
    ``max_depth``. ``truncated`` honestly reports whether at least one
    node at the depth boundary had unvisited neighbors, so callers can
    distinguish "no path exists in source" from "BFS hit the cap."
    """
    if src_rec == dst_rec:
        # Trivial: already there. Single-hop "path" is just the source.
        # No edges to replay either, so the caller's log is untouched.
        return [(src_rec, "fk", None)], False

    visited: set[_index.ClassRecord] = {dst_rec}
    # next_hop_from[ancestor] = (forward_destination, kind, edge): the hop
    # from ``ancestor`` toward dst_rec, and the edge declared on its end.
    next_hop_from: dict[
        _index.ClassRecord, tuple[_index.ClassRecord, str, _index.FKEdge | None]
    ] = {}
    queue: deque[tuple[_index.ClassRecord, int]] = deque([(dst_rec, 0)])
    truncated = False
    while queue:
        rec, depth = queue.popleft()
        if depth >= max_depth:
            # Peek without expanding so the truncated flag honestly
            # reports "more deeper would be visited if we kept going."
            if not truncated:
                peek = [a for a, _, _ in _record_ancestors(idx, rec, log=None)]
                truncated = any(a not in visited for a in peek)
            continue
        # log=None during exploration; replay only the chosen path's
        # edges with the caller's real log after reconstruction.
        for parent_rec, kind, edge in _record_ancestors(idx, rec, log=None):
            if parent_rec in visited:
                continue
            visited.add(parent_rec)
            next_hop_from[parent_rec] = (rec, kind, edge)
            if parent_rec == src_rec:
                hops = [(src_rec, "fk", None)]
                while hops[-1][0] != dst_rec:
                    hops.append(next_hop_from[hops[-1][0]])
                _replay_on_path_heuristics(idx, hops, log)
                return hops, False
            queue.append((parent_rec, depth + 1))
    return None, truncated


def _replay_on_path_heuristics(
    idx: _index.ClassIndex,
    hops: list[tuple[_index.ClassRecord, str, _index.FKEdge | None]],
    log: _HeuristicLog | None,
) -> None:
    """Re-resolve each on-path edge with the caller's real log so only
    path-local same-package-preference picks land in ``warnings``.

    The BFS in :func:`_record_path_to` runs with ``log=None`` so
    discarded side branches don't pollute the log. Once the path is
    chosen, we walk the hops and replay just the resolution call that
    produced each on-path neighbor — this fires
    :func:`_resolve_target_record`'s heuristic-log emit point exactly
    when the on-path resolution would have fired during exploration,
    and only then.

    Two emit shapes match :func:`_record_ancestors`:

    * **FK edge** (``kind`` is one of the FKEdge.kind values): during
      exploration, ``hop[i].record`` had an FK whose ``qualname_target``
      resolved (under same-package preference) to ``hop[i-1].record``.
      Replay the matching ``_resolve_target_record`` call.
    * **Part bridge** (``kind`` in ``("merge_part", "nested_part")``):
      ``hop[i-1].record`` is a part of ``hop[i].record`` (the master);
      :func:`_parts_of_master` resolves the part's master via
      ``_resolve_target_record(idx, master.qualname, anchor_rec=part)``.
      Replay that call.

    No-op when ``log`` is ``None`` — callers that don't care about the
    heuristic provenance pay zero cost.
    """
    if log is None:
        return
    for (prev_rec, _, _), (next_rec, kind, edge) in zip(hops, hops[1:]):
        if kind in ("merge_part", "nested_part"):
            # next_rec is the master; prev_rec is one of its parts.
            # _parts_of_master anchors on the part to look up the master
            # qualname — that's the resolution call we replay here.
            _resolve_target_record(
                idx, next_rec.qualname, anchor_rec=prev_rec, log=log,
            )
        else:
            _resolve_target_record(
                idx, edge.qualname_target, anchor_rec=next_rec, log=log, edge=edge,
            )


def _record_path_payload(
    idx: _index.ClassIndex,
    src_rec: _index.ClassRecord,
    dst_rec: _index.ClassRecord,
    hops: list[tuple[_index.ClassRecord, str, _index.FKEdge | None]],
    max_depth: int,
) -> dict:
    """Build the path payload from record-keyed hops (no qualname round-trip).

    Renders every hop via :func:`_node_dict_from_record`, so file:line and
    record_id come directly from the BFS-visited records.
    """
    rendered: list[dict] = []
    for rec, kind, edge in hops:
        node = _node_dict_from_record(rec, idx=idx)
        node["kind"] = kind
        node["evidence"] = edge.evidence if edge else ""
        # None for part → master hops, which are containment.
        node["in_pk"] = edge.in_pk if edge else None
        rendered.append(node)
    rendered[0]["evidence"] = f"class {src_rec.name}({', '.join(src_rec.bases)}):"
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "path",
        "from": _node_dict_from_record(src_rec, idx=idx),
        "to": _node_dict_from_record(dst_rec, idx=idx),
        "hops": rendered,
        # BFS returns one shortest path; a longer FK chain may carry the
        # relationship the caller actually wants.
        "path_choice": "shortest",
        "max_depth": max_depth,
        "truncated": False,
        "truncated_at_depth": None,
    }


# ---------------------------------------------------------------------------
# Edge metadata (kind / evidence) lookup for rendering
# ---------------------------------------------------------------------------


def _records_for_qualname(
    idx: _index.ClassIndex, qualname: str,
) -> tuple[_index.ClassRecord, ...]:
    """Return ALL records matching ``qualname``. Multi-version classes
    share a qualname (e.g. v0 and v1 ``LFPBandSelection`` both have
    qualname == 'LFPBandSelection'); the FK edge of interest may live
    on only one of them. Callers that pick only the first record
    will miss the edge.

    A placeholder is left out when a real class has the same name, so it
    can't take over that class's foreign keys. It stays when it is the only
    match. A class whose ``definition`` isn't a plain string is not a
    placeholder: it may be the very table the foreign key means."""
    short = qualname.rsplit(".", 1)[-1]
    records = tuple(r for r in idx.get(short, ()) if r.qualname == qualname)
    real = tuple(
        r for r in records if r.definition is None or not _index.is_placeholder(r)
    )
    return real or records


# ---------------------------------------------------------------------------
# Renderers (human-readable + JSON)
# ---------------------------------------------------------------------------


def _ambiguous_payload(name: str, candidates: list[_index.ClassRecord], hint: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "ambiguous",
        "name": name,
        "candidates": [
            {
                "qualname": r.qualname,
                "master": r.master,
                "file": r.file,
                "line": r.line,
                "tier": r.tier,
            }
            for r in candidates
        ],
        "hint": hint,
    }


def _suggest_class_names(
    name: str, idx: _index.ClassIndex, max_n: int = 5,
) -> list[str]:
    """Close-match candidates for a misspelled class name.

    Searches both short names (the index keys) and full qualnames so a
    typo of either ``"LFPV1"`` or ``"LFPOutput.LFPV1"`` gets useful
    suggestions. Cutoff 0.7 (difflib default 0.6) keeps obvious typos
    in and rejects unrelated names.
    """
    short_names = list(idx.keys())
    qualnames = [r.qualname for records in idx.values() for r in records]
    candidates = sorted(set(short_names) | set(qualnames))
    return difflib.get_close_matches(name, candidates, n=max_n, cutoff=0.7)


def _suggest_method_names(
    name: str, idx: _index.ClassIndex, max_n: int = 5,
) -> list[str]:
    """Close-match candidates for a misspelled method name."""
    rev = idx.reverse_methods()
    return difflib.get_close_matches(name, list(rev.keys()), n=max_n, cutoff=0.7)


def _not_found_payload(
    name: str, hint: str, suggestions: list[str] | None = None,
) -> dict:
    payload: dict = {
        "schema_version": SCHEMA_VERSION,
        "kind": "not_found",
        "name": name,
        "hint": hint,
        "suggestions": suggestions or [],
    }
    return payload


def _print_ambiguous_human(name: str, candidates: list[_index.ClassRecord]) -> None:
    print(f"Class '{name}' is ambiguous (defined in {len(candidates)} files):")
    for r in candidates:
        tier = f" (tier: {r.tier})" if r.tier else ""
        master = f" master: {r.master}" if r.master else ""
        print(f"  {r.file}:{r.line}{tier}{master}")
    print("Re-run with --from-file / --to-file (path mode) or --file (other modes).")


def _print_not_found_human(
    name: str, hint: str, suggestions: list[str] | None = None,
) -> None:
    print(f"Class '{name}' not found in the Spyglass index.")
    print(f"Hint: {hint}")
    if suggestions:
        print(f"Did you mean: {', '.join(suggestions)}")


def _print_path_human(payload: dict) -> None:
    src = payload["from"]
    print(f"{src['name']} ({src['file']}:{src['line']})")
    indent = "  "
    for hop in payload["hops"][1:]:
        annotation = (
            f" [{hop['kind']}]" if hop["kind"] in ("proj", "merge_part", "nested_part") else ""
        )
        if hop["in_pk"] is False:
            annotation += " [not in primary key]"
        print(f"{indent}└─> {hop['qualname']}{annotation}  ({hop['file']}:{hop['line']})")
        indent += "    "
    print("(shortest path; other paths may exist)")


def _unresolved(
    name: str,
    idx: _index.ClassIndex,
    err: str | None,
    candidates: list[_index.ClassRecord],
    rerun_hint: str,
) -> tuple[dict, int, Callable[[dict], None]]:
    """``(payload, exit code, text renderer)`` for a name without a single class."""
    if err == "not_found":
        payload = _not_found_payload(
            name,
            "class not in this Spyglass index — check spelling, "
            "or read the v0/v1 source files directly if asking about a specific version",
            suggestions=_suggest_class_names(name, idx),
        )
        return payload, EXIT_NOT_FOUND, lambda p: _print_not_found_human(
            name, p["hint"], p["suggestions"],
        )
    payload = _ambiguous_payload(name, candidates, rerun_hint)
    return payload, EXIT_AMBIGUOUS, lambda _: _print_ambiguous_human(name, candidates)


def _walk_payload(
    root_rec: _index.ClassRecord,
    walk_kind_label: str,
    max_depth: int,
    nodes: list[tuple[_index.ClassRecord, int]],
    edges: list[tuple[_index.ClassRecord, _index.ClassRecord, str, str]],
    truncated: bool = False,
    idx: _index.ClassIndex | None = None,
) -> dict:
    """Build the JSON payload from record-keyed BFS output.

    All file:line citations come directly from the records returned by
    `_bfs_walk_records` — no by-qualname fallback, so multi-version
    same-qualname collisions can't desync rendering from edge resolution.

    ``truncated`` is True when at least one node at ``max_depth`` had
    unvisited neighbors. The agent can rerun with a larger
    ``--max-depth`` to explore further.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": walk_kind_label,
        "root": _node_dict_from_record(root_rec, idx=idx),
        "max_depth": max_depth,
        "truncated": truncated,
        "truncated_at_depth": max_depth if truncated else None,
        "nodes": [
            _node_dict_from_record(rec, depth=d, idx=idx) for rec, d in nodes
        ],
        "edges": [
            {
                "child": child_rec.qualname,
                "parent": parent_rec.qualname,
                "kind": kind,
                "evidence": evidence,
                # Qualnames repeat across pipeline versions; ids do not.
                "child_id": _record_id(child_rec),
                "parent_id": _record_id(parent_rec),
            }
            for parent_rec, child_rec, kind, evidence in edges
        ],
    }


def _summarize_walk(payload: dict, log: _HeuristicLog) -> dict:
    """Replace a walk payload's per-node arrays with classes grouped by file."""
    by_file: dict[str, list[str]] = {}
    for node in sorted(payload["nodes"], key=lambda n: (n["file"], n["line"])):
        by_file.setdefault(node["file"], []).append(f"{node['line']}:{node['qualname']}")
    summary = {k: v for k, v in payload.items() if k not in ("nodes", "edges")}
    summary["node_count"] = len(payload["nodes"])
    summary["classes_by_file"] = by_file
    summary["warning_count"] = len(log.entries)
    summary["omitted"] = ["nodes", "edges", "warnings"]
    return summary


def _node_dict_from_record(
    rec: _index.ClassRecord,
    depth: int | None = None,
    idx: _index.ClassIndex | None = None,
) -> dict:
    """Render a node entry directly from a ClassRecord (no qualname lookup).

    Source-of-truth for the node-shape envelope.
    ``idx`` is required for ``node_kind`` derivation; when omitted it
    defaults to ``"unknown"`` so the field is still present on every
    payload (consistent shape for the agent's branching contract).
    """
    out: dict = {
        "name": rec.name,
        "qualname": rec.qualname,
        "file": rec.file,
        "line": rec.line,
        "record_id": _record_id(rec),
        "node_kind": _node_kind(idx, rec) if idx is not None else "unknown",
    }
    if depth is not None:
        out["depth"] = depth
    return out


def _print_walk_human(payload: dict, walk_label: str) -> None:
    root = payload["root"]
    summary = "classes_by_file" in payload
    count = payload["node_count"] if summary else len(payload["nodes"])
    print(f"{root['name']} ({root['file']}:{root['line']})")
    print(f"  {count} {walk_label} (depth ≤ {payload['max_depth']}):")
    if summary:
        for file, entries in payload["classes_by_file"].items():
            print(f"  {file}: {', '.join(entries)}")
    else:
        _print_walk_tree(payload)
    if payload["truncated"]:
        print(
            f"\n(truncated at depth {payload['truncated_at_depth']}: more "
            f"{walk_label} exist; rerun with a larger --max-depth)"
        )


def _print_walk_tree(payload: dict) -> None:
    """Print the walk's edges as an indented tree.

    Keyed on ``record_id``: v0 and v1 classes share qualnames, and merging
    them would attach one version's dependents to the other.
    """
    near, far = (
        ("child_id", "parent_id") if payload["kind"] == "ancestors"
        else ("parent_id", "child_id")
    )
    adjacent: dict[str, list[tuple[str, str]]] = {}
    for edge in payload["edges"]:
        adjacent.setdefault(edge[near], []).append((edge[far], edge["kind"]))
    nodes = {node["record_id"]: node for node in payload["nodes"]}

    def _walk(record_id: str, prefix: str) -> None:
        # The BFS records one edge per node, so this visits each node once.
        neighbors = adjacent.get(record_id, [])
        for i, (neighbor, kind) in enumerate(neighbors, start=1):
            is_last = i == len(neighbors)
            tag = "" if kind == "fk" else f" [{kind}]"
            node = nodes[neighbor]
            print(
                f"{prefix}{'└── ' if is_last else '├── '}{node['qualname']}{tag}"
                f"  {node['file']}:{node['line']}"
            )
            _walk(neighbor, prefix + ("    " if is_last else "│   "))

    _walk(payload["root"]["record_id"], "  ")


# ---------------------------------------------------------------------------
# Subcommand dispatch
# ---------------------------------------------------------------------------


def cmd_path(args: argparse.Namespace) -> int:
    """Source-only FK / containment traversal.

    Builds paths from parsed class definitions and nested class structure.
    It does not import Spyglass, inspect a live DataJoint connection, count
    rows, or prove that a table exists in the user's current database.
    """
    src_root = _index.resolve_src_root(args.src)
    idx = _index.scan(src_root)  # exits if src_root has no `spyglass/` package
    json_out = bool(args.json)
    fail_on_heuristic = bool(getattr(args, "fail_on_heuristic", False))
    log = _HeuristicLog()

    def _finish(payload: dict, exit_code: int, *, human_render) -> int:
        """Add the warnings, emit, and apply --fail-on-heuristic."""
        # A summary carries `warning_count` in place of the warnings.
        if log and "warning_count" not in payload:
            payload["warnings"] = list(log.entries)
        if exit_code == EXIT_OK and fail_on_heuristic and log:
            exit_code = EXIT_HEURISTIC
        _emit(payload, src_root, idx, human_render, json_out=json_out)
        # Surface warnings on the human path even when JSON is off, so
        # an interactive user notices the heuristic resolution.
        if not json_out and log:
            print(
                f"\n(note: {len(log.entries)} same-qualname resolution(s) "
                f"used same-package preference; pass --json to inspect "
                f"the warnings block, or --fail-on-heuristic to refuse)"
            )
        return exit_code

    def _resolve_or_emit(name: str, file_hint: str | None) -> _index.ClassRecord | int:
        rec, err, candidates = _resolve_class(name, idx, file_hint)
        if rec is not None and not _index.is_placeholder(rec):
            return rec
        if rec is not None:
            payload = _not_found_payload(
                name,
                f"{rec.qualname} is defined at {rec.file}:{rec.line}, but it has no "
                f"`definition` string of its own, so the source lists no foreign "
                f"keys to follow. `describe` shows its bases and methods.",
            )
            return _finish(
                payload, EXIT_NOT_FOUND,
                human_render=lambda p: print(f"No path from source: {p['hint']}"),
            )
        payload, exit_code, human_render = _unresolved(
            name, idx, err, candidates,
            "re-run with --from-file/--to-file (--to mode) or --file (--up/--down mode)",
        )
        return _finish(payload, exit_code, human_render=human_render)

    if args.to:
        from_name, to_name = args.to
        src_rec = _resolve_or_emit(from_name, args.from_file)
        if isinstance(src_rec, int):
            return src_rec
        dst_rec = _resolve_or_emit(to_name, args.to_file)
        if isinstance(dst_rec, int):
            return dst_rec
        # Record-aware BFS so v0/v1 same-qualname collisions don't
        # leak across packages. Endpoint records come from the user's
        # ``--from-file`` / ``--to-file`` disambiguation, and every
        # intermediate hop is the actual ancestor record (visited set
        # keyed on ``ClassRecord``, not qualname).
        hops, truncated = _record_path_to(
            idx, src_rec, dst_rec, args.max_depth, log=log,
        )
        if hops is None:
            reason = f"no FK chain found within max-depth {args.max_depth}"
            if truncated:
                reason += (
                    " (BFS hit max-depth with unexplored nodes; "
                    "rerun with larger --max-depth)"
                )
            payload = {
                "schema_version": SCHEMA_VERSION,
                "kind": "no_path",
                # Match the happy-path shape so callers can iterate over
                # `payload["from"]["file"]` regardless of whether a path was
                # found. Bare strings would force every consumer to type-check.
                "from": _node_dict_from_record(src_rec, idx=idx),
                "to": _node_dict_from_record(dst_rec, idx=idx),
                "max_depth": args.max_depth,
                "truncated": truncated,
                "truncated_at_depth": args.max_depth if truncated else None,
                "reason": reason,
            }

            def _no_path_human(p: dict) -> None:
                print(f"No FK path from {src_rec.qualname} to {dst_rec.qualname}.")
                print(f"(Try the reverse: {dst_rec.qualname} → {src_rec.qualname}.)")
                if truncated:
                    print(
                        f"(BFS truncated at depth {args.max_depth}; "
                        f"rerun with larger --max-depth to keep searching.)"
                    )

            return _finish(payload, EXIT_OK, human_render=_no_path_human)
        payload = _record_path_payload(
            idx, src_rec, dst_rec, hops, args.max_depth,
        )
        return _finish(payload, EXIT_OK, human_render=_print_path_human)

    if args.up or args.down:
        target_name = args.up or args.down
        target_rec = _resolve_or_emit(target_name, args.file)
        if isinstance(target_rec, int):
            return target_rec
        walk_label = "ancestors" if args.up else "descendants"
        nodes, edges, truncated = _bfs_walk_records(
            idx, target_rec, walk_label, args.max_depth, log=log,
        )
        payload = _walk_payload(
            target_rec, walk_label, args.max_depth, nodes, edges,
            truncated=truncated, idx=idx,
        )
        if args.summary:
            payload = _summarize_walk(payload, log)
        return _finish(
            payload, EXIT_OK,
            human_render=lambda p: _print_walk_human(p, walk_label),
        )

    return EXIT_USAGE  # unreachable: argparse guards


def _classify_base(name: str) -> str:
    """Map a textual base name to the bases-list `kind` enum."""
    canonical = _index.MIXIN_ALIASES.get(name, name)
    if canonical in _index.MIXIN_REGISTRY:
        return "inherits_resolved"
    if name in _index.DATAJOINT_BASES:
        return "inherits_annotated"
    return "inherits_unresolved"


def _describe_payload(
    idx: _index.ClassIndex,
    rec: _index.ClassRecord,
    no_inherited: bool,
) -> dict:
    """Build the JSON payload for `describe <CLASS>`."""
    # bases: each carries kind + evidence (the textual class declaration line).
    class_decl = f"class {rec.name}({', '.join(rec.bases)}):"
    bases_out: list[dict] = []
    for base in rec.bases:
        kind = _classify_base(base)
        entry: dict = {"name": base, "kind": kind, "evidence": class_decl}
        if kind == "inherits_resolved":
            base_rec = idx.resolve_base(base)
            if base_rec is not None:
                entry["file"] = base_rec.file
                entry["line"] = base_rec.line
            else:
                # Registry-path miss; treat as unresolved per resolve_base contract.
                entry["kind"] = "inherits_unresolved"
        elif kind == "inherits_annotated":
            entry["annotation"] = "datajoint API reference"
        bases_out.append(entry)

    # body_methods: rec.methods is already private-filtered by _index.scan
    # (kept: public + __lshift__/__rshift__ via _KEPT_DUNDERS). No
    # consumer-side filter needed; same applies to `inherited` below.
    body_methods = [{"name": m.name, "line": m.line} for m in rec.methods]

    # inherited_methods: walk every non-datajoint base. If a base is in
    # MIXIN_REGISTRY (e.g. SpyglassMixin) the registry-path is authoritative;
    # otherwise fall back to a unique top-level class lookup. Recurse on each
    # resolved base's own bases — real Spyglass's SpyglassMixin inherits from
    # CautiousDeleteMixin / ExportMixin / etc., and `fetch_nwb` lives on a
    # sub-mixin. Visited set guards diamond inheritance; max_depth keeps the
    # walk bounded.
    inherited: list[dict] = []
    # Warnings surface in the JSON payload (top-level `warnings`
    # field) so an agent reading only --json sees them. Those of the walk are
    # de-duped per (kind, base) within a single describe call: a wide diamond
    # chain emits one warning per problematic base, not one per visiting path.
    warnings: list[dict] = []
    if _index.is_placeholder(rec):
        warnings.append({
            "kind": "no_schema",
            "class": rec.qualname,
            "message": (
                "this class has no `definition` string of its own that lists "
                "fields or keys: it may be a mixin or helper, inherit its "
                "schema, or build it in code. The empty field and foreign-key "
                "lists don't mean it has none."
            ),
        })
    if not no_inherited:
        # Per-call scope: multiple describe() invocations in the same
        # process must walk independently. A module-level visited set
        # would silently suppress bases on subsequent calls.
        visited: set[str] = set()
        warned_truncated: set[str] = set()
        warned_unresolved: set[str] = set()
        max_depth = 4

        def _walk_base(base_name: str, depth: int) -> None:
            if base_name in _index.DATAJOINT_BASES:
                return
            base_rec = idx.resolve_base(base_name)
            if base_rec is None:
                # Top-level bases are already demoted to
                # `inherits_unresolved` in `bases_out`; this path catches
                # a *sub*-base failing to resolve (e.g. SpyglassMixin's
                # parent renamed upstream without a MIXIN_REGISTRY
                # update) — methods inherited from it disappear silently
                # otherwise.
                if base_name not in warned_unresolved:
                    warned_unresolved.add(base_name)
                    warnings.append({
                        "kind": "unresolved_transitive_base",
                        "base": base_name,
                        "message": (
                            f"could not resolve transitive base "
                            f"{base_name!r}; methods inherited from it "
                            f"(and its parents) are missing from "
                            f"`inherited_methods`. Add to MIXIN_REGISTRY "
                            f"if it's a known mixin."
                        ),
                    })
                return
            if base_rec.qualname in visited:
                return
            if depth > max_depth:
                # Real Spyglass mixin chains are 1-2 deep; truncation
                # means a refactor extended the chain past the cap.
                if base_name not in warned_truncated:
                    warned_truncated.add(base_name)
                    warnings.append({
                        "kind": "depth_truncated",
                        "base": base_name,
                        "max_depth": max_depth,
                        "message": (
                            f"inheritance walk truncated at depth "
                            f"{max_depth} for {base_name!r}; methods "
                            f"deeper in the chain are missing from "
                            f"`inherited_methods`. Bump max_depth if "
                            f"needed."
                        ),
                    })
                return
            visited.add(base_rec.qualname)
            # base_rec.methods is already filtered by _index.scan.
            methods_out = [{"name": m.name, "line": m.line} for m in base_rec.methods]
            if methods_out:
                inherited.append({
                    "from_base": base_name,
                    "from_file": base_rec.file,
                    "methods": methods_out,
                })
            for parent_base in base_rec.bases:
                _walk_base(parent_base, depth + 1)

        for base in rec.bases:
            _walk_base(base, 0)

    # parts: list of nested ClassDef qualnames with file/line (so the agent
    # can navigate to each part's declaration without re-querying).
    # Resolve each part anchored on the master record's file, NOT via a
    # bare qualname lookup — when v0 and v1 declare the
    # same-named nested part (e.g. both `common_ephys.py` and
    # `lfp/analysis/v1/lfp_band.py` define
    # ``LFPBandSelection.LFPBandElectrode``), the bare qualname lookup
    # returns the first match in the index regardless of which master
    # we anchored on. ``_resolve_target_record(..., anchor_rec=rec)``
    # applies the same same-package preference used elsewhere in this
    # module (FK target resolution, parts-of-master, BFS), so the v1
    # master gets the v1 part.
    part_kind = (
        "merge_part" if _is_merge_master(rec) else "nested_part"
    )
    parts_out = []
    for part_qn in rec.parts:
        part_rec = _resolve_target_record(idx, part_qn, anchor_rec=rec, log=None)
        parts_out.append({
            "name": part_qn.split(".")[-1],
            "qualname": part_qn,
            "file": part_rec.file if part_rec else rec.file,
            "line": part_rec.line if part_rec else 0,
            "kind": part_kind,
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "describe",
        "class": {
            "name": rec.name,
            "qualname": rec.qualname,
            "master": rec.master,
            "file": rec.file,
            "line": rec.line,
            "tier": rec.tier,
            "definition": rec.definition,
        },
        "bases": bases_out,
        "pk_fields": [asdict(f) for f in rec.pk_fields],
        "non_pk_fields": [asdict(f) for f in rec.non_pk_fields],
        "fk_edges": [
            {
                "parent": e.parent,
                "qualname_target": e.qualname_target,
                "kind": e.kind,
                "in_pk": e.in_pk,
                "renames": e.renames_dict(),
                "evidence": e.evidence,
                "evidence_line": e.evidence_line,
            }
            for e in rec.fk_edges
        ],
        "body_methods": body_methods,
        "inherited_methods": inherited,
        "parts": parts_out,
        # A missing schema, unresolved transitive bases or depth truncation.
        # Empty list when there is nothing to warn about. Lives in the JSON so
        # an agent reading only --json sees it; the human renderer prints them
        # under a "warnings:" section too.
        "warnings": warnings,
    }


def _print_describe_human(payload: dict) -> None:
    cls = payload["class"]
    tier = f"  tier: {cls['tier']}" if cls.get("tier") else ""
    print(f"{cls['qualname']}   {cls['file']}:{cls['line']}{tier}")
    print("  bases:")
    for b in payload["bases"]:
        if b["kind"] == "inherits_resolved":
            print(f"    {b['name']}   {b['file']}:{b['line']}    (resolved)")
        elif b["kind"] == "inherits_annotated":
            print(f"    {b['name']}    ({b.get('annotation', 'datajoint')} — see API reference)")
        else:
            print(f"    {b['name']}    (unresolved — not in registry, not a known dj base)")
    if cls.get("definition"):
        print("  definition:")
        for line in cls["definition"].splitlines():
            if line.strip():
                print(f"    {line}")
    if payload["pk_fields"] or payload["fk_edges"]:
        print("  primary key:")
        for e in (e for e in payload["fk_edges"] if e["in_pk"]):
            extra = (
                f" [{e['kind']}]" if e["kind"] in ("proj", "merge_part", "nested_part") else ""
            )
            renames = ""
            if e["renames"]:
                renames = " " + ", ".join(f"{k}={v!r}" for k, v in e["renames"].items())
            print(f"    fk: -> {e['parent']}{extra}{renames}")
        for f in payload["pk_fields"]:
            default = f"  default={f['default']}" if f["default"] is not None else ""
            ai = "  auto_increment" if f["auto_increment"] else ""
            print(f"    field: {f['name']}: {f['type']}{default}{ai}")
    if payload["non_pk_fields"] or any(not e["in_pk"] for e in payload["fk_edges"]):
        print("  non-PK fields:")
        for e in (e for e in payload["fk_edges"] if not e["in_pk"]):
            print(f"    fk: -> {e['parent']}")
        for f in payload["non_pk_fields"]:
            default = f"  default={f['default']}" if f["default"] is not None else ""
            print(f"    {f['name']}: {f['type']}{default}")
    if payload["parts"]:
        print("  parts:")
        for p in payload["parts"]:
            tag = f"  [{p['kind']}]"
            print(f"    {p['qualname']}   {p['file']}:{p['line']}{tag}")
    if payload["body_methods"]:
        print("  body-level methods:")
        for m in payload["body_methods"]:
            print(f"    {m['name']}   line {m['line']}")
    for entry in payload.get("inherited_methods", []):
        print(f"  inherited from {entry['from_base']} ({entry['from_file']}):")
        for m in entry["methods"]:
            print(f"    {m['name']}   line {m['line']}")
    if payload.get("warnings"):
        print("  warnings:")
        for w in payload["warnings"]:
            print(f"    [{w['kind']}] {w['message']}")


def cmd_describe(args: argparse.Namespace) -> int:
    """Source-only class description.

    Reports what the checked-out source declares: bases, literal
    definition-derived fields, FK edges, nested parts, and method
    availability. Runtime headings, actual database keys, row state, and
    custom imported tables belong to ``db_graph.py``.
    """
    src_root = _index.resolve_src_root(args.src)
    idx = _index.scan(src_root)  # exits if src_root has no `spyglass/` package
    rec, err, candidates = _resolve_class(args.class_name, idx, args.file)
    if rec is None:
        payload, exit_code, human_render = _unresolved(
            args.class_name, idx, err, candidates, "re-run with --file <path>",
        )
    else:
        payload = _describe_payload(idx, rec, args.no_inherited)
        exit_code, human_render = EXIT_OK, _print_describe_human
    _emit(payload, src_root, idx, human_render, json_out=args.json)
    return exit_code


def _ownership_kind(rec: _index.ClassRecord) -> str:
    """Classify a body-level method definition's owner.

    Four buckets, in priority order:

    * ``"merge"`` — the class itself inherits from `_Merge` / `Merge`
      (it is a merge master). Method shows up as "defined on a merge
      master" in find-method output.
    * ``"mixin"`` — the class itself IS a registered mixin
      (`SpyglassMixin`, `SpyglassAnalysis`, etc. in MIXIN_REGISTRY).
      The method is part of the mixin's API and inherited by every
      subclass.
    * ``"inherits_mixin"`` — the class inherits from a registered
      mixin but isn't itself one (typical concrete table like
      `CurationV1`, `RawPosition`, `Nwbfile`). The method is body-
      level on this specific table — NOT inherited from the mixin.
      Distinct from ``"mixin"`` so the agent can tell "this method
      lives on a concrete table" from "this method lives on a mixin
      and propagates to every subclass."
    * ``"body"`` — everything else (the class doesn't touch the
      registered mixin chain).
    """
    if _is_merge_master(rec):
        return "merge"
    if rec.qualname in _index.MIXIN_REGISTRY or rec.name in _index.MIXIN_REGISTRY:
        return "mixin"
    if any(_classify_base(base) == "inherits_resolved" for base in rec.bases):
        return "inherits_mixin"
    return "body"


def _findmethod_payload(
    idx: _index.ClassIndex,
    src_root: Path,
    method_name: str,
    include_inherited: bool,
) -> dict | None:
    """Build the find-method JSON payload, or None if the method is unknown.

    ``src_root`` is the directory containing the ``spyglass/`` package
    (passed in from ``cmd_find_method`` after one resolution); reusing it
    here avoids a second ``$SPYGLASS_SRC`` lookup that could target a
    different directory than the scan if the env var changed mid-process.
    Note that ``entry["class"]["line"]`` is the class declaration line and
    ``entry["line"]`` is the method's definition line — distinct fields
    by design.
    """
    rev = idx.reverse_methods()
    owners = rev.get(method_name) or []
    if not owners:
        return None

    defined_at = []
    for rec in owners:
        # Look up the (name, lineno) tuple for this method on the owner.
        method_lineno = next(
            (m.line for m in rec.methods if m.name == method_name), rec.line
        )
        # Evidence: try to read the actual `def` line from source for a
        # readable snippet. Fall back to a synthetic line if read fails.
        try:
            full_path = src_root / rec.file
            evidence_lines = full_path.read_text(encoding="utf-8").splitlines()
            evidence = (
                evidence_lines[method_lineno - 1].rstrip()
                if 1 <= method_lineno <= len(evidence_lines)
                else f"def {method_name}(...):"
            )
        except (OSError, UnicodeDecodeError):
            evidence = f"def {method_name}(...):"
        defined_at.append({
            "class": {
                "name": rec.name,
                "qualname": rec.qualname,
                "file": rec.file,
                "line": rec.line,
            },
            "line": method_lineno,
            "ownership_kind": _ownership_kind(rec),
            "evidence": evidence,
        })

    inherited_via: list[dict] = []
    if include_inherited:
        # Surface a per-mixin-base summary (don't enumerate every subclass —
        # that's noisy. The agent uses describe <ClassName> to confirm on a
        # specific class).
        for entry in defined_at:
            # If the owner IS a registered mixin (canonical or aliased),
            # emit a summary keyed on the alias name agents would type.
            for base_name in _index.MIXIN_REGISTRY:
                rec = idx.resolve_base(base_name)
                if rec is None or rec.qualname != entry["class"]["qualname"]:
                    continue
                # Find any aliases that resolve to this canonical name.
                aliases = [a for a, c in _index.MIXIN_ALIASES.items() if c == base_name]
                key = aliases[0] if aliases else base_name
                inherited_via.append({
                    "base": key,
                    "summary": (
                        f"{method_name} is inherited by every class that "
                        f"subclasses {key} (transitive). Use "
                        f"`code_graph.py describe <ClassName>` to confirm "
                        f"on a specific class."
                    ),
                })

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "find-method",
        "method": method_name,
        "defined_at": defined_at,
        "inherited_via": inherited_via,
    }


def _print_findmethod_human(payload: dict) -> None:
    print(f"{payload['method']} defined on:")
    for entry in payload["defined_at"]:
        cls = entry["class"]
        kind = entry["ownership_kind"]
        print(f"  {cls['qualname']}   {cls['file']}:{entry['line']}  ({kind})")
        if entry.get("evidence"):
            print(f"    evidence: {entry['evidence']!r}")
    if payload.get("inherited_via"):
        print()
        print("inherited via:")
        for entry in payload["inherited_via"]:
            print(f"  {entry['base']} → {entry['summary']}")


def _print_method_not_found_human(payload: dict) -> None:
    print(f"No class in this Spyglass index defines a method named {payload['method']!r}.")
    print(f"Hint: {payload['hint']}")
    if payload["suggestions"]:
        print(f"Did you mean: {', '.join(payload['suggestions'])}")


def cmd_find_method(args: argparse.Namespace) -> int:
    """Source-only reverse method lookup.

    Finds classes whose source bodies define ``method_name`` and summarizes
    registered mixin inheritance. It does not inspect runtime monkeypatches,
    DataJoint base methods, custom modules outside ``$SPYGLASS_SRC``, or
    behavior inside the method body beyond the cited source line.
    """
    src_root = _index.resolve_src_root(args.src)
    idx = _index.scan(src_root)  # exits if src_root has no `spyglass/` package
    payload = _findmethod_payload(
        idx, src_root, args.method_name, include_inherited=not args.no_inherited
    )
    if payload is None:
        not_found = {
            "schema_version": SCHEMA_VERSION,
            "kind": "not_found",
            "method": args.method_name,
            "hint": (
                "private methods (leading `_`) are not indexed, so this one may "
                "still exist; search the source for it."
                if args.method_name.startswith("_") else
                "no class in this Spyglass index defines a method by this name. "
                "The method may come from a datajoint base class (fetch, fetch1, "
                "insert, populate, …) — check datajoint docs. Or it may live in "
                "a custom table outside $SPYGLASS_SRC; if so, the user must "
                "import that module before live-DB tools can find it either."
            ),
            "suggestions": _suggest_method_names(args.method_name, idx),
        }
        _emit(not_found, src_root, idx, _print_method_not_found_human, json_out=args.json)
        return EXIT_NOT_FOUND

    _emit(payload, src_root, idx, _print_findmethod_human, json_out=args.json)
    return EXIT_OK


def cmd_info(args: argparse.Namespace) -> int:
    """Dump the tool's machine-readable contract.

    Lets an agent learn the subcommand surface, exit-code semantics,
    enums, and warning kinds in one structured JSON call rather than
    consulting prose documentation. Static — no index scan, no Spyglass
    source needed.
    """
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "info",
        "graph": GRAPH_KIND,
        "authority": AUTHORITY,
        # info is static — no Spyglass source tree is required to call it,
        # so source_root is null. Every other payload kind populates this
        # with the resolved $SPYGLASS_SRC; see `payload_envelopes` below.
        "source_root": None,
        "subcommands": {
            "path": {
                "purpose": "FK edge traversal between classes.",
                "modes": {
                    "--to A B": (
                        "Find the FK chain from A to B (BFS bridges master-part "
                        "containment in both directions)."
                    ),
                    "--up X": (
                        "Containment-ancestor walk; surfaces parts as upstream "
                        "contributors so --up Master reaches the pipelines "
                        "feeding into a merge."
                    ),
                    "--down X": (
                        "FK-impact cascade ('what breaks if I modify X?'); "
                        "follows FK consumers plus a part->master bridge, with "
                        "skip_parts so masters reached via the bridge don't fan "
                        "out to sibling parts."
                    ),
                },
                "hints": [
                    "--from-file / --to-file / --file disambiguate same-named classes.",
                    (
                        "--max-depth caps walk depth (default 12); look for "
                        "'truncated': true in the payload."
                    ),
                    (
                        "--summary replaces a walk's nodes / edges / warnings "
                        "with classes_by_file; use it for widely used tables."
                    ),
                    (
                        "--to returns one shortest path. A hop with "
                        "in_pk=false is a foreign key outside that table's "
                        "primary key."
                    ),
                    (
                        "--fail-on-heuristic exits 5 if any same-qualname "
                        "collision was resolved via same-package preference."
                    ),
                ],
            },
            "describe": {
                "purpose": (
                    "Node view: tier, bases, structured PK/non-PK/FK with "
                    "projected renames, body methods, methods inherited from "
                    "registered mixins, parts."
                ),
                "hints": [
                    "--file to disambiguate; --no-inherited to suppress "
                    "inherited-method walk."
                ],
            },
            "find-method": {
                "purpose": (
                    "Reverse method index: every class that defines METHOD_NAME "
                    "at body level, plus mixin inherited-availability summary."
                ),
                "hints": ["Returns suggestions on close-match misses."],
            },
            "info": {
                "purpose": "This call: dump the tool's machine-readable contract.",
                "hints": [],
            },
        },
        "exit_codes": dict(EXIT_CODES),
        "node_kind_values": list(NODE_KIND_VALUES),
        "fk_edge_kinds": list(FK_EDGE_KIND_VALUES),
        "ownership_kinds": list(OWNERSHIP_KIND_VALUES),
        # Warning kinds emitted in payload `warnings` arrays. Top-level
        # `warnings` on path/walk payloads carries `heuristic_resolution`
        # entries from same-package preference. The describe payload
        # carries `no_schema`, and `unresolved_transitive_base` and
        # `depth_truncated` from the inheritance walk.
        "warning_kinds": [
            "heuristic_resolution",       # path/walk: same-qualname disambiguated
            "unresolved_transitive_base", # describe: inheritance chain dead-end
            "depth_truncated",            # describe: inheritance walk hit depth cap
            "no_schema",                  # describe: no literal `definition`
        ],
        # Every payload kind's top-level field set. ``info`` itself is
        # static, so ``source_root`` is always null on info payloads;
        # all other payloads populate it with the resolved source tree.
        # `every_payload` is the universal envelope.
        "payload_envelopes": {
            "every_payload": [
                "schema_version", "kind", "graph", "authority", "source_root",
            ],
            # Each entry is {file, error}. Classes in these files are missing.
            "every_payload, if files could not be parsed": ["skipped_files"],
            "path": [
                "from", "to", "hops", "path_choice", "max_depth", "truncated",
                "truncated_at_depth",
            ],
            "no_path": [
                "from", "to", "reason", "max_depth", "truncated",
                "truncated_at_depth",
            ],
            "ancestors": [
                "root", "max_depth", "truncated", "truncated_at_depth",
                "nodes", "edges",
            ],
            "descendants": [
                "root", "max_depth", "truncated", "truncated_at_depth",
                "nodes", "edges",
            ],
            "ancestors/descendants with --summary": [
                "root", "max_depth", "truncated", "truncated_at_depth",
                "node_count", "classes_by_file", "warning_count", "omitted",
            ],
            "describe": [
                "class", "bases", "pk_fields", "non_pk_fields", "fk_edges",
                "body_methods", "inherited_methods", "parts", "warnings",
            ],
            "find-method": ["method", "defined_at", "inherited_via"],
            "not_found": ["name_or_method", "hint", "suggestions"],
            "ambiguous": ["name", "candidates", "hint"],
            "info": [
                "subcommands", "exit_codes", "node_kind_values",
                "fk_edge_kinds", "ownership_kinds", "warning_kinds",
                "payload_envelopes",
            ],
        },
    }
    if args.json:
        print(json.dumps(payload))
    else:
        # Human-readable: still useful as a quick contract reminder.
        print("code_graph.py — source-only Spyglass code-graph navigation")
        print(f"\nGraph: {payload['graph']}    Authority: {payload['authority']}")
        print("\nSubcommands:")
        for name, info in payload["subcommands"].items():
            print(f"  {name}: {info['purpose']}")
        print("\nExit codes:")
        for code, meaning in payload["exit_codes"].items():
            print(f"  {code} — {meaning}")
        print(f"\nnode_kind values: {', '.join(payload['node_kind_values'])}")
        print(f"fk_edge kinds: {', '.join(payload['fk_edge_kinds'])}")
        print("\n(Pass --json for the full machine-readable payload.)")
    return EXIT_OK


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.cmd == "path":
        if args.summary and args.to:
            parser.error("--summary applies to --up / --down, not --to")
        return cmd_path(args)
    if args.cmd == "describe":
        return cmd_describe(args)
    if args.cmd == "find-method":
        return cmd_find_method(args)
    if args.cmd == "info":
        return cmd_info(args)
    parser.error("subcommand required")  # exits with code 2


if __name__ == "__main__":
    sys.exit(main())
