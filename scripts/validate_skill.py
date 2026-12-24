#!/usr/bin/env python3
"""Validate the Spyglass Claude Code skill against the actual codebase.

Uses AST parsing (no database connection needed) to check:
1. Import statements: does the module exist and export the name?
2. Method references: do documented methods exist on their classes?
3. Method signatures: do documented keyword arguments actually exist?

Usage:
    python3 scripts/validate_skill.py [--spyglass-src PATH]

    # Verbose mode (show passing checks too):
    python3 scripts/validate_skill.py -v

    # (Use `python3` explicitly. On some systems `python` points to Python 2
    # or is missing entirely; the file contains non-ASCII characters and
    # relies on Python 3's default UTF-8 source decoding.)

Exit codes:
    0: All checks passed
    1: One or more checks failed
"""

import argparse
import ast
import dataclasses
import json
import re
import sys
import textwrap
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "spyglass"
REFERENCES_DIR = SKILL_DIR / "references"
EVALS_DIR = REPO_ROOT / "evals"

# Shared module that powers the skill's code_graph.py. The validator
# uses `_index.scan` as the single source of truth for class
# discovery — every class declared in `$SPYGLASS_SRC/spyglass/` is
# auto-discovered. The previous hand-curated KNOWN_CLASSES dict has
# been removed; if a future case needs an override layer for classes
# outside `$SPYGLASS_SRC`, see the comment block where KNOWN_CLASSES
# used to live (just below this import) for the design constraints.
#
# The sys.path insert is needed because `_index` is a private
# module (under skills/spyglass/scripts/), not a pip-installable package.
# Each subprocess (pre-commit hook, CI, ad-hoc invocation) initializes
# its own sys.path, so this insert doesn't pollute any other consumer.
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import _index  # noqa: E402

# Method-call and kwarg extraction go through `iter_python_blocks` →
# `resolve_table` → `check_methods` / `check_kwargs`. AST-based so
# aliased imports (`from spyglass.common import Session as Sess`) and
# module-qualified receivers (`import spyglass.common as sgc;
# sgc.Session.fetch()`) — both common in real notebooks — resolve
# correctly to canonical classes.

# The five merge masters — tables that inherit from `_Merge` in Spyglass.
# Source of truth for check_merge_registry, which cross-checks this tuple
# against (a) the actual `_Merge` subclasses in Spyglass source and
# (b) the registry table in references/merge_methods.md. Adding a class
# here without adding it to merge_methods.md's registry (or vice versa)
# is a test failure; upstream adding a new `_Merge` subclass without
# updating this tuple is also a test failure.
MERGE_MASTERS = (
    "PositionOutput",
    "LFPOutput",
    "SpikeSortingOutput",
    "DecodingOutput",
    "LinearizedPositionOutput",
)

# DataJoint's own table methods. They work on any table, called on the class or
# on an instance, and aren't in the Spyglass source to be checked against.
DATAJOINT_METHODS = frozenset({
    "fetch", "fetch1", "head", "tail", "preview",
    "restrict", "proj", "aggr", "join",
    "describe", "heading",
    "parents", "children", "ancestors", "descendants", "parts",
    "insert", "insert1", "update1",
    "populate", "progress",
    "delete", "delete_quick", "drop", "drop_quick", "alter",
})

# Names the examples use for a table of the reader's own.
DOC_PLACEHOLDERS = {
    "Table", "Table1", "Table2", "MergeTable",
    "MyTable", "SomeTable", "UpstreamTable", "UpstreamA", "UpstreamB",
    "ParamTable", "SelectionTable", "MySelection", "DownstreamSelection",
    "MyComputed", "AnyTable", "Master",
    # Loop variable (`for T in [...]: T().insert_from_nwbfile(...)`)
    "T",
}


class ValidationResult:
    def __init__(self):
        self.passed = []
        self.failed = []
        self.warnings = []

    def ok(self, msg):
        self.passed.append(msg)

    def fail(self, msg):
        self.failed.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    @property
    def success(self):
        return len(self.failed) == 0


def collect_md_files():
    """Collect all markdown files in the skill directory."""
    files = [SKILL_DIR / "SKILL.md"]
    files.extend(sorted(REFERENCES_DIR.glob("*.md")))
    return files


_FENCE_RE = re.compile(r"\s*(?P<marks>`{3,}|~{3,})(?P<info>.*)")
_PYTHON_TAGS = frozenset({"python", "python3", "py", "py3"})


def _fence_spans(lines):
    """Return ``(open_index, close_index, info)`` for each fenced code block.

    ``info`` is the text after the opening marks. As in CommonMark, only a
    bare run of the same mark, at least as long as the opening one, closes a
    block, and a block that is never closed runs to the end of the file, so
    its ``close_index`` is ``len(lines)``.
    """
    spans = []
    marks = None
    for i, line in enumerate(lines):
        m = _FENCE_RE.fullmatch(line.rstrip())
        if m is None:
            continue
        if marks is None:
            if m["marks"][0] == "`" and "`" in m["info"]:
                continue  # inline code that starts with three backticks
            marks, start, info = m["marks"], i, m["info"].strip()
        elif not m["info"] and m["marks"].startswith(marks):
            spans.append((start, i, info))
            marks = None
    if marks is not None:
        spans.append((start, len(lines), info))
    return spans


def extract_fenced_blocks(content):
    """Return ``(start_line, lang, body_source_str)`` for each fenced
    code block in ``content``. ``lang`` is the first word after the opening
    fence in lowercase (empty when the fence carries no language tag), and
    ``"python"`` for every way of tagging Python.
    Use this when a check needs to discriminate by language; checks
    that only care about Python wrap this with a `lang == "python"`
    filter (or use ``iter_python_blocks``, which AST-parses too).
    """
    lines = content.split("\n")
    blocks = []
    for start, end, info in _fence_spans(lines):
        lang = info.split()[0].lower() if info else ""
        if lang in _PYTHON_TAGS:
            lang = "python"
        # `textwrap.dedent` is conservative: strips the common leading
        # whitespace of all lines, so list-nested fences (3-space indent)
        # parse under ast.parse. Blocks with mixed indentation get a
        # zero-char common prefix and pass through unchanged.
        body = textwrap.dedent("\n".join(lines[start + 1 : end]))
        blocks.append((start + 2, lang, body))
    return blocks


def iter_python_blocks(md_file):
    """Yield (block_start_line, tree) for each ```python block that parses.

    Blocks whose source fails ast.parse() are skipped here (check_python_syntax
    reports those separately). Downstream callers should use this instead of
    regex-scanning code lines — the AST handles multi-line calls natively and
    lets aliased / module-qualified receivers resolve via build_alias_map.
    """
    content = md_file.read_text()
    for block_start, lang, body in extract_fenced_blocks(content):
        if lang != "python":
            continue
        try:
            tree = ast.parse(body)
        except SyntaxError:
            continue
        yield block_start, tree


# What a name stands for when it isn't a Spyglass class. A Spyglass module can
# lead to one (`sgc.Session`); anything imported from elsewhere can't.
_MODULE = "<module>"
_EXTERNAL = "<external>"


def _is_class_name(name):
    return name.lstrip("_")[:1].isupper()


def build_alias_map(tree):
    """Build {local_name: class name, _MODULE or _EXTERNAL} from a block's imports.

    Maps:
      from spyglass.X import Name          -> {"Name": "Name"}
      from spyglass.X import Name as Alias -> {"Alias": "Name"}
      from spyglass.X import module        -> {"module": _MODULE}
      import spyglass.X as sgc             -> {"sgc": _MODULE}
      import spyglass.X                    -> {"spyglass": _MODULE}
      from pathlib import Path             -> {"Path": _EXTERNAL}
    """
    alias_map = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if not node.module:
                continue
            in_spyglass = node.module.split(".")[0] == "spyglass"
            for alias in node.names:
                if not in_spyglass:
                    target = _EXTERNAL
                elif _is_class_name(alias.name):
                    target = alias.name
                else:
                    target = _MODULE
                alias_map[alias.asname or alias.name] = target
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                alias_map[alias.asname or root] = (
                    _MODULE if root == "spyglass" else _EXTERNAL
                )
    return alias_map


class Receiver(NamedTuple):
    """The table an expression stands for."""

    class_name: str  # "Session", or "PositionOutput.TrodesPosV1" for a part
    is_instance: bool
    is_restricted: bool


def resolve_table(node, alias_map, tree, before_line):
    """Return the ``Receiver`` for the expression ``node``, or None.

    ``before_line`` is the line ``node`` is used on: a variable stands for
    what ``tree`` last assigned to it above that line.

    Handled shapes, which can be nested:
    - Class, module.Class, Class.Part, or an alias of one
    - Class()
    - table & restriction, table - restriction
    - variable, unless it can hold something else (a loop target, say)

    Joins, projections and other method results may be of another type, and
    names imported from outside Spyglass are not tables, so they give None.
    """
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.Sub)):
        table = resolve_table(node.left, alias_map, tree, before_line)
        return table and Receiver(table.class_name, True, True)
    if isinstance(node, ast.Call):
        table = resolve_table(node.func, alias_map, tree, before_line)
        if table is None or table.is_instance:
            return None
        return Receiver(table.class_name, True, False)

    chain = []
    while isinstance(node, ast.Attribute):
        chain.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    root = alias_map.get(node.id)
    if root == _EXTERNAL:
        return None
    if root == _MODULE:
        while chain and not _is_class_name(chain[0]):
            chain.pop(0)  # a submodule
    elif root is not None:
        chain.insert(0, root)
    else:
        assigned = _last_assigned(node.id, tree, before_line)
        if assigned is not None:
            # An attribute of a variable could be anything.
            return None if chain else resolve_table(
                assigned.value, alias_map, tree, assigned.lineno
            )
        chain.insert(0, node.id)
    if not chain or not all(map(_is_class_name, chain)):
        return None
    return Receiver(".".join(chain), False, False)


def _last_assigned(name, tree, before_line):
    """Return the assignment that ``name`` gets its value from.

    That is the last one above ``before_line``; None if there is none, or if
    ``name`` can hold something else by then.
    """
    assigns = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and n.lineno < before_line
        and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
    ]
    if not assigns or _changes_after_assignment(name, tree):
        return None
    return max(assigns, key=lambda n: n.lineno)


def _search_name_in_file(src_root, filepath, name, depth=0):
    """Recursively check if name is defined or re-exported from a file."""
    if depth > 5 or not filepath.exists():
        return False
    try:
        source = filepath.read_text()
    except Exception:
        return False

    escaped = re.escape(name)

    # Direct definition
    if (
        re.search(rf"class\s+{escaped}\b", source)
        or re.search(rf"def\s+{escaped}\b", source)
        or re.search(rf"^\s*{escaped}\s*=", source, re.MULTILINE)
    ):
        return True

    # Direct import: from X import name (including multi-line imports)
    if re.search(rf"import\s+.*\b{escaped}\b", source):
        return True
    # Multi-line import: name appears on its own line inside a from...import(...)
    if re.search(rf"^\s*{escaped}\s*[,)]?\s*$", source, re.MULTILINE):
        return True

    # Star import: from X import * — follow into X
    for star_match in re.finditer(
        r"from\s+([\w.]+)\s+import\s+\*", source
    ):
        star_module = star_match.group(1)
        star_parts = star_module.split(".")
        # Try as module file
        star_file = src_root / "/".join(star_parts[:-1]) / f"{star_parts[-1]}.py"
        if not star_file.exists():
            star_file = src_root / "/".join(star_parts) / "__init__.py"
        if _search_name_in_file(src_root, star_file, name, depth + 1):
            return True

    return _is_lazy_export(filepath, source, name)


def _is_lazy_export(filepath, source, name):
    """True if ``name`` is served by a module-level ``__getattr__`` (PEP 562).

    ``spyglass.sharing`` keeps a ``{"ClassName": "submodule"}`` dict and
    resolves it on first access, so importing the package opens no database
    connection. The name counts only if the submodule it maps to defines it.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    if not any(
        isinstance(n, ast.FunctionDef) and n.name == "__getattr__"
        for n in tree.body
    ):
        return False
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)):
            continue
        for key, value in zip(node.value.keys, node.value.values):
            if (
                isinstance(key, ast.Constant)
                and key.value == name
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                target = filepath.parent / f"{value.value.rsplit('.', 1)[-1]}.py"
                return target.exists() and re.search(
                    rf"^(class|def)\s+{re.escape(name)}\b",
                    target.read_text(), re.MULTILINE,
                ) is not None
    return False


def check_module_exports(src_root, module_path, names, results, location):
    """Check that a module exports the given names."""
    mod_file = _resolve_module_file(src_root, module_path)
    if mod_file is None:
        for name in names:
            if name and name.isidentifier():
                results.fail(
                    f"{location}: module {module_path} not found"
                )
        return

    for name in names:
        if not name or not name.isidentifier():
            continue
        if _search_name_in_file(
            src_root, mod_file, name
        ) or _resolve_module_file(src_root, f"{module_path}.{name}"):
            results.ok(f"{location}: {name} found in {module_path}")
        else:
            results.fail(f"{location}: '{name}' NOT FOUND in {module_path}")


def _resolve_module_file(src_root, module_path):
    """Return the .py file or __init__.py that a dotted spyglass module resolves to."""
    parts = module_path.split(".")
    candidates = [
        src_root / "/".join(parts[:-1]) / f"{parts[-1]}.py",
        src_root / "/".join(parts) / "__init__.py",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def check_imports(src_root, results):
    """Check that all import statements in code blocks are valid.

    AST-based. `from spyglass.x import a, b` is validated by checking each
    imported name exists in the target module; `import spyglass.x[.y]` is
    validated by resolving the dotted module path to a file/package.
    """
    for md_file in collect_md_files():
        for block_start, tree in iter_python_blocks(md_file):
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    module_path = node.module
                    if not module_path or not module_path.startswith("spyglass"):
                        continue
                    names = [alias.name for alias in node.names]
                    line_num = block_start + node.lineno - 1
                    location = f"{md_file.name}:{line_num}"
                    check_module_exports(
                        src_root, module_path, names, results, location
                    )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if not alias.name.startswith("spyglass"):
                            continue
                        line_num = block_start + node.lineno - 1
                        location = f"{md_file.name}:{line_num}"
                        mod_file = _resolve_module_file(src_root, alias.name)
                        if mod_file is not None:
                            results.ok(
                                f"{location}: import {alias.name} resolves"
                            )
                        else:
                            results.fail(
                                f"{location}: import {alias.name} — "
                                f"module not found"
                            )


def clear_caches():
    """Drop the `_index.scan` lru_cache.

    Single seam for tests and multi-root callers — `_index.scan` is the
    only cache layer the validator depends on. Schema resolution runs
    against `ClassIndex` methods directly, no separate dict cache.
    """
    _index.scan.cache_clear()


def _ambiguity_warning_text(
    expr_label, ambiguous, named, reason, md_basename, file_version, location,
):
    """Render the maintainer-facing warning for a multi-version drift.

    Two reasons share the same surface (location + class) but diverge
    in the fix instruction. Centralized so check_restriction_fields
    and check_insert_key_shape stay in sync.
    """
    chain_suffix = (
        f" ({ambiguous} via parent chain)" if ambiguous != named else ""
    )
    if reason == "version_mismatch":
        return (
            f"{location}: {expr_label}: declared version {file_version} "
            f"has no record for {ambiguous}{chain_suffix} — fix the marker "
            f"in {md_basename} (or rename the file) to match the version "
            f"the prose actually documents, or rewrite the prose to a "
            f"class that exists at {file_version}"
        )
    return (
        f"{location}: {expr_label}: ambiguous multi-version reference"
        f"{chain_suffix} — add a "
        f"`<!-- pipeline-version: v1 -->` (or v0) marker at the top of "
        f"{md_basename}, or rename the file to include a `_v(N)_` "
        f"segment if the file documents a specific version"
    )


_VERSION_FROM_FILENAME_RE = re.compile(r"_v(\d+)[_./]")
_PIPELINE_VERSION_MARKER_RE = re.compile(r"<!--\s*pipeline-version:\s*v(\d+)\s*-->")


def _version_from_location(location):
    """Parse a version context from a markdown location string.

    Looks for ``_v(\\d+)_`` in the basename of the file the location
    references. ``spikesorting_v0_legacy.md:42`` → ``"v0"``.
    Returns None if the filename has no version segment — callers should
    then check the file CONTENT for an explicit
    ``<!-- pipeline-version: vN -->`` marker via
    ``_version_from_markdown_file``.
    """
    if not location:
        return None
    # Location is typically "filename.md:LINENUM"; extract the filename.
    fname = location.split(":", 1)[0].split("/")[-1]
    m = _VERSION_FROM_FILENAME_RE.search(fname)
    return f"v{m.group(1)}" if m else None


def _version_from_markdown_file(md_file, results=None):
    """Return the version a markdown file documents.

    Checks two sources, in order:

    1. **Filename**: ``_v(\\d+)_`` in the basename
       (``spikesorting_v0_legacy.md`` → ``"v0"``).
    2. **HTML-comment marker**: ``<!-- pipeline-version: vN -->`` anywhere
       in the file body. Files that document a single version but
       don't have a version segment in their filename (most v1
       pipeline references — ``lfp_pipeline.md``, ``ripple_pipeline.md``,
       etc.) use this marker. Place it once near the top of the file.

    Returns None when neither source identifies a version. Cross-cutting
    files (``cardinality_debugging.md``, ``runtime_debugging.md``) without a
    marker resolve to None — multi-version class mentions in those files
    surface as ambiguous and the maintainer adds either the marker or a
    per-mention rewrite.

    Marker hygiene (warnings only when ``results`` is passed):

    * **Filename vs. marker disagreement**: if a versioned filename and
      a body marker name different versions, the filename wins (back-
      compat) and a warning surfaces telling the maintainer to remove
      one of them.
    * **Multiple distinct markers in one body**: only the first match
      takes effect; any subsequent markers naming a different version
      are silently ignored. Surface a warning so the maintainer
      consolidates or splits the file.
    """
    if md_file is None:
        return None
    fname_version = _version_from_location(md_file.name)
    try:
        text = md_file.read_text()
    except OSError:
        return fname_version
    markers = _PIPELINE_VERSION_MARKER_RE.findall(text)
    distinct_markers = list(dict.fromkeys(f"v{m}" for m in markers))
    if results is not None and len(distinct_markers) > 1:
        results.warn(
            f"{md_file.name}: multiple distinct `<!-- pipeline-version -->` "
            f"markers found ({', '.join(distinct_markers)}); only the first "
            f"takes effect. Consolidate to one marker or split the file."
        )
    body_version = distinct_markers[0] if distinct_markers else None
    if fname_version is not None and body_version is not None and fname_version != body_version:
        if results is not None:
            results.warn(
                f"{md_file.name}: filename declares {fname_version} but "
                f"body marker declares {body_version}. Remove the marker "
                f"or rename the file — filename wins for now."
            )
        return fname_version
    return fname_version or body_version


def check_source_parses(src_root, results):
    """Fail for each Spyglass file that can't be parsed.

    The checks don't see the classes in it, so they could neither confirm nor
    refute what the skill says about them.
    """
    for file, error in _index.scan(src_root).skipped:
        results.fail(f"{file}: cannot be parsed ({error})")


def _either_signature(a, b):
    """A ``MethodSpec`` that allows every call ``a`` or ``b`` allows."""
    return dataclasses.replace(
        a,
        params=tuple(dict.fromkeys(a.params + b.params)),
        has_kwargs=a.has_kwargs or b.has_kwargs,
        is_classmethod=a.is_classmethod or b.is_classmethod,
        is_staticmethod=a.is_staticmethod or b.is_staticmethod,
    )


class _ClassRegistry:
    """The methods each Spyglass class has, its own and inherited.

    A class that exists in both v0 and v1 is resolved by the version the page
    documents: strictly that one if the page declares it (a method only the
    other version has is then missing), and otherwise the union, since a method
    of either is valid in prose that doesn't commit to one.
    """

    def __init__(self, src_root):
        self._index = _index.scan(src_root)

    def _records(self, class_name):
        # A class can have a stand-in elsewhere that only refers to the table.
        return self._index.schema_records(class_name) or [
            r for r in self._index.get(class_name.rsplit(".", 1)[-1], ())
            if r.qualname == class_name
        ]

    def is_defined(self, class_name):
        return bool(self._records(class_name))

    def methods(self, class_name, version=None):
        """Return ``{method name: MethodSpec}``, or None if the class isn't
        in Spyglass or has a base outside Spyglass and DataJoint.

        ``class_name`` may be a part, ``"Master.Part"``.
        """
        records = self._records(class_name)
        if len(records) > 1 and version is not None:
            records = [
                r for r in records if _index._version_from_path(r.file) == version
            ]
        methods = {}
        for rec in records:
            found = self._methods_of(rec)
            if found is None:
                return None
            for name, spec in found.items():
                if name in methods:
                    spec = _either_signature(methods[name], spec)
                methods[name] = spec
        return methods if records else None

    def _methods_of(self, rec):
        methods = {}
        for base in reversed(rec.bases):
            if base in _index.DATAJOINT_BASES or base == "object":
                continue
            base_rec = self._index.resolve_base(base)
            inherited = base_rec and self._methods_of(base_rec)
            if inherited is None:
                return None
            methods.update(inherited)
        methods.update((m.name, m) for m in rec.methods)
        return methods


def _warn_unresolved_class(class_name, usage, location, results):
    if class_name.split(".")[0] not in DOC_PLACEHOLDERS:
        results.warn(
            f"{location}: unresolved class '{class_name}' in {usage} — typo, "
            f"class lives outside $SPYGLASS_SRC, or add to DOC_PLACEHOLDERS "
            f"if intentional"
        )


def _classify_method_call(
    class_name, method_name, instance_call, registry, results, location,
    version=None, warn_on_unresolved_class=True, ok_detail=True,
):
    """Shared policy for "Class.method(...)" / "Class().method(...)" validation.

    Used by both check_methods (AST over code blocks) and
    check_evals_content (regex over evals.json prose) so skip-list
    handling, instance-vs-classmethod dispatch, and the unresolved-class
    warning stay in one place. Emits directly into `results` — returns
    None. Returns early (no emission) on any skip reason.

    `warn_on_unresolved_class` is False for the evals prose path outside
    inline-backtick spans (camelcase prose words like "Uses" would
    otherwise trigger false positives on `Uses .fetch()` constructs).
    `ok_detail` toggles the trailing "(instance call)" / "(class/static
    call)" suffix that check_methods wants but check_evals_content does
    not — the two call sites print slightly different success messages
    and preserving that was simpler than changing the message everywhere.
    """
    if method_name in DATAJOINT_METHODS or method_name.startswith("_"):
        return
    methods = registry.methods(class_name, version)
    if methods is None:
        if warn_on_unresolved_class and not registry.is_defined(class_name):
            _warn_unresolved_class(
                class_name, f"'{class_name}.{method_name}()'", location, results
            )
        return
    if method_name not in methods:
        results.fail(
            f"{location}: {class_name}.{method_name}() "
            f"NOT FOUND on {class_name}"
        )
        return
    info = methods[method_name]
    if (
        not instance_call
        and not info.is_classmethod
        and not info.is_staticmethod
    ):
        results.fail(
            f"{location}: {class_name}.{method_name}() is an "
            f"instance method — use {class_name}()."
            f"{method_name}(...)"
        )
        return
    if ok_detail:
        kind = "instance" if instance_call else "class/static"
        results.ok(
            f"{location}: {class_name}.{method_name}() valid ({kind} call)"
        )
    else:
        results.ok(f"{location}: {class_name}.{method_name}() valid")


def _iter_aliased_blocks(md_file):
    """Yield ``(block_start_line, tree, alias_map)`` for each Python block.

    The blocks of a page read as one session, so an import in one also holds
    in those below it.
    """
    alias_map = {}
    for block_start, tree in iter_python_blocks(md_file):
        alias_map = {**alias_map, **build_alias_map(tree)}
        yield block_start, tree, alias_map


class MethodCall(NamedTuple):
    """One `table.method(...)` call in a Python block."""

    md_file: Path
    location: str  # "page.md:line"
    version: str | None  # the pipeline version the page documents
    tree: ast.Module
    alias_map: dict
    node: ast.Call
    receiver: Receiver


def _iter_inline_code(md_file):
    """Yield ``(line, tree, {})`` for each code span that parses as Python.

    A span that starts with a wildcard (`*Group.create_group()`) is skipped.
    """
    prose = _strip_fenced_blocks(md_file.read_text())
    for m in _CODE_SPAN_PATTERN.finditer(prose):
        code = m[0].strip("`").strip()
        if code.startswith("*"):
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        yield prose[: m.start()].count("\n") + 1, tree, {}


def _iter_method_calls(inline=False):
    """Yield a ``MethodCall`` for each call in the skill's Python blocks whose
    receiver ``resolve_table`` can name.

    ``inline`` adds the calls quoted in running text. Leave them out of a check
    for misuse, since the text quotes a misuse to warn against it.
    """
    for md_file in collect_md_files():
        version = _version_from_markdown_file(md_file)
        blocks = list(_iter_aliased_blocks(md_file))
        if inline:
            blocks.extend(_iter_inline_code(md_file))
        for block_start, tree, alias_map in blocks:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(
                    node.func, ast.Attribute
                ):
                    continue
                receiver = resolve_table(
                    node.func.value, alias_map, tree, node.lineno
                )
                if receiver is not None:
                    line = block_start + node.func.lineno - 1
                    yield MethodCall(
                        md_file, f"{md_file.name}:{line}", version, tree,
                        alias_map, node, receiver,
                    )


def check_methods(src_root, results, registry=None):
    """Check that documented method calls reference real methods.

    AST-based. Handles aliased imports, module-qualified receivers, and
    multi-line calls — see iter_python_blocks / resolve_table. The
    actual method-resolution policy lives in _classify_method_call so
    check_evals_content can share it.
    """
    if registry is None:
        registry = _ClassRegistry(src_root)

    for call in _iter_method_calls(inline=True):
        _classify_method_call(
            call.receiver.class_name, call.node.func.attr,
            call.receiver.is_instance, registry, results, call.location,
            call.version,
        )


def check_kwargs(src_root, results, registry=None):
    """Check that documented keyword arguments exist in method signatures.

    AST-based; shares receiver resolution with check_methods. Uses
    node.keywords directly, so we don't have to re-scan argument text
    with a regex.
    """
    if registry is None:
        registry = _ClassRegistry(src_root)

    for call in _iter_method_calls(inline=True):
        node, location = call.node, call.location
        method_name = node.func.attr
        if method_name in DATAJOINT_METHODS or method_name.startswith("_"):
            continue
        class_name = call.receiver.class_name
        methods = registry.methods(class_name, call.version)
        if methods is None or method_name not in methods:
            continue  # method existence handled by check_methods

        method_info = methods[method_name]
        for kw in node.keywords:
            if kw.arg is None:  # **kwargs unpacking
                continue
            if kw.arg in method_info.params or method_info.has_kwargs:
                results.ok(
                    f"{location}: "
                    f"{class_name}.{method_name}({kw.arg}=) valid"
                )
            else:
                results.fail(
                    f"{location}: "
                    f"{class_name}.{method_name}() has no parameter "
                    f"'{kw.arg}' "
                    f"(has: {list(method_info.params)})"
                )


def _extract_arg_list(line, open_paren_idx):
    """Return the text between matched parens starting at open_paren_idx.

    Tracks nested parens/brackets. Returns None if the parens don't close
    within `line` (which for anti-pattern callers is the full block body,
    not a single physical line, so multi-line calls are handled).
    """
    if open_paren_idx >= len(line) or line[open_paren_idx] != "(":
        return None
    depth = 0
    for i in range(open_paren_idx, len(line)):
        ch = line[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return line[open_paren_idx + 1 : i]
    return None


def check_restriction_fields(src_root, results):
    """Warn when a dict restriction names a field, or a table, that doesn't exist.

    DataJoint ignores a dict key the table doesn't have, so
    `(Table & {"typo": x})` returns every row without an error. The same goes
    for `(PositionOutput & {"nwb_file_name": f})`: a merge master has only
    `merge_id` and `source`. A line that shows such a mistake on purpose is
    marked with ❌ and left alone.

    Covers each `table & {...}` whose table resolve_table can name. Warns
    rather than fails, because the field list comes from parsing the
    definitions.
    """
    idx = _index.scan(src_root)
    for md_file in collect_md_files():
        # `results`: this check also reports the page's marker problems.
        file_version = _version_from_markdown_file(md_file, results=results)
        lines = md_file.read_text().split("\n")
        for block_start, tree, alias_map in _iter_aliased_blocks(md_file):
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.BitAnd)
                    and isinstance(node.right, ast.Dict)
                ):
                    continue
                line_num = block_start + node.lineno - 1
                table = resolve_table(node.left, alias_map, tree, node.lineno)
                if table is None or "❌" in lines[line_num - 1]:
                    continue
                canonical = table.class_name
                location = f"{md_file.name}:{line_num}"
                fields = idx.fields_for(canonical, file_version)
                if fields is None:
                    # The class is unknown, exists in several versions, or not
                    # in the one the page documents.
                    ambiguous, reason = idx.find_ambiguous_in_chain(
                        canonical, file_version,
                    )
                    if ambiguous is not None:
                        results.warn(
                            _ambiguity_warning_text(
                                f"({canonical} & {{...}})",
                                ambiguous, canonical, reason,
                                md_file.name, file_version, location,
                            )
                        )
                    elif not idx.schema_records(canonical):
                        _warn_unresolved_class(
                            canonical, f"({canonical} & {{...}})", location, results
                        )
                    continue
                for key_node in node.right.keys:
                    if not isinstance(key_node, ast.Constant):
                        continue
                    if not isinstance(key_node.value, str):
                        continue
                    key = key_node.value
                    if key not in fields:
                        # Show up to a dozen known fields for context
                        sample = sorted(fields)[:12]
                        hint = ", ".join(sample)
                        if len(fields) > len(sample):
                            hint += ", ..."
                        near = _singular_plural_near_miss(key, fields)
                        suggestion = (
                            f" (did you mean '{near}'?)" if near else ""
                        )
                        results.warn(
                            f"{location}: "
                            f"({canonical} & {{\"{key}\": ...}}): "
                            f"field '{key}' not found in schema"
                            f"{suggestion} (known: {hint})"
                        )


# Methods whose first positional arg is an insert-shaped dict (or list of
# dicts). For `populate`, the dict is a restriction — same key-shape check.
# `insert_selection` is a Spyglass convention that mirrors insert1 semantics.
_INSERT_SHAPED_METHODS = frozenset({
    "insert1", "insert", "populate", "insert_selection",
})


# Suffix pairs whose singular/plural collision is the most frequent typo
# class observed in audit rounds (e.g. `position_info_param_name` vs
# `position_info_params_name`, `trodes_pos_param_name` vs
# `trodes_pos_params_name`). Narrow allowlist on purpose: fuzzy matching
# across every word in every file would generate noise.
_SINGULAR_PLURAL_SUFFIXES = (
    ("_param_name", "_params_name"),
    ("_param_id", "_params_id"),
)


def _singular_plural_near_miss(key: str, fields: set) -> str | None:
    """If ``key`` is a singular/plural near-miss of a field in ``fields``,
    return the schema-correct spelling. Else None.

    Examples (when the schema contains ``trodes_pos_params_name``):
      ``trodes_pos_param_name``  → ``trodes_pos_params_name``
      ``trodes_pos_params_name`` → None (already correct)
    """
    for sing, plur in _SINGULAR_PLURAL_SUFFIXES:
        if key.endswith(sing):
            candidate = key[:-len(sing)] + plur
            if candidate in fields:
                return candidate
        if key.endswith(plur):
            candidate = key[:-len(plur)] + sing
            if candidate in fields:
                return candidate
    return None


def _changes_after_assignment(name, tree):
    """True if ``name`` can hold something other than its last ``= {...}``.

    That is the case when it is also a loop target or a function parameter,
    or is changed in place.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.comprehension)):
            if any(isinstance(t, ast.Name) and t.id == name for t in ast.walk(node.target)):
                return True
        elif isinstance(node, ast.arg):
            if node.arg == name:
                return True
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                return True
        elif isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == name
                and node.attr in ("pop", "popitem", "update", "setdefault", "clear")
            ):
                return True
        elif isinstance(node, ast.Subscript):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == name
                and isinstance(node.ctx, (ast.Store, ast.Del))
            ):
                return True
    return False


def _spread_keys(dict_node, tree, before_line, alias_map, idx, version):
    """Field names carried by the ``**`` spreads in ``dict_node``.

    Returns None when any spread can't be followed. Only the literal shapes
    the skill's examples use are followed: ``x = {...}`` and
    ``x = [wrapper(]Table.insert_selection({...})[)]``, whose result is the
    inserted row, so it carries the row's keys plus the table's own PK.
    """
    keys = set()
    for key, value in zip(dict_node.keys, dict_node.values):
        if key is not None:
            continue
        if isinstance(value, ast.Dict):
            source, returned_by = value, None
        elif isinstance(value, ast.Name):
            assigned = _last_assigned(value.id, tree, before_line)
            if assigned is None:
                return None
            source, returned_by = assigned.value, None
            # Unwrap a one-argument helper such as `_one(...)`.
            if (
                isinstance(source, ast.Call)
                and isinstance(source.func, ast.Name)
                and len(source.args) == 1
            ):
                source = source.args[0]
            if (
                isinstance(source, ast.Call)
                and isinstance(source.func, ast.Attribute)
                and source.func.attr == "insert_selection"
                and source.args
            ):
                table = resolve_table(
                    source.func.value, alias_map, tree, source.lineno
                )
                if table is None:
                    return None
                returned_by, before = table.class_name, source.lineno
                source = source.args[0]
                if isinstance(source, ast.Name):
                    source = ast.Dict(keys=[None], values=[source])
            else:
                before = before_line
        else:
            return None
        if not isinstance(source, ast.Dict):
            return None
        for k in source.keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.add(k.value)
        if any(k is None for k in source.keys):
            nested = _spread_keys(
                source, tree,
                before if isinstance(value, ast.Name) else before_line,
                alias_map, idx, version,
            )
            if nested is None:
                return None
            keys |= nested
        if returned_by is not None:
            pk = idx.pk_fields_for(returned_by, version)
            if pk is None:
                return None
            keys |= pk
    return keys


# Fields that identify a session. A merge-table filter on one of these is
# meant to cover every source, unlike a filter on a pipeline-specific field.
_SESSION_FIELDS = frozenset({"nwb_file_name", "subject_id", "interval_list_name"})


def check_merge_session_filters(src_root, results):
    """Warn when a session filter silently skips some merge-table sources.

    ``Master.merge_restrict({...})`` and ``merge_get_part({...})`` drop any
    part whose heading lacks one of the keys, with no error. The v1 parts of
    ``SpikeSortingOutput`` and ``LinearizedPositionOutput`` carry only their
    source table's own primary key, so ``nwb_file_name`` never reaches them.
    """
    idx = _index.scan(src_root)
    for call in _iter_method_calls():
        node, master = call.node, call.receiver.class_name
        if (
            node.func.attr not in ("merge_restrict", "merge_get_part")
            or master not in MERGE_MASTERS
        ):
            continue
        args = node.args[:1] + [
            k.value for k in node.keywords if k.arg == "restriction"
        ]
        if not args:
            continue
        if isinstance(args[0], ast.Name):
            keys = _spread_keys(
                ast.Dict(keys=[None], values=[args[0]]),
                call.tree, node.lineno, call.alias_map, idx, None,
            ) or set()
        elif isinstance(args[0], ast.Dict):
            keys = {
                k.value for k in args[0].keys if isinstance(k, ast.Constant)
            }
        else:
            continue
        if keys - _SESSION_FIELDS:
            continue  # narrowed to one pipeline on purpose
        fields = keys
        skipped = []
        for rec in idx.schema_records(master):
            for part in (p.rsplit(".", 1)[-1] for p in rec.parts):
                part_fields = idx.fields_for(f"{master}.{part}")
                if part_fields is not None and fields - part_fields:
                    skipped.append(part)
        if fields and skipped:
            results.warn(
                f"{call.location}: {master}.{node.func.attr}({sorted(fields)}) silently "
                f"skips {sorted(skipped)}, which lack those fields — "
                f"resolve through the source pipeline instead"
            )


def check_insert_key_shape(src_root, results):
    """Warn when `Class.insert1/insert/populate/insert_selection({...})`
    uses dict keys that don't exist in the table's schema (after projections).

    Would have caught the Apr 21 `linearization_pipeline.md` bug:
    `LinearizationSelection.insert1({"merge_id": ..., "interval_list_name": ...})`
    used the un-projected parent field `merge_id` (real name: `pos_merge_id`)
    and an extraneous `interval_list_name` field that isn't in the schema.

    `**name` spreads, and a bare variable passed as the row, are followed
    back to the dict or `insert_selection(...)` result assigned to that name
    earlier in the block: plain inserts reject extra fields, so spreading one
    selection's key into the next is a runtime `KeyError`.

    Fail-open: if the class isn't discoverable, any transitive parent can't
    be resolved, or a spread can't be followed, the whole call is skipped
    rather than emit a false positive. Warning (not failure) because the
    parser is approximate — see resolve_insert_fields for the projection
    semantics we apply.
    """
    idx = _index.scan(src_root)
    for call in _iter_method_calls():
        md_file, location, node = call.md_file, call.location, call.node
        method_name, class_name = node.func.attr, call.receiver.class_name
        if method_name not in _INSERT_SHAPED_METHODS or not node.args:
            continue
        if any(
            k.arg == "ignore_extra_fields"
            and not (isinstance(k.value, ast.Constant) and k.value.value is False)
            for k in node.keywords
        ):
            continue
        file_version = call.version
        valid_fields = idx.insert_fields_for(class_name, file_version)
        if valid_fields is None:
            ambiguous, reason = idx.find_ambiguous_in_chain(
                class_name, file_version,
            )
            if ambiguous is not None:
                results.warn(
                    _ambiguity_warning_text(
                        f"{class_name}.{method_name}({{...}})",
                        ambiguous, class_name, reason,
                        md_file.name, file_version, location,
                    )
                )
            continue  # unknown class or ambiguous → fail-open

        first_arg = node.args[0]
        if isinstance(first_arg, ast.Dict):
            dicts = [first_arg]
        elif isinstance(first_arg, ast.List):
            dicts = [
                elt for elt in first_arg.elts
                if isinstance(elt, ast.Dict)
            ]
        elif (
            isinstance(first_arg, ast.Name) and method_name != "populate"
        ):
            # `populate(key)` is a restriction: extra fields are
            # ignored there, so only real inserts are followed.
            dicts = [
                ast.Dict(keys=[None], values=[first_arg])
            ]
        else:
            continue  # query / tuple — can't verify

        for d in dicts:
            # `**spread` — ast records None as the key.
            if any(k is None for k in d.keys):
                spread_keys = _spread_keys(
                    d, call.tree, node.lineno, call.alias_map, idx,
                    file_version,
                )
                if spread_keys is None or method_name == "populate":
                    continue
                extra = sorted(spread_keys - valid_fields)
                if extra:
                    results.warn(
                        f"{location}: {class_name}.{method_name}(...): "
                        f"spread or variable carries {extra}, not in "
                        f"schema (known: {sorted(valid_fields)[:12]}). "
                        f"The insert raises KeyError; pass only this "
                        f"table's fields."
                    )
                    continue
            string_keys = {
                k.value
                for k in d.keys
                if isinstance(k, ast.Constant)
                and isinstance(k.value, str)
            }
            for key_node in d.keys:
                if not isinstance(key_node, ast.Constant):
                    continue
                if not isinstance(key_node.value, str):
                    continue
                key = key_node.value
                if key in valid_fields:
                    continue
                sample = sorted(valid_fields)[:12]
                hint = ", ".join(sample)
                if len(valid_fields) > len(sample):
                    hint += ", ..."
                near = _singular_plural_near_miss(key, valid_fields)
                suggestion = (
                    f" (did you mean '{near}'?)" if near else ""
                )
                results.warn(
                    f"{location}: "
                    f"{class_name}.{method_name}({{\"{key}\": ...}}): "
                    f"key '{key}' not in schema"
                    f"{suggestion} (known: {hint})"
                )

            # Partial-PK populate guard. If `Class.populate({...})`
            # passes only a subset of the table's PK fields, the
            # populate runs over every value of the missing PK
            # fields — usually NOT the intended scope (a re-run
            # for a single downstream analysis should pin every
            # PK field). Only run when every provided key is a
            # known field; otherwise the unknown-key warning
            # above is the more actionable signal.
            if (
                method_name == "populate"
                and string_keys
                and string_keys.issubset(valid_fields)
            ):
                pk_fields = idx.pk_fields_for(
                    class_name, file_version,
                )
                if pk_fields is not None:
                    missing_pk = pk_fields - string_keys
                    if missing_pk and string_keys & pk_fields:
                        results.warn(
                            f"{location}: "
                            f"{class_name}.populate({{...}}): "
                            f"partial PK — restriction is missing "
                            f"{sorted(missing_pk)}; populate will "
                            f"run over every combination of those "
                            f"fields (PK is {sorted(pk_fields)}). "
                            f"Include the missing PK fields if you "
                            f"meant to scope this to one row."
                        )


# Pattern for `_Merge` imports so we can confirm the alias resolves before
# scanning for subclasses. If upstream drops the alias entirely the grep
# returns nothing and the subsequent mismatch is the correct failure shape.
_MERGE_ALIAS_ASSIGN_RE = re.compile(r"^_Merge\s*=\s*Merge\b", re.M)


def _discover_merge_masters_in_source(src_root):
    """Return the set of class names that inherit `_Merge` in Spyglass source."""
    return {
        rec.name
        for records in _index.scan(src_root).values()
        for rec in records
        if _index.MERGE_BASE_NAMES.intersection(rec.bases)
    }


def _parse_merge_registry_from_markdown():
    """Extract the claimed merge-master set and the NOT-a-merge set from
    merge_methods.md. Returns (claimed_merges, claimed_non_merges,
    notmerge_marker_found) — the third element lets the caller
    distinguish "marker present, no entries found" (returns `set()`)
    from "marker missing entirely" (the NOT-a-merge subcheck can't run).

    The registry table is recognized by the `## Is this a merge table?`
    heading and is parsed row-by-row; each row's first backticked token
    is the class name. The NOT-a-merge list is parsed from the bullet
    list that follows (`- `... `ClassName` ...`); every backticked
    CamelCase identifier in those bullets counts. The bolded marker
    `**Common lookalikes that are NOT merge tables` is load-bearing —
    if it moves or is renamed the parser signals `marker_found=False`
    so check_merge_registry can fail loudly rather than silently skip.
    """
    merge_md = REFERENCES_DIR / "merge_methods.md"
    if not merge_md.exists():
        return set(), set(), False
    text = merge_md.read_text()

    # Slice to the registry section (through the next H2).
    match = re.search(
        r"##\s+Is this a merge table\?(.*?)(?=\n##\s)",
        text,
        flags=re.DOTALL,
    )
    if not match:
        return set(), set(), False
    section = match.group(1)

    # Split at the NOT-a-merge marker. If the marker isn't in `section`,
    # `split` has length 1 — we preserve that signal via `marker_found`
    # so the caller can fail loudly rather than silently skip check (3).
    split = re.split(r"\*\*Common lookalikes that are NOT merge tables", section)
    marker_found = len(split) > 1
    registry_half = split[0]
    notmerge_half = split[1] if marker_found else ""

    # Registry table rows: `| \`ClassName\` (...) | ...`. Capture the first
    # backticked token per row; skip the header + divider rows by requiring
    # the token start with an uppercase letter and match a bare identifier.
    claimed_merges = set()
    for line in registry_half.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        tokens = re.findall(r"`([A-Z]\w+)`", line)
        if tokens:
            claimed_merges.add(tokens[0])

    # NOT-a-merge bullets: every backticked CamelCase identifier counts.
    claimed_non_merges = set()
    for tok in re.findall(r"`([A-Z]\w+)`", notmerge_half):
        claimed_non_merges.add(tok)

    return claimed_merges, claimed_non_merges, marker_found


def check_merge_registry(src_root, results):
    """Cross-check the merge-table registry three ways.

    1. MERGE_MASTERS tuple ↔ Spyglass source: every listed class must
       inherit `_Merge` upstream; every `_Merge` subclass upstream must be
       in MERGE_MASTERS. Catches renames, deletions, and new merge masters
       added upstream that the skill hasn't picked up yet.

    2. MERGE_MASTERS tuple ↔ merge_methods.md registry table: the two must
       agree. Catches editing one without the other.

    3. merge_methods.md NOT-a-merge list ↔ source: none of those classes
       may actually inherit `_Merge`. Catches the inverse misclassification
       (skill says X isn't a merge, but upstream made it one).

    The `_Merge` alias itself is checked — if it disappears from
    dj_merge_tables.py the subsequent scan returns empty and every
    comparison fails. That's the right shape: the skill's whole mental
    model depends on the alias, so its loss should fail noisily.
    """
    # Sanity: `_Merge = Merge` alias still present in Spyglass?
    alias_file = src_root / "spyglass/utils/dj_merge_tables.py"
    if not alias_file.exists():
        results.fail(
            "merge-registry: dj_merge_tables.py missing — "
            "check_merge_registry cannot run"
        )
        return
    alias_text = alias_file.read_text()
    if not _MERGE_ALIAS_ASSIGN_RE.search(alias_text):
        results.warn(
            "merge-registry: `_Merge = Merge` alias not found in "
            "dj_merge_tables.py — subsequent subclass scan uses the "
            "alias name and may under-count"
        )

    source_merges = _discover_merge_masters_in_source(src_root)
    tuple_merges = set(MERGE_MASTERS)

    # (1) tuple ↔ source
    missing_in_source = tuple_merges - source_merges
    for name in sorted(missing_in_source):
        results.fail(
            f"merge-registry: MERGE_MASTERS lists `{name}` but no "
            f"`class {name}(_Merge, ...)` in Spyglass source — renamed, "
            f"removed, or reclassified upstream"
        )
    extra_in_source = source_merges - tuple_merges
    for name in sorted(extra_in_source):
        results.fail(
            f"merge-registry: `class {name}(_Merge, ...)` exists in "
            f"Spyglass source but is not in MERGE_MASTERS — new merge "
            f"master upstream; update validate_skill.py MERGE_MASTERS "
            f"and merge_methods.md § Is this a merge table?"
        )
    if not missing_in_source and not extra_in_source:
        results.ok(
            f"merge-registry: {len(tuple_merges)} merge masters in "
            f"MERGE_MASTERS match Spyglass source"
        )

    # (2) tuple ↔ merge_methods.md registry table
    (
        claimed_merges,
        claimed_non_merges,
        notmerge_marker_found,
    ) = _parse_merge_registry_from_markdown()
    if not claimed_merges:
        results.fail(
            "merge-registry: could not parse `## Is this a merge table?` "
            "section from merge_methods.md — section renamed or table "
            "format changed"
        )
    else:
        tuple_not_in_md = tuple_merges - claimed_merges
        for name in sorted(tuple_not_in_md):
            results.fail(
                f"merge-registry: `{name}` is in MERGE_MASTERS but missing "
                f"from merge_methods.md registry table"
            )
        md_not_in_tuple = claimed_merges - tuple_merges
        for name in sorted(md_not_in_tuple):
            results.fail(
                f"merge-registry: `{name}` is claimed as a merge master "
                f"in merge_methods.md but not in MERGE_MASTERS"
            )
        if not tuple_not_in_md and not md_not_in_tuple:
            results.ok(
                "merge-registry: merge_methods.md registry table "
                "matches MERGE_MASTERS"
            )

    # (3) NOT-a-merge list ↔ source
    if not notmerge_marker_found:
        results.fail(
            "merge-registry: `**Common lookalikes that are NOT merge "
            "tables` marker missing from merge_methods.md — "
            "check (3) cannot run. Restore the bold marker or update "
            "_parse_merge_registry_from_markdown to use the new shape."
        )
    else:
        for name in sorted(claimed_non_merges):
            if name in source_merges:
                results.fail(
                    f"merge-registry: merge_methods.md lists `{name}` as "
                    f"NOT a merge, but upstream `class {name}(_Merge, "
                    f"...)` exists — skill contradicts source"
                )
        if claimed_non_merges and not (claimed_non_merges & source_merges):
            results.ok(
                f"merge-registry: {len(claimed_non_merges)} NOT-a-merge "
                f"entries confirmed as non-_Merge in source"
            )


def check_prose_assertions(results: ValidationResult):
    """Check a small set of high-risk prose claims for drift.

    These are assertions whose wording matters for LLM correctness but lives
    outside code blocks. Each rule pairs a required statement with an ID so
    reviewers can add/remove rules without hunting for magic strings.

    The `needle` field accepts either a single string (pass if that
    substring is present, case-insensitive) or a list of strings (pass if
    ANY alternative is present). Grouped alternatives let a rule survive
    benign rewording — e.g. the "destructive confirmation" rule can accept
    either "explicit confirmation" or "user confirmation" without
    needing the skill to pick one phrasing forever.
    """
    # (file, rule_id, description, needle: str | list[str])
    # needle is case-insensitive. Use a list when equivalent phrasings
    # should all pass — the rule fires if NONE of the alternatives match.
    required_claims = [
        (
            "SKILL.md", "destructive-list",
            "SKILL.md fences merge-table delete helpers",
            "merge_delete",
        ),
        (
            "SKILL.md", "destructive-confirmation",
            "SKILL.md requires explicit confirmation for destructive ops",
            # Grouped alternatives — any of these wordings satisfies the rule
            ["explicit confirmation", "user confirmation",
             "user confirms", "get user confirmation"],
        ),
        (
            "SKILL.md", "schema-verify",
            "SKILL.md tells LLM to verify schema before querying",
            "table.describe()",
        ),
        (
            "SKILL.md", "pip-install-path",
            "SKILL.md tells pip users how to locate installed source",
            "os.path.dirname(spyglass.__file__)",
        ),
        (
            "references/ingestion.md", "filename-convention",
            "ingestion.md distinguishes raw filename vs copy with trailing _",
            "get_nwb_copy_filename",
        ),
        (
            "references/ingestion.md", "skip-duplicates-warning",
            "ingestion.md warns skip_duplicates=True is not for raw data",
            "appropriate for raw data",
        ),
        (
            "SKILL.md", "authoring-stage",
            "SKILL.md's stage classifier includes pipeline authoring",
            "pipeline authoring",
        ),
        (
            "SKILL.md", "authoring-reference-link",
            "SKILL.md links to custom_pipeline_authoring reference",
            "custom_pipeline_authoring.md",
        ),
        (
            "references/custom_pipeline_authoring.md", "authoring-mixin-rule",
            "authoring ref states SpyglassMixin must be first in inheritance",
            "spyglassmixin",
        ),
        (
            "references/custom_pipeline_authoring.md",
            "authoring-analysisnwbfile",
            "authoring ref teaches AnalysisNwbfile storage pattern",
            "analysisnwbfile",
        ),
        (
            "references/custom_pipeline_authoring.md",
            "authoring-selection-separation",
            "authoring ref enforces params/selection/computed separation",
            "keep parameters, selection, and computed tables separate",
        ),
        (
            "references/custom_pipeline_authoring.md",
            "authoring-merge-guardrail",
            "authoring ref warns against merge tables for single-source pipelines",
            "single-source",
        ),
        (
            "references/custom_pipeline_authoring.md",
            "authoring-devdocs-links",
            "authoring ref links to all five ForDevelopers docs",
            "custompipelines.md",  # just check one; the others are tested below
        ),
    ]

    for rel_path, rule_id, description, needle in required_claims:
        md_file = SKILL_DIR / rel_path
        _evaluate_required_claim(md_file, rel_path, rule_id, description,
                                 needle, results)


def _evaluate_required_claim(
    md_file, rel_path, rule_id, description, needle, results
):
    """Evaluate one required-claim rule against a single file.

    Extracted from the loop body so tests can exercise the real
    alternative-matching logic without having to stage a whole mirror
    of SKILL_DIR. Pass any readable file path; mismatch between that
    file and rel_path is fine — rel_path is display-only here.
    """
    if not md_file.exists():
        results.fail(f"prose[{rule_id}]: file {rel_path} not found")
        return
    content = md_file.read_text().lower()
    alternatives = [needle] if isinstance(needle, str) else list(needle)
    if any(alt.lower() in content for alt in alternatives):
        results.ok(f"prose[{rule_id}]: {description}")
    else:
        shown = alternatives[0] if len(alternatives) == 1 else (
            " | ".join(f"'{a}'" for a in alternatives)
        )
        results.fail(
            f"prose[{rule_id}]: {rel_path} missing required claim "
            f"{shown} ({description})"
        )


def _strip_fenced_blocks(content):
    """Return `content` with all fenced blocks replaced by blank lines.

    Preserves line numbers so regex match offsets still correspond to the
    original file, but removes code examples from prose scans — otherwise
    a `# fixed in PR #1234` comment in an example would trigger prose
    checks that should only apply to narrative text.
    """
    lines = content.split("\n")
    for start, end, _info in _fence_spans(lines):
        for i in range(start, min(end + 1, len(lines))):
            lines[i] = ""
    return "\n".join(lines)


# Citations like "PR #1234" in prose. Banned because:
#   1. PR numbers are frozen in time; git history reorganizes across branches.
#   2. Prior audits in this skill twice got the direction of a PR wrong
#      (narrative said "bumped from X" when the PR actually pinned to X).
#   3. Current-state citations ("Spyglass currently pins X") stay accurate
#      without depending on the maintainer's memory of PR ordering.
PR_CITATION_PATTERN = re.compile(r"\bPR\s+#\d+\b")


def _prose_matches(pattern, results, skip_code=False):
    """Yield ``(location, text, match)`` for ``pattern`` in the markdown files
    and in the evals' expected_output and behavioral_checks.

    ``skip_code`` leaves out fenced blocks. Required and forbidden substrings
    are not prose.
    """
    for md_file in collect_md_files():
        text = md_file.read_text()
        if skip_code:
            text = _strip_fenced_blocks(text)
        for m in pattern.finditer(text):
            line_num = text[: m.start()].count("\n") + 1
            yield f"{md_file.name}:{line_num}", text, m
    for entry in _load_evals_for_check(results):
        parts = [entry.get("expected_output", "") or ""]
        parts.extend(entry.get("assertions", {}).get("behavioral_checks", []) or [])
        text = "\n\n".join(p for p in parts if isinstance(p, str))
        for m in pattern.finditer(text):
            yield f"evals.json[id={entry.get('id', '?')}]", text, m


def check_no_pr_citations(results: ValidationResult):
    """Warn on `PR #nnn` citations in reference prose.

    Code blocks are stripped before scanning so example comments don't
    trigger. SKILL.md and every reference .md are scanned.
    """
    for location, _text, m in _prose_matches(
        PR_CITATION_PATTERN, results, skip_code=True
    ):
        results.warn(
            f"{location}: avoid `{m.group(0)}` in prose — "
            f"cite current source state (e.g. 'current pyproject.toml pins "
            f"X, earlier releases pinned Y') rather than PR history; PR "
            f"numbers are frozen in time and prior audits twice reversed "
            f"the direction of a PR narrative"
        )


# Duplication detector: 5-line rolling window over stripped, non-import,
# non-blank lines. Catches the "bloat via accumulation" failure mode where
# similar examples leak into multiple references during per-PR review.
DUPLICATION_WINDOW_SIZE = 5


def _normalize_block_lines(body):
    """Return (norm_lines, phys_offsets) for a code block body.

    Drops blank lines and pure `from`/`import` statements (too commonly
    shared to meaningfully flag as duplication). `phys_offsets[i]` is the
    0-indexed offset of `norm_lines[i]` within the original block body so
    callers can map a window back to a physical line in the md file.
    """
    norm, offsets = [], []
    for idx, line in enumerate(body.split("\n")):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("import ", "from ")):
            continue
        norm.append(stripped)
        offsets.append(idx)
    return norm, offsets


def check_duplicated_blocks(results: ValidationResult):
    """Warn when a ≥5-line normalized code window appears in 2+ skill files.

    Uses the tuple of normalized lines as the dict key (not Python's
    randomized `hash()`) so false positives cannot arise from hash
    collisions. Within-file repetition is intentionally ignored — the
    failure mode is cross-file drift, not in-file redundancy.

    Overlapping windows that describe the same duplicated block emit a
    single warning: once we report a hit, the 5 normalized-line positions
    it covers in each file are marked visited, and later windows that
    overlap a visited position are skipped.
    """
    # {window_tuple: [(md_file_name, block_start, phys_offset, norm_idx), ...]}
    index = {}
    for md_file in collect_md_files():
        content = md_file.read_text()
        for block_start, lang, body in extract_fenced_blocks(content):
            if lang != "python":
                continue
            norm_lines, phys_offsets = _normalize_block_lines(body)
            if len(norm_lines) < DUPLICATION_WINDOW_SIZE:
                continue
            for i in range(len(norm_lines) - DUPLICATION_WINDOW_SIZE + 1):
                window = tuple(norm_lines[i : i + DUPLICATION_WINDOW_SIZE])
                phys_line = block_start + phys_offsets[i]
                index.setdefault(window, []).append(
                    (md_file.name, phys_line, i, norm_lines[i : i + 3])
                )

    reported_positions = set()  # (filename, norm_idx) — blocks overlap dedup
    any_dup = False
    for hits in index.values():
        # One entry per distinct file (first-seen wins; preserves ordering
        # from sorted collect_md_files()).
        seen_files = {}
        for name, phys_line, norm_idx, first3 in hits:
            if name not in seen_files:
                seen_files[name] = (phys_line, norm_idx, first3)
        if len(seen_files) < 2:
            continue

        # Skip if any file's hit overlaps an already-reported block.
        already = False
        for name, (_, norm_idx, _) in seen_files.items():
            for j in range(norm_idx, norm_idx + DUPLICATION_WINDOW_SIZE):
                if (name, j) in reported_positions:
                    already = True
                    break
            if already:
                break
        if already:
            continue

        for name, (_, norm_idx, _) in seen_files.items():
            for j in range(norm_idx, norm_idx + DUPLICATION_WINDOW_SIZE):
                reported_positions.add((name, j))

        items = sorted(seen_files.items())
        locations = " — ".join(
            f"{name}:{phys_line}" for name, (phys_line, _, _) in items
        )
        preview = " | ".join(items[0][1][2])
        results.warn(
            f"duplication: {locations}: 5+ line code block appears in "
            f"{len(items)} files; first lines: {preview!r}"
        )
        any_dup = True

    if not any_dup:
        results.ok("duplication: no cross-file code block duplication detected")


# Reference-file size budgets. These are soft caps — a reference that
# grows past them is usually carrying bloat or has earned a split.
#   >500 lines: warn (consider splitting; see runtime_debugging.md → the
#               populate_all_common_debugging.md precedent).
#   >700 lines: fail (hard cap — at this point the reference has stopped
#               being skim-able and the progressive-disclosure property
#               of the skill is degraded).
#   H2 subsection >150 lines: warn (a single subsection that large usually
#               duplicates content or should be its own reference).
# SKILL.md is word-capped separately by check_structure(); excluded here.
# Supplementary files under 80 lines are excluded — short intentionally.
REFERENCE_FILE_WARN_LINES = 500
REFERENCE_FILE_FAIL_LINES = 700
H2_SECTION_WARN_LINES = 150
FILE_EXEMPT_BELOW_LINES = 80


def check_section_budgets(results: ValidationResult):
    """Flag reference files or H2 subsections that exceed size budgets.

    Runs over every reference .md (not SKILL.md). Counts whole-file lines
    and per-H2-subsection lines. Emits warnings for soft-cap violations,
    failures for the hard cap.
    """
    for md_file in collect_md_files():
        if md_file.name == "SKILL.md":
            continue
        content = md_file.read_text()
        lines = content.splitlines()
        total = len(lines)
        if total < FILE_EXEMPT_BELOW_LINES:
            continue

        if total > REFERENCE_FILE_FAIL_LINES:
            results.fail(
                f"{md_file.name}: {total} lines exceeds hard cap of "
                f"{REFERENCE_FILE_FAIL_LINES} — split into focused references"
            )
        elif total > REFERENCE_FILE_WARN_LINES:
            results.warn(
                f"{md_file.name}: {total} lines exceeds soft cap of "
                f"{REFERENCE_FILE_WARN_LINES} — consider splitting"
            )
        else:
            results.ok(f"budget: {md_file.name} is {total} lines")

        # Per-H2-subsection line counts. A subsection spans from one `## `
        # heading to the next (or EOF).
        current_heading = None
        current_start = 0
        prose = _strip_fenced_blocks(content).split("\n")
        for i, line in enumerate(prose, start=1):
            if line.startswith("## "):
                if current_heading is not None:
                    span = i - current_start
                    if span > H2_SECTION_WARN_LINES:
                        results.warn(
                            f"{md_file.name}:{current_start}: section "
                            f"'{current_heading}' is {span} lines "
                            f"(warn > {H2_SECTION_WARN_LINES})"
                        )
                current_heading = line[3:].strip()
                current_start = i
        if current_heading is not None:
            span = total - current_start + 1
            if span > H2_SECTION_WARN_LINES:
                results.warn(
                    f"{md_file.name}:{current_start}: section "
                    f"'{current_heading}' is {span} lines "
                    f"(warn > {H2_SECTION_WARN_LINES})"
                )


# Small stopword set tuned for Spyglass skill link text. Deliberately
# conservative — better to skip a questionable link than emit noise.
_LINK_TEXT_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to",
    "for", "of", "with", "by", "from", "via", "as",
    "is", "are", "was", "were", "be", "been", "being",
    "see", "this", "that", "these", "those", "here", "there",
    "above", "below", "also", "just", "only", "not", "any", "all",
    "its", "their", "it", "using", "file", "page", "section",
    "md", "py", "ipynb",
})


def _extract_content_words(text):
    """Tokenize link text and drop stopwords, emphasis, and very short tokens.

    Splits on punctuation INCLUDING `.` so `workflows.md` yields two tokens
    (`workflows`, `md`) rather than one unmatchable whole-filename token.
    """
    cleaned = re.sub(r"[`*_]", " ", text.lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return [
        w for w in cleaned.split()
        if w and w not in _LINK_TEXT_STOPWORDS and len(w) > 2
    ]


def check_link_landing(results: ValidationResult):
    """Warn when a `[text](target.md)` link's substantive words don't appear
    in target.md.

    Catches pedagogical mismatches: a link that says 'see the cardinality
    discovery step' but points at a file that doesn't discuss cardinality
    anywhere. Independent of (and runs after) check_markdown_links, which
    only verifies the target exists and the anchor resolves.

    Heuristic, not strict: we only warn when *none* of the content words
    from link text appear in the target. External links, anchor-only
    links, and links whose text reduces to stopwords are skipped.
    """
    for md_file in collect_md_files():
        for line_num, raw_text, target in _internal_links(md_file):
            path_part = target.split("#", 1)[0] if "#" in target else target
            if not path_part:  # pure anchor link — skip
                continue

            target_file = md_file.parent / path_part
            if not target_file.exists() or target_file.suffix != ".md":
                continue  # broken link or non-markdown target; not our job

            # `[foo.md](foo.md)` names the file; it promises nothing to check.
            if raw_text.strip("`") == target_file.name:
                continue

            text_words = _extract_content_words(raw_text)
            if not text_words:
                continue  # text was all stopwords / too short — can't verify

            target_content = target_file.read_text().lower()
            if any(w in target_content for w in text_words):
                results.ok(f"link-landing: {md_file.name} -> {target}")
                continue

            shown = ", ".join(text_words[:5])
            results.warn(
                f"{md_file.name}:{line_num}: link '{raw_text}' → {target}: "
                f"none of [{shown}] appear in target; target may not cover "
                f"what the link text promises"
            )


# Broader citation pattern than PROSE_CITATION_PATTERN — matches both
# fully-qualified (`src/spyglass/foo.py:N`) and bare-filename (`foo.py:N`)
# cases, single lines or `:N-M` ranges. We explicitly skip comma-lists here;
# the existing check_citation_lines covers their bounds, and extending this
# content check to multi-span citations is pure overhead for the handful
# of cases in current prose that use them.
_CITATION_CONTENT_PATTERN = re.compile(
    r"(?P<path>(?:src/spyglass/[A-Za-z0-9_./-]+|[a-z_][a-z_0-9]*))\.py:"
    r"(?P<lines>\d+(?:\s*[-–]\s*\d+)?)"
)

# Backtick-quoted identifier: `Foo`, `foo_bar`, `Foo.bar`, `foo()`, `Foo.bar()`.
# Parens and dots tolerated; leading digit rejected to avoid matching numbers.
_BACKTICK_IDENT_PATTERN = re.compile(
    r"`([A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*(?:\(\))?)`"
)

# Identifiers we treat as too generic to meaningfully verify against a source
# line — matching `self` anywhere on a cited line proves nothing.
_GENERIC_IDENTIFIERS = frozenset({
    "self", "cls", "key", "data", "name", "params", "kwargs", "args",
    "result", "value", "table", "def", "class", "import", "from", "as",
    "True", "False", "None",
})


def _find_preceding_identifier(content, end_pos, window=120):
    """Return the most recent backtick-quoted identifier in the `window`
    characters before `end_pos`, or None if no usable identifier is present.

    Filters out .py filenames (which the citation itself contains) and the
    _GENERIC_IDENTIFIERS set. Returns the identifier with any trailing `()`
    stripped, since we match against source symbol names.
    """
    snippet = content[max(0, end_pos - window):end_pos]
    matches = list(_BACKTICK_IDENT_PATTERN.finditer(snippet))
    for m in reversed(matches):  # closest-to-citation wins
        ident = m.group(1).rstrip("()")
        if ident.endswith(".py") or ident in _GENERIC_IDENTIFIERS:
            continue
        if len(ident) < 4:  # 3-letter acronyms would match too broadly
            continue
        return ident
    return None


def _identifier_candidates(ident):
    """Yield identifier variants to search for. `Foo.bar` -> ['Foo.bar', 'bar']."""
    yield ident
    if "." in ident:
        yield ident.rsplit(".", 1)[-1]


def check_citation_content(src_root, results: ValidationResult):
    """Warn when a `file.py:N` prose citation's cited line range doesn't
    contain the identifier mentioned in the preceding backticks.

    Complement to check_citation_lines, which only verifies N is in range.
    This check verifies that line N (±8, to tolerate decorators, blank lines,
    and docstrings) *contains* the symbol the prose says is there.

    Heuristic. Skips citations without a backtick identifier in the 120
    preceding characters, bare-filename citations that resolve to multiple
    files (ambiguous), and generic identifiers like `self`/`cls`/`key`.
    """
    bare_to_path = {}
    for p in src_root.rglob("*.py"):
        bare_to_path.setdefault(p.name, []).append(p)

    for location, text, m in _prose_matches(_CITATION_CONTENT_PATTERN, results):
        path_s = m.group("path")
        lines_s = m.group("lines")

        if path_s.startswith("src/spyglass/"):
            target = src_root.parent / (path_s + ".py")
        else:
            candidates = bare_to_path.get(path_s + ".py", [])
            if len(candidates) != 1:
                continue  # ambiguous or missing
            target = candidates[0]

        if not target.exists():
            continue

        ident = _find_preceding_identifier(text, m.start())
        if not ident:
            continue  # no verifiable identifier in context

        # Parse endpoints (single int or `lo-hi`)
        endpoints = re.split(r"\s*[-–]\s*", lines_s, maxsplit=1)
        try:
            lo = int(endpoints[0])
            hi = int(endpoints[-1]) if len(endpoints) > 1 else lo
        except ValueError:
            continue

        try:
            all_lines = target.read_text().splitlines()
        except (OSError, UnicodeDecodeError):
            continue

        if _citation_matches_identifier(all_lines, lo, hi, ident):
            results.ok(
                f"cite-content: {location} "
                f"{path_s}.py:{lines_s} matches `{ident}`"
            )
        else:
            results.warn(
                f"{location}: citation "
                f"'{path_s}.py:{lines_s}' does not contain `{ident}` "
                f"within ±8 lines or inside the enclosing def/class — "
                f"citation may be stale"
            )


def _citation_matches_identifier(all_lines, lo, hi, ident):
    """Return True if `ident` is plausibly represented at cited line range.

    Two acceptance rules (either suffices):
      (a) Literal substring match within ±8 lines of the cited range.
          Covers direct citations like `merge_delete_parent at :468`.
      (b) The cited line sits INSIDE a `def <ident>(...)` or
          `class <ident>:` block that starts within 60 lines above `lo`.
          Covers citations that point into a function body — e.g. a cite
          of :499 where the enclosing `def merge_delete_parent` is at :468.

    Rule (b) uses indentation to detect the block boundary: we scan upward
    for a `def`/`class` line at indent <= the cited line's indent, and
    accept if that definition's name matches any identifier candidate.
    """
    # Rule (a): direct ±8 substring match.
    start_idx = max(0, lo - 1 - 8)
    end_idx = min(len(all_lines), hi + 8)
    window_text = "\n".join(all_lines[start_idx:end_idx])
    for candidate in _identifier_candidates(ident):
        if candidate in window_text:
            return True

    # Rule (b): walk up the nesting stack. Cited line sits inside zero or
    # more enclosing def/class scopes. We accept if ANY enclosing scope's
    # declared name matches. Scan upward tracking a falling indent cap:
    # a def/class at indent < cap is an outer enclosing scope; its indent
    # becomes the new cap (nested inner defs are skipped as `>= cap`).
    # `lo` is 1-indexed; all_lines is 0-indexed.
    if lo <= 0 or lo > len(all_lines):
        return False
    cited_line = all_lines[lo - 1]
    indent_cap = len(cited_line) - len(cited_line.lstrip()) + 1
    # Bound upward scan to ~120 lines — enough to cover a class wrapping
    # a long method, but small enough to avoid false matches from
    # unrelated defs earlier in the file.
    scan_start = max(0, lo - 1 - 120)
    for idx in range(lo - 2, scan_start - 1, -1):
        line = all_lines[idx]
        stripped = line.lstrip()
        if not stripped.startswith(("def ", "class ", "async def ")):
            continue
        indent = len(line) - len(stripped)
        if indent >= indent_cap:
            continue  # nested inner scope we've already exited
        rest = stripped
        if rest.startswith("async def "):
            rest = rest[len("async def "):]
        elif rest.startswith("def "):
            rest = rest[len("def "):]
        elif rest.startswith("class "):
            rest = rest[len("class "):]
        decl_match = re.match(r"[A-Za-z_][A-Za-z_0-9]*", rest)
        if decl_match:
            decl_name = decl_match.group(0)
            for candidate in _identifier_candidates(ident):
                if decl_name == candidate:
                    return True
        indent_cap = indent
        if indent == 0:
            break  # hit top level; no further enclosing scope exists
    return False


def check_python_syntax(results: ValidationResult):
    """Parse every ```python fenced block with ast.parse().

    Catches syntax drift (unclosed brackets, broken f-strings, bad indentation)
    before the model can learn from the mistake. Unlabeled fences are skipped
    because they may be shell, JSON, or output — only ```python means "this
    is runnable example code." A block that is never closed fails too: it
    swallows the rest of the page.
    """
    for md_file in collect_md_files():
        content = md_file.read_text()
        lines = content.split("\n")
        for start, end, _info in _fence_spans(lines):
            if end == len(lines):
                results.fail(
                    f"{md_file.name}:{start + 1}: code block is never closed"
                )
        for block_start, lang, body in extract_fenced_blocks(content):
            if lang != "python":
                continue
            location = f"{md_file.name}:{block_start}"
            try:
                ast.parse(body)
                results.ok(f"syntax: {location} parses as Python")
            except SyntaxError as e:
                # e.lineno is within the block — offset to the file line
                file_line = block_start + (e.lineno - 1 if e.lineno else 0)
                results.fail(
                    f"{md_file.name}:{file_line}: python block has "
                    f"SyntaxError: {e.msg}"
                )


# Paths matching these prefixes in prose are expected to exist under the
# spyglass repo root. Ordering matters only for display.
PROSE_PATH_PREFIXES = (
    "src/spyglass/",
    "docs/src/",
    "notebooks/py_scripts/",
    "scripts/",
)
PROSE_PATH_PATTERN = re.compile(
    r"(?:`|\(|\s|^)(?P<p>(?:"
    + "|".join(re.escape(p) for p in PROSE_PATH_PREFIXES)
    + r")[A-Za-z0-9_./*-]+)"
)


def check_prose_paths(src_root, results: ValidationResult):
    """Verify that repo paths mentioned in prose actually exist.

    LLMs treat prose paths as authoritative. A stale `src/spyglass/foo/` from
    an old refactor is more dangerous than a stale code snippet because it
    looks like a pointer to truth. We check paths under the spyglass repo
    root (one level above --spyglass-src).
    """
    seen = set()
    repo_root = src_root.parent
    for location, _text, m in _prose_matches(PROSE_PATH_PATTERN, results):
        raw = m.group("p")
        path = raw.rstrip(".,:;)")
        key = (location, path)
        if key in seen:
            continue
        seen.add(key)
        if "*" in path:
            continue
        # `scripts/` names the skill's own scripts or Spyglass's.
        if (repo_root / path).exists() or (SKILL_DIR / path).exists():
            results.ok(f"path: {location} -> {path} exists")
        else:
            results.fail(
                f"{location}: referenced path '{path}' does not "
                f"exist under {repo_root}"
            )


# Notebook filename pattern: `NN_Word_Word.py`. The prefix number and
# PascalCase-ish tail distinguishes canonical-workflow notebook names from
# arbitrary .py/.ipynb identifiers in prose. Match both suffixes because
# .ipynb is the tutorial users run and .py is the py_scripts/ mirror.
NOTEBOOK_NAME_PATTERN = re.compile(
    r"\b(\d{2}_[A-Za-z][A-Za-z_0-9]*\.(?:py|ipynb))\b"
)


# `src/spyglass/path.py:123`, `:123, 456`, `:90-150`, or mixed `:1-5, 10, 20-30`.
PROSE_CITATION_PATTERN = re.compile(
    r"(?P<path>src/spyglass/[A-Za-z0-9_./-]+\.py):"
    r"(?P<lines>\d+(?:\s*[-,]\s*\d+)*)"
)


def _parse_cited_lines(expr):
    """Expand a citation line-expression into a list of line numbers.

    Accepts comma-separated integers and dash-ranges, in any combination:
      "499"         -> [499]
      "499, 505"    -> [499, 505]
      "88-108"      -> [88, 108]   (both endpoints; bounds-only check)
      "1-5, 10, 20" -> [1, 5, 10, 20]

    We deliberately list only the two range endpoints rather than every
    line in between — upper-bound rot is the failure we care about, and
    exhaustive enumeration would dominate the pass count.
    """
    out = []
    for part in expr.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            out.append(int(lo.strip()))
            out.append(int(hi.strip()))
        else:
            out.append(int(part))
    return out


def check_citation_lines(src_root, results: ValidationResult):
    """Verify that `file.py:N[, M][, A-B]` citations in prose point at real lines.

    Catches stale citations after refactors: if the skill says
    `dj_merge_tables.py:499, 505` but the file has been truncated or
    rewritten, the citations no longer land on relevant code. Supports
    comma lists and dash ranges — for ranges, both endpoints are checked
    (the classic failure mode is an upper bound that rotted past EOF).
    Semantic accuracy (does line N contain the claimed symbol) is still
    out of scope; bounds only.
    """
    for location, _text, m in _prose_matches(PROSE_CITATION_PATTERN, results):
        path = m.group("path")
        lines_str = m.group("lines")
        target = src_root.parent / path
        if not target.exists():
            continue  # check_prose_paths / check_eval_prose_paths handles missing files
        try:
            line_count = len(target.read_text().splitlines())
        except (OSError, UnicodeDecodeError):
            continue
        cited = _parse_cited_lines(lines_str)
        out_of_range = [n for n in cited if n < 1 or n > line_count]
        if out_of_range:
            results.fail(
                f"{location}: citation '{path}:{lines_str}' — "
                f"line(s) {out_of_range} out of range "
                f"(file has {line_count} lines)"
            )
        else:
            results.ok(
                f"{location}: citation '{path}:{lines_str}' in range"
            )


# Pattern matches `ClassName.method(` or `ClassName().method(` appearing in
# eval prose (expected_output, behavioral_checks, required_substrings).
# The leading \b and uppercase requirement on class_name avoid matching
# lowercase variable refs like `rel.fetch()` in a discovery-step example.
_EVAL_METHOD_CALL_PATTERN = re.compile(
    r"\b([A-Z]\w+)(\(\))?\.(\w+)\("
)


def _load_evals_for_check(results, fail_on_parse=False):
    """Load the eval suite for per-eval checks. Returns the list of eval
    entries (or [] if the file is absent / unparseable).

    `check_evals_content` is the canonical parse-error reporter — it runs
    first with `fail_on_parse=True` so any JSON error is surfaced once.
    The hygiene check runs later and silently skips on a
    parse failure to avoid double-reporting the same error.
    """
    evals_path = EVALS_DIR / "evals.json"
    if not evals_path.exists():
        return []
    try:
        data = json.loads(evals_path.read_text())
    except json.JSONDecodeError as e:
        if fail_on_parse:
            results.fail(f"evals.json: JSON parse error: {e}")
        return []
    return data.get("evals", []) or []


def _looks_code_like(s: str, registry=None) -> bool:
    """True if a required_substring is a code-shaped token (class/method/path/
    flag/kwarg/CLI-flag/dict-key) rather than a bare English word/phrase.

    The substring-hygiene rule (evals/README.md §Common faults) warns
    about bare words ("restart" matches "no need to restart") and
    phrasing-locked bigrams ("recommend v1" fails on "use v1"). This
    helper is the conservative exempt side — anything with code-looking
    punctuation, digits, internal caps, or a known Spyglass class name
    is unlikely to be bare, so the hygiene check skips it.

    Bare-word examples (_looks_code_like returns False — the check will
    warn): `Manual`, `legacy`, `noise`, `Raw`, `derivative`, `restart`,
    `kernel`.
    Code-looking examples (returns True — skipped): `Manual table`
    (has space), `SpikeSorting.populate` (dotted), `raise_err=True`
    (has `=`), `target_sampling_rate` (underscored), `LFPV1` (digit),
    `--dry-run` (CLI flag), `['raw']` (dict-key), `Electrode` (known
    Spyglass class — discriminating even though the string itself looks
    bare).
    """
    if not s:
        return True  # empty = degenerate, skip
    # Any code-punct is a strong signal the substring is a specific
    # identifier / path / call site / CLI flag / dict-key / string
    # literal. Hyphens cover `--dry-run`; brackets+quotes cover
    # `['raw']`; comparison/operator chars cover flags like `<=`.
    if any(c in s for c in "._@/():=&-[]{}'\"<>,;!?*%"):
        return True
    if any(c.isdigit() for c in s):
        return True
    # Internal capitals (LFPBandV1, CamelCase) signal a typed identifier.
    # A lone leading capital ("Nyquist", "Manual") does NOT — those read
    # as ordinary proper nouns or title-cased English.
    if any(c.isupper() for c in s[1:]):
        return True
    # Known Spyglass class names are discriminating by definition even
    # if they look like a single leading-capital word (`Electrode`,
    # `Session`, `Nwbfile`). The registry check lets these through while
    # still catching single English words like `Manual` or `Computed`
    # that aren't class names.
    if registry is not None and registry.methods(s) is not None:
        return True
    return False


def check_eval_required_substring_hygiene(
    src_root, results: ValidationResult, registry=None,
):
    """Warn on required_substrings that are likely to suffer from the
    substring-hygiene traps documented in evals/README.md.

    Two patterns caught:

    1. **Bare single word** — a required_substring that's a single
       alphabetic word with no code-punct or digits. `required_substrings:
       ["Manual"]` passes on "this is not a Manual table" just as well
       as "it IS a Manual table". The README's guidance: pair with a
       disambiguating word or use a phrase.

    2. **Overly-literal formatting** — a required_substring that includes
       literal backticks (`` `Raw` ``), a trailing open-paren
       (`SpikeSorting.populate(`), or other formatting punctuation that
       locks the match to one specific rendering. Correct answers using
       a different code-style would false-fail.

    Both are warnings, not failures — author may intentionally want a
    bare match (e.g., for a rare domain term) or an exact form. Silence
    per-eval by adding `assertions.required_substrings_exempt: [...]`
    with the exact substring. Author-discipline: the exempt list is
    itself audit-worthy — every entry should be a conscious choice that
    the substring discriminates despite being bare.
    """
    if registry is None:
        registry = _ClassRegistry(src_root)
    for eval_entry in _load_evals_for_check(results):
        eid = eval_entry.get("id", "?")
        a = eval_entry.get("assertions", {}) or {}
        reqs = a.get("required_substrings", []) or []
        exempt = set(a.get("required_substrings_exempt", []) or [])
        for sub in reqs:
            if not isinstance(sub, str) or sub in exempt:
                continue
            stripped = sub.strip()
            if stripped.startswith("`") or stripped.endswith("`"):
                results.warn(
                    f"evals.json[id={eid}]: required_substring {sub!r} wraps "
                    f"literal backticks — correct answers using a different "
                    f"code-style rendering will false-fail. Drop the backticks "
                    f"or add to required_substrings_exempt if intentional."
                )
                continue
            if stripped.endswith("("):
                results.warn(
                    f"evals.json[id={eid}]: required_substring {sub!r} ends "
                    f"with '(' — locks the match to a specific call form "
                    f"(`.populate()` vs `.populate(key)` vs `.populate` verb). "
                    f"Drop the paren or add to required_substrings_exempt."
                )
                continue
            if " " not in stripped and not _looks_code_like(stripped, registry):
                results.warn(
                    f"evals.json[id={eid}]: required_substring {sub!r} is a "
                    f"bare word (no code-punct, no digits, no internal caps) — "
                    f"matches denial phrasings ('not {stripped}') equally well. "
                    f"Pair with a disambiguating word, use a phrase, or add "
                    f"to required_substrings_exempt if the bare match really "
                    f"is discriminating (rare domain term)."
                )


def check_evals_content(src_root, results: ValidationResult, registry=None):
    """Scan evals.json for method/class references that don't resolve.

    The same author-discipline failures that the validator catches in
    reference prose and code blocks also happen when writing eval
    expected_output: hallucinated kwargs, nonexistent methods, misspelled
    class names. Previously the validator ignored the evals/ directory
    entirely, so eval 6 shipped twice with bugs that code review caught
    instead of CI (interval_list_name missing, reference_electrodes vs
    reference_electrode_list, etc.).

    This check applies the same method-existence logic to eval prose via
    a regex scan — AST parsing isn't usable here because expected_output
    is narrative English with inline code fragments, not a python source.
    Scans expected_output + behavioral_checks + required_substrings.
    Skips forbidden_substrings (those are intentionally-wrong patterns
    the eval is designed to reject).

    When evals.json is absent the check is a no-op — skills without an
    evals/ directory shouldn't fail validation. Malformed JSON fails hard
    so CI catches edit mistakes.

    Regex-match discipline: matches inside inline-backtick code spans
    (`Class.method()`) are always evaluated. Matches in bare prose are
    evaluated for method-existence and instance-vs-classmethod (high-
    signal failures), but the "unresolved class" warning is suppressed
    outside backticks — camelcase prose words like "Uses" or "Either"
    otherwise trigger false positives on `Uses .fetch()` constructs.
    """
    if registry is None:
        registry = _ClassRegistry(src_root)

    for eval_entry in _load_evals_for_check(results, fail_on_parse=True):
        eval_id = eval_entry.get("id", "?")
        assertions = eval_entry.get("assertions", {}) or {}
        # Join the scannable text fields into one blob. Forbidden_substrings
        # is intentionally excluded — those strings are wrong by design.
        parts = [eval_entry.get("expected_output", "")]
        parts.extend(assertions.get("behavioral_checks", []) or [])
        parts.extend(assertions.get("required_substrings", []) or [])
        text = "\n".join(p for p in parts if isinstance(p, str))

        for match in _EVAL_METHOD_CALL_PATTERN.finditer(text):
            class_name = match.group(1)
            instance_call = bool(match.group(2))
            method_name = match.group(3)
            # Matches inside inline-backtick spans are high-confidence code;
            # prose matches are lower-confidence and we suppress the weakest
            # signal (unresolved-class warnings) for them via the
            # `warn_on_unresolved_class` flag below.
            start = match.start()
            in_backticks = start > 0 and text[start - 1] == "`"
            location = f"evals.json[id={eval_id}]"
            _classify_method_call(
                class_name, method_name, instance_call,
                registry, results, location,
                warn_on_unresolved_class=in_backticks,
                ok_detail=False,
            )


def check_notebook_names(src_root, results: ValidationResult):
    """Verify notebook filenames mentioned in prose exist in the spyglass repo.

    The routing table in SKILL.md references canonical workflows by bare
    filename (e.g., `10_Spike_SortingV1.ipynb`). If a notebook is renamed
    upstream, the skill silently ships a dead pointer. We scan all skill
    markdown for the NN_Word.ipynb OR NN_Word.py pattern. The .ipynb
    tutorial is canonical (notebooks/); the .py form in notebooks/py_scripts/
    is a PR-review mirror — accept either suffix as valid.
    """
    nb_dir_ipynb = src_root.parent / "notebooks"
    nb_dir_py = src_root.parent / "notebooks" / "py_scripts"
    if not nb_dir_ipynb.is_dir():
        results.fail(
            f"notebooks: expected {nb_dir_ipynb} to exist for notebook-name "
            f"validation. Pass --spyglass-src pointing at a repo checkout."
        )
        return
    # Stems exist if either the .ipynb in notebooks/ OR the .py in
    # notebooks/py_scripts/ is present.
    stems_ipynb = {p.stem for p in nb_dir_ipynb.glob("*.ipynb")}
    stems_py = (
        {p.stem for p in nb_dir_py.glob("*.py")} if nb_dir_py.is_dir() else set()
    )
    available_stems = stems_ipynb | stems_py
    seen = set()
    for md_file in collect_md_files():
        content = md_file.read_text()
        for m in NOTEBOOK_NAME_PATTERN.finditer(content):
            name = m.group(1)
            key = (md_file.name, name)
            if key in seen:
                continue
            seen.add(key)
            line_num = content[: m.start()].count("\n") + 1
            location = f"{md_file.name}:{line_num}"
            stem = name.rsplit(".", 1)[0]
            if stem in available_stems:
                results.ok(f"notebook: {location} -> {name} exists")
            else:
                results.fail(
                    f"{location}: notebook '{name}' not found in "
                    f"notebooks/ or notebooks/py_scripts/"
                )


# Markdown link pattern: [text](target). Skips http(s) — those are external
# and should be caught by a separate link-checker if needed, not by the
# offline AST validator.
MD_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_CODE_SPAN_PATTERN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)


def _internal_links(md_file):
    """Yield ``(line, text, target)`` for each link to a file or heading.

    ``x["a"](b)`` in a code block or a code span isn't a link, but a link's
    text may itself be a code span.
    """
    prose = _strip_fenced_blocks(md_file.read_text())
    masked = _CODE_SPAN_PATTERN.sub(lambda m: re.sub(r"[^\n]", "x", m[0]), prose)
    for m in MD_LINK_PATTERN.finditer(masked):
        target = m[2].strip()
        if not target.startswith(("http://", "https://", "mailto:")):
            line = masked[: m.start()].count("\n") + 1
            yield line, prose[m.start(1) : m.end(1)].strip(), target


def _slugify_heading(heading):
    """Approximate GitHub's anchor-slug algorithm.

    Rules: lowercase; strip backticks/asterisks; drop non-word non-space
    non-hyphen chars; replace each space with one hyphen. Underscores are
    intentionally preserved — GFM keeps them in slugs (e.g. `SPYGLASS_BASE_DIR`
    → `spyglass_base_dir`). Per-space replacement (not `\\s+` collapse) is
    also intentional: punctuation like `/` removed between words leaves two
    visible spaces → two hyphens, matching GitHub's rendered anchor.
    """
    s = heading.strip().lower()
    s = re.sub(r"[`*]", "", s)
    s = re.sub(r"[^\w\s-]", "", s)
    s = s.replace(" ", "-")
    return s.strip("-")


def check_markdown_links(results: ValidationResult):
    """Verify internal markdown links resolve.

    Checks two kinds of links that rot silently:
    1. File links like `[x](references/y.md)` — target file must exist
    2. Anchor links like `[x](#section)` or `[x](y.md#section)` — anchor
       must correspond to a heading in the target file (after slugifying)

    External http(s) links are not checked (requires network, out of scope).
    """
    # Precompute anchors for each skill md file
    all_anchors = {}
    for md_file in collect_md_files():
        content = _strip_fenced_blocks(md_file.read_text())
        anchors = set()
        for line in content.split("\n"):
            stripped = line.lstrip("#").strip() if line.startswith("#") else ""
            if stripped and line.startswith("#"):
                anchors.add(_slugify_heading(stripped))
        all_anchors[md_file.name] = anchors

    for md_file in collect_md_files():
        for line_num, _text, target in _internal_links(md_file):
            location = f"{md_file.name}:{line_num}"

            # Split `path#anchor` / `#anchor` / `path`
            if "#" in target:
                path_part, anchor = target.split("#", 1)
            else:
                path_part, anchor = target, None

            if path_part:
                target_file = md_file.parent / path_part
                if not target_file.exists():
                    results.fail(
                        f"{location}: broken link target '{target}' "
                        f"(resolved to {target_file})"
                    )
                    continue
                target_name = target_file.name
            else:
                # Same-file anchor
                target_name = md_file.name

            if anchor is not None:
                anchors = all_anchors.get(target_name, set())
                if _slugify_heading(anchor) not in anchors:
                    results.fail(
                        f"{location}: broken anchor '#{anchor}' in "
                        f"'{target}' (target file has no matching heading)"
                    )
                else:
                    results.ok(f"link: {location} -> {target} resolves")
            else:
                results.ok(f"link: {location} -> {target} resolves")


def _iter_insert_sessions_calls(body):
    """Yield (start_offset, args_str) for each insert_sessions(...) call.

    Uses _extract_arg_list for balanced-paren extraction so nested parens
    (tuples, method calls, list comps inside args) don't terminate the match
    early — a simple `[^)]*` regex evades this exact case. Multi-line calls
    are handled because _extract_arg_list walks the full body, not a line.
    """
    for m in re.finditer(r"insert_sessions\s*\(", body):
        paren_idx = m.end() - 1
        args = _extract_arg_list(body, paren_idx)
        if args is not None:
            yield m.start(), args


MERGE_CLASSMETHODS = frozenset({
    "merge_delete", "merge_delete_parent", "merge_restrict",
    "merge_get_part", "merge_get_parent", "merge_view", "merge_html",
})


def check_merge_classmethod_discard(results: ValidationResult):
    """Fail on ``(MergeTable & key).merge_method()``.

    Python calls a classmethod with the class, so the restriction is lost and
    the method runs on the whole table. The same holds when the restricted
    table was put in a variable first.
    """
    found = False
    for call in _iter_method_calls():
        method, table = call.node.func.attr, call.receiver
        if (
            method in MERGE_CLASSMETHODS
            and table.is_restricted
            and table.class_name in MERGE_MASTERS
        ):
            found = True
            results.fail(
                f"{call.location}: anti-pattern[merge-classmethod-discard]: "
                f"{table.class_name}.{method}() is a classmethod, so calling it "
                f"on a restricted table silently drops the restriction. Pass "
                f"it as an argument: {table.class_name}.{method}(restriction)"
            )
    if not found:
        results.ok("anti-pattern[merge-classmethod-discard]: clean")


# Each anti-pattern: (rule_id, description, matcher_fn).
# matcher_fn(body) -> iterator of (start_offset, matched_repr), run on the
# bodies of ```python blocks only, because the prose quotes some of these
# patterns to warn against them.
#
# Note: these matchers are deliberately structural (find `insert_sessions(`
# then inspect balanced args) rather than one flat regex. A flat regex
# using `[^)]*` would evade any call with nested parens in an earlier arg.
ANTI_PATTERNS = [
    (
        "trailing-underscore-nwb",
        "insert_sessions() called with a '_.nwb' copy filename instead of "
        "the raw filename (f-string filenames are not detected)",
        lambda body: [
            (start, args)
            for start, args in _iter_insert_sessions_calls(body)
            if re.search(r'["\'][^"\']*_\.nwb["\']', args)
        ],
    ),
    (
        "skip-duplicates-raw-ingestion",
        "skip_duplicates=True used inside an insert_sessions() call "
        "(use reinsert=True for raw re-ingestion)",
        lambda body: [
            (start, args)
            for start, args in _iter_insert_sessions_calls(body)
            if re.search(r"skip_duplicates\s*=\s*True", args)
        ],
    ),
    (
        "spyglassmixin-not-first",
        "class inherits from dj.{Manual,Lookup,Computed,Imported,Part} "
        "without a Spyglass mixin as the first parent — "
        "required for Spyglass method overrides to work correctly",
        # Match `class Foo(..., dj.Manual):` where the first parent is not a
        # Spyglass mixin. Handles multi-line
        # class declarations — the negative lookahead spans leading
        # whitespace so `class Foo(\n    SpyglassMixin, dj.X):` correctly
        # passes (earlier `(?!SpyglassMixin\b)` at a fixed position would
        # let the engine backtrack `\s*` and sneak past the mixin check).
        lambda body: [
            (m.start(), m.group(0))
            for m in re.finditer(
                r"class\s+\w+\s*\("
                r"(?!\s*(?:SpyglassMixin|SpyglassMixinPart|SpyglassIngestion"
                r"|SpyglassAnalysis)\b)"
                r"[^)]*\bdj\.(?:Manual|Lookup|Computed|Imported|Part)\b",
                body,
            )
        ],
    ),
]


def check_anti_patterns(results: ValidationResult):
    """Fail on patterns that look correct but teach the wrong thing.

    These are things the skill already warns against in prose — the validator
    makes sure no code example slips past and contradicts the guidance.
    """
    for md_file in collect_md_files():
        code_bodies = [
            (start, body)
            for start, lang, body in extract_fenced_blocks(md_file.read_text())
            if lang == "python"
        ]
        for rule_id, description, matcher in ANTI_PATTERNS:
            matched = False
            for start_line, body in code_bodies:
                for offset_pos, _text in matcher(body):
                    line_offset = body[:offset_pos].count("\n")
                    results.fail(
                        f"{md_file.name}:{start_line + line_offset}: "
                        f"anti-pattern[{rule_id}]: {description}"
                    )
                    matched = True
            if not matched:
                results.ok(
                    f"anti-pattern[{rule_id}]: {md_file.name} clean"
                )
    check_merge_classmethod_discard(results)


def _frontmatter(skill_content: str) -> dict:
    """Return ``{key: value text}`` for the top-level frontmatter keys.

    A value's continuation lines are joined to it with single spaces. Empty if
    the file doesn't start with a frontmatter block.
    """
    block = re.match(r"---\n(.*?)\n---(?:\n|$)", skill_content, re.DOTALL)
    values = {}
    key = None
    for line in block[1].split("\n") if block else []:
        top_level = re.match(r"([\w-]+):(?: |$)", line)
        if top_level:
            key = top_level[1]
            values[key] = line[top_level.end():].strip()
        elif key and line[:1] in (" ", "\t"):
            values[key] = f"{values[key]} {line.strip()}".strip()
    return values


def _frontmatter_description(skill_content: str) -> str:
    """Return the frontmatter ``description`` as Claude sees it, or ""."""
    text = _frontmatter(skill_content).get("description", "")
    text = re.sub(r"^[>|][+-]?(?= |$)", "", text).strip()
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text


def check_frontmatter(results: ValidationResult):
    """Fail unless SKILL.md declares a name and a description that load."""
    values = _frontmatter((SKILL_DIR / "SKILL.md").read_text())
    if values.get("name") == SKILL_DIR.name:
        results.ok("frontmatter: name matches the skill's folder")
    else:
        results.fail(
            f"frontmatter: name is {values.get('name')!r}, not the folder's "
            f"name {SKILL_DIR.name!r}"
        )
    description = values.get("description", "")
    if not description or description in (">", "|", ">-", "|-", "''", '""'):
        results.fail("frontmatter: no description, so the skill never triggers")
    elif description[0] not in ">|\"'" and re.search(r": | #|:$", description):
        results.fail(
            "frontmatter: an unquoted description can't contain ': ' or ' #'; "
            "YAML reads them as a key or a comment"
        )
    else:
        results.ok("frontmatter: description present")


def check_structure(results: ValidationResult):
    """Check structural conventions: TOCs, ref links, trigger precision."""
    # Check that long reference files have a Contents section
    for md_file in sorted(REFERENCES_DIR.glob("*.md")):
        content = md_file.read_text()
        line_count = content.count("\n") + 1
        if line_count > 100 and "## Contents" not in content:
            results.fail(
                f"structure: {md_file.name} is {line_count} lines "
                f"but has no '## Contents' section"
            )
        elif line_count > 100:
            results.ok(f"structure: {md_file.name} has Contents section")

    # Check that every ref file is linked from SKILL.md
    skill_content = (SKILL_DIR / "SKILL.md").read_text()
    for md_file in sorted(REFERENCES_DIR.glob("*.md")):
        ref_name = f"references/{md_file.name}"
        if ref_name in skill_content:
            results.ok(f"structure: {ref_name} linked from SKILL.md")
        else:
            results.fail(
                f"structure: {ref_name} NOT linked from SKILL.md"
            )

    check_frontmatter(results)

    # Check frontmatter for overly broad trigger phrases
    broad_phrases = [
        "neural data analysis",
        "NWB files",
        "DataJoint tables",
        "neuroscience data",
    ]
    # Extract description from frontmatter. It is a folded multi-line YAML
    # scalar, so read the whole thing (see _frontmatter_description) rather
    # than the first physical line — the latter undercounts the length below
    # and let a >1024-char description pass undetected.
    description = _frontmatter_description(skill_content)

    for phrase in broad_phrases:
        if phrase.lower() in description.lower():
            results.warn(
                f"trigger: frontmatter description contains broad phrase "
                f"'{phrase}' which may cause false activations"
            )
        else:
            results.ok(f"trigger: no broad phrase '{phrase}'")

    # Hard constraints on the frontmatter description:
    # 1. length <= 1024 characters, matching Codex's skill validator.
    # 2. description must be third-person (no "I can", "you can", ...)
    desc_body = description.strip()
    desc_chars = len(desc_body)
    if desc_chars > 1024:
        results.fail(
            f"description: frontmatter description is {desc_chars} chars; "
            f"cap is 1024 characters"
        )
    else:
        results.ok(f"description: length {desc_chars}/1024 chars")

    # SKILL.md body size — hard caps. Don't bump without migrating content
    # to references first. Anthropic target is <500 words for frequently-loaded
    # skills; the cap gives headroom over the realistic post-migration size
    # while still forcing migration rather than unbounded growth.
    body = re.sub(r"^---\n.*?\n---\n", "", skill_content, count=1, flags=re.DOTALL)
    body_words = len(body.split())
    body_lines = body.count("\n") + 1
    WORD_HARD_CAP = 1400
    LINE_HARD_CAP = 500     # Anthropic's explicit cap on SKILL.md body
    if body_words > WORD_HARD_CAP:
        results.fail(
            f"body: SKILL.md body is {body_words} words (hard cap {WORD_HARD_CAP}); "
            f"migrate content to a reference file rather than raising the cap"
        )
    else:
        results.ok(f"body: SKILL.md body {body_words} words (<{WORD_HARD_CAP})")
    if body_lines > LINE_HARD_CAP:
        results.fail(
            f"body: SKILL.md body is {body_lines} lines; "
            f"Anthropic caps it at {LINE_HARD_CAP}"
        )
    else:
        results.ok(f"body: SKILL.md body {body_lines} lines (<{LINE_HARD_CAP})")

    # Over-generalization detector — flag "e.g." in non-code prose. Every past
    # over-generalization bug was introduced via "e.g." lists where a pipeline-
    # specific API got framed as a generic example (e.g. fetch_results on
    # DecodingOutput, which does not exist on other *Output tables). This is a
    # warning, not a fail — forces a human decision rather than silent acceptance.
    body_text_only = _strip_fenced_blocks(body)
    body_text_only = re.sub(r"`[^`]+`", "", body_text_only)  # strip inline code too
    eg_hits = re.findall(r"\be\.g\.,?\s+\S", body_text_only)
    if eg_hits:
        results.warn(
            f"prose: 'e.g.' pattern found in SKILL.md body ({len(eg_hits)} hits) — "
            f"verify no pipeline-specific APIs are implied as generic examples"
        )
    else:
        results.ok("prose: no 'e.g.' patterns in SKILL.md body")

    # First/second person detection — Anthropic guidance says descriptions
    # are injected into the system prompt and must be third-person.
    person_patterns = [
        (r"\bI\s+(can|will|help)\b", "first-person ('I can/will/help')"),
        (r"\byou\s+(can|should|will|may)\b", "second-person ('you can/should/...')"),
        (r"\byour\b", "second-person possessive ('your')"),
    ]
    person_hit = False
    for pat, label in person_patterns:
        if re.search(pat, desc_body, flags=re.IGNORECASE):
            results.fail(
                f"description: contains {label} — must be third-person per "
                f"Anthropic guidance"
            )
            person_hit = True
    if not person_hit:
        results.ok("description: third-person wording")


def main():
    parser = argparse.ArgumentParser(
        description="Validate Spyglass skill against codebase (no DB needed)"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Show passing checks too"
    )
    parser.add_argument(
        "--spyglass-src", type=Path, default=None,
        help="Path to spyglass src/ directory"
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="Treat warnings as failures (exit non-zero on any warning)"
    )
    parser.add_argument(
        "--baseline-warnings", type=int, default=None, metavar="N",
        help=(
            "CI-friendly: exit non-zero only if warnings > N. Lets a tree "
            "with N known-accepted warnings catch *new* warnings without "
            "requiring the old ones to be resolved first. Ignored under "
            "--strict (which fails on any warning)."
        ),
    )
    args = parser.parse_args()

    # Find spyglass source
    src_root = args.spyglass_src
    if src_root is None:
        # Try common locations (cwd-based only, no hardcoded paths)
        candidates = [
            Path.cwd() / "src",
            Path.cwd(),
        ]
        for candidate in candidates:
            if candidate is not None and (candidate / "spyglass").is_dir():
                src_root = candidate
                break

    if src_root is None or not (src_root / "spyglass").is_dir():
        print(
            "ERROR: Cannot find spyglass source. "
            "Use --spyglass-src PATH or run from the repo root.",
            file=sys.stderr,
        )
        return 1

    print("=" * 60)
    print("Spyglass Skill Validation (AST-based, no DB needed)")
    print(f"Source: {src_root}")
    print("=" * 60)

    results = ValidationResult()
    check_source_parses(src_root, results)

    print("\n[1/21] Checking import statements in skill files...")
    check_imports(src_root, results)

    # Build the class registry once and share it across method + kwarg checks
    registry = _ClassRegistry(src_root)

    print("[2/21] Checking method references...")
    check_methods(src_root, results, registry=registry)

    print("[3/21] Checking keyword arguments...")
    check_kwargs(src_root, results, registry=registry)

    print("[4/21] Checking skill structure...")
    check_structure(results)

    print("[5/21] Checking prose assertions...")
    check_prose_assertions(results)

    print("[6/21] Parsing Python code blocks (ast.parse)...")
    check_python_syntax(results)

    print("[7/21] Verifying prose path references exist in repo...")
    check_prose_paths(src_root, results)

    print("[8/21] Verifying notebook names exist in repo...")
    check_notebook_names(src_root, results)

    print("[9/21] Verifying internal markdown links and anchors...")
    check_markdown_links(results)

    print("[10/21] Scanning for documented anti-patterns...")
    check_anti_patterns(results)

    print("[11/21] Checking dict-restriction field names against schemas...")
    check_restriction_fields(src_root, results)

    print("[12/21] Verifying citation line numbers are in range...")
    check_citation_lines(src_root, results)

    print("[13/21] Scanning evals.json for hallucinated class/method refs...")
    check_evals_content(src_root, results, registry=registry)

    print("[14/21] Scanning prose for banned PR-number citations...")
    check_no_pr_citations(results)

    print("[15/21] Enforcing reference-file and section size budgets...")
    check_section_budgets(results)

    print("[16/21] Checking markdown link-landing content overlap...")
    check_link_landing(results)

    print("[17/21] Verifying citation lines contain cited identifiers...")
    check_citation_content(src_root, results)

    print("[18/21] Detecting duplicated code blocks across references...")
    check_duplicated_blocks(results)

    print("[19/21] Checking DataJoint insert/populate key shape...")
    check_insert_key_shape(src_root, results)

    print("[20/21] Cross-checking merge-table registry and session filters...")
    check_merge_registry(src_root, results)
    check_merge_session_filters(src_root, results)

    print("[21/21] Checking eval required_substring hygiene (bare-word / literal-format)...")
    check_eval_required_substring_hygiene(src_root, results, registry=registry)


    # Report
    print("\n" + "=" * 60)

    if args.verbose and results.passed:
        print(f"\nPASSED ({len(results.passed)}):")
        for msg in results.passed:
            print(f"  [ok] {msg}")

    if results.warnings:
        print(f"\nWARNINGS ({len(results.warnings)}):")
        for msg in results.warnings:
            print(f"  [warn] {msg}")

    if results.failed:
        print(f"\nFAILED ({len(results.failed)}):")
        for msg in results.failed:
            print(f"  [FAIL] {msg}")

    print(
        f"\nSummary: {len(results.passed)} passed, "
        f"{len(results.warnings)} warnings, "
        f"{len(results.failed)} failed"
    )

    # Exit status:
    #   failures → exit 1
    #   warnings + --strict → exit 1 (any warning)
    #   warnings + --baseline-warnings N → exit 1 only if count > N
    #   warnings alone → exit 0, but message distinguishes from clean
    #
    # --strict wins over --baseline-warnings when both are passed; the
    # baseline is a CI-friendly middle ground for trees with known-accepted
    # warnings, and --strict's zero-tolerance is a stronger statement.
    has_failures = bool(results.failed)
    warn_count = len(results.warnings)

    if has_failures:
        print("\nSome checks failed — review and fix the skill files.")
        return 1
    if warn_count:
        if args.strict:
            print(f"\nPassed with {warn_count} warning(s) "
                  "(--strict: treated as failure) — review above.")
            return 1
        if args.baseline_warnings is not None:
            if warn_count > args.baseline_warnings:
                print(f"\n{warn_count} warning(s) exceeds baseline of "
                      f"{args.baseline_warnings} — new warnings detected. "
                      "Fix them or raise --baseline-warnings.")
                return 1
            print(f"\nPassed with {warn_count} warning(s) "
                  f"(≤ baseline of {args.baseline_warnings}) — review above.")
            return 0
        print(f"\nPassed with {warn_count} warning(s) — review above.")
        return 0
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
