#!/usr/bin/env python3
"""DB-resolved Spyglass inspection (sends no writes through DataJoint).

Lifecycle
---------

Prototype here. Upstream candidate: ``spyglass.utils.db_graph`` or
``spyglass.cli.db_graph``. Sibling to ``code_graph.py`` (source-only): this
script answers "what rows / runtime DataJoint tables exist in the
configured session?" rather than "what does the checked-out source
declare?"

Read-only enforcement
---------------------

Importing a module that defines tables is not read-only in DataJoint: it can
create the schema, create the tables, fill ``Lookup`` contents, and (for
``spyglass.common``) load ``entries.yaml``. Before importing any Spyglass or
``--import`` module, this script therefore replaces two DataJoint methods for
the life of the process:

* ``Connection.query`` passes only SELECT / SHOW / DESCRIBE / EXPLAIN.
  Anything else raises before it reaches the server.
* ``Table.insert`` does nothing while a module is being imported, so the
  import can finish without filling tables. The skipped calls are counted on
  stderr.

A module whose schema does not exist yet cannot be imported this way; the
script exits ``6`` instead of creating it.

The guard covers DataJoint only. A module you ``--import`` is still arbitrary
Python: it can write files or open its own database connection. Importing
Spyglass also creates its configured directories if they are missing, and
fetching a ``filepath@`` field can copy the file into the local stage.

Boundary
--------

This script is an adapter over DataJoint / Spyglass primitives, not a
second DataJoint query language. Relational semantics stay in DataJoint:
``&``, ``-``, ``*``, ``proj``, ``aggr``, ``fetch``, ``len``, ``heading``,
and ``parents`` / ``children`` are the execution layer. Spyglass's broader
restriction-cascade machinery (``RestrGraph`` / ``TableChain``) and stock
merge helpers remain the authority for workflow code. This script's value is
the LLM-facing contract around those primitives: deterministic resolution,
field validation for DataJoint silent no-ops, bounded fetches, JSON
provenance, truncation / incomplete markers, and scrubbed structured errors.

Subcommands
-----------

* ``db_graph.py info --json`` — static contract dump. Does NOT import
  DataJoint or Spyglass; works on a system Python where neither is
  installed. Use this to discover the tool's surface (subcommands, exit
  codes, payload envelopes, security profile) without paying connection
  cost.
* ``db_graph.py find-instance --class CLS [...]`` — bounded row lookup,
  count, merge-key resolution, conservative set ops, and grouped counts.

Exit codes
----------

* ``0`` — query succeeded. ``count: 0`` is a successful answer; opt into
  non-zero on empty via ``--fail-on-empty`` (exit ``7``).
* ``2`` — usage error (argparse default; also missing required flag combos
  like ``--merge-master`` without ``--part``).
* ``3`` — class resolution ambiguous; re-run with module path or
  ``--import``.
* ``4`` — class/table not found (distinct from "0 rows": this means the
  thing the user named could not be located at all).
* ``5`` — environment or DB/session error: DataJoint or Spyglass missing, a
  module that raises on import, no credentials, connection, auth, or schema.
  Distinct from ``code_graph.py``'s exit ``5`` (heuristic
  refusal). The ``info --json.comparison`` block flags this divergence.
* ``6`` — refused: the request would write, or the read-only guard cannot be
  installed in this DataJoint version.
* ``7`` — query succeeded but ``--fail-on-empty`` was set and ``count == 0``.

Lazy-import discipline
----------------------

Top-of-module imports stay stdlib + ``_index`` + ``code_graph``. Both
co-located helpers are stdlib-only (no ``datajoint``, no ``spyglass``).
DataJoint and Spyglass are imported only when the resolver actually
needs them, always through ``_import_module``, which installs the read-only
guard first. Resolution paths that fail earlier (ambiguous, malformed
input, missing module) never pay the DataJoint or Spyglass import cost,
and ``info --json`` runs on a Python where neither is installed. This is
the property that lets an LLM call ``info`` to introspect the tool
before paying import + connection cost.
"""

from __future__ import annotations

import argparse
import contextlib
import decimal
import importlib
import importlib.metadata
import importlib.util
import inspect
import json
import math
import os
import re
import struct
import sys
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

# Co-located helper modules; same directory as this script. Both are stdlib-
# only — no datajoint, no spyglass — so importing them does not violate the
# "info runs on a Python without DataJoint installed" discipline. The
# `code_graph` import is intentional: db_graph reuses code_graph's
# class-resolution logic (`_resolve_class`) rather than duplicating the
# same-qualname-disambiguation rules. The leading-underscore convention
# marks it as module-private; the reuse keeps the two CLIs' rules identical.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _index  # noqa: E402
import code_graph  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = _index.SCHEMA_VERSION  # = 1, shared with code_graph.py.
GRAPH_KIND = "db"
AUTHORITY = "runtime-db"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_AMBIGUOUS = 3
EXIT_NOT_FOUND = 4
# DB / session error: connection, auth, schema, datajoint import. Distinct
# from code_graph.py's EXIT_HEURISTIC=5; the divergence is documented in
# the ``comparison`` block of ``info --json`` so an LLM that already knows
# code_graph.py's contract does not carry over the wrong assumption.
EXIT_DB = 5
EXIT_UNSAFE = 6
# Opt-in via ``--fail-on-empty``; default behavior on empty is exit 0 with
# ``count: 0`` because "I checked; there are zero rows" is a valid answer.
EXIT_EMPTY = 7

# Rows are printed as one JSON document that an agent reads in full: 100 keys
# is a few thousand tokens, and past 1000 rows a script using DataJoint
# directly is the better tool. ``count`` is exact whatever the limit.
LIMIT_DEFAULT = 100
LIMIT_HARD_MAX = 1000
# Same default as code_graph.py, so a source walk and a runtime walk of the
# same table are comparable. The longest Spyglass chain is ~8 hops.
MAX_DEPTH_DEFAULT = 12

# Shared by every ``--help`` epilog and ``info``.
EXIT_CODES = {
    "0": "ok. Zero rows is still success: `count: 0` is an answer.",
    "2": (
        "usage error, or a query DataJoint would silently mishandle "
        "(`invalid_query`: unknown field, null, blob, attachment)."
    ),
    "3": (
        "class name ambiguous; re-run with a dotted qualname (`Master.Part`) "
        "or `module:Class`. --import alone does not disambiguate."
    ),
    "4": "no such class or module, or it is not a DataJoint table.",
    "5": (
        "environment or DB/session error; `error.kind` says which. (In "
        "code_graph.py, 5 means a heuristic was refused.)"
    ),
    "6": (
        "refused: the request would write to the database, or read-only "
        "access cannot be enforced (`unsafe` payload, error.kind `read_only`)."
    ),
    "7": "--fail-on-empty was set and count == 0.",
}

# ``error.kind`` values of the exit-5 and exit-6 payloads.
ERROR_KINDS = {
    "datajoint_import": "DataJoint is not installed for this Python.",
    "spyglass_import": "Spyglass is not installed for this Python.",
    "import_error": "The module exists but raised while being imported.",
    "config": "No saved database user or password; DataJoint would prompt.",
    "auth": "The server rejected the credentials or privileges.",
    "connection": "The server could not be reached, or the connection dropped.",
    "schema": "The table or schema is not declared on this server.",
    "runtime": "Any other error; read `error.message`.",
    "read_only": "Refused write (exit 6).",
}

# Result-shape enum surfaced via ``info --json.result_shapes``.
RESULT_SHAPE_VALUES = (
    "rows",
    "count",
    "merge",
    "grouped_count",
    "describe",
    "path",
    "error",
)

# Timings keys promised by the contract: every successful DB-reaching
# payload has all of these populated (integer milliseconds; ``total >=
# sum(parts) - 1`` to allow rounding).
TIMINGS_KEYS = (
    "import",
    "connect",
    "resolve",
    "heading",
    "query",
    "serialize",
    "total",
)


# ---------------------------------------------------------------------------
# Provenance / payload helpers
# ---------------------------------------------------------------------------


def _provenance_fields(source_root: Path | str | None) -> dict:
    """Top-level provenance stamp shared by every JSON payload.

    Mirrors ``code_graph._provenance_fields`` but stamps DB-graph
    identity. ``source_root`` is the resolved Spyglass source tree (used
    for stock short-name resolution); ``None`` is the right value for
    static payloads like ``info`` that never touch the source tree.
    """
    return {
        "graph": GRAPH_KIND,
        "authority": AUTHORITY,
        "source_root": str(source_root) if source_root is not None else None,
    }


def _stamp_envelope(
    kind: str,
    *,
    source_root: Path | str | None = None,
    extra: dict | None = None,
) -> dict:
    """Build the canonical top-of-payload envelope in stable order.

    Order matters: LLM consumers benefit from consistent field placement
    when reading payloads (especially comparing two payloads in a diff).
    Insertion order is preserved by Python's ``dict``; do not refactor
    to ``sort_keys=True`` in callers' ``json.dumps``.
    """
    payload: dict = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
    }
    payload.update(_provenance_fields(source_root))
    if extra:
        payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# Timer
# ---------------------------------------------------------------------------


class _Timer:
    """Cumulative ms timer tracked across the canonical phases.

    The keys mirror ``TIMINGS_KEYS``; ``total`` is filled by ``finalize()``
    rather than tracked as a phase, because the phases may overlap (e.g.,
    serialize starts before query fully closes when streaming) and ``total``
    is wall-clock. Use ``mark(name)`` to start a phase and ``stop()`` to
    end the most recently started one. Missing phases stay ``0``.
    """

    def __init__(self) -> None:
        self._start = time.perf_counter()
        self._phase: str | None = None
        self._phase_start: float | None = None
        self._accum: dict[str, int] = {k: 0 for k in TIMINGS_KEYS}

    def mark(self, phase: str) -> None:
        """Start a phase. Closes any currently open phase first."""
        if phase not in self._accum:
            raise ValueError(
                f"Unknown timer phase {phase!r}; expected one of {TIMINGS_KEYS!r}"
            )
        self.stop()
        self._phase = phase
        self._phase_start = time.perf_counter()

    def stop(self) -> None:
        """Close the currently open phase, if any."""
        if self._phase is None or self._phase_start is None:
            return
        elapsed_ms = int((time.perf_counter() - self._phase_start) * 1000)
        self._accum[self._phase] += elapsed_ms
        self._phase = None
        self._phase_start = None

    def finalize(self) -> dict[str, int]:
        """Stop any open phase, fill ``total`` from wall-clock, return dict."""
        self.stop()
        self._accum["total"] = int((time.perf_counter() - self._start) * 1000)
        return dict(self._accum)


# ---------------------------------------------------------------------------
# Class resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Resolved:
    """Successful class-resolution result.

    Carries enough provenance for the find-instance payload to cite which
    resolution path won (so an LLM can see why a particular class was
    chosen, especially when the same short name resolves to different
    things via stock-index vs module-path).
    """

    # ``cls`` is a DataJoint ``UserTable`` subclass. Annotated as ``object``
    # because the type checker cannot follow the ``_is_datajoint_user_table``
    # runtime narrowing across the dataclass boundary; expressing this with
    # a Protocol would require importing DataJoint at type-check time, which
    # the lazy-import discipline forbids.
    cls: object
    name: str  # the user-supplied --class argument, verbatim
    qualname: str  # dotted Spyglass qualname (e.g., "LFPOutput.LFPV1")
    module: str  # importable Python module path
    source: str  # "module_path" | "stock_index" | "imported_module"
    src_root: Path | None  # populated when source == "stock_index"


class _ClassResolutionError(Exception):
    """Base for class-resolution failures.

    Subclass declares `exit_code` and the structured payload bits the
    find-instance handler should emit. Using exceptions rather than a
    tagged union keeps the happy path readable and lets each error site
    short-circuit at the point of failure.
    """

    exit_code: int = EXIT_NOT_FOUND


class _AmbiguousClass(_ClassResolutionError):
    exit_code = EXIT_AMBIGUOUS

    def __init__(self, name: str, candidates: list) -> None:
        super().__init__(f"{name!r} resolves to multiple classes")
        self.name = name
        self.candidates = candidates


class _ClassNotFound(_ClassResolutionError):
    exit_code = EXIT_NOT_FOUND

    def __init__(
        self,
        name: str,
        hint: str = "",
        suggestions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(f"{name!r} not found")
        self.name = name
        self.hint = hint
        self.suggestions = tuple(suggestions)


class _NotADataJointTable(_ClassResolutionError):
    exit_code = EXIT_NOT_FOUND

    def __init__(
        self, name: str, qualname: str, module: str, actual_kind: str
    ) -> None:
        super().__init__(f"{qualname!r} is not a DataJoint table")
        self.name = name
        self.qualname = qualname
        self.module = module
        self.actual_kind = actual_kind


class _ImportFailed(_ClassResolutionError):
    """The class may exist, but this interpreter cannot import it.

    Kept apart from ``_ClassNotFound`` because the recovery differs: fix the
    environment, not the class name. ``kind`` becomes ``error.kind``.
    """

    exit_code = EXIT_DB

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


_WRONG_PYTHON_HINT = (
    f"This ran under {sys.executable}. Run db_graph.py with the Python that "
    "runs your Spyglass session (activate that environment, or call its "
    "`python` by path)."
)


# ---------------------------------------------------------------------------
# Read-only guard
# ---------------------------------------------------------------------------

# First keyword of the statements that may reach the server. WITH is left out
# because MySQL accepts `WITH ... DELETE`. A leading "(" is DataJoint's UNION.
_READ_STATEMENT_RE = re.compile(
    r"[\s(]*(SELECT|SHOW|DESCRIBE|DESC|EXPLAIN)\b", re.IGNORECASE
)


@dataclass
class _GuardState:
    """What the read-only guard has done so far in this process."""

    installed: bool = False
    importing: bool = False
    skipped_inserts: int = 0


_guard = _GuardState()


def _install_read_only_guard() -> None:
    """Make DataJoint refuse writes for the rest of this process.

    See "Read-only enforcement" in the module docstring. Raises
    ``_ImportFailed`` when DataJoint is missing (``datajoint_import``) or has
    no method to guard (``read_only``): without the guard, importing a table
    module could write, so there is no unguarded fallback.
    """
    if _guard.installed:
        return
    try:
        connection = importlib.import_module("datajoint.connection")
        table = importlib.import_module("datajoint.table")
        errors = importlib.import_module("datajoint.errors")
    except ImportError as exc:
        raise _ImportFailed(
            "datajoint_import",
            f"DataJoint is not importable: {exc}",
            hint=_WRONG_PYTHON_HINT,
        ) from exc
    try:
        original_query = connection.Connection.query
        original_insert = table.Table.insert
        access_error = errors.AccessError
    except AttributeError as exc:
        raise _ImportFailed(
            "read_only",
            f"cannot enforce read-only access with this DataJoint: {exc}",
            hint="Query the table from a Python session instead.",
        ) from exc

    class ReadOnlyViolation(access_error):  # type: ignore[misc, valid-type]
        """A write reached the guard.

        An ``AccessError`` because ``Table.declare`` tolerates that type: a
        missing table then stays undeclared and the import continues, as it
        does for a database user without CREATE privilege.
        """

        def __init__(self, blocked: str) -> None:
            super().__init__(f"db_graph.py is read-only; refused: {blocked}")
            self.blocked = blocked

    def query(self, query, *args, **kwargs):  # noqa: ANN001, ANN202
        if not _READ_STATEMENT_RE.match(query):
            raise ReadOnlyViolation(" ".join(query.split())[:80])
        return original_query(self, query, *args, **kwargs)

    def insert(self, *args, **kwargs):  # noqa: ANN001, ANN202
        if _guard.importing:
            _guard.skipped_inserts += 1
            return None
        return original_insert(self, *args, **kwargs)

    def refuse_prompt(prompt: str = "", *_args: object) -> str:
        # DataJoint asks on the terminal for a missing user or password; an
        # agent's shell would hang there until its timeout.
        raise _ImportFailed(
            "config",
            (
                "DataJoint has no saved credentials (it asked: "
                f"{prompt.strip()!r}). Set database.user and "
                "database.password in the DataJoint config that applies to "
                "this directory, or DJ_USER / DJ_PASS."
            ),
        )

    connection.Connection.query = query
    table.Table.insert = insert
    # ``conn()`` looks both names up in its own module.
    connection.input = refuse_prompt
    connection.getpass = refuse_prompt
    _guard.installed = True


@contextlib.contextmanager
def _import_phase(module_name: str) -> Iterator[None]:
    """Skip inserts, and keep the module's prints out of the JSON on stdout."""
    before = _guard.skipped_inserts
    _guard.importing = True
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        _guard.importing = False
        skipped = _guard.skipped_inserts - before
        if skipped:
            print(
                f"db_graph.py: read-only: skipped {skipped} insert call(s) "
                f"made while importing {module_name!r} (Lookup contents or "
                "prepopulated rows not in the database yet)",
                file=sys.stderr,
            )


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield ``exc`` and the exceptions that caused it, outermost first."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _import_module(user_name: str, module_name: str) -> object:
    """Import ``module_name`` under the read-only guard.

    Raises ``_ClassNotFound`` when there is no such module (the name is
    wrong) and ``_ImportFailed`` when the module exists but this environment
    cannot import it.
    """
    top_level = module_name.partition(".")[0]
    not_found = _ClassNotFound(
        user_name,
        hint=(
            f"module {module_name!r} not importable: no such module on this "
            "interpreter's path. For a module outside site-packages, add its "
            "directory to PYTHONPATH (the current directory is not searched)."
        ),
    )
    if not all(part.isidentifier() for part in module_name.split(".")):
        raise not_found
    if top_level not in sys.modules and importlib.util.find_spec(top_level) is None:
        if top_level == "spyglass":
            raise _ImportFailed(
                "spyglass_import",
                "Spyglass is not installed for this interpreter.",
                hint=_WRONG_PYTHON_HINT,
            )
        raise not_found

    _install_read_only_guard()
    try:
        with _import_phase(module_name):
            # spyglass.common loads entries.yaml when this is true, and reads
            # back rows whose insert the guard skipped. A lab module can
            # import spyglass.common too.
            if importlib.util.find_spec("spyglass") is not None:
                try:
                    settings = importlib.import_module("spyglass.settings")
                    settings.prepopulate = False
                except Exception:
                    if top_level == "spyglass":
                        raise
            return importlib.import_module(module_name)
    except (Exception, SystemExit) as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name is not None:
            if f"{module_name}.".startswith(f"{exc.name}."):
                raise not_found from exc
        for cause in _exception_chain(exc):
            if isinstance(cause, _ImportFailed):
                raise cause from exc
        kind = _classify_dj_error(exc)
        # Truncated: a failed native library lists every path it tried.
        # Scrubbed first, so the cut can't split a credential from its "@".
        message = (
            f"importing {module_name!r} failed: {type(exc).__name__}: "
            f"{_scrub_secrets(str(exc))[:500]}"
        )
        hint = ""
        if kind == "read_only":
            blocked = next(
                c.blocked for c in _exception_chain(exc) if hasattr(c, "blocked")
            )
            message = (
                f"importing {module_name!r} would write to the database; "
                f"refused: {blocked}"
            )
            if blocked.lstrip().upper().startswith("CREATE DATABASE"):
                hint = (
                    "The schema does not exist on this server yet. Check the "
                    "host and schema name; if creating it is intended, import "
                    "the module from a Python session."
                )
            else:
                hint = (
                    "The module runs this statement when it is imported. Move "
                    "it into a function, or inspect the table from a Python "
                    "session."
                )
        elif kind == "schema" and type(exc).__module__.startswith("datajoint"):
            hint = (
                "A table this module depends on is not declared on this "
                "server, and db_graph.py does not create it."
            )
        elif kind not in ("auth", "connection"):
            # "table" in a non-DataJoint message says nothing about the server.
            kind = "import_error"
        raise _ImportFailed(kind, _scrub_secrets(message), hint=hint) from exc


def _select_src_root(arg_src: str | None) -> Path | None:
    """Pick a Spyglass source root, with installed-package fallback.

    Plan order:

    1. ``--src PATH`` if supplied (highest priority).
    2. Installed-package parent (located, not imported).
       This is the directory containing the ``spyglass/`` package, which is
       what ``_index.scan`` requires (it looks up ``src_root / "spyglass"``).
    3. ``$SPYGLASS_SRC`` (lowest priority).

    Returns ``None`` when none of the above resolve. The caller is then
    free to skip the stock-index lookup and fall back to module-path
    resolution — custom-table users who supply ``--import`` or
    ``module:Class`` can still proceed without a Spyglass source tree.

    Diverges intentionally from ``_index.resolve_src_root``, which exits
    ``2`` instead of returning ``None`` and lacks the installed-package
    fallback. The divergence is documented in ``info --json.comparison``.
    """
    if arg_src:
        candidate = Path(arg_src).resolve()
        if (candidate / "spyglass").is_dir():
            return candidate
        # User asked for a specific src_root that does not contain
        # spyglass/ — fall through so the resolver can surface a clear
        # error rather than silently swallowing the bogus path.
        return candidate
    # ``find_spec`` locates the package without running it: importing Spyglass
    # creates its directories, and a broken install would raise here.
    spec = importlib.util.find_spec("spyglass")
    if spec is not None and spec.origin is not None:
        return Path(spec.origin).resolve().parent.parent
    env = os.environ.get("SPYGLASS_SRC")
    if env:
        return Path(env).resolve()
    return None


def _record_module_path(record: _index.ClassRecord) -> str:
    """Convert ``ClassRecord.file`` (rel-to-src_root) to an importable module path.

    ``file`` looks like ``"spyglass/common/common_session.py"``; output
    is ``"spyglass.common.common_session"``. ``__init__.py`` files map
    to the package itself.
    """
    f = record.file
    if f.endswith(".py"):
        f = f[:-3]
    parts = f.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_datajoint_user_table(obj: object) -> bool:
    """Predicate for the DataJoint-table check.

    Avoids ``isinstance(cls(), dj.Table)`` because instantiation can
    connect to the database. ``UserTable`` is the public superclass for
    ``dj.Manual``, ``dj.Lookup``, ``dj.Imported``, ``dj.Computed``, and
    ``dj.Part``. Only called after ``_import_module``, which has already
    established that DataJoint is importable.
    """
    from datajoint.user_tables import UserTable  # ty: ignore[unresolved-import]

    return inspect.isclass(obj) and issubclass(obj, UserTable)


def _import_walk(
    user_name: str,
    module_name: str,
    qualname_tail: str,
    *,
    source: str,
    src_root: Path | None = None,
) -> _Resolved:
    """Import ``module_name`` and walk the dotted ``qualname_tail`` to a class.

    Used by every resolution path: stock-index lookup converts
    ``ClassRecord`` to ``(module, qualname)`` and dispatches here;
    explicit ``module:Class`` form passes them in directly; dotted
    fallback splits on the last ``.`` and dispatches here.

    Walking the qualname tail (rather than treating it as a flat
    attribute name) lets a single import resolve nested classes like
    ``LFPOutput.LFPV1`` — which is a part-table whose master class is
    the importable top-level symbol.

    Raises ``_ClassNotFound`` for missing module/attribute and
    ``_NotADataJointTable`` when the resolved object is not a
    ``UserTable`` subclass.
    """
    obj = _import_module(user_name, module_name)
    for piece in qualname_tail.split("."):
        try:
            obj = getattr(obj, piece)
        except AttributeError as exc:
            raise _ClassNotFound(
                user_name,
                hint=(
                    f"module {module_name!r} has no attribute path "
                    f"{qualname_tail!r}; failed at {piece!r}"
                ),
            ) from exc

    if not _is_datajoint_user_table(obj):
        actual_kind = (
            obj.__name__ if inspect.isclass(obj) else type(obj).__name__
        )
        raise _NotADataJointTable(
            name=user_name,
            qualname=qualname_tail,
            module=module_name,
            actual_kind=actual_kind,
        )

    return _Resolved(
        cls=obj,  # `_Resolved.cls` is annotated `object`; runtime is UserTable.
        name=user_name,
        qualname=qualname_tail,
        module=module_name,
        source=source,
        src_root=src_root,
    )


def resolve_class(
    name: str,
    src: str | None = None,
    imports: tuple[str, ...] | list[str] = (),
) -> _Resolved:
    """Resolve a user-supplied ``--class`` argument to a live DataJoint class.

    Resolution order:

    1. Run user ``--import MODULE`` statements first so any custom-table
       module is in ``sys.modules`` before the stock-name lookup or the
       module-path fallback runs.
    2. Explicit ``module:Class`` syntax — split on ``:``, import, walk.
    3. Stock-index lookup against ``--src`` / installed-package /
       ``$SPYGLASS_SRC``. Reuses ``code_graph._resolve_class`` for the
       same-qualname-disambiguation rules so the two CLIs report the
       same set of ambiguity / not-found cases.
    4. Dotted module-path fallback (``a.b.c.D`` → import ``a.b.c``,
       getattr ``D``).
    5. Otherwise raise ``_ClassNotFound``.

    Raises ``_ClassResolutionError`` subclasses on every failure mode.
    """
    for mod_name in imports:
        _import_module(name, mod_name)

    # Explicit `module:Class` form.
    if ":" in name:
        module_name, _, class_name = name.rpartition(":")
        if not module_name or not class_name:
            raise _ClassNotFound(
                name,
                hint=f"malformed module:Class form: {name!r}",
            )
        return _import_walk(
            name, module_name, class_name, source="module_path"
        )

    # Stock _index lookup (also handles dotted qualnames like
    # `LFPOutput.LFPV1` — see code_graph._resolve_class for the rules).
    # Track failure modes separately so the not_found hint can name
    # the specific recovery the user needs (rather than a generic
    # message that mis-blames an unset --src when the user actually
    # supplied a bogus one).
    src_root = _select_src_root(src)
    index_attempted = False
    src_root_invalid = False
    if src_root is not None:
        if (src_root / "spyglass").is_dir():
            index_attempted = True
            idx = _index.scan(src_root)
            record, error_kind, candidates = code_graph._resolve_class(name, idx)
            if error_kind is None and record is not None:
                module_name = _record_module_path(record)
                return _import_walk(
                    name,
                    module_name,
                    record.qualname,
                    source="stock_index",
                    src_root=src_root,
                )
            if error_kind == "ambiguous":
                raise _AmbiguousClass(name, list(candidates))
            # `error_kind == "not_found"` — fall through to module-path attempt.
        else:
            # `src_root` resolved (from --src, installed package, or env)
            # but does not actually contain a `spyglass/` package. Most
            # commonly: user passed --src to a wrong directory.
            src_root_invalid = True

    # Dotted module-path fallback (only if no `:`, since that branch
    # already returned).
    if "." in name:
        module_name, _, class_name = name.rpartition(".")
        return _import_walk(
            name, module_name, class_name, source="module_path"
        )

    # Genuine not_found. Pick the hint that describes what was
    # actually tried, not a generic "no source root" message.
    if src_root_invalid:
        hint = (
            f"resolved source root {str(src_root)!r} does not contain "
            "a 'spyglass/' package. If --src was supplied, point it at "
            "the directory CONTAINING `spyglass/` (e.g. the `src/` dir "
            "of an editable Spyglass checkout). Otherwise pass --import "
            "MODULE plus module:Class (or a dotted module path) to "
            "resolve a non-stock class without an _index lookup."
        )
    elif not index_attempted:
        hint = (
            "No Spyglass source root resolved: --src not given, "
            "spyglass package not importable, $SPYGLASS_SRC unset. "
            "Pass --src PATH, or use --import MODULE plus module:Class "
            "(or a dotted module path) to resolve a non-stock class."
        )
    else:
        hint = (
            "Tried _index lookup against the resolved Spyglass source "
            "root and found no records matching this short name. For a "
            "custom or lab-specific class, use --import MODULE plus "
            "module:Class (or a dotted module path) — --import alone "
            "does not make a short name resolvable."
        )
    raise _ClassNotFound(name, hint=hint)


# ---------------------------------------------------------------------------
# Payload envelope catalogue (the contract surfaced by ``info``)
# ---------------------------------------------------------------------------

# Every payload kind's top-level field set, in stable order. Field validation
# errors (exit 2) and empty-success results (exit 0, count: 0) reuse the
# ``find-instance`` envelope; the values differ but the shape does not.
PAYLOAD_ENVELOPES: dict[str, list[str]] = {
    "every_payload": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
    ],
    "find-instance": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "count",
        "limit",
        "truncated",
        "incomplete",
        "timings_ms",
        "rows",
    ],
    "merge": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "merge",
        "count",
        "limit",
        "truncated",
        "incomplete",
        "timings_ms",
        "rows",
    ],
    "grouped_count": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "count",
        "limit",
        "truncated",
        "incomplete",
        "timings_ms",
        "groups",
    ],
    # ``describe`` carries the runtime heading + adjacency in a
    # sub-block (vs the source-only fields ``code_graph.py describe``
    # exposes at the top level). The sub-block keeps the top-level
    # shape compact and lets later additions extend the runtime view
    # without churn.
    "describe": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "describe",
        "timings_ms",
    ],
    # ``--to`` produces ``hops``; ``--up`` / ``--down`` produce
    # ``nodes`` + ``edges``. The envelope lists the union; the actual
    # emitted shape carries either ``hops`` OR ``nodes``+``edges``,
    # with ``query.mode`` discriminating ("to" vs "ancestors" vs
    # "descendants").
    "path": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        # All three list fields are emitted on every path payload —
        # ``--to`` populates ``hops`` and leaves ``nodes`` / ``edges``
        # empty; ``--up`` / ``--down`` do the inverse. An LLM consumer
        # can read fixed field names without mode-conditional
        # branching.
        "hops",
        "nodes",
        "edges",
        "max_depth",
        "truncated",
        "truncated_at_depth",
        # ``incomplete`` distinguishes "searched and no path exists"
        # (hops empty, incomplete false) from "the traversal could
        # not finish" (hops empty, incomplete true). ``errors``
        # carries the per-node breakdown.
        "incomplete",
        "errors",
        "timings_ms",
    ],
    "info": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "subcommands",
        "exit_codes",
        "error_kinds",
        "payload_envelopes",
        "result_shapes",
        "timings_keys",
        "security_profile",
        "null_policy",
        "comparison",
    ],
    # Error envelopes carry ``timings_ms`` because resolution-stage failures
    # (ambiguous, not_found, not_a_table) still pay for the index scan, and
    # the diagnostic value of seeing where time went outweighs the per-key
    # cost. db_error is the canonical example; the others mirror it for
    # contract symmetry.
    "not_found": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "error",
        "timings_ms",
    ],
    "ambiguous": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "candidates",
        "hint",
        "timings_ms",
    ],
    "db_error": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "error",
        "timings_ms",
    ],
    "unsafe": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "error",
        "timings_ms",
    ],
    # Field-validation / restriction-malformed shape: the class was
    # resolved successfully but the user-supplied query is malformed in
    # a way DataJoint would silently no-op (unknown field, blob
    # restriction, --key-json with non-JSON value). Maps to exit 2 — a
    # usage error in the same family as "argparse complained" — but the
    # structured payload lets an LLM see exactly which field was bad and
    # what the valid alternatives are.
    "invalid_query": [
        "schema_version",
        "kind",
        "graph",
        "authority",
        "source_root",
        "db",
        "query",
        "error",
        "timings_ms",
    ],
}


# ---------------------------------------------------------------------------
# Argparse
# ---------------------------------------------------------------------------


def _nonnegative_int(raw: str) -> int:
    """argparse ``type=`` validator: parse ``raw`` as an int >= 0.

    Raises ``argparse.ArgumentTypeError`` on negatives and on values
    that are not parseable ints. Used by ``path --max-depth`` because
    a negative depth was previously accepted and produced a payload
    with ``truncated: true``, ``truncated_at_depth: 0``, and an
    empty walk — surface-level "safe" but nonsensical for the caller.
    """
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a non-negative integer, got {raw!r}"
        ) from exc
    if value < 0:
        raise argparse.ArgumentTypeError(
            f"must be >= 0, got {value}"
        )
    return value


_SRC_HELP = (
    "Spyglass source root for short-name lookup: the directory containing "
    "`spyglass/`. Default: the installed package's parent directory, then "
    "$SPYGLASS_SRC."
)


def _build_parser() -> argparse.ArgumentParser:
    epilog = "exit codes:\n" + "\n".join(
        f"  {code}  {meaning}" for code, meaning in EXIT_CODES.items()
    )
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            epilog + "\n\n"
            "`db_graph.py info --json` dumps the machine-readable contract."
        ),
    )
    parser.add_argument("--src", default=None, help=_SRC_HELP)

    # Subcommands take --src too, so it works on either side of the
    # subcommand. SUPPRESS keeps an omitted one from overwriting the other.
    src_parent = argparse.ArgumentParser(add_help=False)
    src_parent.add_argument("--src", default=argparse.SUPPRESS, help=_SRC_HELP)
    common = {
        "formatter_class": argparse.RawDescriptionHelpFormatter,
        "epilog": epilog,
    }

    sub = parser.add_subparsers(dest="cmd", required=True)

    # info
    p_info = sub.add_parser(
        "info",
        **common,
        help="Dump the tool's machine-readable contract (no DataJoint import).",
        description=(
            "Static contract dump. Does not import DataJoint or Spyglass — "
            "available even when the user's DB environment is broken."
        ),
    )
    p_info.add_argument("--json", action="store_true", help="Emit JSON.")

    # describe — runtime introspection. Smaller surface than
    # `code_graph.py describe`: heading, parent/child/part class names,
    # optional row count. Where ``code_graph.py describe`` is the
    # canonical source-only view (definitions, body methods, mixin
    # inheritance), ``db_graph.py describe`` is the runtime-truth
    # view — useful when the source graph and live-DB schema disagree.
    p_describe = sub.add_parser(
        "describe",
        parents=[src_parent],
        **common,
        help=(
            "Runtime view: heading (PK / secondary attrs / types), "
            "parent / child / part class names, optional row count."
        ),
        description=(
            "Read-only runtime introspection of a DataJoint table. "
            "Pulls heading + relationships from the live server (which "
            "differs from `code_graph.py describe`'s source-only view "
            "when the schema has drifted from the checked-out source)."
        ),
    )
    p_describe.add_argument(
        "class_name",
        metavar="CLASS",
        help="Class short name, dotted module path, or `module:Class`.",
    )
    p_describe.add_argument(
        "--import",
        dest="imports",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "Import a custom/lab module before class resolution "
            "(repeatable). Pair with `module:Class` form."
        ),
    )
    p_describe.add_argument(
        "--count",
        action="store_true",
        help=(
            "Include row count in the payload. Off by default because "
            "describe is intended for schema introspection; counting "
            "is a separate DB round-trip."
        ),
    )
    p_describe.add_argument(
        "--json", action="store_true", help="Emit JSON."
    )

    # path — runtime graph traversal. Mirrors code_graph.py path in
    # shape (--to / --up / --down with --max-depth) but operates on
    # the live DataJoint adjacency rather than the source-only FK
    # graph. Used when source and runtime disagree, or when a
    # custom-table subgraph that is not visible to the static index
    # needs to be walked.
    p_path = sub.add_parser(
        "path",
        parents=[src_parent],
        **common,
        help=(
            "Runtime graph traversal: BFS over DataJoint parents / "
            "children. --to A B / --up CLASS / --down CLASS."
        ),
        description=(
            "Read-only runtime graph traversal via DataJoint's "
            "parents() / children() metadata. Returns DataJoint "
            "full-table-name identifiers (schema-qualified). For the "
            "source-only sibling, see `code_graph.py path`."
        ),
    )
    g = p_path.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--to",
        nargs=2,
        metavar=("FROM", "TO"),
        help="Find a runtime parent→child path between two classes.",
    )
    g.add_argument(
        "--up",
        metavar="CLASS",
        help="Walk all upstream ancestors via parents() bounded by --max-depth.",
    )
    g.add_argument(
        "--down",
        metavar="CLASS",
        help="Walk all downstream descendants via children() bounded by --max-depth.",
    )
    p_path.add_argument(
        "--max-depth",
        type=_nonnegative_int,
        default=MAX_DEPTH_DEFAULT,
        help=(
            f"Cap walk depth (default {MAX_DEPTH_DEFAULT}). Must be >= 0; "
            "``--max-depth 0`` returns just the start node. Truncation "
            "is reported in the payload's `truncated_at_depth` field."
        ),
    )
    p_path.add_argument(
        "--import",
        dest="imports",
        action="append",
        default=[],
        metavar="MODULE",
        help="Import a custom/lab module before class resolution (repeatable).",
    )
    p_path.add_argument("--json", action="store_true", help="Emit JSON.")

    # find-instance — read-only DataJoint inspection (resolve, restrict,
    # fetch, count, merge-key, set ops, grouped counts).
    p_fi = sub.add_parser(
        "find-instance",
        parents=[src_parent],
        **common,
        help=(
            "Bounded row lookup / count / merge-key resolution / set ops / "
            "grouped counts. Read-only."
        ),
        description=(
            "Read-only DataJoint inspection: resolve a class, restrict by "
            "scalar key, fetch bounded rows or counts, route merge-master "
            "lookups through the part, and run conservative set operations."
        ),
    )
    p_fi.add_argument(
        "--class",
        dest="class_name",
        default=None,
        help=(
            "Class short name, dotted module path, or `module:Class`. "
            "Required for non-merge queries. In merge mode "
            "(`--merge-master M --part P`), --class is optional and "
            "ignored if supplied."
        ),
    )
    p_fi.add_argument(
        "--import",
        dest="imports",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "Import a custom/lab module before class resolution "
            "(repeatable). Pair with `--class module:Class` or a dotted "
            "module path — --import alone does NOT make a short name "
            "resolvable; the resolver still needs to know which symbol "
            "in the module is the target."
        ),
    )
    p_fi.add_argument(
        "--key",
        action="append",
        default=[],
        metavar="FIELD=VALUE",
        help=(
            "Equality restriction (repeatable). VALUE is read as a number "
            "for numeric columns and as text for the others. `null` and "
            "`none` are refused, and so are blob, file-path and attachment "
            "columns."
        ),
    )
    p_fi.add_argument(
        "--key-json",
        action="append",
        default=[],
        metavar="FIELD=JSON",
        help=(
            "Equality restriction with one JSON text or number (repeatable), "
            "for text that --key refuses, such as 'name=\"none\"'."
        ),
    )
    p_fi.add_argument(
        "--fields",
        default="KEY",
        help="Comma-separated fields to fetch. Default `KEY` (primary key only).",
    )
    p_fi.add_argument(
        "--count",
        action="store_true",
        help="Return count only, not rows.",
    )
    p_fi.add_argument(
        "--limit",
        type=_limit_int,
        default=LIMIT_DEFAULT,
        help=f"Row cap (default {LIMIT_DEFAULT}, hard max {LIMIT_HARD_MAX}).",
    )
    p_fi.add_argument(
        "--merge-master",
        default=None,
        metavar="MASTER",
        help="Merge master class. Requires --part.",
    )
    p_fi.add_argument(
        "--part",
        default=None,
        metavar="PART",
        help="Merge part class. Required when --merge-master is set.",
    )
    p_fi.add_argument(
        "--intersect",
        default=None,
        metavar="CLASS",
        help="DB-side intersection: `L & R.proj()` along shared attributes.",
    )
    p_fi.add_argument(
        "--except",
        dest="except_class",
        default=None,
        metavar="CLASS",
        help="DB-side antijoin: the rows of L that --intersect leaves out.",
    )
    p_fi.add_argument(
        "--join",
        default=None,
        metavar="CLASS",
        help="DataJoint natural join: `L * R`. Requires shared attributes.",
    )
    p_fi.add_argument(
        "--group-by",
        default=None,
        metavar="f1,f2",
        help="Bounded grouped count by explicit fields (with --count-distinct).",
    )
    p_fi.add_argument(
        "--group-by-table",
        default=None,
        metavar="CLASS",
        help=(
            "Bounded grouped count keyed by another class's primary key "
            "(with --count-distinct)."
        ),
    )
    p_fi.add_argument(
        "--count-distinct",
        default=None,
        metavar="FIELD",
        help="Field to count distinct values of, paired with --group-by[-table].",
    )
    p_fi.add_argument(
        "--fail-on-empty",
        action="store_true",
        help=(
            "Exit 7 instead of 0 when the query succeeds with count == 0. "
            "Default on empty is exit 0 with `count: 0`."
        ),
    )
    p_fi.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON (the only output format in MVP).",
    )

    return parser


def _limit_int(s: str) -> int:
    """Validator for ``--limit``: positive int, no greater than the hard max."""
    try:
        n = int(s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--limit must be an integer, got {s!r}"
        ) from exc
    if n <= 0:
        raise argparse.ArgumentTypeError(f"--limit must be > 0, got {n}")
    if n > LIMIT_HARD_MAX:
        raise argparse.ArgumentTypeError(
            f"--limit hard max is {LIMIT_HARD_MAX}, got {n}"
        )
    return n


# ---------------------------------------------------------------------------
# Subcommand: info
# ---------------------------------------------------------------------------


def cmd_info(args: argparse.Namespace) -> int:
    """Static machine-readable contract dump.

    Must not import DataJoint or Spyglass — exists so an LLM can introspect
    this tool even when the user's DB environment is broken (which is when
    the agent most needs to know the tool's contract).
    """
    payload = _stamp_envelope("info", source_root=None)
    payload["subcommands"] = {
        "find-instance": {
            "purpose": (
                "Read-only DataJoint inspection: resolve a class, restrict "
                "by scalar key, fetch bounded rows or counts, route merge-"
                "master lookups through the part, run conservative set ops, "
                "and emit bounded grouped counts."
            ),
            "modes": {
                "rows": "Default. Returns up to --limit rows in `rows`.",
                "count": "--count. Returns `count` only; `rows: []`.",
                "merge": (
                    "--merge-master MASTER --part PART. Restricts the part "
                    "by user keys, resolves master keys via the part's "
                    "`.master` class attribute (DataJoint sets this on "
                    "every Part at schema-decoration time), and returns "
                    "master rows + part-evidence in `merge`. No shared-PK "
                    "fallback: if `.master` is unset, the call is refused "
                    "with exit 3 rather than guessing the link."
                ),
                "intersect/except/join": (
                    "--intersect / --except / --join CLASS. DB-side "
                    "relational operations along shared attribute "
                    "names: intersect → `L & R.proj()`, except → "
                    "`L - (L & R.proj()).proj()`, which keeps rows of L "
                    "whose link to R is NULL, join → `L * R`. Refuses with "
                    "kind=invalid_query / no_shared_attributes when "
                    "the actual operator's shared attributes are "
                    "empty: for intersect/except this is "
                    "L.heading.names ∩ R.heading.primary_key (because "
                    "R.proj() drops R to its PK, so a secondary-only "
                    "overlap is NOT enough); for join this is "
                    "L.heading.names ∩ R.heading.names. Either way, a "
                    "Cartesian product can never accidentally land. "
                    "Restrictions route narrowest-owner: a key on "
                    "base only applies to L; a key on partner only "
                    "applies to R (before R.proj() for "
                    "intersect/except); a key on both applies to "
                    "both. The chosen application point is recorded "
                    "in `query.restriction_applied_to`. "
                    "`query.shared_attributes` lists the fields compared, "
                    "and `query.unused_shared_fields` those that both tables "
                    "have but that were not. `query.warnings` always repeats "
                    "this and names the other key fields left out. R may hold "
                    "one of those under another name. If the question depends "
                    "on a field left out, the count doesn't answer it."
                ),
                "grouped_count": (
                    "--group-by f1,f2 --count-distinct FIELD: "
                    "`dj.U(f1, f2).aggr(C, n=count(distinct FIELD))`. "
                    "--group-by-table CLASS --count-distinct FIELD: "
                    "`dj.U(*G.primary_key).aggr(C * G.proj(), "
                    "n=count(distinct FIELD))` — one row per matching G "
                    "primary-key tuple. `query.joined_on` lists the fields "
                    "that link C to G: those of G's primary key that C has, "
                    "or, if there are none, G's other fields that are in C's "
                    "primary key. `query.unlinked_group_fields` lists the rest "
                    "of G's primary key; groups that differ only in those get "
                    "the same count. `query.unused_shared_fields` lists other "
                    "fields that G and C share but that don't link "
                    "the rows. `query.warnings` reports both. The "
                    "FIELD must exist on the COUNTED relation C, not "
                    "the grouping table."
                ),
            },
            "hints": [
                "Default --limit is 100; hard max is 1000.",
                "Empty result is exit 0 with count: 0; opt into exit 7 via --fail-on-empty.",
                (
                    "--key values are read as numbers for numeric columns and as "
                    "text for the others. `null` and `none` are refused."
                ),
                "Read `query.warnings` before citing a count.",
                (
                    "--merge-master requires --part, and exits 2 with set "
                    "operations, grouping or --count-distinct."
                ),
                (
                    "Source resolution order: --src > installed `spyglass` "
                    "package parent > $SPYGLASS_SRC."
                ),
                (
                    "--import MODULE is not a standalone resolution path: "
                    "pair it with `--class module:Class` (or a dotted "
                    "module path). --import alone runs the module's "
                    "import side effects but does not register a short "
                    "name."
                ),
            ],
        },
        "describe": {
            "purpose": (
                "Runtime introspection of a DataJoint table: heading "
                "(primary_key / secondary_attributes / per-attribute "
                "type), parent / child / part class names from the "
                "live server, optional row count. The runtime-truth "
                "sibling of `code_graph.py describe` (source-only)."
            ),
            "modes": {
                "default": (
                    "describe CLASS --json. Returns heading + "
                    "adjacency. Row count omitted unless --count."
                ),
                "--count": (
                    "Add a count(*) round-trip; the count goes into "
                    "`describe.count`."
                ),
            },
            "hints": [
                (
                    "Use when source and runtime disagree (eg schema "
                    "drift), or for custom tables outside $SPYGLASS_SRC."
                ),
                (
                    "Heading is the canonical source for restriction-"
                    "field validation; describe surfaces it without "
                    "running a query."
                ),
                (
                    "Before interpreting `describe.parents` / "
                    "`describe.children` / `describe.parts` as "
                    "confirmed empty, inspect "
                    "`describe.relationship_metadata_status.<name>"
                    ".status`. Three values: 'ok' (the call returned, "
                    "list is authoritative), 'unavailable' (method "
                    "not exposed on this object — older DataJoint or "
                    "a custom relation), 'error' (the method raised; "
                    "see `.error` for the scrubbed message). 'ok + "
                    "[]' is the ONLY state that means 'no relationships'; "
                    "the others mean 'the tool does not know.'"
                ),
            ],
        },
        "path": {
            "purpose": (
                "Runtime graph traversal: BFS over DataJoint "
                "parents() / children() metadata. The runtime sibling "
                "of `code_graph.py path` (source-only). Identifiers "
                "are DataJoint full table names (schema-qualified)."
            ),
            "modes": {
                "--to FROM TO": (
                    "Find a runtime parent→child path between two "
                    "classes. Returns `hops` (ordered list of "
                    "full_table_name + depth) when reachable; empty "
                    "hops when no path was found within --max-depth."
                ),
                "--up CLASS": (
                    "BFS over `parents()` from CLASS, bounded by "
                    "--max-depth. Returns `nodes` + `edges` with "
                    "`mode: 'ancestors'`."
                ),
                "--down CLASS": (
                    "BFS over `children()` from CLASS, bounded by "
                    "--max-depth. Returns `nodes` + `edges` with "
                    "`mode: 'descendants'`."
                ),
            },
            "hints": [
                (
                    f"--max-depth defaults to {MAX_DEPTH_DEFAULT}; check `truncated` and "
                    "`truncated_at_depth` to decide whether to re-run "
                    "with a larger cap."
                ),
                (
                    "ALWAYS check `incomplete` before concluding `--to` "
                    "found no path: `hops: []` with `incomplete: false` "
                    "and `truncated: false` "
                    "means the BFS finished and no parent→child chain "
                    "exists. With `truncated: true` a longer chain may exist "
                    "beyond --max-depth. `hops: []` with `incomplete: true` "
                    "means the traversal hit failures and the answer "
                    "is unknown. The `errors` array lists which nodes' "
                    "neighbor lookups raised."
                ),
                (
                    "For `--up` / `--down` walks, per-node `error` is "
                    "also surfaced on individual nodes; `incomplete` "
                    "is true iff any node failed. The walk continues "
                    "past a failed node — one bad metadata round-trip "
                    "does not abort the whole result."
                ),
                (
                    "All three list fields (`hops`, `nodes`, `edges`) "
                    "appear on every payload. `--to` populates `hops` "
                    "only; `--up` / `--down` populate `nodes` + "
                    "`edges` only. The unused arrays are empty, not "
                    "absent."
                ),
                (
                    "Returns DataJoint full table names. To map back "
                    "to Python class qualnames, use `code_graph.py "
                    "describe` or `db_graph.py describe`."
                ),
            ],
        },
        "info": {
            "purpose": "This call: dump the tool's machine-readable contract.",
            "modes": {"--json": "Emit machine-readable JSON."},
            "hints": [
                "Static — does not import DataJoint or Spyglass.",
                "Use this to introspect the tool before paying connection cost.",
            ],
        },
    }
    payload["exit_codes"] = dict(EXIT_CODES)
    payload["error_kinds"] = dict(ERROR_KINDS)
    payload["payload_envelopes"] = {
        k: list(v) for k, v in PAYLOAD_ENVELOPES.items()
    }
    payload["result_shapes"] = list(RESULT_SHAPE_VALUES)
    payload["timings_keys"] = list(TIMINGS_KEYS)
    payload["security_profile"] = {
        "read_only": True,
        "enforcement": (
            "Before any Spyglass or --import module is imported, DataJoint's "
            "Connection.query is replaced: only SELECT / SHOW / DESCRIBE / "
            "EXPLAIN reach the server. Table.insert is a no-op while a module "
            "is being imported, so Lookup contents and entries.yaml are not "
            "loaded; the count of skipped inserts goes to stderr."
        ),
        "writes_refused": [
            "insert",
            "insert1",
            "update1",
            "delete",
            "delete_quick",
            "drop",
            "drop_quick",
            "populate",
            "alter",
            "CREATE DATABASE / CREATE TABLE at import",
        ],
        "not_covered": [
            "An --import module is arbitrary Python: it can write files or "
            "open its own database connection.",
            "Importing Spyglass creates its configured directories if missing.",
            "Fetching a `filepath@` field can copy the file into the local "
            "stage and checksum it.",
        ],
        "raw_sql": False,
        "python_eval": False,
        "secrets_policy": (
            "Connection passwords, credentials, and full tracebacks are never "
            "printed. Use scrub_dj_config.py to inspect a DataJoint config."
        ),
    }
    payload["null_policy"] = {
        "key_null_refused": True,
        "reason": (
            "`null` and `none` could mean NULL or the text itself, so --key "
            "refuses both. This tool doesn't filter on NULL: fetch the rows and "
            "filter them. For the text, use --key-json 'field=\"none\"'."
        ),
        "blob_restriction_refused": True,
        "blob_reason": (
            "DataJoint cannot restrict on blob/longblob attributes server-"
            "side."
        ),
        "file_restriction_refused": True,
        "file_reason": (
            "File-path and attachment columns hold a hash that points to the "
            "file, so a path never matches."
        ),
    }
    payload["comparison"] = {
        "sibling_tool": "code_graph.py",
        "shared": {
            "schema_version": SCHEMA_VERSION,
            "exit_codes_0_2_3_4": (
                "Same semantics: ok / usage / ambiguous / not-found."
            ),
        },
        "differences": {
            "graph": "db_graph='db'; code_graph='code'.",
            "authority": "db_graph='runtime-db'; code_graph='source-only'.",
            "exit_code_5": (
                "db_graph=DB/session error; code_graph=heuristic refusal "
                "(--fail-on-heuristic). Same number, different cause."
            ),
            "src_root_resolution": (
                "db_graph adds an installed-package fallback "
                "(located without importing it) before "
                "$SPYGLASS_SRC. code_graph requires --src or $SPYGLASS_SRC."
            ),
        },
    }
    if args.json:
        print(json.dumps(payload))
    else:
        print("db_graph.py — read-only DB-resolved Spyglass inspection")
        print(f"\nGraph: {payload['graph']}    Authority: {payload['authority']}")
        print("\nSubcommands:")
        for name, info in payload["subcommands"].items():
            purpose = str(info["purpose"])
            print(f"  {name}: {purpose.splitlines()[0]}")
        print("\nExit codes:")
        for code, meaning in payload["exit_codes"].items():
            print(f"  {code} — {meaning.splitlines()[0]}")
        print("\n(Pass --json for the full machine-readable payload.)")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Resolution-failure payload emitters
# ---------------------------------------------------------------------------


def _failure_query_block(args: argparse.Namespace) -> dict:
    """Build the standard ``query`` block for failure payloads.

    All emitters route through this helper so error payloads carry the
    same context regardless of which classes the user named.

    * Merge mode: include ``merge_master`` and ``part``.
    * Set-op mode: include ``set_op``, ``set_op_partner``, and
      ``set_op_form`` so a failed payload still tells an LLM which
      relational operation the user attempted (failed evidence is
      still evidence).
    * Grouping mode: include ``group_by``, ``group_by_table``, and
      ``count_distinct_field``.

    ``args.class_name`` falls back to ``args.merge_master`` in main(),
    so ``query.class`` is non-null even when the user only supplied
    --merge-master/--part.
    """
    # Use ``getattr`` defensively because ``_failure_query_block`` is
    # also called from subcommands (``describe``, ``path``) whose
    # argparse namespace does not define the find-instance-only flags
    # — and ``path`` does not even declare ``--class``. Treating
    # missing attrs as None keeps the helper a safe drop-in for any
    # subcommand that wants standardized failure context.
    query: dict[str, object] = {"class": getattr(args, "class_name", None)}
    merge_master = getattr(args, "merge_master", None)
    part = getattr(args, "part", None)
    intersect = getattr(args, "intersect", None)
    except_class = getattr(args, "except_class", None)
    join = getattr(args, "join", None)
    group_by = getattr(args, "group_by", None)
    group_by_table = getattr(args, "group_by_table", None)
    count_distinct = getattr(args, "count_distinct", None)
    if merge_master:
        query["merge_master"] = merge_master
    if part:
        query["part"] = part
    set_op: str | None = None
    set_op_partner: str | None = None
    if intersect:
        set_op, set_op_partner = "intersect", intersect
    elif except_class:
        set_op, set_op_partner = "except", except_class
    elif join:
        set_op, set_op_partner = "join", join
    if set_op is not None:
        query["set_op"] = set_op
        query["set_op_partner"] = set_op_partner
        query["set_op_form"] = _set_op_canonical_form(set_op)
    if group_by:
        query["group_by"] = group_by
    if group_by_table:
        query["group_by_table"] = group_by_table
    if count_distinct:
        query["count_distinct_field"] = count_distinct
    # Path-mode inputs (``--to FROM TO`` / ``--up CLASS`` / ``--down CLASS``)
    # are surfaced when present so a path-mode failure payload still
    # tells an LLM which class(es) the user actually named — without
    # them the only identifier in a post-resolution schema error
    # would be ``resolved_class``.
    to_pair = getattr(args, "to", None)
    up_target = getattr(args, "up", None)
    down_target = getattr(args, "down", None)
    if to_pair:
        query["from"], query["to"] = to_pair[0], to_pair[1]
    if up_target:
        query["up"] = up_target
    if down_target:
        query["down"] = down_target
    return query


def _record_summary(rec: _index.ClassRecord) -> dict:
    """Render a ``ClassRecord`` for the candidates list of an ambiguous payload.

    Mirrors the agent-readable shape ``code_graph.py`` uses for
    same-name candidates so the LLM can rely on a stable per-record
    structure across both tools.
    """
    return {
        "qualname": rec.qualname,
        "file": rec.file,
        "line": rec.line,
        "tier": rec.tier,
    }


def _emit_ambiguous(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    exc: _AmbiguousClass,
    src_root: Path | None,
) -> int:
    """Print the ambiguous-class payload, return exit 3."""
    payload = _stamp_envelope("ambiguous", source_root=src_root)
    payload["db"] = None
    payload["query"] = _failure_query_block(args)
    payload["candidates"] = [_record_summary(r) for r in exc.candidates]
    payload["hint"] = (
        f"{exc.name!r} matches multiple records in the source index. "
        "Re-run with a dotted qualname (e.g. `Master.Part`), the explicit "
        "`module:Class` form, or `--import MODULE` plus `module:Class` "
        "if this is a custom table — `--import` alone does not make a "
        "short name resolvable."
    )
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_AMBIGUOUS


def _emit_not_found(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    exc: _ClassNotFound,
    src_root: Path | None,
) -> int:
    """Print the not_found payload, return exit 4."""
    payload = _stamp_envelope("not_found", source_root=src_root)
    payload["db"] = None
    payload["query"] = _failure_query_block(args)
    payload["error"] = {
        "kind": "not_found",
        "message": f"class {exc.name!r} not found",
        "hint": exc.hint,
        "suggestions": list(exc.suggestions),
    }
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_NOT_FOUND


def _emit_not_a_table(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    exc: _NotADataJointTable,
    src_root: Path | None,
) -> int:
    """Print the not-a-DataJoint-table payload, return exit 4.

    Reuses the ``not_found`` envelope shape but distinguishes the case via
    ``error.kind="not_a_table"`` so an LLM can tell "I couldn't find the
    class" apart from "the class exists but is not a DataJoint table".
    """
    payload = _stamp_envelope("not_found", source_root=src_root)
    payload["db"] = None
    query = _failure_query_block(args)
    query["module"] = exc.module
    query["qualname"] = exc.qualname
    payload["query"] = query
    payload["error"] = {
        "kind": "not_a_table",
        "message": (
            f"{exc.qualname!r} from module {exc.module!r} is not a "
            f"DataJoint table; got {exc.actual_kind!r}. "
            "find-instance requires a class that subclasses "
            "datajoint.user_tables.UserTable."
        ),
        "hint": "",
        "suggestions": [],
    }
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_NOT_FOUND


def _emit_query_error(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    exc: Exception,
    src_root: Path | None,
    resolved: _Resolved,
) -> int:
    """Report an exception raised while running the query.

    A value that MySQL can't convert to the column's type is a mistake in the
    request (exit 2); anything else is a database error (exit 5).
    """
    if _mysql_error_code(exc) == 1525:  # e.g. Incorrect DATE value: 'x'
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=resolved,
            exc=_InvalidQuery("bad_value", str(exc.args[-1])),
            src_root=src_root,
        )
    return _emit_db_error(
        args=args,
        timer=timer,
        error_kind=_classify_dj_error(exc),
        message=_scrub_secrets(str(exc)),
        src_root=src_root,
        resolved=resolved,
    )


def _emit_db_error(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    error_kind: str,
    message: str,
    src_root: Path | None,
    resolved: _Resolved | None = None,
    hint: str = "",
) -> int:
    """Print the db_error payload and return exit 5.

    A ``read_only`` refusal uses the ``unsafe`` payload and exit 6 instead.
    ``error_kind`` is one of ``ERROR_KINDS``. When a ``_Resolved`` is supplied,
    the payload's ``query`` block carries the resolution provenance so
    a follow-up tool call can see *which class* triggered the failure
    rather than just the raw ``--class`` argument.
    """
    refused = error_kind == "read_only"
    payload = _stamp_envelope(
        "unsafe" if refused else "db_error", source_root=src_root
    )
    payload["db"] = _build_db_envelope() if resolved is not None else None
    query: dict[str, object] = _failure_query_block(args)
    if resolved is not None:
        query.update(
            {
                "resolved_class": f"{resolved.module}.{resolved.qualname}",
                "module": resolved.module,
                "qualname": resolved.qualname,
                "resolution_source": resolved.source,
            }
        )
    payload["query"] = query
    payload["error"] = {
        "kind": error_kind,
        "message": message,
    }
    if hint:
        payload["error"]["hint"] = hint
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_UNSAFE if refused else EXIT_DB


# ---------------------------------------------------------------------------
# Restriction parsing, fetch path, safe serialization
# ---------------------------------------------------------------------------


class _InvalidQuery(Exception):
    """Field-validation or restriction error before the query reaches DataJoint.

    Distinct from ``_ClassResolutionError`` (which fires before we have a
    table to query, or when the module cannot be imported). ``_InvalidQuery`` means the
    class was resolved, the runtime is healthy, but the user-supplied
    query is malformed in a way DataJoint would silently no-op
    (unknown field, blob restriction, etc.). Maps to the ``invalid_query``
    envelope and exit ``2`` so an LLM does not interpret it as a runtime
    failure.
    """

    exit_code: int = EXIT_USAGE

    def __init__(self, kind: str, message: str, **extra: object) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.extra = extra


_NUMERIC_TYPE_RE = re.compile(
    r"(tiny|small|medium|big)?int|integer|bool|float|double|real|decimal|numeric|year",
    re.IGNORECASE,
)
_FLOAT_TYPE_RE = re.compile(r"float", re.IGNORECASE)
_REAL_TYPE_RE = re.compile(r"float|double|real", re.IGNORECASE)
_TEXT_TYPE_RE = re.compile(
    r"(var)?char|enum|set\b|(tiny|medium|long)?text|uuid|date|time", re.IGNORECASE
)


def _coerce_key_values(
    restriction: dict[str, object], heading_attributes: dict
) -> dict[str, object]:
    """Convert each key value to its column's type.

    ``--key`` values arrive as text. MySQL compares text with a number by
    converting the text, so ``name = 0`` matches every name that doesn't start
    with a digit, and ``bad_channel = 0`` matches nothing. A number therefore
    goes only to a numeric column, and text only to the others. Columns of an
    unknown type are left alone.

    Values that DataJoint would turn into a different query are refused: it
    compares a list as its printed text, and doesn't escape a double quote.
    """
    out: dict[str, object] = {}
    for field, value in restriction.items():
        attr = heading_attributes.get(field)
        column_type = str(getattr(attr, "type", "") or "")
        if isinstance(value, (list, dict)):
            raise _InvalidQuery(
                "one_value_per_key",
                (
                    f"--key-json {field}=... must be a single text or number. "
                    "DataJoint would compare a list or object as its printed "
                    "text. Run one query per value instead."
                ),
                field=field,
            )
        if isinstance(value, str) and _NUMERIC_TYPE_RE.match(column_type):
            value = _parse_number(field, value, column_type)
        elif isinstance(value, (bool, int, float)) and _TEXT_TYPE_RE.match(
            column_type
        ):
            raise _InvalidQuery(
                "text_column_needs_text",
                (
                    f"{field!r} is a {column_type} column, and {value!r} is not "
                    "text. MySQL would compare them as numbers and match "
                    f"the wrong rows. Pass --key {field}=VALUE instead."
                ),
                field=field,
            )
        if isinstance(value, str) and '"' in value:
            raise _InvalidQuery(
                "double_quote_refused",
                (
                    f"the value for {field!r} contains a double quote, which "
                    "DataJoint doesn't escape, so it would change the query. "
                    "Restrict on another field, or fetch the rows and filter them."
                ),
                field=field,
            )
        if isinstance(value, str):
            _check_text_value(field, value, column_type)
        if _FLOAT_TYPE_RE.match(column_type) and isinstance(value, (int, float)):
            value = _as_single_precision(value)
        out[field] = value
    return out


def _check_text_value(field: str, value: str, column_type: str) -> None:
    """Refuse a value the column can't hold, which would match nothing."""
    kind = column_type.lower()
    if kind == "uuid":
        import uuid

        try:
            uuid.UUID(value)
        except ValueError as exc:
            raise _InvalidQuery(
                "not_a_uuid",
                f"{field!r} is a uuid column, but {value!r} is not a UUID.",
                field=field,
                received=value,
            ) from exc
    # MySQL's own comparison also ignores accents and trailing spaces, and the
    # type shows a backslash escaped. Those are left to MySQL.
    elif kind.startswith("enum(") and f"{column_type}{value}".isascii() and (
        "\\" not in f"{column_type}{value}"
    ):
        choices = [
            c.replace("''", "'") for c in re.findall(r"'((?:[^']|'')*)'", column_type)
        ]
        # MySQL ignores case here.
        if value.rstrip().lower() not in [c.rstrip().lower() for c in choices]:
            raise _InvalidQuery(
                "not_an_enum_value",
                f"{field!r} can only be one of {choices!r}, not {value!r}.",
                field=field,
                received=value,
            )
    # MySQL refuses a bad date or datetime itself, but a bad time matches nothing.
    elif re.match(r"time\b", kind) and not re.fullmatch(
        r"-?([0-7]?[0-9]{1,2}|8[0-2][0-9]|83[0-8]):[0-5][0-9](:[0-5][0-9](\.[0-9]+)?)?",
        value,
    ):
        raise _InvalidQuery(
            "bad_value",
            (
                f"{field!r} is a time column, but {value!r} is not a time "
                "between -838:59:59 and 838:59:59. Write it as HH:MM:SS."
            ),
            field=field,
            received=value,
        )


def _restriction_warnings(restriction: dict, heading_attributes: dict) -> list[str]:
    """Say when a restriction can match fewer rows than its value suggests."""
    fields = [
        field for field in restriction
        if _FLOAT_TYPE_RE.match(
            str(getattr(heading_attributes.get(field), "type", "") or "")
        )
    ]
    if not fields:
        return []
    return [
        f"{fields!r}: MySQL shows a float column rounded to about 6 digits but "
        "compares the stored value, so a value copied from a result may match "
        "nothing. Restrict on another field, or fetch the rows and compare them."
    ]


def _as_single_precision(value: float) -> float:
    """``value`` as a MySQL ``float`` column stores it.

    The column keeps 24 bits, so 0.1 is stored as 0.10000000149... and
    ``f = 0.1`` matches nothing.
    """
    try:
        # "<f", because the native "f" turns a too large value into inf.
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError:  # too large for the column, so no row can hold it
        return value


def _parse_number(field: str, raw: str, column_type: str) -> int | float | str:
    """Read ``raw`` as a number for the numeric column ``field``.

    For a decimal column the digits are returned as text: MySQL compares those
    exactly, while a Python float keeps only about 16 of them.
    """
    raw = raw.strip()
    lowered = raw.lower()
    if lowered in ("true", "false"):
        return int(lowered == "true")
    if re.fullmatch(r"[+-]?[0-9]+", raw):
        return int(raw)
    try:
        number = None if "_" in raw else float(raw)
    except ValueError:
        number = None
    if number is None:
        raise _InvalidQuery(
            "not_a_number",
            f"{field!r} is a {column_type} column, but {raw!r} is not a number.",
            field=field,
            received=raw,
        )
    # NaN / Inf can't be compared in SQL, and ``json.dumps`` would echo them
    # as literals that strict JSON parsers reject.
    if not math.isfinite(number):
        raise _InvalidQuery(
            "non_finite_restriction",
            (
                f"--key value {raw!r} parses to a non-finite float "
                f"({number}); DataJoint cannot restrict on NaN / "
                "Inf and the value would emit non-strict JSON."
            ),
            field=field,
            received=raw,
        )
    if column_type.lower().startswith(("decimal", "numeric")):
        exact = decimal.Decimal(raw)
        if abs(exact.adjusted()) > 65:
            raise _InvalidQuery(
                "bad_value",
                f"{raw!r} has more digits than a decimal column can hold (65).",
                field=field,
                received=raw,
            )
        return format(exact, "f")
    return number


def _parse_key_args(
    key_args: list[str], key_json_args: list[str]
) -> dict[str, object]:
    """Parse ``--key`` and ``--key-json`` flags into a single restriction dict.

    Each flag value is ``FIELD=VALUE``; the FIELD before ``=`` is the
    DataJoint attribute name. A ``--key`` VALUE stays text here, because its
    type depends on the column; ``_coerce_key_values`` converts it once the
    heading is loaded. A ``--key-json`` VALUE is parsed as JSON. Duplicate
    FIELDs across both flag types are rejected because the restriction would
    be ambiguous.
    """
    out: dict[str, object] = {}
    for flag, items in (("--key", key_args), ("--key-json", key_json_args)):
        for raw in items:
            if "=" not in raw:
                raise _InvalidQuery(
                    "malformed_key",
                    f"{flag} expected FIELD=VALUE, got {raw!r}",
                    flag=flag,
                    received=raw,
                )
            field, _, value = raw.partition("=")
            if not field:
                raise _InvalidQuery(
                    "malformed_key",
                    f"{flag} {raw!r} has empty FIELD",
                    flag=flag,
                    received=raw,
                )
            if field in out:
                raise _InvalidQuery(
                    "duplicate_key",
                    f"field {field!r} given twice in --key/--key-json",
                    field=field,
                )
            if flag == "--key-json":
                # ``parse_constant`` fires on bare ``NaN``, ``Infinity``,
                # and ``-Infinity`` tokens — Python's ``json.loads``
                # accepts them by default, but the tool's contract is
                # strict-JSON end-to-end, and DataJoint cannot restrict
                # on non-finite floats. Reject at parse time so the
                # error surfaces as a structured invalid_query rather
                # than as a downstream serialization failure. Bind the
                # loop's ``field`` / ``value`` as defaults so the
                # closure captures the current iteration, not the
                # final loop value.
                def _refuse_constant(
                    token: str,
                    *,
                    field: str = field,
                    value: str = value,
                ) -> object:
                    raise _InvalidQuery(
                        "non_finite_restriction",
                        (
                            f"--key-json {field}=... contains the JSON "
                            f"constant {token!r}; DataJoint cannot "
                            "restrict on NaN / Inf and the value would "
                            "emit non-strict JSON."
                        ),
                        field=field,
                        received=value,
                    )

                def _exact_float(
                    token: str, *, field: str = field, value: str = value
                ) -> float:
                    number = float(token)
                    if math.isfinite(number) and (
                        decimal.Decimal(repr(number)) != decimal.Decimal(token)
                    ):
                        raise _InvalidQuery(
                            "bad_value",
                            (
                                f"--key-json {field}=... has more digits than "
                                f"a JSON number keeps. Pass --key {field}={token}."
                            ),
                            field=field,
                            received=value,
                        )
                    return number

                try:
                    parsed = json.loads(
                        value, parse_constant=_refuse_constant,
                        parse_float=_exact_float,
                    )
                except json.JSONDecodeError as exc:
                    raise _InvalidQuery(
                        "malformed_key",
                        f"--key-json {field}=... value is not valid JSON: {exc}",
                        field=field,
                        received=value,
                    ) from exc
                if parsed is None:
                    raise _InvalidQuery(
                        "null_restriction_refused",
                        (
                            "--key-json field=null is refused: this tool "
                            "doesn't filter on NULL. Fetch the rows and "
                            "filter them instead."
                        ),
                        field=field,
                        received=value,
                    )
                # ``json.loads`` with the default ``parse_float=float``
                # also accepts numerics like ``1e999`` that overflow to
                # ``inf`` after parsing. Walk the structure so a
                # non-finite buried inside an object/array still gets
                # refused.
                _refuse_non_finite(parsed, field=field, received=value)
                out[field] = parsed
            else:
                if value.lower() in ("null", "none"):
                    raise _InvalidQuery(
                        "null_restriction_refused",
                        (
                            f"--key {field}={value} could mean NULL, which this "
                            "tool doesn't filter on: fetch the rows and filter "
                            f"them instead. For the text {value!r}, pass "
                            f"--key-json '{field}=\"{value}\"'."
                        ),
                        field=field,
                        received=value,
                    )
                out[field] = value
    return out


def _refuse_non_finite(value: object, *, field: str, received: str) -> None:
    """Raise ``_InvalidQuery`` if ``value`` contains a non-finite float.

    ``json.loads`` accepts overflow literals (``1e999`` → ``inf``) even
    with the default float parser, and ``parse_constant`` only catches
    bare ``NaN`` / ``Infinity`` tokens. Walk objects and arrays so a
    non-finite value at any depth is refused rather than emitted in the
    payload as non-strict JSON.
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _InvalidQuery(
                "non_finite_restriction",
                (
                    f"--key-json {field}=... contains a non-finite "
                    f"float ({value}); DataJoint cannot restrict on "
                    "NaN / Inf and the value would emit non-strict JSON."
                ),
                field=field,
                received=received,
            )
        return
    if isinstance(value, dict):
        for v in value.values():
            _refuse_non_finite(v, field=field, received=received)
    elif isinstance(value, list):
        for v in value:
            _refuse_non_finite(v, field=field, received=received)


def _parse_fields_arg(fields_raw: str) -> list[str]:
    """Parse ``--fields f1,f2`` into a list. ``KEY`` is the primary-key sentinel.

    Empty entries (e.g. trailing commas) are dropped silently because
    DataJoint accepts ``KEY`` and field-name strings interchangeably and
    a stray empty string would surface as a confusing fetch error. The
    sentinel ``KEY`` is preserved verbatim — DataJoint's fetch API takes
    it directly.

    ``KEY`` mixed with explicit field names (``--fields KEY,name``) is
    refused: real DataJoint accepts the union (primary-key fields +
    extras), but the payload's per-row dict shape is ambiguous (a
    literal ``"KEY"`` column appears alongside the PK fields it
    expands to, and downstream LLMs cannot tell which is authoritative).
    Pick one form: ``--fields KEY`` for the primary key, or ``--fields
    f1,f2,...`` for an explicit projection.
    """
    fields = [f.strip() for f in fields_raw.split(",") if f.strip()]
    if not fields:
        return ["KEY"]
    if "KEY" in fields and len(fields) > 1:
        raise _InvalidQuery(
            "malformed_fields",
            (
                "--fields KEY mixed with explicit fields is refused. "
                "Use --fields KEY for the primary key, or --fields "
                "f1,f2,... for an explicit projection — not both."
            ),
            received=fields_raw,
        )
    return fields


def _validate_restriction_fields(
    restriction: dict[str, object],
    heading_names: tuple[str, ...],
) -> None:
    """Refuse restriction keys that DataJoint would silently drop.

    The unknown-attribute footgun: ``(rel & {"unknown": "x"})`` returns
    the unrestricted relation, which an LLM would then mis-cite as
    "filter applied, no rows match." Validating field names against the
    actual heading closes the footgun before it can fire.
    """
    unknown = sorted(set(restriction.keys()) - set(heading_names))
    if unknown:
        raise _InvalidQuery(
            "unknown_field",
            (
                f"restriction fields {unknown!r} are not in the table heading. "
                "DataJoint silently drops unknown-attribute restrictions "
                "(returning the whole relation), which is the wrong-count "
                "footgun this tool exists to close."
            ),
            unknown_fields=unknown,
            valid_fields=list(heading_names),
        )


def _validate_blob_restrictions(
    restriction: dict[str, object],
    heading_attributes: dict,
) -> None:
    """Reject restrictions on blob, file-path and attachment attributes.

    DataJoint cannot restrict on blob attributes server-side; the
    restriction would either silently no-op or raise an opaque error
    deep in the SQL layer. Refusing here gives the LLM a clear message
    pointing to the actual cause. A ``filepath`` or ``attach`` column holds a
    hash that points to the file, so a path or file name never matches it.
    """
    blob_types = ("blob", "longblob", "tinyblob", "mediumblob")
    bad: list[str] = []
    for field in restriction:
        attr = heading_attributes.get(field)
        if attr is None:
            continue
        attr_type = getattr(attr, "type", "") or ""
        if any(blob_type in str(attr_type).lower() for blob_type in blob_types):
            bad.append(field)
    if bad:
        raise _InvalidQuery(
            "blob_restriction_refused",
            (
                f"fields {bad!r} are blob/longblob types; DataJoint cannot "
                "restrict on blob attributes server-side."
            ),
            blob_fields=bad,
        )
    files = [
        field for field in restriction
        if str(getattr(heading_attributes.get(field), "type", "") or "")
        .lower().startswith(("filepath", "attach"))
    ]
    if files:
        raise _InvalidQuery(
            "file_restriction_refused",
            (
                f"fields {files!r} hold a hash that points to the file, so a path "
                "or file name never matches. Restrict on another field, such as "
                "the table's file name, or fetch the rows and compare the paths."
            ),
            file_fields=files,
        )


def _validate_fetch_fields(
    fetch_fields: list[str],
    heading_names: tuple[str, ...],
    heading_attributes: dict,
) -> None:
    """Refuse ``--fields`` entries that are unknown or are attachments.

    Fetching an attachment makes DataJoint write the file into the current
    directory, so it is not a read-only request.

    The ``KEY`` sentinel is always valid (DataJoint expands it to the
    primary key). All other entries must be in ``heading_names``.
    """
    unknown = [f for f in fetch_fields if f != "KEY" and f not in heading_names]
    if unknown:
        raise _InvalidQuery(
            "unknown_field",
            (
                f"fetch fields {unknown!r} are not in the table heading."
            ),
            unknown_fields=unknown,
            valid_fields=list(heading_names),
        )
    attachments = [
        f
        for f in fetch_fields
        if getattr(heading_attributes.get(f), "is_attachment", False)
    ]
    if attachments:
        raise _InvalidQuery(
            "attachment_fetch_refused",
            (
                f"fetch fields {attachments!r} are attachments; fetching one "
                "writes the file into the current directory. Leave them out "
                "of --fields, or fetch them from a Python session."
            ),
            attachment_fields=attachments,
        )


def _safe_repr(value: object) -> str:
    """``repr(value)`` that tolerates objects whose ``__repr__`` raises.

    Pathological blob values (custom classes deserialized from a
    longblob) can have ``__repr__`` implementations that themselves
    throw. Returning a placeholder lets the per-field envelope still
    serialize rather than bubbling the failure up to ``json.dumps``.
    """
    try:
        return repr(value)
    except Exception as exc:
        return f"<unrepresentable: {type(value).__name__}: {exc!r}>"


def _safe_serialize_value(
    value: object, _seen: set[int] | None = None
) -> object:
    """Coerce DataJoint fetch values to JSON-safe forms, per-field.

    Per the plan: per-field substitution, never aborting the whole
    payload. UUID → string, bytes → ``{type:"bytes", length}``, ndarray
    → ``{type:"ndarray", shape, dtype}``, datetime → ISO-8601, NumPy
    scalars → Python scalars, everything else falls back to ``repr`` if
    ``json.dumps`` cannot handle it.

    Recurses through dicts, lists, and tuples so nested non-finite
    floats (e.g. ``{"payload": {"nested": float("nan")}}``) get the
    same structured ``_unserializable`` envelope that top-level
    NaN / Inf scalars do — otherwise the payload would emit
    non-strict ``NaN`` / ``Infinity`` literals and break LLM
    consumers piping through ``allow_nan=False`` parsers.

    ``_seen`` tracks ``id()`` of containers currently being walked so
    cyclic blob values (a list/dict that references itself) emit a
    ``_unserializable`` envelope instead of recursing forever. The
    set is fresh per top-level call (one per row field) so it never
    leaks across rows.
    """
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        # NaN / inf are not JSON-representable; substitute structured envelope.
        if math.isnan(value) or math.isinf(value):
            return {
                "_unserializable": True,
                "type": "float",
                "value": str(value),
            }
        return value
    if isinstance(value, (dict, list, tuple)):
        seen = _seen if _seen is not None else set()
        ident = id(value)
        if ident in seen:
            return {
                "_unserializable": True,
                "type": type(value).__name__,
                "reason": "cycle",
            }
        seen.add(ident)
        try:
            if isinstance(value, dict):
                # ``json.dumps`` only accepts
                # ``str / int / float / bool / None`` as object keys.
                # DataJoint longblob values can deserialize arbitrary
                # Python objects (tuples, frozensets, custom classes
                # ...), and a single bad key elsewhere in the payload
                # would abort serialization for the whole row.
                # Envelope the dict rather than recursing when any
                # key is not JSON-safe.
                if all(
                    isinstance(k, (str, int, float, bool)) or k is None
                    for k in value
                ):
                    return {
                        k: _safe_serialize_value(v, seen)
                        for k, v in value.items()
                    }
                return {
                    "_unserializable": True,
                    "type": "dict",
                    "length": len(value),
                    "key_types": sorted(
                        {type(k).__name__ for k in value}
                    ),
                }
            return [_safe_serialize_value(v, seen) for v in value]
        finally:
            seen.discard(ident)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {
            "_unserializable": True,
            "type": "bytes",
            "length": len(bytes(value)),
        }
    # datetime / date / time. Importing locally avoids a top-level dep.
    import datetime as _dt

    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    # uuid.UUID: string repr.
    import uuid as _uuid

    if isinstance(value, _uuid.UUID):
        return str(value)
    # NumPy: imported lazily; many DataJoint scalars are numpy types.
    try:
        import numpy as np  # ty: ignore[unresolved-import]
    except ImportError:
        np = None  # type: ignore[assignment]
    if np is not None:
        if isinstance(value, np.generic):
            # Recurse so a NumPy NaN/Inf scalar (np.float32("nan") etc.)
            # picks up the float-NaN/Inf envelope path; otherwise
            # ``value.item()`` returns a Python float that ``json.dumps``
            # serializes as the non-strict ``NaN`` literal.
            return _safe_serialize_value(value.item(), _seen)
        if isinstance(value, np.ndarray):
            return {
                "_unserializable": True,
                "type": "ndarray",
                "shape": list(value.shape),
                "dtype": str(value.dtype),
            }
    # Last resort: repr so the payload still serializes. Mark it so the
    # LLM does not interpret repr text as the actual value. ``_safe_repr``
    # tolerates objects whose ``__repr__`` raises so a single
    # pathological blob cannot abort the row.
    try:
        json.dumps(value)
    except TypeError:
        return {
            "_unserializable": True,
            "type": type(value).__name__,
            "repr": _safe_repr(value)[:200],
        }
    return value


def _serialize_rows(rows: list[dict], heading_attributes: dict) -> list[dict]:
    """Rows as JSON-safe dicts, with NULL numbers as null.

    DataJoint fetches a NULL in a float or double column as NaN, which such a
    column can't hold.
    """
    real = {
        name for name, attr in heading_attributes.items()
        if _REAL_TYPE_RE.match(str(getattr(attr, "type", "") or ""))
    }
    return [
        {
            k: None if k in real and v is not None and math.isnan(v)
            else _safe_serialize_value(v)
            for k, v in row.items()
        }
        for row in rows
    ]


def _build_db_envelope() -> dict:
    """Populate the ``db`` field with sanitized DataJoint config + versions.

    Pulls host / user from ``dj.config`` (no password / connection URL),
    schema prefix from ``dj.config['database.prefix']`` or
    ``custom['database.prefix']`` if set, and version strings via
    ``__version__`` with importlib-metadata fallback. Never raises:
    a malformed or absent value emits ``null`` in the corresponding
    field rather than aborting the whole payload.
    """
    info: dict[str, object] = {
        "host": None,
        "user": None,
        "database": None,
        "spyglass_version": None,
        "datajoint_version": None,
    }
    try:
        import datajoint as dj  # ty: ignore[unresolved-import]

        cfg = getattr(dj, "config", {}) or {}
        info["host"] = cfg.get("database.host")
        info["user"] = cfg.get("database.user")
        prefix = cfg.get("database.prefix")
        if not prefix:
            custom = cfg.get("custom") or {}
            prefix = custom.get("database.prefix")
        info["database"] = prefix or None
        info["datajoint_version"] = getattr(dj, "__version__", None)
    except Exception:
        pass
    # Never import Spyglass just to report its version.
    info["spyglass_version"] = getattr(
        sys.modules.get("spyglass"), "__version__", None
    )
    if info["spyglass_version"] is None:
        try:
            info["spyglass_version"] = importlib.metadata.version("spyglass-neuro")
        except importlib.metadata.PackageNotFoundError:
            pass
    return info


def _emit_invalid_query(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    resolved: _Resolved | None,
    exc: _InvalidQuery,
    src_root: Path | None,
) -> int:
    """Print the invalid_query payload, return exit 2.

    Reuses the find-instance envelope shape with an explicit ``error``
    block so an LLM sees both the resolved-class context (when the
    resolution succeeded but the query was malformed) and the specific
    field that caused the rejection.
    """
    payload = _stamp_envelope("invalid_query", source_root=src_root)
    payload["db"] = _build_db_envelope() if resolved is not None else None
    payload["query"] = _failure_query_block(args)
    if resolved is not None:
        payload["query"].update(
            {
                "module": resolved.module,
                "qualname": resolved.qualname,
                "resolution_source": resolved.source,
            }
        )
    payload["error"] = {
        "kind": exc.kind,
        "message": exc.message,
        **{k: v for k, v in exc.extra.items()},
    }
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_USAGE


# ---------------------------------------------------------------------------
# Merge-aware lookup
# ---------------------------------------------------------------------------


def _identify_master_key_fields(
    part_cls: object,
    master_cls: object,
    _part_heading,
    master_heading,
) -> tuple[str, ...]:
    """Identify the part columns that link to the master.

    DataJoint sets ``Part.master`` on every Part class at
    schema-decoration time. Spyglass tables rely on this attribute,
    and lab/custom Parts that wrap Spyglass merges set it the same
    way. Resolution policy:

    1. If ``part_cls.master`` is set and equals the user-supplied
       master class, return ``master_heading.primary_key`` as the
       link-field tuple.
    2. If ``part_cls.master`` is set but disagrees, raise
       ``_MergeLinkUndecidable``: the user named the wrong master,
       and silently using their pick would defeat the structural
       check.
    3. If ``part_cls.master`` is absent, refuse with
       ``_MergeLinkUndecidable`` rather than fall back to a shared-PK
       heuristic. The single-shared-PK-name case is intentionally
       excluded as a false-positive risk for custom/lab classes;
       when in doubt, force the user to configure ``master`` on the
       Part. ``heading.foreign_keys`` inspection is intentionally
       NOT used because the shape varies by DataJoint version.

    Raises ``_MergeLinkUndecidable`` (exit 3 ambiguous-shaped payload)
    in cases 2 and 3. The hint includes a fix suggestion so an LLM
    can act on it without re-reading source.

    ``part_heading`` is unused today (kept in the signature for the
    future heading.foreign_keys path).
    """
    declared_master = getattr(part_cls, "master", None)
    if declared_master is None:
        raise _MergeLinkUndecidable(
            "part class has no `.master` attribute. Spyglass Part "
            "tables and lab/custom Parts that wrap Spyglass merges "
            "should set `master = <MasterClass>` on the Part class "
            "(DataJoint does this automatically when the Part is a "
            "nested class of the master). If this is genuinely not a "
            "DataJoint Part, do not use --merge-master/--part — use "
            "--class with a direct restriction instead."
        )
    if declared_master is master_cls:
        return tuple(master_heading.primary_key)
    master_name = getattr(master_cls, "__name__", str(master_cls))
    declared_name = getattr(
        declared_master, "__name__", str(declared_master)
    )
    raise _MergeLinkUndecidable(
        f"part.master ({declared_name!r}) disagrees with "
        f"--merge-master ({master_name!r}); the user named the "
        "wrong master for this part. Use --merge-master with the "
        f"class the part actually points to ({declared_name!r})."
    )


class _MergeLinkUndecidable(Exception):
    """Master / part link cannot be identified unambiguously.

    Maps to exit 3 (ambiguous family). Distinct from ``_AmbiguousClass``
    because no source-index records are involved — the ambiguity is
    structural in the DataJoint metadata.
    """

    exit_code: int = EXIT_AMBIGUOUS

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _emit_merge_link_undecidable(
    *,
    args: argparse.Namespace,
    timer: _Timer,
    master: _Resolved | None,
    part: _Resolved | None,
    exc: _MergeLinkUndecidable,
    src_root: Path | None,
) -> int:
    """Emit an ambiguous-shaped payload for a merge-link failure, exit 3."""
    payload = _stamp_envelope("ambiguous", source_root=src_root)
    payload["db"] = _build_db_envelope()
    query: dict[str, object] = {"class": args.merge_master or args.class_name}
    if master is not None:
        query["merge_master_resolved"] = f"{master.module}.{master.qualname}"
    if part is not None:
        query["part_resolved"] = f"{part.module}.{part.qualname}"
    payload["query"] = query
    # Empty candidates list — the ambiguity is structural, not
    # source-index ambiguity. The hint carries the actionable info.
    payload["candidates"] = []
    payload["hint"] = exc.message
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_AMBIGUOUS


def _cmd_find_instance_merge(
    args: argparse.Namespace,
    *,
    restriction: dict,
    fetch_fields: list[str],
    src_root_used: Path | None,
    timer: _Timer,
) -> int:
    """Merge-aware find-instance: ``--merge-master MASTER --part PART``.

    Narrow evidence wrapper, not a replacement for Spyglass ``_Merge``
    workflow helpers such as ``merge_restrict`` / ``merge_get_part`` /
    ``merge_restrict_class``. Use those helpers for normal Spyglass
    pipeline code. This mode exists so an LLM can produce a bounded,
    explicit payload for "which master rows are linked through this part
    under these part-side keys?", including custom Part classes where
    source-only lookup is insufficient.

    Closes the silent-wrong-count footgun structurally: restrictions
    are applied to the part (whose heading carries the part-only
    fields the user wants to filter on), the part-master link is
    identified via DataJoint's structural metadata, and the master is
    queried by the resolved key set rather than by the user's keys
    directly. ``query.restriction`` echoes the user's keys verbatim;
    the ``merge`` block records which class actually saw them.

    Failure modes:

    * Either class fails to resolve → kind=ambiguous / not_found /
      not_a_table / db_error, exit 3 / 4 / 4 / 5.
    * Restriction names a field absent from the part heading →
      kind=invalid_query / error.kind=unknown_field, exit 2. (This is
      the silent-wrong-count footgun: a misspelled key on the master
      tail-rows the part-side restriction without warning.)
    * part.master disagrees with --merge-master → kind=ambiguous with
      a structural hint, exit 3.
    * No structural link identifiable → same.
    """
    timer.mark("resolve")
    master_or_rc = _handle_resolve(
        args, args.merge_master, timer=timer, src_root_used=src_root_used
    )
    if isinstance(master_or_rc, int):
        return master_or_rc
    master = master_or_rc
    part_or_rc = _handle_resolve(
        args, args.part, timer=timer, src_root_used=src_root_used
    )
    if isinstance(part_or_rc, int):
        return part_or_rc
    part = part_or_rc

    timer.mark("heading")
    try:
        master_callable = master.cls
        part_callable = part.cls
        master_rel = master_callable()  # ty: ignore[call-non-callable]
        part_rel = part_callable()  # ty: ignore[call-non-callable]
        master_heading = master_rel.heading
        part_heading = part_rel.heading
        part_heading_names: tuple[str, ...] = tuple(part_heading.names)
        part_heading_attrs = dict(part_heading.attributes)
    except Exception as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(str(exc)),
            src_root=src_root_used,
            resolved=part,
        )

    # Validate restriction against the PART heading. This is the merge
    # algorithm's central discipline: every user key must be a real
    # part-heading attribute. Restrictions on master-only fields are
    # caught here, not silently applied to the master and lost.
    try:
        _validate_restriction_fields(restriction, part_heading_names)
        _validate_blob_restrictions(restriction, part_heading_attrs)
        restriction = _coerce_key_values(restriction, part_heading_attrs)
        _validate_fetch_fields(
            fetch_fields,
            tuple(master_heading.names),
            master_heading.attributes,
        )
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=part,
            exc=exc,
            src_root=src_root_used,
        )

    # Identify the part→master link.
    try:
        master_key_fields = _identify_master_key_fields(
            part.cls,
            master.cls,
            part_heading,
            master_heading,
        )
    except _MergeLinkUndecidable as exc:
        return _emit_merge_link_undecidable(
            args=args, timer=timer, master=master, part=part,
            exc=exc, src_root=src_root_used,
        )

    timer.mark("query")
    try:
        restricted_part = part_rel & restriction if restriction else part_rel
        import datajoint as dj  # ty: ignore[unresolved-import]

        # The DISTINCT master keys of the restricted part. ``proj`` would keep
        # the part's own primary key: its duplicates, and its other key
        # fields, which would then be matched against the master's.
        distinct_master_keys_rel = dj.U(*master_key_fields) & restricted_part
        # Counted without pagination, so ``count`` is unbounded by
        # ``--limit``. Pagination below only governs how many master
        # rows we round-trip back to the caller.
        count = len(master_rel & distinct_master_keys_rel)

        if args.count:
            fetched_master_keys: list[dict] = []
            fetched_rows: list[dict] = []
            truncated = False
        else:
            # Paginate the distinct keys, so an underfilled page can never
            # hide master IDs that would have fit under ``--limit``.
            # (Paginating raw part rows would: 150 part rows for the
            # same merge_id followed by one row for a different
            # merge_id would fill the page with the first merge_id and
            # silently drop the second.)
            fetched_master_keys = distinct_master_keys_rel.fetch(
                *master_key_fields, as_dict=True, limit=args.limit + 1
            )
            truncated = len(fetched_master_keys) > args.limit
            fetched_master_keys = fetched_master_keys[: args.limit]
            master_keys_for_restrict = [
                {k: r[k] for k in master_key_fields}
                for r in fetched_master_keys
            ]
            if master_keys_for_restrict:
                master_restricted = master_rel & master_keys_for_restrict
                fetched_rows = master_restricted.fetch(
                    *fetch_fields, as_dict=True, limit=args.limit + 1
                )
                rows_truncated = len(fetched_rows) > args.limit
                truncated = truncated or rows_truncated
                fetched_rows = fetched_rows[: args.limit]
            else:
                fetched_rows = []
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args, timer=timer, resolved=part,
            exc=exc, src_root=src_root_used,
        )
    except Exception as exc:
        return _emit_query_error(
            args=args, timer=timer, exc=exc, src_root=src_root_used, resolved=part
        )

    timer.mark("serialize")
    serialized_rows = _serialize_rows(fetched_rows, dict(master_heading.attributes))
    # Multiple part rows can point to the same master-key tuple (a
    # part typically has its own primary key on top of the master FK).
    # The ``merge_ids`` payload field names a SET of master keys, so
    # dedupe on the master-key tuple in arrival order — otherwise a
    # downstream LLM would over-count "distinct master rows" by
    # treating part-row evidence as unique.
    seen_master_key_tuples: set[tuple] = set()
    serialized_merge_ids: list[dict] = []
    for r in fetched_master_keys:
        key_tuple = tuple(r.get(f) for f in master_key_fields)
        if key_tuple in seen_master_key_tuples:
            continue
        seen_master_key_tuples.add(key_tuple)
        serialized_merge_ids.append(
            {k: _safe_serialize_value(v) for k, v in r.items()}
        )

    payload = _stamp_envelope(
        "merge", source_root=master.src_root or part.src_root
    )
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": args.merge_master,
        "merge_master_resolved": f"{master.module}.{master.qualname}",
        "part_resolved": f"{part.module}.{part.qualname}",
        "restriction": restriction,
        "warnings": _restriction_warnings(restriction, part_heading_attrs),
        "fields": fetch_fields,
        "mode": "count" if args.count else "rows",
    }
    payload["merge"] = {
        "master": args.merge_master,
        "part": args.part,
        "restriction_applied_to": "part",
        "master_key_fields": list(master_key_fields),
        "merge_ids": serialized_merge_ids,
    }
    payload["count"] = count
    payload["limit"] = args.limit
    payload["truncated"] = truncated
    payload["incomplete"] = False
    payload["timings_ms"] = timer.finalize()
    payload["rows"] = serialized_rows

    print(json.dumps(payload))
    if count == 0 and args.fail_on_empty:
        return EXIT_EMPTY
    return EXIT_OK


# ---------------------------------------------------------------------------
# Set operations and grouped counts
# ---------------------------------------------------------------------------


def _unused_fields_note(table_name: str, fields: list[str]) -> str:
    if not fields:
        return ""
    return f" {table_name} also has {fields!r}, which was not used to match rows."


def _matching_note(
    args: argparse.Namespace, partner_name: str, *, shared: list[str],
    unused: list[str], pinned: list[str], base: object, partner: object,
) -> str:
    """Say which fields a set operation compared, and which it did not.

    Given for every set operation. Whether a field left out makes the count
    wrong depends on the question, and the partner may hold it under another
    name, so the reader has to judge.
    """
    known = {*shared, *unused, *pinned}
    left_out = [f"{unused!r} (in both tables)"] if unused else []
    for name, heading in ((args.class_name, base), (partner_name, partner)):
        rest = [f for f in heading.primary_key if f not in known]
        if rest:
            left_out.append(f"{rest!r} (key of {name})")
    note = f"Rows are matched on {shared!r}."
    if pinned:
        note += f" The --key value limits {pinned!r} in both tables."
    if left_out:
        note += " Not compared: " + ", ".join(left_out) + "."
    return note


def _set_op_canonical_form(op: str) -> str:
    """Render the canonical DataJoint expression for a set-op flag.

    Documented in payloads so an LLM can see the exact relational
    expression the tool ran (rather than guessing from the flag name).
    """
    return {
        "intersect": "L & R.proj()",
        "except": "L - (L & R.proj()).proj()",
        "join": "L * R",
    }[op]


def _resolve_setop_pair(
    args: argparse.Namespace,
    *,
    src_root_used: Path | None,
    timer: _Timer,
    partner_name: str,
) -> tuple[_Resolved, _Resolved] | int:
    """Resolve --class L and the partner R; return (L, R) or an exit code.

    The exit-code return is the rc from the appropriate emitter when
    either resolution fails, so callers can ``return`` it directly.
    """
    timer.mark("resolve")
    base_or_rc = _handle_resolve(
        args, args.class_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(base_or_rc, int):
        return base_or_rc
    partner_or_rc = _handle_resolve(
        args, partner_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(partner_or_rc, int):
        return partner_or_rc
    return base_or_rc, partner_or_rc


def _cmd_find_instance_setop(
    args: argparse.Namespace,
    *,
    restriction: dict,
    fetch_fields: list[str],
    src_root_used: Path | None,
    timer: _Timer,
) -> int:
    """Handle ``--intersect`` / ``--except`` / ``--join``.

    Thin wrapper around DataJoint operators after heading validation; this
    does not implement a separate relational algebra:

    * intersect: ``L & R.proj()`` — DataJoint natural restriction along
      shared attribute names.
    * except:    ``L - (L & R.proj()).proj()`` — the rows of L that the
      intersection leaves out. ``L - R.proj()`` would become ``NOT IN``,
      which also drops the rows of L whose link to R is NULL.
    * join:      ``L * R`` — DataJoint natural join.

    Shared-attribute requirement: at least one heading attribute name
    must appear in both ``L.heading.names`` and ``R.heading.names``.
    Zero overlap is refused with exit 2 (``invalid_query`` /
    ``no_shared_attributes``); silently degenerating to a Cartesian
    product would be the wrong-shape footgun this tool exists to close.
    """
    if args.intersect:
        op, partner_name = "intersect", args.intersect
    elif args.except_class:
        op, partner_name = "except", args.except_class
    else:
        op, partner_name = "join", args.join

    pair = _resolve_setop_pair(
        args, src_root_used=src_root_used, timer=timer,
        partner_name=partner_name,
    )
    if isinstance(pair, int):
        return pair
    base, partner = pair

    timer.mark("heading")
    try:
        base_callable = base.cls
        partner_callable = partner.cls
        base_rel = base_callable()  # ty: ignore[call-non-callable]
        partner_rel = partner_callable()  # ty: ignore[call-non-callable]
        base_heading_names: tuple[str, ...] = tuple(base_rel.heading.names)
        partner_heading_names: tuple[str, ...] = tuple(
            partner_rel.heading.names
        )
        partner_heading_attrs = dict(partner_rel.heading.attributes)
        base_heading_attrs = dict(base_rel.heading.attributes)
    except Exception as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(str(exc)),
            src_root=src_root_used,
            resolved=base,
        )

    # Shared-attribute requirement. The actual operator's shared-attr
    # set depends on the op: intersect / except use ``R.proj()`` which
    # drops R to its primary key, so the overlap that matters is
    # ``base.heading.names ∩ partner.heading.primary_key``. ``join``
    # uses the full natural-join overlap.
    partner_primary_key: tuple[str, ...] = tuple(partner_rel.heading.primary_key)
    if op == "join":
        shared = sorted(
            set(base_heading_names) & set(partner_heading_names)
        )
    else:
        shared = sorted(
            set(base_heading_names) & set(partner_primary_key)
        )
    if not shared:
        partner_overlap_field = (
            "heading.names"
            if op == "join"
            else "primary_key (R.proj() drops R to its PK)"
        )
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "no_shared_attributes",
                (
                    f"--{op} requires at least one shared attribute "
                    f"between {args.class_name!r} and {partner_name!r}; "
                    f"checked overlap of base.heading.names against "
                    f"partner.{partner_overlap_field}. Use --class with a "
                    "different partner, or restrict beforehand so the "
                    "operands share a key."
                ),
                base_heading=list(base_heading_names),
                partner_heading=list(partner_heading_names),
                partner_primary_key=list(partner_primary_key),
                op=op,
            ),
            src_root=src_root_used,
        )

    if op == "join" and base.cls is partner.cls:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "same_table", "--join needs two different tables."
            ),
            src_root=src_root_used,
        )
    dependent = sorted(
        set(shared) - {*base_rel.heading.primary_key, *partner_primary_key}
    )
    if dependent:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "dependent_attribute",
                (
                    f"{args.class_name!r} and {partner_name!r} share "
                    f"{dependent!r}, which is in neither primary key. DataJoint "
                    "refuses to join on such a field."
                ),
                fields=dependent,
            ),
            src_root=src_root_used,
        )

    # Narrower-owner restriction routing per plan:
    #
    # * field unique to the base → applied as ``L & {field: val}``.
    # * field unique to the partner → applied as ``R & {field: val}``
    #   BEFORE ``.proj()`` for intersect / except so the partner is
    #   filtered before projecting to its PK.
    # * field on BOTH → applied to both operands (semantically AND-of-
    #   filters; equivalent to applying after the operation when the
    #   shared attr survives the operator).
    # * field on NEITHER → invalid_query / unknown_field.
    #
    # The chosen application point is recorded in
    # ``query.restriction_applied_to`` so an LLM can see how the keys
    # were routed without re-deriving from headings.
    partner_heading_attrs = dict(partner_rel.heading.attributes)
    base_keys: dict = {}
    partner_keys: dict = {}
    application_map: dict[str, str] = {}
    unknown_keys: list[str] = []
    for field, value in restriction.items():
        in_base = field in base_heading_names
        in_partner = field in partner_heading_names
        if not in_base and not in_partner:
            unknown_keys.append(field)
            continue
        if in_base:
            base_keys[field] = value
        if in_partner:
            partner_keys[field] = value
        if in_base and in_partner:
            application_map[field] = "both"
        elif in_base:
            application_map[field] = "base"
        else:
            application_map[field] = "partner"
    if unknown_keys:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "unknown_field",
                (
                    f"restriction fields {unknown_keys!r} are not in "
                    "either operand's heading. DataJoint silently drops "
                    "unknown-attribute restrictions, which would return "
                    "the wrong-shape relation."
                ),
                unknown_fields=unknown_keys,
                base_heading=list(base_heading_names),
                partner_heading=list(partner_heading_names),
            ),
            src_root=src_root_used,
        )
    try:
        _validate_blob_restrictions(base_keys, base_heading_attrs)
        _validate_blob_restrictions(partner_keys, partner_heading_attrs)
        base_keys = _coerce_key_values(base_keys, base_heading_attrs)
        partner_keys = _coerce_key_values(partner_keys, partner_heading_attrs)
        restriction = {**restriction, **partner_keys, **base_keys}
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args, timer=timer, resolved=base, exc=exc,
            src_root=src_root_used,
        )

    if op == "join":
        # Join's output heading is the union of both operands; validate
        # fields against the union.
        post_join_names = tuple(
            sorted(set(base_heading_names) | set(partner_heading_names))
        )
        try:
            _validate_fetch_fields(
                fetch_fields,
                post_join_names,
                {**partner_heading_attrs, **base_heading_attrs},
            )
        except _InvalidQuery as exc:
            return _emit_invalid_query(
                args=args, timer=timer, resolved=base, exc=exc,
                src_root=src_root_used,
            )
    else:
        # intersect / except preserve the base's heading. Validate
        # fetch fields against the base.
        try:
            _validate_fetch_fields(
                fetch_fields, base_heading_names, base_heading_attrs
            )
        except _InvalidQuery as exc:
            return _emit_invalid_query(
                args=args, timer=timer, resolved=base, exc=exc,
                src_root=src_root_used,
            )

    timer.mark("query")
    try:
        if base_keys:
            base_rel = base_rel & base_keys
        if partner_keys:
            partner_rel = partner_rel & partner_keys
        if op == "intersect":
            result = base_rel & partner_rel.proj()
        elif op == "except":
            result = base_rel - (base_rel & partner_rel.proj()).proj()
        else:  # join
            result = base_rel * partner_rel

        if args.count:
            count = len(result)
            fetched = []
            truncated = False
        else:
            fetched = result.fetch(
                *fetch_fields, as_dict=True, limit=args.limit + 1
            )
            truncated = len(fetched) > args.limit
            count = len(result) if truncated else len(fetched)
            fetched = fetched[: args.limit]
    except Exception as exc:
        return _emit_query_error(
            args=args, timer=timer, exc=exc, src_root=src_root_used, resolved=base
        )

    timer.mark("serialize")
    heading_attrs = {**partner_heading_attrs, **base_heading_attrs}
    serialized_rows = _serialize_rows(fetched, heading_attrs)
    in_both = [
        f for f in base_heading_names
        if f in partner_heading_names and f not in shared
    ]
    pinned = [f for f in in_both if f in restriction]
    unused = [f for f in in_both if f not in restriction]

    payload = _stamp_envelope("find-instance", source_root=base.src_root)
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": args.class_name,
        "resolved_class": f"{base.module}.{base.qualname}",
        "module": base.module,
        "qualname": base.qualname,
        "resolution_source": base.source,
        "set_op": op,
        "set_op_partner": partner_name,
        "set_op_partner_resolved": f"{partner.module}.{partner.qualname}",
        "set_op_form": _set_op_canonical_form(op),
        "shared_attributes": shared,
        "unused_shared_fields": unused,
        "restriction": restriction,
        "restriction_applied_to": application_map,
        "warnings": [
            *_restriction_warnings(restriction, heading_attrs),
            _matching_note(
                args, partner_name, shared=shared, unused=unused, pinned=pinned,
                base=base_rel.heading, partner=partner_rel.heading,
            ),
        ],
        "fields": fetch_fields,
        "mode": "count" if args.count else "rows",
    }
    payload["count"] = count
    payload["limit"] = args.limit
    payload["truncated"] = truncated
    # Set ops run DB-side; ``incomplete`` reserves the
    # bounded-Python-fallback marker for a future iteration. Always
    # False today.
    payload["incomplete"] = False
    payload["timings_ms"] = timer.finalize()
    payload["rows"] = serialized_rows

    print(json.dumps(payload))
    if count == 0 and args.fail_on_empty:
        return EXIT_EMPTY
    return EXIT_OK


def _cmd_find_instance_grouped_count(
    args: argparse.Namespace,
    *,
    restriction: dict,
    src_root_used: Path | None,
    timer: _Timer,
) -> int:
    """Handle ``--group-by`` / ``--group-by-table`` + ``--count-distinct``.

    Thin wrapper around DataJoint aggregation. The tool validates the
    named fields and returns a stable, bounded JSON shape; DataJoint
    remains responsible for the actual group-by / count-distinct query.

    Two forms (per plan):

    * Explicit fields: ``--group-by f1,f2 --count-distinct FIELD`` →
      group by (f1, f2) on the counted relation, count distinct
      ``FIELD`` per group.
    * By table: ``--group-by-table G --count-distinct FIELD`` →
      ``dj.U(*G.primary_key).aggr(C * G.proj(), count_distinct_FIELD=...)``
      groups by G's primary key, counts distinct FIELD on C per group.
      ``G.aggr`` would also match G's secondary fields against C, and MySQL
      refuses it when G has only key fields. When G's primary key shares
      nothing with C, as for the part of a merge table, the join uses the
      secondary fields of G that are in C's primary key.

    ``count`` in the payload is the number of groups; rows are
    enumerated under ``groups``. ``count-distinct`` field must exist on
    the counted relation (``C``); group-by fields must exist on C; the
    grouping table (when supplied) is resolved separately. ``joined_on``
    lists the fields that link the two tables, and ``unlinked_group_fields``
    the rest of G's primary key, on which the count can't depend.
    """
    timer.mark("resolve")
    base_or_rc = _handle_resolve(
        args, args.class_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(base_or_rc, int):
        return base_or_rc
    base = base_or_rc

    grouping: _Resolved | None = None
    if args.group_by_table:
        grouping_or_rc = _handle_resolve(
            args, args.group_by_table, timer=timer, src_root_used=src_root_used
        )
        if isinstance(grouping_or_rc, int):
            return grouping_or_rc
        grouping = grouping_or_rc

    timer.mark("heading")
    try:
        base_callable = base.cls
        base_rel = base_callable()  # ty: ignore[call-non-callable]
        base_heading_names: tuple[str, ...] = tuple(base_rel.heading.names)
        base_heading_attrs = dict(base_rel.heading.attributes)
        grouping_rel = None
        grouping_pk: tuple[str, ...] = ()
        joined_on: list[str] = []
        unlinked: list[str] = []
        unused: list[str] = []
        if grouping is not None:
            grouping_callable = grouping.cls
            grouping_rel = grouping_callable()  # ty: ignore[call-non-callable]
            grouping_pk = tuple(grouping_rel.heading.primary_key)
            joined_on = [f for f in grouping_pk if f in base_heading_names] or [
                f for f in grouping_rel.heading.names
                if f in base_rel.heading.primary_key
            ]
            unlinked = [f for f in grouping_pk if f not in joined_on]
            unused = [
                f for f in grouping_rel.heading.names
                if f in base_heading_names and f not in joined_on
            ]
    except Exception as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(str(exc)),
            src_root=src_root_used,
            resolved=base,
        )

    # Validate count-distinct field is on the counted relation, NOT
    # the grouping table — the eval-#19 ground truth pins this.
    if args.count_distinct not in base_heading_names:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "unknown_field",
                (
                    f"--count-distinct field {args.count_distinct!r} is "
                    f"not in {args.class_name!r}'s heading. The field "
                    "must exist on the COUNTED relation, not the "
                    "grouping table."
                ),
                unknown_fields=[args.count_distinct],
                valid_fields=list(base_heading_names),
            ),
            src_root=src_root_used,
        )

    # DataJoint accepts a join with nothing in common and returns every
    # combination, which would give each group the full total.
    if grouping is not None and not joined_on:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=base,
            exc=_InvalidQuery(
                "no_shared_attributes",
                (
                    f"--group-by-table {args.group_by_table!r} and "
                    f"{args.class_name!r} share no field that is in the primary "
                    "key of either, so its rows can't group the counted ones."
                ),
                base_heading=list(base_heading_names),
                grouping_primary_key=list(grouping_pk),
            ),
            src_root=src_root_used,
        )

    # Validate explicit-group-by fields against the counted heading.
    explicit_group_fields: list[str] = []
    if args.group_by:
        explicit_group_fields = [
            f.strip() for f in args.group_by.split(",") if f.strip()
        ]
        unknown = [
            f for f in explicit_group_fields if f not in base_heading_names
        ]
        if unknown:
            return _emit_invalid_query(
                args=args,
                timer=timer,
                resolved=base,
                exc=_InvalidQuery(
                    "unknown_field",
                    f"--group-by fields {unknown!r} are not in heading.",
                    unknown_fields=unknown,
                    valid_fields=list(base_heading_names),
                ),
                src_root=src_root_used,
            )

    # Validate restriction.
    try:
        _validate_fetch_fields(
            explicit_group_fields, base_heading_names, base_heading_attrs
        )
        _validate_restriction_fields(restriction, base_heading_names)
        _validate_blob_restrictions(restriction, base_heading_attrs)
        restriction = _coerce_key_values(restriction, base_heading_attrs)
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args, timer=timer, resolved=base, exc=exc,
            src_root=src_root_used,
        )

    timer.mark("query")
    agg_name = f"count_distinct_{args.count_distinct}"
    agg_expr = f"count(distinct `{args.count_distinct}`)"
    try:
        if restriction:
            base_rel = base_rel & restriction
        if grouping_rel is not None:
            linking = [f for f in joined_on if f not in grouping_pk]
            joined = base_rel * grouping_rel.proj(*linking)
            group_key_fields = grouping_pk
        else:
            # Explicit ``--group-by f1,f2`` form. ``dj.U(*fields)`` is a
            # Universal relation whose primary key is exactly the group
            # fields, so aggregating against the counted relation
            # produces one row per (f1, f2) tuple. This is the
            # canonical DataJoint pattern for "group by an arbitrary
            # set of fields"; using ``base_rel.proj(*group_fields)``
            # would not work because DataJoint's ``proj`` preserves the
            # original PK and the group key would still be the PK.
            joined = base_rel
            group_key_fields = tuple(explicit_group_fields)
        import datajoint as dj  # ty: ignore[unresolved-import]

        result = dj.U(*group_key_fields).aggr(joined, **{agg_name: agg_expr})

        groups_data = result.fetch(
            *group_key_fields,
            agg_name,
            as_dict=True,
            limit=args.limit + 1,
        )
        truncated = len(groups_data) > args.limit
        # Number of groups; when truncated we still need a COUNT(*) to
        # report the true total.
        count = len(result) if truncated else len(groups_data)
        groups_data = groups_data[: args.limit]
    except Exception as exc:
        return _emit_query_error(
            args=args, timer=timer, exc=exc, src_root=src_root_used, resolved=base
        )

    timer.mark("serialize")
    serialized_groups = _serialize_rows(groups_data, base_heading_attrs)
    warnings = _restriction_warnings(restriction, base_heading_attrs)
    if unlinked or unused:
        warnings.append(
            f"{args.class_name} is linked to {args.group_by_table} only by "
            f"{joined_on!r}."
            + (
                f" Groups that differ only in {unlinked!r} get the same rows and "
                "the same count."
                if unlinked else ""
            )
            + _unused_fields_note(args.group_by_table, unused)
        )

    payload = _stamp_envelope("grouped_count", source_root=base.src_root)
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": args.class_name,
        "resolved_class": f"{base.module}.{base.qualname}",
        "module": base.module,
        "qualname": base.qualname,
        "resolution_source": base.source,
        "group_by": args.group_by,
        "group_by_table": args.group_by_table,
        "group_by_table_resolved": (
            f"{grouping.module}.{grouping.qualname}"
            if grouping is not None
            else None
        ),
        "group_key_fields": list(group_key_fields),
        "joined_on": joined_on,
        "unlinked_group_fields": unlinked if grouping is not None else None,
        "unused_shared_fields": unused if grouping is not None else None,
        "count_distinct_field": args.count_distinct,
        "count_distinct_alias": agg_name,
        "restriction": restriction,
        "warnings": warnings,
        "mode": "grouped_count",
    }
    payload["count"] = count
    payload["limit"] = args.limit
    payload["truncated"] = truncated
    payload["incomplete"] = False
    payload["timings_ms"] = timer.finalize()
    payload["groups"] = serialized_groups

    print(json.dumps(payload))
    if count == 0 and args.fail_on_empty:
        return EXIT_EMPTY
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: path — runtime graph traversal
# ---------------------------------------------------------------------------


def _full_table_name(cls: object) -> str | None:
    """Best-effort retrieval of a DataJoint full-table name.

    DataJoint Tables expose ``full_table_name`` as a class attribute
    (a metaclass property), looking like ``\\`schema\\`.\\`table\\```.
    Tests using fakes set the same attribute directly. Returns None
    if the attribute is missing or accessing it raises (e.g. an
    undeclared table that needs a connection).
    """
    try:
        name = getattr(cls, "full_table_name", None)
    except Exception:
        return None
    return str(name) if name is not None else None


def _declared_table_name(cls: object) -> str | None:
    """``_full_table_name``, or None if the server has no such table.

    DataJoint computes the name in Python, so having one doesn't mean that
    the table exists. If the check itself fails, the name is returned and
    the walk reports the error.
    """
    name = _full_table_name(cls)
    try:
        declared = getattr(cls(), "is_declared", True)
    except Exception:
        return name
    return name if declared else None


def _load_schema_of(dj: object, conn: object, table_name: str) -> None:
    """Make the foreign keys around ``table_name`` visible to DataJoint.

    ``parents()`` and ``children()`` only see foreign keys that touch a
    schema registered on the connection, and importing one module registers
    few of them. Without this the walk ends early and looks complete.
    """
    schemas = getattr(conn, "schemas", None)
    database = table_name.split("`")[1] if table_name.count("`") >= 2 else None
    if schemas is not None and database is not None and database not in schemas:
        dj.Schema(  # registers itself on the connection
            database, connection=conn, create_schema=False, create_tables=False
        )


def _path_neighbors(name: str, *, direction: str) -> tuple[list[str], str | None]:
    """Return (neighbors, error_message) for a single graph step.

    ``direction`` is ``"parents"`` or ``"children"``. Returns an empty
    list with an error message when DataJoint refuses or the metadata
    round-trip fails — the walker treats that as a soft local failure
    (the node is still in the result, just with no further hops) so
    one disconnected node does not abort the whole walk.
    """
    try:
        import datajoint as dj  # ty: ignore[unresolved-import]
    except ImportError as exc:
        return [], f"datajoint not importable: {exc}"
    try:
        conn = dj.conn()
        _load_schema_of(dj, conn, name)
        ft = dj.FreeTable(conn, name)
        result = ft.parents() if direction == "parents" else ft.children()
    except Exception as exc:
        return [], _scrub_secrets(str(exc))
    return list(result) if result is not None else [], None


def _bfs_walk(
    start: str, *, direction: str, max_depth: int
) -> tuple[list[dict], list[dict], bool, int | None]:
    """BFS from ``start`` along ``parents`` or ``children``.

    Returns ``(nodes, edges, truncated, truncated_at_depth)``. Each
    node carries ``full_table_name`` and ``depth``; each edge carries
    ``parent`` and ``child`` (canonical direction regardless of walk
    direction). ``truncated_at_depth`` records the depth at which the
    walk hit the cap so an LLM can decide whether to re-run with a
    larger ``--max-depth``.
    """
    visited: dict[str, int] = {start: 0}
    nodes: list[dict] = [{"full_table_name": start, "depth": 0, "error": None}]
    edges: list[dict] = []
    truncated = False
    truncated_at_depth: int | None = None
    queue: deque[tuple[str, int]] = deque([(start, 0)])
    while queue:
        name, depth = queue.popleft()
        if depth >= max_depth:
            if not truncated:
                truncated = True
                truncated_at_depth = depth
            continue
        neighbors, err = _path_neighbors(name, direction=direction)
        if err is not None:
            # Annotate the originating node; do not abort the walk.
            for node in nodes:
                if node["full_table_name"] == name and node["error"] is None:
                    node["error"] = err
                    break
            continue
        for neighbor in neighbors:
            if direction == "parents":
                edges.append({"parent": neighbor, "child": name})
            else:
                edges.append({"parent": name, "child": neighbor})
            if neighbor not in visited:
                visited[neighbor] = depth + 1
                nodes.append(
                    {
                        "full_table_name": neighbor,
                        "depth": depth + 1,
                        "error": None,
                    }
                )
                queue.append((neighbor, depth + 1))
    return nodes, edges, truncated, truncated_at_depth


def _bfs_path(
    from_name: str, to_name: str, max_depth: int
) -> tuple[list[dict], bool, int | None, list[dict], bool]:
    """Find a runtime parent→child path from ``from_name`` to ``to_name``.

    Returns ``(hops, truncated, truncated_at_depth, errors, incomplete)``.

    * ``hops`` is empty when no path was found within ``max_depth``;
      otherwise it is the sequence of full-table names from
      ``from_name`` to ``to_name``.
    * ``errors`` is a list of ``{"full_table_name", "error"}`` entries
      for every node whose ``children()`` lookup raised. The walk
      continues past those nodes — one bad neighbor lookup does not
      abort the whole traversal.
    * ``incomplete`` is ``True`` iff any neighbor lookup raised. This
      is the discriminator between "searched and no path exists"
      (``hops: [], incomplete: false``) and "the traversal was
      incomplete" (``hops: [], incomplete: true``). An LLM consuming
      the payload should treat the latter as "the tool does not know"
      rather than "no path."
    """
    parent_of: dict[str, str | None] = {from_name: None}
    queue: deque[tuple[str, int]] = deque([(from_name, 0)])
    truncated = False
    truncated_at_depth: int | None = None
    errors: list[dict] = []
    incomplete = False
    while queue:
        name, depth = queue.popleft()
        if name == to_name:
            chain: list[str] = []
            current: str | None = name
            while current is not None:
                chain.append(current)
                current = parent_of[current]
            chain.reverse()
            hops = [
                {"full_table_name": p, "depth": i}
                for i, p in enumerate(chain)
            ]
            return hops, truncated, truncated_at_depth, errors, incomplete
        if depth >= max_depth:
            if not truncated:
                truncated = True
                truncated_at_depth = depth
            continue
        children, err = _path_neighbors(name, direction="children")
        if err is not None:
            errors.append({"full_table_name": name, "error": err})
            incomplete = True
            continue
        for child in children:
            if child not in parent_of:
                parent_of[child] = name
                queue.append((child, depth + 1))
    return [], truncated, truncated_at_depth, errors, incomplete


def _handle_resolve(
    args: argparse.Namespace,
    name: str,
    *,
    timer: _Timer,
    src_root_used: Path | None,
) -> _Resolved | int:
    """Resolve a class; on failure, return an emitter exit code.

    Returns the ``_Resolved`` object on success, or the rc from the
    appropriate failure emitter so callers can ``return`` it directly.
    On failure, ``args.class_name`` is set to ``name`` so the shared
    failure emitters' ``query.class`` field names whichever class
    actually failed (important for handlers that resolve multiple
    classes — merge / set-op / path / grouped-count). On success
    ``args.class_name`` is left untouched so that downstream success
    payloads keep echoing the user's original ``--class`` argument
    rather than a partner / grouping name resolved on the side.

    The ``path`` subparser does not declare a ``--class`` argument
    (its inputs are ``--to FROM TO`` / ``--up CLASS`` / ``--down CLASS``),
    so ``args.class_name`` may be absent entirely. Treat that as "no
    previous value to restore" and only set the attribute on failure
    paths, where downstream emitters depend on it.
    """
    had_class_name = hasattr(args, "class_name")
    previous = getattr(args, "class_name", None)
    args.class_name = name
    try:
        resolved = resolve_class(
            name, src=args.src, imports=tuple(args.imports)
        )
    except _AmbiguousClass as exc:
        return _emit_ambiguous(
            args=args, timer=timer, exc=exc, src_root=src_root_used
        )
    except _NotADataJointTable as exc:
        return _emit_not_a_table(
            args=args, timer=timer, exc=exc, src_root=src_root_used
        )
    except _ImportFailed as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=exc.kind,
            message=exc.message,
            hint=exc.hint,
            src_root=src_root_used,
        )
    except _ClassNotFound as exc:
        return _emit_not_found(
            args=args, timer=timer, exc=exc, src_root=src_root_used
        )
    if had_class_name:
        args.class_name = previous
    else:
        del args.class_name
    return resolved


def cmd_path(args: argparse.Namespace) -> int:
    """Runtime graph traversal: ``path --to A B`` / ``--up C`` / ``--down C``.

    Pulls parent/child adjacency from the live DataJoint server via
    ``dj.FreeTable(dj.conn(), full_name).parents() / children()``,
    BFS-walks the graph, and emits a payload aligned in shape with
    ``code_graph.py path`` (``hops`` for ``--to``; ``nodes`` + ``edges``
    for ``--up`` / ``--down``). Identifiers are DataJoint
    schema-qualified full table names; per-source qualnames are not
    surfaced because runtime metadata does not carry the original
    Python class info.

    This is a metadata BFS, not a replacement for Spyglass
    ``RestrGraph`` / ``TableChain``. It does not cascade restrictions,
    compute restricted relations, or explain row-level provenance.

    Walk failures on individual nodes (e.g. one parent's metadata
    round-trip raises) are local — the node is still in the result,
    annotated with the scrubbed error, and the walk continues.
    """
    timer = _Timer()
    src_root_used = _select_src_root(args.src)

    timer.mark("resolve")
    if args.to:
        from_name, to_name = args.to
        from_resolved = _handle_resolve(
            args, from_name, timer=timer, src_root_used=src_root_used
        )
        if isinstance(from_resolved, int):
            return from_resolved
        to_resolved = _handle_resolve(
            args, to_name, timer=timer, src_root_used=src_root_used
        )
        if isinstance(to_resolved, int):
            return to_resolved
        from_full = _declared_table_name(from_resolved.cls)
        to_full = _declared_table_name(to_resolved.cls)
        if not from_full or not to_full:
            return _emit_db_error(
                args=args,
                timer=timer,
                error_kind="schema",
                message=(
                    "one or both endpoints are not declared on this server"
                ),
                src_root=src_root_used,
                resolved=from_resolved,
            )
        timer.mark("query")
        (
            hops,
            truncated,
            truncated_at_depth,
            errors,
            incomplete,
        ) = _bfs_path(from_full, to_full, args.max_depth)
        payload = _stamp_envelope("path", source_root=from_resolved.src_root)
        payload["db"] = _build_db_envelope()
        payload["query"] = {
            "from": from_name,
            "to": to_name,
            "from_resolved_class": (
                f"{from_resolved.module}.{from_resolved.qualname}"
            ),
            "to_resolved_class": f"{to_resolved.module}.{to_resolved.qualname}",
            "from_full_table_name": from_full,
            "to_full_table_name": to_full,
            "mode": "to",
        }
        # Always emit hops / nodes / edges even when one mode produces
        # only a subset, so an LLM can read fixed field names without
        # mode-conditional branching. ``--to`` populates ``hops``;
        # ``--up`` / ``--down`` populate ``nodes`` + ``edges``.
        payload["hops"] = hops
        payload["nodes"] = []
        payload["edges"] = []
        payload["max_depth"] = args.max_depth
        payload["truncated"] = truncated
        payload["truncated_at_depth"] = truncated_at_depth
        # ``incomplete`` is the canonical "the traversal could not
        # finish" flag. Distinct from ``hops: []`` alone, which on a
        # complete walk means "no path exists." LLMs consuming the
        # payload should always check ``incomplete`` before drawing
        # the "no path" conclusion.
        payload["incomplete"] = incomplete
        payload["errors"] = errors
        payload["timings_ms"] = timer.finalize()
        print(json.dumps(payload))
        return EXIT_OK

    target_name = args.up if args.up else args.down
    direction = "parents" if args.up else "children"
    walk_kind = "ancestors" if args.up else "descendants"
    resolved = _handle_resolve(
        args, target_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(resolved, int):
        return resolved
    full_name = _declared_table_name(resolved.cls)
    if not full_name:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind="schema",
            message=(
                f"{target_name!r} is not declared on this server"
            ),
            src_root=src_root_used,
            resolved=resolved,
        )
    timer.mark("query")
    nodes, edges, truncated, truncated_at_depth = _bfs_walk(
        full_name, direction=direction, max_depth=args.max_depth
    )
    # ``incomplete`` for walks: True iff any node accumulated a per-node
    # error from a failed neighbor lookup. Mirrors the ``--to`` flag so
    # an LLM can use the same "always check before concluding" rule
    # across all path modes.
    walk_errors = [
        {"full_table_name": n["full_table_name"], "error": n["error"]}
        for n in nodes
        if n.get("error")
    ]
    incomplete = bool(walk_errors)
    payload = _stamp_envelope("path", source_root=resolved.src_root)
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": target_name,
        "resolved_class": f"{resolved.module}.{resolved.qualname}",
        "module": resolved.module,
        "qualname": resolved.qualname,
        "full_table_name": full_name,
        "mode": walk_kind,
    }
    # Always emit hops / nodes / edges (see --to branch above for why).
    payload["hops"] = []
    payload["nodes"] = nodes
    payload["edges"] = edges
    payload["max_depth"] = args.max_depth
    payload["truncated"] = truncated
    payload["truncated_at_depth"] = truncated_at_depth
    payload["incomplete"] = incomplete
    payload["errors"] = walk_errors
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: describe — runtime introspection
# ---------------------------------------------------------------------------


def _describe_attribute(name: str, attr: object, primary_key: tuple) -> dict:
    """Render a DataJoint heading attribute as a JSON-friendly dict.

    The real ``datajoint.heading.Attribute`` is a namedtuple with many
    fields (type, nullable, default, autoincrement, numeric, string,
    is_blob, is_uuid, ...). We surface the few that an LLM consuming
    the contract is likely to act on; extras can join later without
    breaking the envelope.
    """
    return {
        "type": getattr(attr, "type", None),
        "in_primary_key": name in primary_key,
        "nullable": getattr(attr, "nullable", None),
    }


def _safe_runtime_metadata(
    rel: object, method_name: str
) -> tuple[list, str, str | None]:
    """Call ``rel.parents()`` / ``children()`` / ``parts()`` defensively.

    Returns ``(values, status, error_message)`` so the describe
    payload can distinguish "confirmed empty" from "metadata
    unavailable" — the main hallucination risk in describe is an LLM
    reading ``parents: []`` and concluding the table has no parents
    when the tool only knew the call failed.

    ``status`` is one of:

    * ``"ok"`` — the method exists and returned (possibly empty list).
    * ``"unavailable"`` — the method is not exposed on this object
      (older DataJoint, custom non-Table, fake without the method).
    * ``"error"`` — the call raised; ``error_message`` carries the
      scrubbed exception text.
    """
    fn = getattr(rel, method_name, None)
    if fn is None:
        return [], "unavailable", None
    try:
        result = fn()
    except Exception as exc:
        return [], "error", _scrub_secrets(str(exc))
    return list(result) if result is not None else [], "ok", None


def cmd_describe(args: argparse.Namespace) -> int:
    """Runtime introspection of a DataJoint table.

    Adapter over DataJoint heading and relationship metadata. Read-only:
    instantiates the class (DataJoint cached heading; no schema mutation),
    reads ``heading.primary_key`` / ``heading.names`` /
    ``heading.attributes``, optionally calls
    ``rel.parents()`` / ``children()`` / ``parts()`` for the
    runtime-graph adjacency. Optional ``--count`` adds a count(*)
    round-trip; off by default since describe is for schema work.

    Failure modes are the same as find-instance: ambiguous=3,
    not_found=4, not_a_table=4, datajoint_import=5. Heading or
    metadata read errors surface as db_error with the
    ``error.kind`` discriminator (connection / auth / schema /
    runtime). Relationship metadata that cannot be retrieved emits
    as an empty list rather than aborting the payload — softer than
    the heading itself, which is genuinely required for describe to
    be useful.
    """
    timer = _Timer()
    src_root_used = _select_src_root(args.src)

    timer.mark("resolve")
    result = _handle_resolve(
        args, args.class_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(result, int):
        return result
    resolved = result

    timer.mark("heading")
    try:
        cls_callable = resolved.cls
        rel = cls_callable()  # ty: ignore[call-non-callable]
        heading = rel.heading
        primary_key: tuple[str, ...] = tuple(heading.primary_key)
        all_names: tuple[str, ...] = tuple(heading.names)
        secondary_attributes = [
            n for n in all_names if n not in primary_key
        ]
        attributes_block = {
            n: _describe_attribute(n, heading.attributes.get(n), primary_key)
            for n in all_names
        }
    except Exception as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(str(exc)),
            src_root=src_root_used,
            resolved=resolved,
        )

    parents, parents_status, parents_error = _safe_runtime_metadata(
        rel, "parents"
    )
    children, children_status, children_error = _safe_runtime_metadata(
        rel, "children"
    )
    parts, parts_status, parts_error = _safe_runtime_metadata(rel, "parts")

    count: int | None = None
    if args.count:
        timer.mark("query")
        try:
            count = len(rel)
        except Exception as exc:
            return _emit_db_error(
                args=args,
                timer=timer,
                error_kind=_classify_dj_error(exc),
                message=_scrub_secrets(str(exc)),
                src_root=src_root_used,
                resolved=resolved,
            )

    payload = _stamp_envelope("describe", source_root=resolved.src_root)
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": args.class_name,
        "resolved_class": f"{resolved.module}.{resolved.qualname}",
        "module": resolved.module,
        "qualname": resolved.qualname,
        "resolution_source": resolved.source,
    }
    payload["describe"] = {
        "primary_key": list(primary_key),
        "secondary_attributes": secondary_attributes,
        "attributes": attributes_block,
        "parents": parents,
        "children": children,
        "parts": parts,
        # Per-list status so an LLM can tell "confirmed empty" apart
        # from "metadata unavailable / errored." Without this block,
        # ``parents: []`` could be misread as "this table has no
        # parents" when in fact the lookup failed.
        "relationship_metadata_status": {
            "parents": {"status": parents_status, "error": parents_error},
            "children": {
                "status": children_status,
                "error": children_error,
            },
            "parts": {"status": parts_status, "error": parts_error},
        },
        "count": count,
    }
    payload["timings_ms"] = timer.finalize()
    print(json.dumps(payload))
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: find-instance — basic restriction + fetch + count
# ---------------------------------------------------------------------------


def cmd_find_instance(args: argparse.Namespace) -> int:
    """Resolve the class, validate the query, fetch bounded rows.

    Scope:

    * Scalar ``--key`` restrictions, JSON-typed ``--key-json`` restrictions.
    * Heading-based field validation (refuses unknown / blob restrictions).
    * ``--count`` returns count-only payload with ``rows: []``.
    * Default fetch returns up to ``--limit`` rows; ``truncated`` set when
      the relation has more rows than the limit.
    * Per-field safe serialization for DataJoint blob / NumPy / UUID /
      datetime values.
    * Empty result is exit ``0`` with ``count: 0`` (the canonical scientific
      answer); ``--fail-on-empty`` opts into exit ``7``.

    Direct-relation discipline: this code path never references
    ``RestrGraph`` or ``TableChain``. Source-text grep over db_graph.py
    confirms (``tests/test_db_graph.py`` pins this).

    Failure modes: ambiguous=3, not_found=4, not_a_table=4,
    datajoint_import=5, invalid_query=2 (malformed restrictions /
    unknown fields).
    """
    timer = _Timer()

    # Parse user input BEFORE anything that imports Spyglass or
    # DataJoint. Malformed --key / --key-json / --fields are detected
    # synchronously, with no cold Spyglass init cost.
    try:
        restriction = _parse_key_args(args.key, args.key_json)
        fetch_fields = _parse_fields_arg(args.fields)
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=None,
            exc=exc,
            src_root=None,
        )

    src_root_used = _select_src_root(args.src)

    # Merge-aware lookup branches off here. The merge handler shares
    # the parser-fast-path above and the src_root resolution; from
    # this point it has its own resolution + heading + restriction
    # logic, returning a kind="merge" payload instead of "find-instance".
    if args.merge_master:
        return _cmd_find_instance_merge(
            args,
            restriction=restriction,
            fetch_fields=fetch_fields,
            src_root_used=src_root_used,
            timer=timer,
        )

    # Set ops (intersect/except/join) and grouped counts
    # (group-by/group-by-table) take dedicated handlers. Each carries
    # its own kind in the emitted payload (find-instance for set ops,
    # grouped_count for aggregates) so an LLM can dispatch on kind.
    if args.intersect or args.except_class or args.join:
        return _cmd_find_instance_setop(
            args,
            restriction=restriction,
            fetch_fields=fetch_fields,
            src_root_used=src_root_used,
            timer=timer,
        )
    if args.group_by or args.group_by_table:
        return _cmd_find_instance_grouped_count(
            args,
            restriction=restriction,
            src_root_used=src_root_used,
            timer=timer,
        )

    timer.mark("resolve")
    result = _handle_resolve(
        args, args.class_name, timer=timer, src_root_used=src_root_used
    )
    if isinstance(result, int):
        return result
    resolved = result

    timer.mark("heading")

    # Build the relation and read its heading. Both can raise
    # DataJoint connection / auth / schema errors; surface them as
    # db_error with the `error.kind` discriminator that ``info --json``
    # documents.
    try:
        # `_Resolved.cls` is annotated `object` (the lazy-import discipline
        # forbids importing UserTable at type-check time). Runtime
        # narrowing via `_is_datajoint_user_table` already proved this is
        # callable; the cast satisfies the type checker without changing
        # behavior.
        cls_callable = resolved.cls
        rel = cls_callable()  # ty: ignore[call-non-callable]
        heading = rel.heading
        heading_names: tuple[str, ...] = tuple(heading.names)
        heading_attributes = dict(heading.attributes)
    except Exception as exc:
        return _emit_db_error(
            args=args,
            timer=timer,
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(str(exc)),
            src_root=src_root_used,
            resolved=resolved,
        )

    # Validate fields against the runtime heading. Both restriction
    # keys and fetch fields are checked here; either being malformed
    # is exit 2 invalid_query.
    try:
        _validate_restriction_fields(restriction, heading_names)
        _validate_blob_restrictions(restriction, heading_attributes)
        restriction = _coerce_key_values(restriction, heading_attributes)
        _validate_fetch_fields(fetch_fields, heading_names, heading_attributes)
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=resolved,
            exc=exc,
            src_root=src_root_used,
        )

    # Apply restriction and run the query.
    timer.mark("query")
    try:
        restricted = rel & restriction if restriction else rel
        rows: list[dict] = []
        truncated = False
        if args.count:
            count = len(restricted)
        else:
            # Fetch limit + 1 to detect truncation in one round-trip; if
            # the result fits, ``count`` is just ``len(fetched)`` — no
            # separate COUNT(*) query.
            fetched = restricted.fetch(
                *fetch_fields, as_dict=True, limit=args.limit + 1
            )
            truncated = len(fetched) > args.limit
            count = len(restricted) if truncated else len(fetched)
            fetched = fetched[: args.limit]
            timer.mark("serialize")
            rows = _serialize_rows(fetched, heading_attributes)
    except _InvalidQuery as exc:
        return _emit_invalid_query(
            args=args,
            timer=timer,
            resolved=resolved,
            exc=exc,
            src_root=src_root_used,
        )
    except Exception as exc:
        return _emit_query_error(
            args=args, timer=timer, exc=exc, src_root=src_root_used, resolved=resolved
        )

    # Build the success payload. Shape and field order match
    # ``PAYLOAD_ENVELOPES["find-instance"]``; the schema-envelope
    # fixture in tests pins this so the handler cannot drift it.
    payload = _stamp_envelope("find-instance", source_root=resolved.src_root)
    payload["db"] = _build_db_envelope()
    payload["query"] = {
        "class": args.class_name,
        "resolved_class": f"{resolved.module}.{resolved.qualname}",
        "module": resolved.module,
        "qualname": resolved.qualname,
        "resolution_source": resolved.source,
        "restriction": restriction,
        "warnings": _restriction_warnings(restriction, heading_attributes),
        "fields": fetch_fields,
        "mode": "count" if args.count else "rows",
    }
    payload["count"] = count
    payload["limit"] = args.limit
    payload["truncated"] = truncated
    # ``incomplete`` is reserved for set-op fallbacks; a basic
    # find-instance is always complete within --limit.
    payload["incomplete"] = False
    payload["timings_ms"] = timer.finalize()
    payload["rows"] = rows

    print(json.dumps(payload))
    if count == 0 and args.fail_on_empty:
        return EXIT_EMPTY
    return EXIT_OK


def _classify_dj_error(exc: BaseException) -> str:
    """Map a DataJoint / pymysql exception to a stable ``error.kind``.

    Returns ``read_only`` / ``config`` / ``auth`` / ``connection`` /
    ``schema``, or ``runtime`` for anything we cannot classify.

    A guard refusal is searched for along the whole exception chain because
    DataJoint re-raises it as its own error (e.g. "could not be created").

    Auth-message check goes BEFORE the class-name check because pymysql
    raises ``OperationalError("(1045, 'Access denied...')")`` for
    auth failures — classifying that as ``connection`` would point an
    LLM at the wrong recovery (network / VPN troubleshooting instead
    of credential review). Message-text wins on the auth path; the
    class-name list is the second-pass guard for true network failures.
    """
    for cause in _exception_chain(exc):
        if hasattr(cause, "blocked"):
            return "read_only"
        if isinstance(cause, _ImportFailed):
            return cause.kind
    name = type(exc).__name__
    msg = str(exc).lower()
    code = _mysql_error_code(exc)
    if name == "AccessError" or "access denied" in msg:
        return "auth"
    if name in ("LostConnectionError", "OperationalError", "InterfaceError") and (
        code is None or 2000 <= code < 3000 or code in _SERVER_CONNECTION_ERRORS
    ):
        return "connection"
    if "schema" in msg or "table" in msg or "unknown database" in msg:
        return "schema"
    return "runtime"


# Too many connections, handshake failed, shutting down, host blocked or not
# allowed, idle connection closed. Codes 2000 to 2999 come from the client and
# are all about the connection; pymysql raises OperationalError for many
# other server codes too, such as a lock timeout or a bad date.
_SERVER_CONNECTION_ERRORS = frozenset({0, 1040, 1043, 1053, 1129, 1130, 4031})


def _mysql_error_code(exc: BaseException) -> int | None:
    code = exc.args[0] if exc.args else None
    return code if isinstance(code, int) else None


def _scrub_secrets(text: str) -> str:
    """Best-effort redaction of credentials in DataJoint error messages.

    Plan: never print raw passwords, connection URLs with credentials,
    or full tracebacks. DataJoint error text occasionally embeds parts
    of the connection string (especially ``OperationalError`` from
    pymysql). Replace anything that looks like ``user:password@host``.
    """
    # Replace `name:secret@host` with `name:***@host`. Greedy, because a
    # password can itself contain "@".
    text = re.sub(r"([\w\-.]+):(?!//)\S+@", r"\1:***@", text)
    # Replace bare-password mentions.
    text = re.sub(
        r"(password|passwd|pwd|passphrase|secret|token|credential|api_key)[^\s]*[:=]\s*\S+",
        r"\1=***",
        text,
        flags=re.IGNORECASE,
    )
    return text


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.cmd == "info":
        return cmd_info(args)
    # Inside a paper export Spyglass logs every fetch to the export tables;
    # a lookup made with this script is not part of the paper.
    os.environ.pop("SPYGLASS_EXPORT_ID", None)
    try:
        return _dispatch(parser, args)
    except Exception as exc:
        # The contract is one JSON document; a traceback could also show
        # connection details.
        return _emit_db_error(
            args=args,
            timer=_Timer(),
            error_kind=_classify_dj_error(exc),
            message=_scrub_secrets(f"{type(exc).__name__}: {exc}"),
            src_root=None,
        )


def _dispatch(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> int:
    """Check cross-flag rules argparse cannot express, then run the command."""
    if args.cmd == "describe":
        return cmd_describe(args)
    if args.cmd == "path":
        return cmd_path(args)
    if args.cmd == "find-instance":
        # Cross-flag validation that argparse cannot express. Keep these in
        # sync with `info --json`'s `subcommands.find-instance.hints` and
        # `subcommands.find-instance.modes`. Each rule is pinned with a
        # fixture so the handlers cannot drift into accepting malformed
        # combinations.
        if bool(args.merge_master) != bool(args.part):
            parser.error("--merge-master and --part must be supplied together")
        # One-of: --class XOR (--merge-master + --part). Merge mode names
        # both classes via --merge-master/--part, so --class is optional;
        # non-merge queries require --class.
        if not args.merge_master and not args.class_name:
            parser.error(
                "--class is required (or use --merge-master MASTER --part PART "
                "for merge-aware lookup)"
            )
        if args.merge_master:
            ignored = [
                flag
                for flag, value in (
                    ("--intersect", args.intersect),
                    ("--except", args.except_class),
                    ("--join", args.join),
                    ("--group-by", args.group_by),
                    ("--group-by-table", args.group_by_table),
                    ("--count-distinct", args.count_distinct),
                )
                if value
            ]
            if ignored:
                parser.error(
                    f"--merge-master cannot be combined with {', '.join(ignored)}"
                )
        # In merge mode, ``args.class_name`` is what shared emitters
        # print as ``query.class``. Default it to merge_master so error
        # payloads always carry a non-null class identifier even when
        # the user did not pass --class.
        if args.merge_master and not args.class_name:
            args.class_name = args.merge_master
        if args.group_by and args.group_by_table:
            parser.error(
                "--group-by and --group-by-table are mutually exclusive; "
                "pick one grouping form"
            )
        if (args.group_by or args.group_by_table) and not args.count_distinct:
            parser.error(
                "--group-by / --group-by-table require --count-distinct FIELD; "
                "free-form aggregates are out of MVP"
            )
        if args.count_distinct and not (args.group_by or args.group_by_table):
            parser.error(
                "--count-distinct requires --group-by FIELDS or "
                "--group-by-table CLASS"
            )
        # main() validates the mutually-exclusive shape (one of
        # {intersect, except, join, group-by/group-by-table}) so set-op
        # + aggregate combinations cannot reach the handlers.
        set_op_flags = sum(
            1 for f in (args.intersect, args.except_class, args.join) if f
        )
        if set_op_flags > 1:
            parser.error(
                "--intersect / --except / --join are mutually exclusive; "
                "pick one set operation"
            )
        if set_op_flags and (args.group_by or args.group_by_table):
            parser.error(
                "set-op flags (--intersect / --except / --join) cannot "
                "be combined with grouping (--group-by / --group-by-table)"
            )
        return cmd_find_instance(args)
    # Argparse's `required=True` on the subparsers makes this unreachable
    # at runtime; `parser.error` raises SystemExit, so no return is needed.
    parser.error(f"unknown subcommand {args.cmd!r}")


if __name__ == "__main__":
    sys.exit(main())
