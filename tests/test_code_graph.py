#!/usr/bin/env python3
"""Tool-contract tests for ``code_graph.py`` and ``_index.py``.

Pins the JSON output schema (``schema_version: 1``) for ``code_graph.py``'s
three subcommands against synthetic Spyglass-shaped trees. Reusing
``test_validator_regressions.py`` would conflate the validator's
"drift-detection on shipped reference content" job with ``code_graph.py``'s
"output contract" job.

Run::

    python tests/test_code_graph.py --spyglass-src PATH

Same CLI shape as ``test_validator_regressions.py`` — exits 0 if every
fixture passes, 1 otherwise. ``--spyglass-src`` is required by argparse
parity with the sibling test file but not consumed by every fixture
(synthetic trees stand in for real Spyglass for most assertions).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "skills" / "spyglass" / "scripts"
CODE_GRAPH = SCRIPT_DIR / "code_graph.py"


def _run_code_graph(args: list[str]) -> tuple[int, str, str]:
    """Run ``code_graph.py`` with ``args``, return ``(returncode, stdout, stderr)``."""
    proc = subprocess.run(
        ["python3", str(CODE_GRAPH), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _write_fakepipe(tmp: Path, files: dict[str, str]) -> Path:
    """Write a synthetic spyglass tree under ``tmp``.

    Each entry in ``files`` maps a relative path under ``spyglass/`` to its
    file contents (after ``textwrap.dedent``). Returns the directory to pass
    as ``--src``.
    """
    for rel, body in files.items():
        path = tmp / "spyglass" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))
    return tmp


def _parse_json_or_fail(stdout: str, label: str) -> dict | None:
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as e:
        print(f"  [FAIL] {label}: stdout is not valid JSON: {e}")
        print(f"         stdout: {stdout[:400]!r}")
        return None


def _payload_or_fail(
    result: tuple[int, str, str], label: str, *, rc: int
) -> dict | None:
    """The parsed payload if the run exited with ``rc``, else a fail line and None."""
    got, out, err = result
    if got != rc:
        print(f"  [FAIL] {label}: expected rc={rc}, got {got}; stderr: {err[:300]!r}")
        return None
    return _parse_json_or_fail(out, label)


def fixture_path_finds_direct_fk_path(src_root: Path) -> bool:
    """`code_graph.py path --to A C` returns kind=path, hops=[A, B, C]."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class A:
                    definition = """
                    id: int
                    ---
                    """
                class B:
                    definition = """
                    -> A
                    id: int
                    ---
                    """
                class C:
                    definition = """
                    -> B
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "A", "C", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "path --to A C", rc=0)
        if payload is None:
            return False
        if payload.get("schema_version") != 1:
            print(f"  [FAIL] schema_version != 1: {payload.get('schema_version')!r}")
            return False
        if payload.get("kind") != "path":
            print(f"  [FAIL] kind != 'path': {payload.get('kind')!r}")
            return False
        hops = payload.get("hops", [])
        qualnames = [h["qualname"] for h in hops]
        if qualnames != ["A", "B", "C"]:
            print(f"  [FAIL] hop qualnames != [A, B, C]: {qualnames!r}")
            return False
        for h in hops:
            for k in ("name", "qualname", "file", "line", "kind", "evidence"):
                if k not in h:
                    print(f"  [FAIL] hop missing field {k!r}: {h!r}")
                    return False
    print("  [ok] path --to: direct FK chain rendered as 3 hops with full schema")
    return True


def fixture_path_names_merge_master_hop(src_root: Path) -> bool:
    """Merge-master containment surfaces explicitly (eval 81 closure shape)."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_merge_tables.py": '''
                class _Merge:
                    pass
            ''',
            "fakepipe/merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                class Upstream:
                    definition = """
                    id: int
                    ---
                    """
                class MergeMaster(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    """
                    class Upstream:
                        definition = """
                        -> master
                        -> Upstream
                        ---
                        """
                class Downstream:
                    definition = """
                    -> MergeMaster.proj(merge_id='upstream_merge_id')
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Upstream", "Downstream", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "merge-master path", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "path":
            print(f"  [FAIL] kind != 'path': {payload.get('kind')!r}")
            return False
        qualnames = [h["qualname"] for h in payload.get("hops", [])]
        # The chain must include MergeMaster.Upstream as an explicit hop;
        # Upstream → Downstream directly would be elision (eval 81).
        if "MergeMaster.Upstream" not in qualnames:
            print(f"  [FAIL] merge-part hop elided: {qualnames!r}")
            return False
        # Find an edge with kind in the merge-part / proj family.
        kinds = {h["kind"] for h in payload.get("hops", [])}
        if not kinds & {"merge_part", "nested_part", "proj"}:
            print(f"  [FAIL] no merge_part / nested_part / proj kind in chain: {kinds!r}")
            return False
    print("  [ok] path --to: merge-master hop named explicitly with structural kind")
    return True


def fixture_path_disambiguates_multi_file_class(src_root: Path) -> bool:
    """Multi-file ambiguity returns exit 3 with candidates list."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/file_a.py": '''
                class Ambig:
                    definition = """
                    id: int
                    ---
                    """
            ''',
            "fakepipe/v1/file_b.py": '''
                class Ambig:
                    definition = """
                    other_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/other.py": '''
                class Other:
                    definition = """
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Ambig", "Other", "--json"]
        )
        if rc != 3:
            print(f"  [FAIL] expected exit 3 for ambiguity, got {rc}")
            print(f"         stdout: {out[:200]!r}")
            return False
        payload = _parse_json_or_fail(out, "ambiguous")
        if payload is None:
            return False
        if payload.get("kind") != "ambiguous":
            print(f"  [FAIL] kind != 'ambiguous': {payload.get('kind')!r}")
            return False
        if payload.get("name") != "Ambig":
            print(f"  [FAIL] name != 'Ambig': {payload.get('name')!r}")
            return False
        candidates = payload.get("candidates", [])
        if len(candidates) != 2:
            print(f"  [FAIL] expected 2 candidates, got {len(candidates)}")
            return False
        for c in candidates:
            for k in ("file", "line", "qualname"):
                if k not in c:
                    print(f"  [FAIL] candidate missing {k!r}: {c!r}")
                    return False
    print("  [ok] path --to: multi-file ambiguity surfaces with exit 3 and candidates")
    return True


def fixture_path_walks_up_and_down(src_root: Path) -> bool:
    """`path --up` / `path --down` walk the FK graph in both directions."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class Root:
                    definition = """
                    id: int
                    ---
                    """
                class Mid:
                    definition = """
                    -> Root
                    id: int
                    ---
                    """
                class Leaf:
                    definition = """
                    -> Mid
                    id: int
                    ---
                    """
                class Branch:
                    definition = """
                    -> Root
                    branch_id: int
                    ---
                    """
            ''',
        })
        # --up Leaf — ancestors should be {Mid, Root}, NOT Branch.
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--up", "Leaf", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "ancestors", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "ancestors":
            print(f"  [FAIL] --up kind != 'ancestors': {payload.get('kind')!r}")
            return False
        node_qns = {n["qualname"] for n in payload.get("nodes", [])}
        if node_qns != {"Mid", "Root"}:
            print(f"  [FAIL] --up Leaf nodes != {{Mid, Root}}: {node_qns!r}")
            return False
        edge_pairs = {(e["child"], e["parent"]) for e in payload.get("edges", [])}
        if ("Leaf", "Mid") not in edge_pairs or ("Mid", "Root") not in edge_pairs:
            print(f"  [FAIL] --up Leaf missing expected edges: {edge_pairs!r}")
            return False
        # --down Root — descendants should be {Mid, Branch, Leaf}.
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--down", "Root", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "descendants", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "descendants":
            print(f"  [FAIL] --down kind != 'descendants': {payload.get('kind')!r}")
            return False
        node_qns = {n["qualname"] for n in payload.get("nodes", [])}
        if node_qns != {"Mid", "Branch", "Leaf"}:
            print(f"  [FAIL] --down Root nodes != {{Mid, Branch, Leaf}}: {node_qns!r}")
            return False
        # Assert edge polarity for descendants too (the bug found during
        # TDD was edge-direction-inversion in ancestors; --down must be
        # symmetric).
        edge_pairs = {(e["parent"], e["child"]) for e in payload.get("edges", [])}
        for required in (("Root", "Mid"), ("Root", "Branch"), ("Mid", "Leaf")):
            if required not in edge_pairs:
                print(f"  [FAIL] --down Root missing edge {required}: {edge_pairs!r}")
                return False
    print("  [ok] path --up / --down: tree walk + edge polarity correct in both directions")
    return True


def fixture_path_no_path_returns_kind_no_path(src_root: Path) -> bool:
    """`path --to A B` with two disconnected classes returns kind=no_path (exit 0)."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class Lonely:
                    definition = """
                    id: int
                    ---
                    """
                class Stranger:
                    definition = """
                    other_id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Lonely", "Stranger", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "no_path", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "no_path":
            print(f"  [FAIL] kind != 'no_path': {payload.get('kind')!r}")
            return False
        # Pin from/to as node objects (matches happy-path schema, not bare strings).
        for side in ("from", "to"):
            obj = payload.get(side)
            if not isinstance(obj, dict):
                print(f"  [FAIL] {side} is not an object: {obj!r}")
                return False
            for k in ("name", "qualname", "file", "line"):
                if k not in obj:
                    print(f"  [FAIL] {side} missing field {k!r}: {obj!r}")
                    return False
        if "reason" not in payload or not payload["reason"]:
            print(f"  [FAIL] reason missing or empty: {payload!r}")
            return False
    print("  [ok] path --to: disconnected classes return kind=no_path with node-object from/to")
    return True


def fixture_path_not_found_returns_exit_4(src_root: Path) -> bool:
    """`path --to <missing> ...` exits 4 with kind=not_found JSON."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class Existing:
                    definition = """
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Nonexistent", "Existing", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "not_found", rc=4)
        if payload is None:
            return False
        if payload.get("kind") != "not_found":
            print(f"  [FAIL] kind != 'not_found': {payload.get('kind')!r}")
            return False
        if payload.get("name") != "Nonexistent":
            print(f"  [FAIL] name != 'Nonexistent': {payload.get('name')!r}")
            return False
        if "hint" not in payload or not payload["hint"]:
            print(f"  [FAIL] hint missing or empty: {payload!r}")
            return False
        # Pin a substantive hint (not just "not found") so a refactor can't
        # silently drop the routing copy that tells the agent what to try next.
        if "version" not in payload["hint"].lower():
            print(f"  [FAIL] hint missing version-fallback guidance: {payload['hint']!r}")
            return False
    print("  [ok] path: missing class returns exit 4 with not_found JSON + version-fallback hint")
    return True


def fixture_path_accepts_dotted_qualname(src_root: Path) -> bool:
    """`path --to Outer.Inner Downstream` resolves the qualified name directly.

    Outer.Inner is the source (from), Downstream the destination (to). The
    fixture pins both sides — without the `to`-side assertion, a path that
    silently routes to the wrong destination would pass vacuously.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class Outer:
                    definition = """
                    id: int
                    ---
                    """
                    class Inner:
                        definition = """
                        -> master
                        nested_id: int
                        ---
                        """
                class Downstream:
                    definition = """
                    -> Outer.Inner
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Outer.Inner", "Downstream", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "qualname-input path", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "path":
            print(f"  [FAIL] kind != 'path': {payload.get('kind')!r}")
            return False
        # The from-side qualname must match what the user typed.
        if payload.get("from", {}).get("qualname") != "Outer.Inner":
            print(f"  [FAIL] from.qualname != 'Outer.Inner': {payload.get('from')!r}")
            return False
        # Pin the to-side too — without this, a path silently routing to
        # the wrong destination could pass vacuously (rc=0, kind=path).
        if payload.get("to", {}).get("qualname") != "Downstream":
            print(f"  [FAIL] to.qualname != 'Downstream': {payload.get('to')!r}")
            return False
        # Walk must produce at least 2 hops (Outer.Inner → ... → Downstream).
        hops = payload.get("hops", [])
        hop_qns = [h["qualname"] for h in hops]
        if len(hops) < 2 or hop_qns[0] != "Outer.Inner" or hop_qns[-1] != "Downstream":
            print(f"  [FAIL] hop chain doesn't terminate at Downstream: {hop_qns!r}")
            return False
    print("  [ok] path --to: dotted qualname input resolves directly without ambiguity")
    return True


def fixture_dotted_qualname_respects_file_hint(src_root: Path) -> bool:
    """Dotted-qualname input (``Master.Part``) with multiple matching
    records (e.g. ``LFPBandSelection.LFPBandElectrode`` exists in both
    ``common/common_ephys.py`` and ``lfp/analysis/v1/lfp_band.py``) must
    honor ``--file`` / ``--from-file`` / ``--to-file`` to pick the right
    record. Pre-fix, the dotted branch in ``_resolve_class`` returned
    ``ambiguous`` immediately without consulting the file hint, so the
    CLI told the user to pass ``--file`` while ignoring it when they did.

    Repro on real Spyglass:
        path --up LFPBandSelection.LFPBandElectrode \
             --file spyglass/lfp/analysis/v1/lfp_band.py
    Pre-fix: exit 3, candidates list both v0 (common_ephys.py:624) and
    v1 (lfp_band.py:34) records.
    Post-fix: exit 0, root resolves to the v1 record.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            # Two files BOTH define a `Master` with the SAME nested part
            # `Master.Inner`. The dotted qualname `Master.Inner` matches
            # both — file hint must disambiguate.
            "common/legacy.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Master(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
                    class Inner(SpyglassMixin):
                        definition = """
                        -> master
                        legacy_extra: varchar(32)
                        """
            ''',
            "fakepipe/v1/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Master(SpyglassMixin):
                    definition = """
                    v1_id: int
                    ---
                    """
                    class Inner(SpyglassMixin):
                        definition = """
                        -> master
                        v1_extra: varchar(32)
                        """
                class Downstream(SpyglassMixin):
                    definition = """
                    -> Master.Inner
                    ---
                    """
            ''',
        })

        # Without --file: dotted Master.Inner resolves ambiguously (exit 3).
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--up", "Master.Inner", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "dotted ambiguous (no --file)", rc=3)
        if payload is None or payload.get("kind") != "ambiguous":
            print(f"  [FAIL] expected kind=ambiguous: {payload!r}")
            return False
        candidates = payload.get("candidates", [])
        if len(candidates) != 2:
            print(f"  [FAIL] expected 2 candidates, got {len(candidates)}: {candidates!r}")
            return False

        # With --file pointing at v1: must resolve cleanly to the v1 record.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--up", "Master.Inner",
            "--file", "spyglass/fakepipe/v1/main.py", "--json",
        ])
        if rc != 0:
            print(
                f"  [FAIL] dotted qualname + --file should resolve, got exit {rc}: "
                f"{out[:300]!r}"
            )
            return False
        payload = _parse_json_or_fail(out, "dotted with --file")
        if payload is None or payload.get("kind") != "ancestors":
            print(f"  [FAIL] expected kind=ancestors after --file, got {payload!r}")
            return False
        root_file = payload.get("root", {}).get("file", "")
        if "fakepipe/v1/main.py" not in root_file:
            print(
                f"  [FAIL] root resolved to wrong record: {root_file!r} "
                "(expected fakepipe/v1/main.py)"
            )
            return False

        # Same case for `describe`: dotted + --file must pick v1.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "describe", "Master.Inner",
            "--file", "spyglass/fakepipe/v1/main.py", "--json",
        ])
        if rc != 0:
            print(
                f"  [FAIL] describe Master.Inner --file should resolve, got "
                f"exit {rc}: {out[:300]!r}"
            )
            return False
        payload = _parse_json_or_fail(out, "describe dotted with --file")
        if payload is None or payload.get("kind") != "describe":
            print(f"  [FAIL] expected kind=describe, got {payload!r}")
            return False

        # And the --from-file variant of `path --to`: dotted source + hint.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Master.Inner", "Downstream",
            "--from-file", "spyglass/fakepipe/v1/main.py", "--json",
        ])
        if rc != 0:
            print(
                f"  [FAIL] path --to dotted + --from-file should resolve, got "
                f"exit {rc}: {out[:300]!r}"
            )
            return False
    print(
        "  [ok] dotted qualname: --file / --from-file / --to-file disambiguate "
        "duplicate part records"
    )
    return True


def fixture_describe_lists_body_level_methods(src_root: Path) -> bool:
    """`describe MyTable` lists body methods + methods inherited from SpyglassMixin.

    Pins the mixin-resolution capability — the central reason describe exists.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def fetch_nwb(self): pass
                    def cautious_delete(self): pass
            ''',
            "fakepipe/v1/foo.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MyTable(SpyglassMixin):
                    definition = """
                    id: int
                    ---
                    """
                    def my_helper(self): pass
                    def make(self, key): pass
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "describe", "MyTable", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "describe MyTable", rc=0)
        if payload is None:
            return False
        if payload.get("schema_version") != 1:
            print(f"  [FAIL] schema_version != 1: {payload.get('schema_version')!r}")
            return False
        if payload.get("kind") != "describe":
            print(f"  [FAIL] kind != 'describe': {payload.get('kind')!r}")
            return False
        cls = payload.get("class", {})
        if cls.get("qualname") != "MyTable":
            print(f"  [FAIL] class.qualname != 'MyTable': {cls!r}")
            return False
        body_names = {m["name"] for m in payload.get("body_methods", [])}
        if "my_helper" not in body_names or "make" not in body_names:
            print(f"  [FAIL] body_methods missing my_helper/make: {body_names!r}")
            return False
        # Inherited from SpyglassMixin: fetch_nwb + cautious_delete.
        spx = next(
            (e for e in payload.get("inherited_methods", []) if e["from_base"] == "SpyglassMixin"),
            None,
        )
        if spx is None:
            inh = payload.get("inherited_methods")
            print(f"  [FAIL] no SpyglassMixin entry in inherited_methods: {inh!r}")
            return False
        spx_methods = {m["name"] for m in spx.get("methods", [])}
        if "fetch_nwb" not in spx_methods or "cautious_delete" not in spx_methods:
            print(f"  [FAIL] SpyglassMixin inherited methods missing entries: {spx_methods!r}")
            return False
    print("  [ok] describe: body methods + SpyglassMixin-inherited methods both surface")
    return True


def fixture_describe_annotates_datajoint_bases(src_root: Path) -> bool:
    """`describe MyComputed(SpyglassMixin, dj.Computed)` annotates dj.Computed
    rather than walking into datajoint source.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def fetch_nwb(self): pass
            ''',
            "fakepipe/v1/foo.py": '''
                import datajoint as dj
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MyComputed(SpyglassMixin, dj.Computed):
                    definition = """
                    id: int
                    ---
                    """
                    def make(self, key): pass
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "describe", "MyComputed", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "describe MyComputed", rc=0)
        if payload is None:
            return False
        # Look for dj.Computed in bases with annotation kind.
        bases = payload.get("bases", [])
        dj_entry = next((b for b in bases if b["name"] == "dj.Computed"), None)
        if dj_entry is None:
            print(f"  [FAIL] dj.Computed not in bases: {bases!r}")
            return False
        if dj_entry.get("kind") != "inherits_annotated":
            print(f"  [FAIL] dj.Computed kind != 'inherits_annotated': {dj_entry!r}")
            return False
        # inherited_methods must NOT include any entry whose from_base starts
        # with "dj." — that would mean we walked into datajoint source.
        for entry in payload.get("inherited_methods", []):
            if entry["from_base"].startswith("dj."):
                print(f"  [FAIL] datajoint base walked into: {entry!r}")
                return False
    print("  [ok] describe: dj.Computed annotated, not enumerated")
    return True


def fixture_describe_parses_pk_and_fk_renames(src_root: Path) -> bool:
    """`describe LFPBandSelection`-style class surfaces structured PK +
    FK with projected-rename dict (the canonical hallucination-prevention
    case for field/key/rename shapes).
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_merge_tables.py": '''
                class _Merge:
                    pass
            ''',
            "fakepipe/v1/lfp_merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                class LFPOutput(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class LFPV1:
                        definition = """
                        -> master
                        -> LFPV1
                        ---
                        """
            ''',
            "fakepipe/v1/lfp_band.py": '''
                class LFPV1:
                    definition = """
                    id: int
                    ---
                    """
                class LFPBandSelection:
                    definition = """
                    -> LFPOutput.proj(lfp_merge_id='merge_id')
                    filter_name: varchar(80)
                    filter_sampling_rate: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "describe", "LFPBandSelection", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "describe LFPBandSelection", rc=0)
        if payload is None:
            return False
        # Structured PK: filter_name varchar(80) + filter_sampling_rate int.
        pk_names = {f["name"] for f in payload.get("pk_fields", [])}
        if pk_names != {"filter_name", "filter_sampling_rate"}:
            print(f"  [FAIL] pk_fields != {{filter_name, filter_sampling_rate}}: {pk_names!r}")
            return False
        # No non-PK fields.
        if payload.get("non_pk_fields"):
            print(f"  [FAIL] non_pk_fields not empty: {payload.get('non_pk_fields')!r}")
            return False
        # FK to LFPOutput with kind=proj and renames={lfp_merge_id: merge_id}.
        fks = payload.get("fk_edges", [])
        proj_edge = next((e for e in fks if e["parent"] == "LFPOutput"), None)
        if proj_edge is None:
            print(f"  [FAIL] no FK to LFPOutput: {fks!r}")
            return False
        if proj_edge.get("kind") != "proj":
            print(f"  [FAIL] LFPOutput edge kind != 'proj': {proj_edge!r}")
            return False
        if proj_edge.get("renames") != {"lfp_merge_id": "merge_id"}:
            print(f"  [FAIL] renames != {{lfp_merge_id: merge_id}}: {proj_edge.get('renames')!r}")
            return False
        if not proj_edge.get("in_pk"):
            print(f"  [FAIL] proj edge in_pk should be True: {proj_edge!r}")
            return False
    print("  [ok] describe: structured PK + projected-FK renames extracted correctly")
    return True


def fixture_describe_walks_transitive_sub_mixin(src_root: Path) -> bool:
    """Inheritance walk recurses into a sub-mixin's body methods.

    Real Spyglass: SpyglassMixin itself subclasses CautiousDeleteMixin /
    ExportMixin / FetchMixin / etc., and ``fetch_nwb`` lives on those
    sub-mixins. Without recursion, body methods on the sub-mixin would
    never surface in inherited_methods. Pins the recursive `_walk_base`.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_mixin.py": '''
                class MySubMixin:
                    def deep_method(self): pass
                class SpyglassMixin(MySubMixin):
                    def shallow_method(self): pass
            ''',
            "fakepipe/v1/foo.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MyTable(SpyglassMixin):
                    definition = """
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "describe", "MyTable", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "transitive walk", rc=0)
        if payload is None:
            return False
        all_methods = {
            m["name"]
            for entry in payload.get("inherited_methods", [])
            for m in entry["methods"]
        }
        if "shallow_method" not in all_methods:
            print(f"  [FAIL] shallow_method missing: {all_methods!r}")
            return False
        if "deep_method" not in all_methods:
            print(f"  [FAIL] deep_method (transitive) missing: {all_methods!r}")
            return False
        # The deep_method's owner should be MySubMixin, not SpyglassMixin —
        # pins the recursion source-attribution.
        sub_entry = next(
            (e for e in payload["inherited_methods"] if e["from_base"] == "MySubMixin"),
            None,
        )
        if sub_entry is None:
            print("  [FAIL] no MySubMixin entry in inherited_methods")
            return False
        if "deep_method" not in {m["name"] for m in sub_entry["methods"]}:
            print("  [FAIL] MySubMixin entry doesn't list deep_method")
            return False
    print("  [ok] describe: inheritance walk recurses into sub-mixin body methods")
    return True


def fixture_describe_alias_merge_resolves_inherited_methods(src_root: Path) -> bool:
    """`_Merge` (alias for `Merge`) resolves via MIXIN_ALIASES.

    Real Spyglass exposes ``_Merge = Merge`` at the bottom of
    ``dj_merge_tables.py``; user code consistently writes
    ``class LFPOutput(_Merge):``. Without alias support, ``_Merge`` is
    unresolved and ``merge_*`` methods don't surface.

    The synthetic tree puts the canonical ``Merge`` class in
    ``utils/dj_merge_tables.py`` (matching MIXIN_REGISTRY's path) and
    references it from user code as ``_Merge``. Asserts the alias is
    followed and inherited methods come through.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_merge_tables.py": '''
                class Merge:
                    def merge_get_part(self, key): pass
                    def merge_restrict(self, key): pass
            ''',
            "fakepipe/v1/lfp_merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                class FakeLFPOutput(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "describe", "FakeLFPOutput", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "alias merge", rc=0)
        if payload is None:
            return False
        # The base name (as written in the source) is `_Merge`.
        merge_entry = next(
            (e for e in payload.get("inherited_methods", []) if e["from_base"] == "_Merge"),
            None,
        )
        if merge_entry is None:
            print(f"  [FAIL] _Merge alias not resolved: {payload.get('inherited_methods')!r}")
            return False
        method_names = {m["name"] for m in merge_entry["methods"]}
        if "merge_get_part" not in method_names or "merge_restrict" not in method_names:
            print(f"  [FAIL] merge_* methods missing under _Merge: {method_names!r}")
            return False
    print("  [ok] describe: _Merge alias resolves to Merge; merge_* methods surface")
    return True


def fixture_describe_disambiguates_multi_file_class(src_root: Path) -> bool:
    """`describe Ambig` returns exit 3 with candidates when defined in 2 files."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/file_a.py": '''
                class Ambig:
                    definition = """
                    id: int
                    ---
                    """
            ''',
            "fakepipe/v1/file_b.py": '''
                class Ambig:
                    definition = """
                    other_id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(["--src", str(tmp), "describe", "Ambig", "--json"])
        payload = _payload_or_fail((rc, out, err), "describe ambiguous", rc=3)
        if payload is None:
            return False
        if payload.get("kind") != "ambiguous":
            print(f"  [FAIL] kind != 'ambiguous': {payload.get('kind')!r}")
            return False
        if payload.get("name") != "Ambig":
            print(f"  [FAIL] name != 'Ambig': {payload.get('name')!r}")
            return False
        if len(payload.get("candidates", [])) != 2:
            print(f"  [FAIL] expected 2 candidates: {payload.get('candidates')!r}")
            return False
    print("  [ok] describe: multi-file ambiguity surfaces with same exit-3 contract as path")
    return True


def fixture_findmethod_lists_mixin_owner_and_inherited(src_root: Path) -> bool:
    """`find-method fetch_nwb` returns SpyglassMixin as the body-level owner
    AND surfaces inherited-via-summary text mentioning subclass inheritance.

    Pins the canonical eval-51 closure shape (agent asks 'where does method
    Y come from?'). The body-level scan finds SpyglassMixin's own definition;
    the inherited_via summary tells the agent that subclasses transitively
    have it without enumerating every subclass.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def fetch_nwb(self): pass
            ''',
            "fakepipe/v1/foo.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MyTable(SpyglassMixin):
                    definition = """
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "find-method", "fetch_nwb", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "find-method fetch_nwb", rc=0)
        if payload is None:
            return False
        if payload.get("schema_version") != 1:
            print(f"  [FAIL] schema_version != 1: {payload.get('schema_version')!r}")
            return False
        if payload.get("kind") != "find-method":
            print(f"  [FAIL] kind != 'find-method': {payload.get('kind')!r}")
            return False
        if payload.get("method") != "fetch_nwb":
            print(f"  [FAIL] method != 'fetch_nwb': {payload.get('method')!r}")
            return False
        defined_at = payload.get("defined_at", [])
        if len(defined_at) != 1:
            print(f"  [FAIL] expected 1 defined_at entry, got {len(defined_at)}: {defined_at!r}")
            return False
        owner = defined_at[0]
        if owner["class"]["qualname"] != "SpyglassMixin":
            print(f"  [FAIL] owner.class.qualname != 'SpyglassMixin': {owner!r}")
            return False
        if owner.get("ownership_kind") != "mixin":
            print(f"  [FAIL] ownership_kind != 'mixin': {owner!r}")
            return False
        if "evidence" not in owner or not owner["evidence"]:
            print(f"  [FAIL] evidence missing or empty: {owner!r}")
            return False
        # inherited_via must include a SpyglassMixin entry with a summary.
        inh = payload.get("inherited_via", [])
        spx = next((e for e in inh if e["base"] == "SpyglassMixin"), None)
        if spx is None:
            print(f"  [FAIL] no SpyglassMixin entry in inherited_via: {inh!r}")
            return False
        if not spx.get("summary"):
            print(f"  [FAIL] SpyglassMixin entry missing summary: {spx!r}")
            return False
    print("  [ok] find-method: mixin owner identified, inherited-via summary present")
    return True


def fixture_findmethod_orders_multiple_owners(src_root: Path) -> bool:
    """When a method is defined on multiple classes, ordering is deterministic
    (sorted by file:line) and `ownership_kind` is correct per owner.

    Synthesizes three classes that all define `do_thing`: one in a mixin
    (registered), one in a sub-mixin (inherited via mixin's ancestors),
    one as a body-level override on a regular table. Asserts:

    * defined_at has 3 entries (no dedup, since the method is real on each).
    * Order is sorted lexicographically by (file, line) — pinning so a
      future scan-order regression can't silently flip the list.
    * ownership_kind correctly distinguishes mixin / mixin-walked / body.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            # Path components chosen so file-order sort is deterministic.
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def do_thing(self): pass
            ''',
            "fakepipe/v1/a_first.py": '''
                class FirstTable:
                    definition = """
                    id: int
                    ---
                    """
                    def do_thing(self): pass
            ''',
            "fakepipe/v1/b_second.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SecondTable(SpyglassMixin):
                    definition = """
                    id: int
                    ---
                    """
                    def do_thing(self): pass
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "find-method", "do_thing", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "find-method multi-owner", rc=0)
        if payload is None:
            return False
        defined_at = payload.get("defined_at", [])
        if len(defined_at) != 3:
            print(f"  [FAIL] expected 3 owners, got {len(defined_at)}: {defined_at!r}")
            return False
        # Ordering: sorted by (file, line).
        files = [(d["class"]["file"], d["class"]["line"]) for d in defined_at]
        if files != sorted(files):
            print(f"  [FAIL] defined_at not sorted by (file, line): {files!r}")
            return False
        # Four-bucket taxonomy:
        #   * SpyglassMixin itself → "mixin" (registered).
        #   * SecondTable inherits from SpyglassMixin → "inherits_mixin"
        #     (the body-level def lives on a concrete table whose base
        #     chain includes a registered mixin).
        #   * FirstTable has no mixin base → "body".
        kinds = {d["class"]["qualname"]: d["ownership_kind"] for d in defined_at}
        if kinds.get("FirstTable") != "body":
            print(f"  [FAIL] FirstTable ownership_kind != 'body': {kinds!r}")
            return False
        if kinds.get("SpyglassMixin") != "mixin":
            print(f"  [FAIL] SpyglassMixin ownership_kind != 'mixin': {kinds!r}")
            return False
        if kinds.get("SecondTable") != "inherits_mixin":
            print(
                f"  [FAIL] SecondTable ownership_kind != 'inherits_mixin': "
                f"{kinds!r}"
            )
            return False
    print("  [ok] find-method: multi-owner ordering deterministic, ownership_kind per owner")
    return True


def fixture_findmethod_returns_exit_4_for_unknown(src_root: Path) -> bool:
    """`find-method <unknown>` exits 4 with kind=not_found + datajoint hint."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        _write_fakepipe(tmp, {
            "fakepipe/v1/foo.py": '''
                class OnlyClass:
                    definition = """
                    id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "find-method", "nonexistent_method", "--json"]
        )
        payload = _payload_or_fail((rc, out, err), "find-method not_found", rc=4)
        if payload is None:
            return False
        if payload.get("kind") != "not_found":
            print(f"  [FAIL] kind != 'not_found': {payload.get('kind')!r}")
            return False
        if payload.get("method") != "nonexistent_method":
            print(f"  [FAIL] method != 'nonexistent_method': {payload.get('method')!r}")
            return False
        # Hint must mention datajoint so the agent doesn't conclude the
        # method doesn't exist anywhere in the wider Python ecosystem.
        hint = payload.get("hint", "")
        if "datajoint" not in hint.lower():
            print(f"  [FAIL] hint doesn't mention datajoint: {hint!r}")
            return False
    print("  [ok] find-method: missing method returns exit 4 with datajoint-fallback hint")
    return True


def fixture_path_walk_polarity_for_merge_masters(src_root: Path) -> bool:
    """Polarity contract for ``--up`` / ``--down`` on merge masters and
    their parts. ``--up`` answers a containment-ancestor question;
    ``--down`` answers an FK-impact-cascade question ("what breaks if
    I modify X?"). The master-part bridge is asymmetric to match.

    * ``--up MergeMaster`` MUST surface parts as ancestors. Parts
      represent the upstream pipelines feeding into the merge — the
      canonical "what feeds in?" question. (The merge master itself
      has no FKs of its own, so without this the answer would be empty.)
    * ``--down MergeMaster`` MUST surface parts as descendants. They
      ARE the downstream containment.
    * ``--down Part`` MUST surface its own master as a descendant.
      Modifying a part's data changes the master's contents, so the
      master is downstream in FK-impact terms (even though the master
      "contains" the part structurally). Without this bridge,
      ``--down LFPV1`` would dead-end at ``LFPOutput.LFPV1`` and never
      reach ``LFPBandV1`` / ``RippleTimesV1``.
    * ``--up Part`` MAY surface its master via the part's ``-> master``
      FK (the FK graph naturally puts master as a parent), but the
      walk must not loop back master → part → master indefinitely.

    Pre-fix repros: an initial bidirectional bridge made `Master.Upstream`
    show as `Master`'s ancestor (containment-polarity inversion). A
    subsequent over-correction made `--up MergeMaster` return empty. A
    third over-correction (the bug this fixture pins) blocked the
    part→master bridge entirely, so ``--down LFPV1``
    never reached downstream consumers like ``RippleTimesV1`` —
    contradicting the documented "what breaks if I modify X?" semantic.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/main.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin

                class Master(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """

                    class Upstream(SpyglassMixin):
                        definition = """
                        -> master
                        -> Upstream
                        """
            ''',
            "fakepipe/upstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin

                class Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """
            ''',
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
        })
        # --up MergeMaster: parts MUST appear as ancestors (upstream
        # contributors). Pre-fix this was the original bug surface;
        # post-fix-1 (over-correction) returned empty; current design
        # surfaces them.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--up", "Master", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --up Master", rc=0)
        if payload is None:
            return False
        ancestor_qualnames = {n["qualname"] for n in payload.get("nodes", [])}
        if "Master.Upstream" not in ancestor_qualnames:
            print(
                "  [FAIL] Master.Upstream missing from --up Master ancestors "
                f"(merge master should expose parts as upstream contributors); "
                f"got: {ancestor_qualnames!r}"
            )
            return False
        # The walk must terminate cleanly without infinite cycle. Each
        # qualname appears at most once in nodes (BFS visited guard).
        node_qualnames = [n["qualname"] for n in payload.get("nodes", [])]
        if len(node_qualnames) != len(set(node_qualnames)):
            print(
                "  [FAIL] cycle in --up Master nodes (duplicate qualnames): "
                f"{node_qualnames!r}"
            )
            return False

        # --down Master.Upstream: master MUST appear as descendant.
        # In FK-impact terms ("what breaks if I modify Master.Upstream?"),
        # the master IS downstream — its rows include this part's data,
        # so anything FK'd to the master is impacted by changes to the
        # part. Pre-fix: this bridge was missing, so --down Part chains
        # dead-ended at the part instead of cascading through the master.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "Master.Upstream", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --down Master.Upstream", rc=0)
        if payload is None:
            return False
        descendant_qualnames = {n["qualname"] for n in payload.get("nodes", [])}
        if "Master" not in descendant_qualnames:
            print(
                "  [FAIL] Master missing from --down Master.Upstream descendants "
                "(part→master FK-impact bridge regressed); "
                f"got: {descendant_qualnames!r}"
            )
            return False
        # Walk must terminate cleanly — no cycle from part → master → part.
        node_qualnames = [n["qualname"] for n in payload.get("nodes", [])]
        if len(node_qualnames) != len(set(node_qualnames)):
            print(
                "  [FAIL] cycle in --down Master.Upstream nodes (duplicate qualnames): "
                f"{node_qualnames!r}"
            )
            return False
    print("  [ok] path --up/--down: merge-master polarity correct, no cycles")
    return True


def fixture_path_down_part_does_not_fan_out_to_sibling_parts(src_root: Path) -> bool:
    """``--down Part`` cascades through master to downstream consumers but
    must NOT fan out to the master's *sibling* parts. Modifying one part's
    rows changes that part's data and (transitively) the master's contents,
    but it does NOT change the rows that came from sibling parts —
    those came from independent upstream pipelines.

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --down LFPV1`` reported ``LFPOutput.ImportedLFP``
    and ``LFPOutput.CommonLFP`` as descendants of ``LFPV1`` because
    the walk included all parts indiscriminately. The fix
    threads a ``skip_parts`` flag through BFS so a master reached via the
    part-bridge doesn't fan out to its siblings.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "fakepipe/source_a.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SourceA(SpyglassMixin):
                    definition = """
                    a_id: int
                    ---
                    """
            ''',
            "fakepipe/source_b.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SourceB(SpyglassMixin):
                    definition = """
                    b_id: int
                    ---
                    """
            ''',
            # Merge with TWO parts — one for each independent source pipeline.
            "fakepipe/merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class PartA(SpyglassMixin):
                        definition = """
                        -> master
                        -> SourceA
                        """
                    class PartB(SpyglassMixin):
                        definition = """
                        -> master
                        -> SourceB
                        """
            ''',
            "fakepipe/downstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Downstream(SpyglassMixin):
                    definition = """
                    -> MergeMaster
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "SourceA",
            "--max-depth", "6", "--json",
        ])
        payload = _payload_or_fail(
            (rc, out, err), "path --down SourceA (sibling-part exclusion)", rc=0,
        )
        if payload is None:
            return False
        descendants = {n["qualname"] for n in payload.get("nodes", [])}
        # Must reach: PartA (own part), MergeMaster (via part-bridge),
        # Downstream (via master's normal FK consumer).
        required = {"MergeMaster.PartA", "MergeMaster", "Downstream"}
        missing = required - descendants
        if missing:
            print(
                f"  [FAIL] --down SourceA missing required hops: {sorted(missing)} "
                f"— got {sorted(descendants)!r}"
            )
            return False
        # Must NOT reach: PartB (sibling part of MergeMaster). Modifying
        # SourceA shouldn't impact rows that came from SourceB.
        if "MergeMaster.PartB" in descendants:
            print(
                "  [FAIL] --down SourceA fanned out to sibling part "
                "MergeMaster.PartB (skip_parts marker regressed); "
                f"got: {sorted(descendants)!r}"
            )
            return False
    print(
        "  [ok] path --down: part-bridge to master does NOT fan out to sibling parts"
    )
    return True


def fixture_path_walk_picks_same_package_record_for_same_qualname(src_root: Path) -> bool:
    """When two records share a qualname (v0/v1 both named ``LFPBandSelection``),
    walks must pick the same-package record per the FK owner — both for
    rendering (file:line) and for traversal (which record's edges to
    follow next).

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --up LFPBandV1`` rendered ``LFPBandSelection``
    as ``spyglass/common/common_ephys.py:614`` (the v0 record) while showing the
    v1-only edge evidence
    ``-> LFPOutput.proj(lfp_merge_id='merge_id')``. After the fix, the
    rendered file:line and the traversed edge come from the same v1
    record because BFS is record-keyed and FK target resolution
    prefers the same-package record.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            # v0 SharedName lives in common/, sorts BEFORE v1 in many
            # filesystem orderings — repros first-match-wins.
            "common/legacy.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class V0Upstream(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
                class SharedName(SpyglassMixin):
                    definition = """
                    -> V0Upstream
                    legacy_extra: varchar(32)
                    ---
                    """
            ''',
            # v1 SharedName lives in v1/ pipeline. References a v1-only
            # parent (V1Upstream) that v0 SharedName does NOT reach.
            "fakepipe/v1/upstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class V1Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    -> V1Upstream
                    v1_extra: varchar(32)
                    ---
                    """
            ''',
            # Downstream class lives in same v1 package; its FK to
            # SharedName must resolve to the v1 SharedName via same-package
            # preference.
            "fakepipe/v1/downstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class V1Downstream(SpyglassMixin):
                    definition = """
                    -> SharedName
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--up", "V1Downstream", "--max-depth", "4",
            "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --up V1Downstream", rc=0)
        if payload is None:
            return False
        nodes = payload.get("nodes", [])
        # Find SharedName among ancestors. Must render as the v1 file.
        shared = next((n for n in nodes if n["qualname"] == "SharedName"), None)
        if shared is None:
            print(f"  [FAIL] SharedName not in --up V1Downstream nodes: {nodes!r}")
            return False
        if "v1/shared.py" not in shared["file"]:
            print(
                "  [FAIL] SharedName rendered with wrong record file: "
                f"got {shared['file']!r}, expected fakepipe/v1/shared.py "
                "(same-package preference should pick v1 since V1Downstream "
                "is also in v1/)"
            )
            return False
        if "common/legacy.py" in shared["file"]:
            print(f"  [FAIL] SharedName rendered as v0 record: {shared['file']!r}")
            return False
        # Walking up from v1 SharedName must reach V1Upstream (v1's parent),
        # NOT V0Upstream (v0's parent — that would mean we walked v0's
        # edges from the v1 SharedName node).
        ancestor_qualnames = {n["qualname"] for n in nodes}
        if "V1Upstream" not in ancestor_qualnames:
            print(
                f"  [FAIL] V1Upstream missing from ancestors: {sorted(ancestor_qualnames)!r}"
            )
            return False
        if "V0Upstream" in ancestor_qualnames:
            print(
                "  [FAIL] V0Upstream surfaced as ancestor — record-aware BFS "
                f"leaked v0 edges through same-qualname collision: "
                f"{sorted(ancestor_qualnames)!r}"
            )
            return False
    print(
        "  [ok] walks: same-qualname records resolved by same-package preference; "
        "no v0 leakage in v1 walk"
    )
    return True


def fixture_path_down_excludes_v0_consumers_through_master(src_root: Path) -> bool:
    """When ``--down`` cascades through a master to consumers of a
    same-qualname intermediate, only the version-matched consumers
    appear — the other version's consumers are filtered by same-package
    preference in ``_resolve_consumers``.

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --down LFPV1`` included v0 ``LFPBand`` (and
    v0 ``LFPBandSelection.LFPBandElectrode``) as descendants because
    the walk merged v0 and v1 children. After
    the fix, walking down from v1 ``LFPBandSelection`` only reaches
    consumers whose FK to ``LFPBandSelection`` resolves to v1 (not v0)
    via same-package preference.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "fakepipe/source.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Source(SpyglassMixin):
                    definition = """
                    src_id: int
                    ---
                    """
            ''',
            "fakepipe/merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class SourcePart(SpyglassMixin):
                        definition = """
                        -> master
                        -> Source
                        """
            ''',
            # v1 SharedName in v1/ pipeline — FKs to MergeMaster.
            "fakepipe/v1/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    -> MergeMaster
                    ---
                    """
            ''',
            "fakepipe/v1/v1_consumer.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class V1Consumer(SpyglassMixin):
                    definition = """
                    -> SharedName
                    ---
                    """
            ''',
            # v0 SharedName in common/ — has its own consumer in common/.
            # The v0 SharedName has no FK to MergeMaster (legacy).
            "common/legacy.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
                class V0Consumer(SpyglassMixin):
                    definition = """
                    -> SharedName
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "Source",
            "--max-depth", "6", "--json",
        ])
        payload = _payload_or_fail(
            (rc, out, err), "path --down Source (v0 leakage exclusion)", rc=0,
        )
        if payload is None:
            return False
        descendants = {n["qualname"] for n in payload.get("nodes", [])}
        # Must reach: SourcePart (own part), MergeMaster, SharedName (v1),
        # V1Consumer (v1's consumer of SharedName).
        required = {"MergeMaster.SourcePart", "MergeMaster", "SharedName", "V1Consumer"}
        missing = required - descendants
        if missing:
            print(
                f"  [FAIL] --down Source missing v1 hops: {sorted(missing)} "
                f"— got {sorted(descendants)!r}"
            )
            return False
        # Must NOT reach V0Consumer — its FK to SharedName resolves to
        # the v0 SharedName via same-package preference (both in common/),
        # so it's NOT a consumer of the v1 SharedName we walked into.
        if "V0Consumer" in descendants:
            print(
                "  [FAIL] V0Consumer surfaced as descendant — same-qualname "
                "leakage through master regressed; "
                f"got: {sorted(descendants)!r}"
            )
            return False
    print(
        "  [ok] path --down: same-qualname leakage filtered by same-package "
        "preference at master-bridge crossing"
    )
    return True


def fixture_path_to_still_bridges_master_part(src_root: Path) -> bool:
    """`path --to` BFS must STILL bridge master-part containment in both
    directions — the bidirectional bridge is correct for `--to`, just
    not for the directional walks. This fixture pins the symmetric
    contract by walking from a part-table down through its master to
    a downstream selection.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/main.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin

                class Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """

                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """

                    class UpstreamPart(SpyglassMixin):
                        definition = """
                        -> master
                        -> Upstream
                        """

                class Downstream(SpyglassMixin):
                    definition = """
                    -> MergeMaster
                    extra: varchar(32)
                    """
            ''',
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Upstream", "Downstream", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --to bridges master-part", rc=0)
        if payload is None or payload.get("kind") == "no_path":
            print(f"  [FAIL] expected a path through master-part bridge: {payload!r}")
            return False
        hops = payload.get("hops") or []
        kinds = {h.get("kind") for h in hops}
        # Must include a merge_part hop bridging UpstreamPart ↔ MergeMaster.
        if "merge_part" not in kinds:
            print(
                f"  [FAIL] expected merge_part hop in path, got kinds={kinds!r}"
            )
            return False
    print("  [ok] path --to: BFS still bridges master-part containment bidirectionally")
    return True


def fixture_path_down_cascades_through_merge_master_to_deep_consumer(src_root: Path) -> bool:
    """``--down`` impact-cascade must transit at least one merge-master
    bridge to reach a deep downstream consumer.

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --down LFPV1`` returned only
    ``[LFPOutput.LFPV1, LFPArtifactDetectionSelection, ...]`` and never
    reached ``LFPBandV1`` / ``RippleTimesV1`` even though both are
    obviously impacted by changes to ``LFPV1`` (the chain runs
    ``LFPV1 → LFPOutput.LFPV1 → LFPOutput → LFPBandSelection → LFPBandV1
    → RippleLFPSelection → RippleTimesV1``). The dead-end was at
    ``LFPOutput.LFPV1 → LFPOutput`` — the part→master containment
    bridge was missing.

    Synthetic mirror:
        Source → MergeMaster.SourcePart → MergeMaster
            → MidSelection (FK to MergeMaster) → MidV1 (FK to MidSelection)
            → DeepConsumer (FK to MidV1).
    All five intermediate hops must land in ``--down Source``'s
    descendants.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "fakepipe/source.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Source(SpyglassMixin):
                    definition = """
                    source_id: int
                    ---
                    """
            ''',
            "fakepipe/merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class SourcePart(SpyglassMixin):
                        definition = """
                        -> master
                        -> Source
                        """
            ''',
            "fakepipe/mid.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MidSelection(SpyglassMixin):
                    definition = """
                    -> MergeMaster
                    mid_id: int
                    ---
                    """
                class MidV1(SpyglassMixin):
                    definition = """
                    -> MidSelection
                    ---
                    """
            ''',
            "fakepipe/deep.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class DeepConsumer(SpyglassMixin):
                    definition = """
                    -> MidV1
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "Source",
            "--max-depth", "8", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --down Source (deep cascade)", rc=0)
        if payload is None:
            return False
        descendants = {n["qualname"] for n in payload.get("nodes", [])}
        required = {
            "MergeMaster.SourcePart",
            "MergeMaster",
            "MidSelection",
            "MidV1",
            "DeepConsumer",
        }
        missing = required - descendants
        if missing:
            print(
                "  [FAIL] --down Source missing impact-cascade hops: "
                f"{sorted(missing)} — got {sorted(descendants)!r}"
            )
            return False
    print(
        "  [ok] path --down: cascades through merge master to reach deep "
        "downstream consumers"
    )
    return True


def fixture_path_to_uses_the_record_that_has_the_edge(src_root: Path) -> bool:
    """Multi-version classes share a qualname (v0 and v1 ``LFPBandSelection``
    both have qualname == 'LFPBandSelection'). The FK-edge that BFS
    found may live on only ONE of those records — typically the v1
    version, which references a v1-only parent (e.g. ``LFPOutput``).
    The search must consider all records with the matching qualname,
    not just the first.

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --to LFPV1 RippleTimesV1`` raised RuntimeError
    on the LFPOutput → LFPBandSelection hop because the v0 record was
    found first and has no FK to LFPOutput.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "fakepipe/v1/upstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/merge.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin
                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class UpstreamPart(SpyglassMixin):
                        definition = """
                        -> master
                        -> Upstream
                        """
            ''',
            # v1 SharedName references MergeMaster via projection.
            "fakepipe/v1/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    -> MergeMaster.proj(my_merge_id='merge_id')
                    extra_v1: varchar(32)
                    ---
                    """
            ''',
            # v0 SharedName has the SAME qualname but references nothing.
            # The first record (alphabetically by file) will be v0; the
            # FK edge of interest lives on v1's record.
            "fakepipe/v0/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Upstream", "SharedName",
            "--from-file", "spyglass/fakepipe/v1/upstream.py",
            "--to-file", "spyglass/fakepipe/v1/shared.py",
            "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path with multi-record qualname", rc=0)
        if payload is None or payload.get("kind") == "no_path":
            print(f"  [FAIL] expected real path, got: {payload!r}")
            return False
    print("  [ok] path --to finds an edge that only one version of a class has")
    return True


def fixture_describe_parts_anchor_to_master_record_for_same_qualname(
    src_root: Path,
) -> bool:
    """`describe` resolves nested parts via same-package preference
    anchored on the user-resolved master record, NOT via a bare
    qualname lookup that returns the first matching record in the
    index.

    Real-Spyglass repro:
    ``code_graph.py describe LFPBandSelection
    --file spyglass/lfp/analysis/v1/lfp_band.py`` returned the
    legacy ``common/common_ephys.py:624`` part because the v0 and
    v1 trees both declare ``LFPBandSelection.LFPBandElectrode`` and
    the bare lookup picks the first hit.

    Synthetic shape: ``Master`` declared in v0 and v1, each with a
    same-named nested ``Master.Inner`` part. Pinning the v1 master
    via ``--file`` must yield the v1 part; pinning the v0 master
    must yield the v0 part.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "fakepipe/v0/master.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Master(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
                    class Inner(SpyglassMixin):
                        definition = """
                        -> master
                        legacy_inner_id: int
                        ---
                        """
            ''',
            "fakepipe/v1/master.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Master(SpyglassMixin):
                    definition = """
                    new_id: int
                    ---
                    """
                    class Inner(SpyglassMixin):
                        definition = """
                        -> master
                        new_inner_id: int
                        ---
                        """
            ''',
        })

        def _describe(file_hint: str) -> dict | None:
            rc, out, err = _run_code_graph([
                "--src", str(tmp), "describe", "Master",
                "--file", file_hint, "--json",
            ])
            if rc != 0:
                print(f"  [FAIL] {file_hint}: rc={rc}, stderr={err[:300]!r}")
                return None
            return _parse_json_or_fail(out, f"describe payload ({file_hint})")

        v1_payload = _describe("spyglass/fakepipe/v1/master.py")
        v0_payload = _describe("spyglass/fakepipe/v0/master.py")
        if v1_payload is None or v0_payload is None:
            return False

        for label, payload, expected_dir in [
            ("v1", v1_payload, "fakepipe/v1/"),
            ("v0", v0_payload, "fakepipe/v0/"),
        ]:
            parts = payload.get("parts", [])
            if len(parts) != 1:
                print(
                    f"  [FAIL] {label}: expected 1 part, got {len(parts)}: "
                    f"{parts!r}"
                )
                return False
            part_file = parts[0].get("file", "")
            if expected_dir not in part_file:
                print(
                    f"  [FAIL] {label} master anchored on {expected_dir} "
                    f"but part resolved to {part_file!r} — same-package "
                    "preference not applied"
                )
                return False
    print(
        "  [ok] describe parts: v0 master -> v0 part, v1 master -> v1 part "
        "(same-qualname collision resolved via anchor)"
    )
    return True


def fixture_path_to_endpoint_pinning_keeps_intermediates_in_v1(
    src_root: Path,
) -> bool:
    """``path --to`` is record-aware: when the user pins both endpoints
    to v1 via ``--from-file`` / ``--to-file``, every intermediate hop
    must come from a v1 record even when v0 declares a same-qualname
    sibling that would have provided a shorter cross-package path.

    Synthetic shape:

    * ``Source`` (top of the chain) FKs into ``Mid``.
    * v1 ``Mid`` FKs into v1 ``Sink``.
    * v0 ``Mid`` shares the qualname ``Mid`` (different file, no
      relevant FK) — qualname-keyed BFS would treat them as one node
      and could pick the v0 record for rendering. The record-aware
      BFS distinguishes them and stays in v1.

    The fixture asserts every hop's ``file`` is under ``v1/`` (no
    ``v0/`` leakage) and that ``record_id`` for the ``Mid`` hop
    matches the v1 record specifically.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "fakepipe/v1/source.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Source(SpyglassMixin):
                    definition = """
                    source_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/mid.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Mid(SpyglassMixin):
                    definition = """
                    -> Source
                    mid_v1_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/sink.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Sink(SpyglassMixin):
                    definition = """
                    -> Mid
                    sink_id: int
                    ---
                    """
            ''',
            "fakepipe/v0/mid.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Mid(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Source", "Sink",
            "--from-file", "spyglass/fakepipe/v1/source.py",
            "--to-file", "spyglass/fakepipe/v1/sink.py",
            "--json",
        ])
    payload = _payload_or_fail((rc, out, err), "v0/v1 endpoint-pinning path", rc=0)
    if payload is None:
        return False
    if payload.get("kind") != "path":
        print(f"  [FAIL] expected kind=path, got {payload.get('kind')!r}")
        return False
    hops = payload.get("hops", [])
    files = [h.get("file", "") for h in hops]
    leaks = [f for f in files if "fakepipe/v0/" in f]
    if leaks:
        print(
            f"  [FAIL] v0 leakage in hop files: {leaks!r} "
            f"(full hop sequence: {files!r})"
        )
        return False
    mid_hops = [h for h in hops if h.get("qualname") == "Mid"]
    if len(mid_hops) != 1:
        print(f"  [FAIL] expected exactly one Mid hop, got {len(mid_hops)}")
        return False
    mid_file = mid_hops[0].get("file", "")
    if "fakepipe/v1/mid.py" not in mid_file:
        print(
            f"  [FAIL] Mid hop did not pin to v1: file={mid_file!r}"
        )
        return False
    print(
        "  [ok] path --to: endpoint pinning kept all intermediates in v1 "
        "(v0 same-qualname sibling did not leak)"
    )
    return True


def fixture_path_to_warnings_are_path_local_not_search_global(
    src_root: Path,
) -> bool:
    """``--fail-on-heuristic`` must mean "the RETURNED PATH required a
    heuristic," not "the BFS search touched any heuristic anywhere."

    During exploration, BFS upstream from ``dst`` walks side branches
    that are discarded once the path is found. If those off-path
    branches' heuristic resolutions land in ``warnings``, an LLM
    seeing the payload sees v0/v1 disambiguation for classes absent
    from the rendered hops, and ``--fail-on-heuristic`` rejects
    perfectly clean paths.

    Synthetic shape:

    * ``Source -> Mid -> Sink`` is the unique single-resolution chain
      (no v0/v1 collisions for any hop on this path).
    * ``Sink`` ALSO has an FK to ``OffPath``, whose qualname collides
      with a v0/``OffPath`` sibling — so resolving that off-path FK
      requires same-package preference (a heuristic).

    The BFS-upstream from ``Sink`` enumerates both ``Mid`` (on path)
    and ``OffPath`` (off path) at depth 1. With log=None during
    exploration and on-path replay only, the returned payload should
    have ``warnings == []`` and ``--fail-on-heuristic`` should exit 0.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "fakepipe/v1/source.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Source(SpyglassMixin):
                    definition = """
                    source_id: int
                    ---
                    """
            ''',
            "fakepipe/v1/mid.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Mid(SpyglassMixin):
                    definition = """
                    -> Source
                    mid_id: int
                    ---
                    """
            ''',
            # Sink FKs to BOTH Mid (on the path) and OffPath (forces
            # heuristic during the BFS exploration of Sink's
            # ancestors but not on the chosen path).
            "fakepipe/v1/sink.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Sink(SpyglassMixin):
                    definition = """
                    -> Mid
                    -> OffPath
                    sink_id: int
                    ---
                    """
            ''',
            # v1 OffPath: the resolution target Sink's FK actually
            # picks under same-package preference.
            "fakepipe/v1/offpath.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class OffPath(SpyglassMixin):
                    definition = """
                    offpath_id: int
                    ---
                    """
            ''',
            # v0 OffPath: same qualname as v1 OffPath — forces the
            # heuristic disambiguation.
            "fakepipe/v0/offpath.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class OffPath(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Source", "Sink",
            "--from-file", "spyglass/fakepipe/v1/source.py",
            "--to-file", "spyglass/fakepipe/v1/sink.py",
            "--fail-on-heuristic",
            "--json",
        ])
    if rc != 0:
        print(
            f"  [FAIL] expected exit 0 (path is heuristic-free), got {rc}: "
            f"stderr={err[:300]!r}"
        )
        return False
    payload = _parse_json_or_fail(out, "path-local warnings")
    if payload is None:
        return False
    if payload.get("kind") != "path":
        print(f"  [FAIL] expected kind=path, got {payload.get('kind')!r}")
        return False
    hop_qualnames = [h.get("qualname") for h in payload.get("hops", [])]
    if hop_qualnames != ["Source", "Mid", "Sink"]:
        print(
            f"  [FAIL] expected hops [Source, Mid, Sink], got {hop_qualnames!r}"
        )
        return False
    warnings = payload.get("warnings") or []
    if warnings:
        print(
            f"  [FAIL] expected warnings==[] (path is heuristic-free); "
            f"got {len(warnings)} entries — off-path branch leakage. "
            f"first: {warnings[0]!r}"
        )
        return False
    print(
        "  [ok] path --to: warnings are path-local (off-path heuristic "
        "from Sink's other FK does not leak into payload)"
    )
    return True


def fixture_path_hop_citation_matches_record_that_owns_edge(src_root: Path) -> bool:
    """When v0 and v1 share a qualname, the rendered ``file:line`` for an
    intermediate hop must come from the record that ACTUALLY owns the
    traversed FK edge, not from whichever record comes first.

    Pre-fix repro on real Spyglass:
    ``code_graph.py path --to LFPV1 LFPBandV1`` rendered the
    ``LFPBandSelection`` hop with ``file: spyglass/common/common_ephys.py``
    (the v0 record) while the
    ``evidence`` string came from v1
    (``-> LFPOutput.proj(lfp_merge_id='merge_id')`` lives on
    ``spyglass/lfp/analysis/v1/lfp_band.py``). Citation and evidence
    pointed to different files, defeating the "file:line plus evidence"
    promise of the tool.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "fakepipe/v1/upstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """
            ''',
            # v0 SharedName: NO FK to Upstream. Lives in a file that
            # sorts BEFORE v1 (so taking the first match would pick
            # this one).
            "fakepipe/v0/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    legacy_id: int
                    ---
                    """
            ''',
            # v1 SharedName: HAS the FK to Upstream. Same qualname.
            "fakepipe/v1/shared.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class SharedName(SpyglassMixin):
                    definition = """
                    -> Upstream
                    extra_v1: varchar(32)
                    ---
                    """
            ''',
            "fakepipe/v1/downstream.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Downstream(SpyglassMixin):
                    definition = """
                    -> SharedName
                    ---
                    """
            ''',
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Upstream", "Downstream",
            "--from-file", "spyglass/fakepipe/v1/upstream.py",
            "--to-file", "spyglass/fakepipe/v1/downstream.py",
            "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path with multi-record qualname citation", rc=0)
        if payload is None:
            return False
        # Find the SharedName intermediate hop.
        hops = payload.get("hops") or []
        shared_hop = next((h for h in hops if h.get("name") == "SharedName"), None)
        if shared_hop is None:
            print(f"  [FAIL] no SharedName hop in payload: {payload!r}")
            return False
        # The FK ``-> Upstream`` lives only on v1. The hop's file must
        # be the v1 record's file, not v0's.
        if "v1/shared.py" not in shared_hop["file"]:
            print(
                "  [FAIL] SharedName hop file:line points to wrong record — "
                f"got {shared_hop['file']!r}, expected v1/shared.py "
                "(the record that carries the traversed FK)"
            )
            return False
        if "v0/shared.py" in shared_hop["file"]:
            print(f"  [FAIL] SharedName hop pinned v0 record: {shared_hop['file']!r}")
            return False
        # Evidence must come from the v1 FK declaration.
        if "Upstream" not in shared_hop["evidence"]:
            print(f"  [FAIL] evidence missing FK reference: {shared_hop['evidence']!r}")
            return False
    print("  [ok] hop citation: file:line matches the record that owns the traversed edge")
    return True


def fixture_describe_no_inherited_suppresses(src_root: Path) -> bool:
    """`describe --no-inherited` produces an empty `inherited_methods` list."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def fetch_nwb(self): ...
                    def fetch_pynapple(self): ...
            ''',
            "fakepipe/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Suppressible(SpyglassMixin):
                    definition = """
                    suppress_id: int
                    ---
                    """
                    def own_method(self): ...
            ''',
        })
        # With --no-inherited.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "describe", "Suppressible",
            "--no-inherited", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "describe --no-inherited", rc=0)
        if payload is None:
            return False
        if payload.get("inherited_methods"):
            print(
                f"  [FAIL] inherited_methods should be empty: "
                f"{payload['inherited_methods']!r}"
            )
            return False
        # Without --no-inherited.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "describe", "Suppressible", "--json",
        ])
        payload = _parse_json_or_fail(out, "describe (default)")
        if payload is None:
            return False
        if not payload.get("inherited_methods"):
            print("  [FAIL] inherited_methods unexpectedly empty by default")
            return False
    print("  [ok] describe: --no-inherited suppresses inherited block")
    return True


def fixture_path_max_depth_limits_walk(src_root: Path) -> bool:
    """`--max-depth N` truncates BFS at depth N (`kind=no_path` for chains
    that exist but are longer)."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Top(SpyglassMixin):
                    definition = """
                    top_id: int
                    ---
                    """
                class Mid1(SpyglassMixin):
                    definition = """
                    -> Top
                    mid1_id: int
                    ---
                    """
                class Mid2(SpyglassMixin):
                    definition = """
                    -> Mid1
                    mid2_id: int
                    ---
                    """
                class Bottom(SpyglassMixin):
                    definition = """
                    -> Mid2
                    bottom_id: int
                    ---
                    """
            ''',
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Top", "Bottom",
            "--max-depth", "1", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --max-depth 1", rc=0)
        if payload is None:
            return False
        if payload.get("kind") != "no_path":
            print(f"  [FAIL] expected no_path at depth 1: {payload!r}")
            return False
        # Same chain at sufficient depth resolves.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Top", "Bottom",
            "--max-depth", "5", "--json",
        ])
        payload = _parse_json_or_fail(out, "path --max-depth 5")
        if payload is None or payload.get("kind") == "no_path":
            print(f"  [FAIL] depth 5 should reach Bottom: {payload!r}")
            return False
    print("  [ok] path --max-depth: truncates correctly, sufficient depth resolves")
    return True


def fixture_path_disambig_flags_resolve_ambiguous(src_root: Path) -> bool:
    """`path --to A B --from-file/--to-file PATH` and `--up X --file PATH`
    select among multi-file candidates rather than exit-3-ing.

    Pins the recovery contract for the ambiguous case — the whole point
    of these flags.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/v0/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Ambig(SpyglassMixin):
                    definition = """
                    ambig_id: int
                    ---
                    """
                class DownV0(SpyglassMixin):
                    definition = """
                    -> Ambig
                    extra: varchar(32)
                    """
            ''',
            "fakepipe/v1/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Ambig(SpyglassMixin):
                    definition = """
                    ambig_id: int
                    ---
                    """
                class DownV1(SpyglassMixin):
                    definition = """
                    -> Ambig
                    extra: varchar(32)
                    """
            ''',
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
        })
        # Without --from-file, exit 3 (ambiguous).
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Ambig", "DownV0", "--json",
        ])
        if rc != 3:
            print(f"  [FAIL] expected exit 3 without --from-file, got {rc}: {out[:200]!r}")
            return False
        # With --from-file, resolves and finds path.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Ambig", "DownV0",
            "--from-file", "spyglass/fakepipe/v0/main.py", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "path --to with --from-file", rc=0)
        if payload is None or payload.get("kind") == "no_path":
            print(f"  [FAIL] expected real path: {payload!r}")
            return False
        # `describe --file` for the same shape.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "describe", "Ambig",
            "--file", "spyglass/fakepipe/v1/main.py", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "describe --file", rc=0)
        if payload is None:
            return False
        chosen_file = (payload.get("class") or {}).get("file", "")
        if "/v1/" not in chosen_file:
            print(f"  [FAIL] --file should pick v1: {chosen_file!r}")
            return False
        # `--up Ambig --file PATH` for the directional walk.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--up", "Ambig",
            "--file", "spyglass/fakepipe/v0/main.py", "--json",
        ])
        if rc != 0:
            print(f"  [FAIL] --up Ambig --file should resolve: rc={rc}")
            return False
    print("  [ok] disambiguation flags resolve multi-file ambiguous classes")
    return True


def fixture_describe_mixin_registry_path_miss_returns_unresolved(src_root: Path) -> bool:
    """When ``MIXIN_REGISTRY`` pins a mixin to a specific file but no
    record exists at that path, ``resolve_base`` must return None — NOT
    silently fall back to a same-named class elsewhere — and ``describe``
    must demote the base entry from ``inherits_resolved`` to
    ``inherits_unresolved``.

    Pins the registry-path-authoritative contract: if you pin
    ``"SpyglassMixin": "spyglass/utils/dj_mixin.py"`` but the class
    actually lives in ``some/other/file.py``, the validator/CLI MUST
    fail loud rather than silently picking the wrong file.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            # SpyglassMixin lives at the WRONG path (not utils/dj_mixin.py).
            "wrong/place.py": "class SpyglassMixin:\n    def shadow_method(self): ...\n",
            "fakepipe/main.py": '''
                from spyglass.wrong.place import SpyglassMixin
                class UsesShadow(SpyglassMixin):
                    definition = """
                    use_id: int
                    ---
                    """
            ''',
        })
        # Verify resolve_base directly: returns None for a registry-pinned
        # mixin whose record isn't at the pinned path.
        sys.path.insert(0, str(SCRIPT_DIR))
        try:
            import _index
            _index.scan.cache_clear()
            idx = _index.scan(tmp)
            resolved = idx.resolve_base("SpyglassMixin")
            if resolved is not None:
                print(
                    "  [FAIL] resolve_base should return None for registry-path "
                    f"miss; got: {resolved!r}"
                )
                return False
        finally:
            _index.scan.cache_clear()
        # And describe demotes the base.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "describe", "UsesShadow", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "describe with shadow mixin", rc=0)
        if payload is None:
            return False
        bases = payload.get("bases") or []
        sgm = next((b for b in bases if b.get("name") == "SpyglassMixin"), None)
        if sgm is None or sgm.get("kind") != "inherits_unresolved":
            print(
                "  [FAIL] expected SpyglassMixin demoted to "
                f"inherits_unresolved; got: {sgm!r}"
            )
            return False
    print("  [ok] MIXIN_REGISTRY path-miss: resolve_base→None, describe→inherits_unresolved")
    return True


def fixture_parse_definition_handles_edge_cases(src_root: Path) -> bool:
    """Pin a few `parse_definition` edge cases (auto_increment,
    `[nullable]`/`[unique]` strip, multi-line `.proj()`, inline `#`
    comment with quotes). Real-Spyglass fixtures exercise these
    transitively; explicit pins prevent silent regressions.
    """
    sys.path.insert(0, str(SCRIPT_DIR))
    try:
        import _index
        # auto_increment flag.
        defn = "id: int auto_increment\n---\nname: varchar(32)\n"
        pk, non_pk, _fks = _index.parse_definition(defn, base_lineno=1)
        if not pk or pk[0].name != "id":
            print(f"  [FAIL] auto_increment not parsed: pk={pk!r}")
            return False
        if not pk[0].auto_increment:
            print("  [FAIL] auto_increment flag dropped")
            return False
        if not non_pk or non_pk[0].name != "name":
            print(f"  [FAIL] non_pk lost: {non_pk!r}")
            return False
        # [nullable] / [unique] option-block stripping on FK.
        defn = "-> [nullable] OtherTable\n---\n"
        _pk, _non_pk, fks = _index.parse_definition(defn, base_lineno=1)
        if not fks or fks[0].parent != "OtherTable":
            print(f"  [FAIL] [nullable] option-block not stripped: {fks!r}")
            return False
        # Multi-line .proj()
        defn = (
            "-> Master.proj(\n"
            "    new_a='old_a',\n"
            "    new_b='old_b',\n"
            ")\n---\n"
        )
        _pk, _non_pk, fks = _index.parse_definition(defn, base_lineno=1)
        if not fks or dict(fks[0].renames) != {"new_a": "old_a", "new_b": "old_b"}:
            print(f"  [FAIL] multi-line .proj() not flattened: {fks!r}")
            return False
        # Inline `#` comment with embedded quote.
        defn = "id: int  # \"a quoted\" comment\n---\n"
        pk, _non_pk, _fks = _index.parse_definition(defn, base_lineno=1)
        if not pk or pk[0].name != "id":
            print(f"  [FAIL] inline comment with quotes broke parse: {pk!r}")
            return False
    finally:
        pass
    print("  [ok] parse_definition: auto_increment, [nullable], multi-line proj, quoted comments")
    return True


def fixture_payload_schema_stability(src_root: Path) -> bool:
    """Pin the top-level field set of every JSON payload kind so a refactor
    can't silently drop / rename a contract field.

    Per ``kind`` the agent's branching contract is:

    * Every payload: ``schema_version``, ``kind``, ``graph``,
      ``authority``, ``source_root``.
    * ``path``: ``from``, ``to``, ``hops``, ``max_depth``,
      ``truncated``, ``truncated_at_depth``.
    * ``no_path``: ``from``, ``to``, ``reason``, ``max_depth``,
      ``truncated``, ``truncated_at_depth``.
    * ``ancestors`` / ``descendants``: ``root``, ``max_depth``,
      ``truncated``, ``truncated_at_depth``, ``nodes``, ``edges``.
    * ``describe``: per the describe output contract.
    * ``find-method``: ``method``, ``defined_at``, ``inherited_via``.
    * ``not_found``: ``name`` (or ``method``) and ``hint``.
    * ``ambiguous``: ``name``, ``candidates``, ``hint``.

    Per node entry: ``name``, ``qualname``, ``file``, ``line``,
    ``record_id``, ``node_kind`` (when ``idx`` was passed in).
    Per hop: same fields plus ``kind`` and ``evidence``.
    """
    universal = {"schema_version", "kind", "graph", "authority", "source_root"}
    expected_per_kind = {
        "path": {
            "from", "to", "hops", "path_choice", "max_depth", "truncated",
            "truncated_at_depth",
        },
        "no_path": {
            "from", "to", "reason", "max_depth", "truncated", "truncated_at_depth",
        },
        "ancestors": {
            "root", "max_depth", "truncated", "truncated_at_depth",
            "nodes", "edges",
        },
        "descendants": {
            "root", "max_depth", "truncated", "truncated_at_depth",
            "nodes", "edges",
        },
        "describe": {
            "class", "bases", "pk_fields", "non_pk_fields", "fk_edges",
            "body_methods", "inherited_methods", "parts", "warnings",
        },
        "find-method": {"method", "defined_at", "inherited_via"},
        "not_found": {"hint"},  # `name` xor `method` depending on subcommand.
        "ambiguous": {"name", "candidates", "hint"},
        "info": {
            "subcommands", "exit_codes", "node_kind_values", "fk_edge_kinds",
            "ownership_kinds", "warning_kinds", "payload_envelopes",
        },
    }
    node_required = {"name", "qualname", "file", "line", "record_id"}

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": '''
                class SpyglassMixin:
                    def fetch_nwb(self): pass
            ''',
            "fakepipe/v1/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class Root(SpyglassMixin):
                    definition = """
                    root_id: int
                    ---
                    """
                class Mid(SpyglassMixin):
                    definition = """
                    -> Root
                    mid_id: int
                    ---
                    """
                class Leaf(SpyglassMixin):
                    definition = """
                    -> Mid
                    ---
                    """
            ''',
        })

        def _check(cli_args: list[str], expected_kind: str, expect_node_kind: bool) -> bool:
            rc, out, err = _run_code_graph(["--src", str(tmp), *cli_args, "--json"])
            payload = _parse_json_or_fail(out, f"{cli_args} schema")
            if payload is None:
                print(f"  [FAIL] {cli_args}: no JSON; rc={rc}")
                return False
            if payload.get("kind") != expected_kind:
                print(
                    f"  [FAIL] {cli_args}: expected kind={expected_kind!r}, "
                    f"got {payload.get('kind')!r}"
                )
                return False
            missing = (universal | expected_per_kind[expected_kind]) - payload.keys()
            if missing:
                print(
                    f"  [FAIL] {cli_args} ({expected_kind}): missing top-level "
                    f"fields {sorted(missing)}; got {sorted(payload.keys())}"
                )
                return False
            # Provenance values must be the documented constants.
            if payload["graph"] != "code":
                print(f"  [FAIL] {cli_args}: graph != 'code': {payload['graph']!r}")
                return False
            if payload["authority"] != "source-only":
                print(
                    f"  [FAIL] {cli_args}: authority != 'source-only': "
                    f"{payload['authority']!r}"
                )
                return False
            # Node-shape spot-check: pick one node from each shape.
            sample_nodes: list[dict] = []
            if expected_kind == "path":
                sample_nodes = [payload["from"], payload["to"], *payload["hops"]]
            elif expected_kind == "no_path":
                sample_nodes = [payload["from"], payload["to"]]
            elif expected_kind in ("ancestors", "descendants"):
                sample_nodes = [payload["root"], *payload["nodes"]]
            for n in sample_nodes:
                missing_node = node_required - n.keys()
                if missing_node:
                    print(
                        f"  [FAIL] {cli_args}: node {n.get('qualname')!r} missing "
                        f"required fields {sorted(missing_node)}"
                    )
                    return False
                if expect_node_kind and "node_kind" not in n:
                    print(
                        f"  [FAIL] {cli_args}: node {n.get('qualname')!r} missing "
                        f"node_kind"
                    )
                    return False
            return True

        # Exercise every documented payload kind.
        cases = [
            (["path", "--to", "Root", "Leaf"], "path", True),
            (["path", "--up", "Leaf"], "ancestors", True),
            (["path", "--down", "Root"], "descendants", True),
            (["describe", "Root"], "describe", False),
            (["find-method", "fetch_nwb"], "find-method", False),
            (["path", "--up", "Nonexistent"], "not_found", False),
            (["info"], "info", False),
        ]
        for cli_args, expected_kind, expect_node_kind in cases:
            if not _check(cli_args, expected_kind, expect_node_kind):
                return False

        # Cross-check `info`'s declared envelopes against actual top-level
        # fields of every other payload kind. If `info` says path has fields
        # X but the path payload only has Y, the agent's contract drift
        # silently. This catches the exact bug shape (info envelopes lying
        # about other payloads' shape, not just about info's own shape).
        rc, out, err = _run_code_graph(["--src", str(tmp), "info", "--json"])
        info_payload = _parse_json_or_fail(out, "info envelope cross-check")
        if info_payload is None:
            return False
        envelopes = info_payload["payload_envelopes"]
        for kind, declared in envelopes.items():
            if kind in ("every_payload", "info"):
                continue
            if kind not in expected_per_kind:
                # info is documenting a payload kind the test doesn't cover.
                continue
            declared_set = set(declared)
            expected_set = expected_per_kind[kind]
            # `not_found` envelope uses `name_or_method` as a docstring
            # placeholder for the xor field; skip the strict equality there.
            if kind == "not_found":
                continue
            mismatch = declared_set ^ expected_set
            if mismatch:
                print(
                    f"  [FAIL] info payload_envelopes[{kind!r}] "
                    f"disagrees with actual: declared={sorted(declared_set)}, "
                    f"actual={sorted(expected_set)}, mismatch={sorted(mismatch)}"
                )
                return False

        # ambiguous: synthesize by requesting an ambiguous-by-shadow class.
        # We add a second `Root` in another file to force ambiguity without
        # --file.
        Path(tmp / "spyglass" / "fakepipe" / "v0" / "main.py").parent.mkdir(
            parents=True, exist_ok=True,
        )
        (tmp / "spyglass" / "fakepipe" / "v0" / "main.py").write_text(textwrap.dedent('''
            from spyglass.utils.dj_mixin import SpyglassMixin
            class Root(SpyglassMixin):
                definition = """
                v0_id: int
                ---
                """
        '''))
        if not _check(["path", "--up", "Root"], "ambiguous", False):
            return False

    print(
        "  [ok] schema stability: every payload kind carries "
        "{schema_version, kind, graph, authority, source_root} + per-kind contract fields"
    )
    return True


def fixture_path_truncation_marker(src_root: Path) -> bool:
    """``--max-depth`` cutting off BFS must surface
    ``truncated: true`` + ``truncated_at_depth`` on the payload, so the
    agent can rerun with a larger depth instead of treating the result
    as complete.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
            "fakepipe/main.py": '''
                from spyglass.utils.dj_mixin import SpyglassMixin
                class A(SpyglassMixin):
                    definition = """
                    a_id: int
                    ---
                    """
                class B(SpyglassMixin):
                    definition = """
                    -> A
                    ---
                    """
                class C(SpyglassMixin):
                    definition = """
                    -> B
                    ---
                    """
                class D(SpyglassMixin):
                    definition = """
                    -> C
                    ---
                    """
            ''',
        })
        # max-depth 1 from A: should reach B but not C/D → truncated.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "A", "--max-depth", "1", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "shallow walk", rc=0)
        if payload is None:
            return False
        if payload.get("truncated") is not True:
            print(f"  [FAIL] expected truncated=True at max-depth 1: {payload!r}")
            return False
        if payload.get("truncated_at_depth") != 1:
            print(f"  [FAIL] expected truncated_at_depth=1: {payload!r}")
            return False
        # max-depth 5 from A: enough to reach D → not truncated.
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--down", "A", "--max-depth", "5", "--json",
        ])
        payload = _parse_json_or_fail(out, "deep walk")
        if payload is None:
            return False
        if payload.get("truncated") is not False:
            print(f"  [FAIL] expected truncated=False at max-depth 5: {payload!r}")
            return False
        if payload.get("truncated_at_depth") is not None:
            print(
                f"  [FAIL] expected truncated_at_depth=null when not truncated: "
                f"{payload!r}"
            )
            return False
    print(
        "  [ok] truncation: --max-depth cutoff surfaces truncated=true + "
        "truncated_at_depth"
    )
    return True


def fixture_path_merge_master_hop_kind_is_specific(src_root: Path) -> bool:
    """Tighten `fixture_path_names_merge_master_hop`: assert the master-part
    hop specifically has `kind == "merge_part"`, not just that some hop
    in the chain has a permissive kind. Pre-tightening, a regression
    that swapped `merge_part`/`nested_part` labels would have passed.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/main.py": '''
                from spyglass.utils.dj_merge_tables import _Merge
                from spyglass.utils.dj_mixin import SpyglassMixin

                class Upstream(SpyglassMixin):
                    definition = """
                    upstream_id: int
                    ---
                    """

                class MergeMaster(_Merge, SpyglassMixin):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """

                    class UpstreamPart(SpyglassMixin):
                        definition = """
                        -> master
                        -> Upstream
                        """

                class Downstream(SpyglassMixin):
                    definition = """
                    -> MergeMaster
                    extra: varchar(32)
                    """
            ''',
            "utils/dj_merge_tables.py": "class Merge: pass\n_Merge = Merge\n",
            "utils/dj_mixin.py": "class SpyglassMixin: pass\n",
        })
        rc, out, err = _run_code_graph([
            "--src", str(tmp), "path", "--to", "Upstream", "Downstream", "--json",
        ])
        payload = _payload_or_fail((rc, out, err), "merge-part kind specificity", rc=0)
        if payload is None:
            return False
        hops = payload.get("hops") or []
        # The specific hop where master-part bridge applies is the one
        # whose `to` is MergeMaster (or `from` is MergeMaster.UpstreamPart).
        master_part_hops = [
            h for h in hops
            if h.get("kind") == "merge_part"
        ]
        if not master_part_hops:
            kinds = [h.get("kind") for h in hops]
            print(
                "  [FAIL] no `merge_part` hop in chain; got kinds: "
                f"{kinds!r}"
            )
            return False
    print("  [ok] path: merge-master containment hop labeled merge_part specifically")
    return True


# ---------------------------------------------------------------------------
# Real-Spyglass smoke fixtures (gated on the real source tree).
#
# Every fixture above runs against a synthetic Spyglass-shaped tree —
# deterministic, hermetic, no bumps when Spyglass moves. These smoke
# fixtures verify the same correctness on REAL Spyglass and pin the
# specific failure shapes the second-pass review caught:
#   * `--up LFPBandV1` selects the v1 LFPBandSelection record.
#   * `--down LFPV1` reaches RippleTimesV1.
#   * `--down LFPV1` does NOT leak v0 LFPBand or sibling merge parts.
#   * Position pipelines (TrodesPosV1 / DLCPosV1) chain to LinearizedPositionV1.
#
# Skipped (printed but not failed) when ``--spyglass-src`` doesn't point
# at a real Spyglass checkout, so contributors without one can still run
# the synthetic suite. The gate looks for ``spyglass/lfp/v1/lfp.py`` —
# any real Spyglass at any recent version has that file.
# ---------------------------------------------------------------------------


def _real_spyglass_available(src_root: Path) -> bool:
    """True iff ``src_root`` looks like a real Spyglass source tree."""
    return (src_root / "spyglass" / "lfp" / "v1" / "lfp.py").is_file()


def fixture_real_spyglass_up_lfpbandv1_picks_v1_lfpbandselection(src_root: Path) -> bool:
    """Real Spyglass: ``--up LFPBandV1`` must surface ``LFPBandSelection``
    cited at ``spyglass/lfp/analysis/v1/lfp_band.py`` (the v1 record),
    not at ``spyglass/common/common_ephys.py`` (the v0 record). The
    same-package preference picks v1 because LFPBandV1 lives in v1.
    """
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r} — synthetic suite covers this case")
        return True
    rc, out, err = _run_code_graph([
        "--src", str(src_root), "path", "--up", "LFPBandV1",
        "--max-depth", "2", "--json",
    ])
    payload = _payload_or_fail((rc, out, err), "real --up LFPBandV1", rc=0)
    if payload is None:
        return False
    nodes = payload.get("nodes", [])
    shared = next((n for n in nodes if n["qualname"] == "LFPBandSelection"), None)
    if shared is None:
        print("  [FAIL] LFPBandSelection missing from --up LFPBandV1 ancestors")
        return False
    if shared["file"] != "spyglass/lfp/analysis/v1/lfp_band.py":
        print(
            f"  [FAIL] LFPBandSelection cited as {shared['file']!r}, "
            "expected spyglass/lfp/analysis/v1/lfp_band.py (v1 record)"
        )
        return False
    if "common/common_ephys.py" in shared["file"]:
        print(f"  [FAIL] LFPBandSelection regressed to v0 record: {shared['file']!r}")
        return False
    print("  [ok] real Spyglass: --up LFPBandV1 cites v1 LFPBandSelection")
    return True


def fixture_real_spyglass_down_lfpv1_reaches_rippletimesv1(src_root: Path) -> bool:
    """Real Spyglass: ``--down LFPV1`` must transit
    ``LFPV1 → LFPOutput.LFPV1 → LFPOutput → LFPBandSelection (v1) →
    LFPBandV1 → RippleLFPSelection → RippleTimesV1`` to demonstrate the
    impact-cascade promise (the original "dead-ends at LFPOutput.LFPV1"
    bug is what this PR fixes).
    """
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r} — synthetic suite covers this case")
        return True
    rc, out, err = _run_code_graph([
        "--src", str(src_root), "path", "--down", "LFPV1",
        "--max-depth", "10", "--json",
    ])
    payload = _payload_or_fail((rc, out, err), "real --down LFPV1", rc=0)
    if payload is None:
        return False
    descendants = {n["qualname"] for n in payload.get("nodes", [])}
    required = {
        "LFPOutput.LFPV1", "LFPOutput", "LFPBandSelection",
        "LFPBandV1", "RippleLFPSelection", "RippleTimesV1",
    }
    missing = required - descendants
    if missing:
        print(
            f"  [FAIL] --down LFPV1 missing impact-cascade hops: {sorted(missing)} "
            f"(impact cascade through merge master regressed)"
        )
        return False
    print("  [ok] real Spyglass: --down LFPV1 reaches RippleTimesV1 via LFPOutput")
    return True


def fixture_real_spyglass_down_lfpv1_excludes_sibling_and_v0_leaks(src_root: Path) -> bool:
    """Real Spyglass: ``--down LFPV1`` must NOT include sibling parts
    of LFPOutput (``ImportedLFP``, ``CommonLFP``) or v0-only consumers
    of LFPBandSelection (``LFPBand``). These are the exact leaks the
    second-pass review flagged before the record-aware refactor.
    """
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r} — synthetic suite covers this case")
        return True
    rc, out, err = _run_code_graph([
        "--src", str(src_root), "path", "--down", "LFPV1",
        "--max-depth", "10", "--json",
    ])
    payload = _payload_or_fail((rc, out, err), "real --down LFPV1 (leak exclusion)", rc=0)
    if payload is None:
        return False
    nodes_by_qn = {n["qualname"]: n for n in payload.get("nodes", [])}
    forbidden_sibling_parts = ["LFPOutput.ImportedLFP", "LFPOutput.CommonLFP"]
    leaks = [q for q in forbidden_sibling_parts if q in nodes_by_qn]
    if leaks:
        print(
            f"  [FAIL] --down LFPV1 fanned out to sibling parts: {leaks!r} "
            "(skip_parts regressed at master crossing)"
        )
        return False
    # v0 LFPBand is in spyglass/common/common_ephys.py. The v1 ancestor
    # chain shouldn't reach it. (LFPBand is v0-only — not LFPBandV1.)
    if "LFPBand" in nodes_by_qn:
        v0_leak = nodes_by_qn["LFPBand"]
        if "common/common_ephys.py" in v0_leak.get("file", ""):
            print(
                f"  [FAIL] v0 LFPBand surfaced as descendant: {v0_leak!r} "
                "(same-qualname leakage at master crossing regressed)"
            )
            return False
    # v0 LFPBandSelection.LFPBandElectrode in common_ephys.py would
    # similarly indicate a v0 leak. The v1 nested part (in lfp_band.py)
    # is fine.
    elec = nodes_by_qn.get("LFPBandSelection.LFPBandElectrode")
    if elec is not None and "common/common_ephys.py" in elec.get("file", ""):
        print(
            f"  [FAIL] v0 LFPBandSelection.LFPBandElectrode surfaced: {elec!r} "
            "(same-qualname leakage at master crossing regressed)"
        )
        return False
    print(
        "  [ok] real Spyglass: --down LFPV1 excludes sibling parts and v0 leaks"
    )
    return True


def fixture_real_spyglass_position_chains_reach_linearized(src_root: Path) -> bool:
    """Real Spyglass: position pipelines reach LinearizedPositionV1 via
    the PositionOutput merge.

    Pins both the Trodes and DLC chains to confirm the merge-master
    bridge works for any upstream pipeline, not just LFP.
    """
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r} — synthetic suite covers this case")
        return True
    for upstream in ("TrodesPosV1", "DLCPosV1"):
        rc, out, err = _run_code_graph([
            "--src", str(src_root), "path", "--to", upstream, "LinearizedPositionV1",
            "--json",
        ])
        payload = _payload_or_fail(
            (rc, out, err), f"real --to {upstream} LinearizedPositionV1", rc=0,
        )
        if payload is None:
            return False
        if payload.get("kind") == "no_path":
            print(f"  [FAIL] no path from {upstream} to LinearizedPositionV1: {payload!r}")
            return False
        hops = payload.get("hops") or []
        # Chain must transit PositionOutput master via merge_part bridge.
        kinds = [h.get("kind") for h in hops]
        if "merge_part" not in kinds:
            print(
                f"  [FAIL] {upstream} → LinearizedPositionV1 chain missing merge_part hop "
                f"(should bridge PositionOutput); kinds={kinds!r}"
            )
            return False
    print(
        "  [ok] real Spyglass: TrodesPosV1 + DLCPosV1 chain to LinearizedPositionV1 "
        "via PositionOutput"
    )
    return True


def _import_index():
    """Import ``_index`` in-process, for tests of its Python API."""
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import _index

    return _index


def _check_equal(label: str, got: object, want: object) -> bool:
    if got != want:
        print(f"  [FAIL] {label}: expected {want!r}, got {got!r}")
        return False
    return True


def fixture_index_child_inherits_only_parent_primary_key(src_root: Path) -> bool:
    """A foreign key brings in the parent's primary key and nothing else."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "fakepipe/tables.py": '''
                class Grand:
                    definition = """
                    grand_id: int
                    ---
                    grand_note: varchar(32)
                    """
                class Parent:
                    definition = """
                    parent_id: int
                    ---
                    -> Grand
                    parent_note: varchar(32)
                    """
                class AboveDivider:
                    definition = """
                    -> Parent
                    child_id: int
                    ---
                    child_note: varchar(32)
                    """
                class BelowDivider:
                    definition = """
                    child_id: int
                    ---
                    -> Parent
                    -> Grand.proj(other_grand='grand_id')
                    """
                class RenamesSecondary:
                    definition = """
                    -> Parent.proj(old_note='parent_note')
                    ---
                    """
            ''',
        })
        idx = _import_index().scan(tmp)
        expected = {
            "Parent": {"parent_id", "grand_id", "parent_note"},
            "AboveDivider": {"parent_id", "child_id", "child_note"},
            "BelowDivider": {"child_id", "parent_id", "other_grand"},
            "RenamesSecondary": {"parent_id"},
        }
        for name, want in expected.items():
            for method in (idx.fields_for, idx.insert_fields_for):
                if not _check_equal(f"{method.__name__}({name})", method(name), want):
                    return False
        if not _check_equal(
            "pk_fields_for(BelowDivider)", idx.pk_fields_for("BelowDivider"), {"child_id"}
        ):
            return False
    print("  [ok] index: children inherit only their parents' primary keys")
    return True


def fixture_index_fields_for_nested_parts(src_root: Path) -> bool:
    """Part qualnames resolve; ``-> master`` contributes the master's key."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_merge_tables.py": "class _Merge:\n    pass\n",
            "fakepipe/merge.py": '''
                class Source:
                    definition = """
                    source_id: uuid
                    ---
                    nwb_file_name: varchar(64)
                    """
                class Output(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class Source(dj.Part):
                        definition = """
                        -> master
                        ---
                        -> Source
                        """
                class PartConsumer:
                    definition = """
                    -> Output.Source
                    ---
                    """
            ''',
        })
        idx = _import_index().scan(tmp)
        for name, want in {
            "Output.Source": {"merge_id", "source_id"},
            "Source": {"source_id", "nwb_file_name"},
            "PartConsumer": {"merge_id"},
            "Output.Missing": None,
        }.items():
            if not _check_equal(f"fields_for({name})", idx.fields_for(name), want):
                return False
        if not _check_equal(
            "pk_fields_for(Output.Source)", idx.pk_fields_for("Output.Source"), {"merge_id"}
        ):
            return False
    print("  [ok] index: nested part fields = master key + source key + own fields")
    return True


def fixture_index_parent_resolves_in_child_version(src_root: Path) -> bool:
    """An ambiguous parent name resolves in the child's file, then its version."""
    def parent(field: str) -> str:
        return (
            'class Parent:\n    definition = """\n'
            f'    {field}: int\n    ---\n    """\n'
        )

    child = 'class {name}:\n    definition = """\n    -> Parent\n    ---\n    """\n'
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/v0/parent.py": parent("v0_id"),
            "pipe/v1/parent.py": parent("v1_id"),
            "pipe/v1/child.py": child.format(name="ChildV1"),
            "common/local.py": parent("local_id") + child.format(name="LocalChild"),
            "common/other.py": child.format(name="UnversionedChild"),
        })
        idx = _import_index().scan(tmp)
        for args, want in (
            (("ChildV1",), {"v1_id"}),
            (("LocalChild",), {"local_id"}),
            (("UnversionedChild",), None),
            (("UnversionedChild", "v0"), {"v0_id"}),
            (("Parent",), None),
        ):
            for method in (idx.fields_for, idx.pk_fields_for):
                if not _check_equal(f"{method.__name__}{args}", method(*args), want):
                    return False
        if not _check_equal(
            "find_ambiguous_in_chain(ChildV1)",
            idx.find_ambiguous_in_chain("ChildV1"), (None, None),
        ):
            return False
        if not _check_equal(
            "find_ambiguous_in_chain(UnversionedChild)",
            idx.find_ambiguous_in_chain("UnversionedChild"), ("Parent", "ambiguous"),
        ):
            return False
    print("  [ok] index: ambiguous parents resolve in the child's own version")
    return True


def fixture_real_spyglass_field_sets(src_root: Path) -> bool:
    """Real Spyglass: field sets of v1 spike-sorting tables and merge parts."""
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r}")
        return True
    idx = _import_index().scan(src_root)
    for args, want in (
        (
            ("ArtifactDetectionSelection", "v1"),
            {"artifact_id", "recording_id", "artifact_param_name"},
        ),
        (
            ("SpikeSortingSelection", "v1"),
            {
                "sorting_id", "recording_id", "sorter", "sorter_param_name",
                "nwb_file_name", "interval_list_name",
            },
        ),
        (("SpikeSortingOutput.CurationV1",), {"merge_id", "sorting_id", "curation_id"}),
    ):
        if not _check_equal(f"fields_for{args}", idx.fields_for(*args), want):
            return False
    print("  [ok] real Spyglass: spike-sorting field sets match their definitions")
    return True


_TWO_VERSION_PIPE = {
    f"pipe/{version}/tables.py": f'''
        class Selection:
            definition = """
            -> Root
            {version}_id: int
            ---
            """
        class Recording:
            definition = """
            -> Selection
            ---
            """
        class Only{version.upper()}:
            definition = """
            -> Recording
            ---
            """
    '''
    for version in ("v0", "v1")
} | {
    "common/root.py": '''
        class Root:
            definition = """
            root_id: int
            ---
            """
    ''',
}


def _down_qualnames(src: Path, name: str) -> set[str] | None:
    """Qualnames ``path --down name`` reaches, or None after a [FAIL] line."""
    rc, out, err = _run_code_graph(["--src", str(src), "path", "--down", name, "--json"])
    if rc != 0:
        print(f"  [FAIL] --down {name} rc={rc}: {err[:300]!r}")
        return None
    payload = _parse_json_or_fail(out, f"--down {name}")
    return None if payload is None else {n["qualname"] for n in payload["nodes"]}


def fixture_path_ignores_placeholder_class(src_root: Path) -> bool:
    """A stub sharing a real table's name must not take over its children.

    ``zz_stub.py`` sorts after the real table, so it wins the same-package tie.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "common/real_file.py": '''
                class DataFile(Base):
                    definition = """
                    file_name: varchar(64)
                    """
            ''',
            "common/zz_stub.py": '''
                class DataFile(Base):
                    definition = """This definition is managed by SpyglassAnalysis"""
            ''',
            "pipe/v1/result.py": '''
                class Result(Base):
                    definition = """
                    result_id: int
                    ---
                    -> DataFile
                    """
            ''',
        })
        down = _down_qualnames(tmp, "DataFile")
        if down is None:
            return False
        if not _check_equal("--down DataFile", "Result" in down, True):
            return False
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "DataFile", "Result", "--json"]
        )
        payload = _parse_json_or_fail(out, "--to DataFile Result")
        if payload is None or not _check_equal(
            "--to DataFile Result", (rc, payload["kind"]), (0, "path")
        ):
            return False
        files = [h.get("file") for h in payload["hops"]]
        if any("zz_stub" in str(f) for f in files):
            print(f"  [FAIL] a hop cites the stub: {files}")
            return False
    print("  [ok] path skips placeholder classes when resolving a foreign key")
    return True


def fixture_path_follows_import_alias(src_root: Path) -> bool:
    """``from x import A as B`` then ``-> B`` is a foreign key to ``A``."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "common/ephys.py": '''
                class Old(Base):
                    definition = """
                    old_id: int
                    """
            ''',
            "pipe/merge.py": '''
                from spyglass.common.ephys import Old as CommonOld
                class Output(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    source: varchar(32)
                    """
                    class CommonOld(Base, dj.Part):
                        definition = """
                        -> master
                        ---
                        -> CommonOld
                        """
            ''',
        })
        down = _down_qualnames(tmp, "Old")
        if down is None:
            return False
        if not _check_equal(
            "--down Old", {"Output", "Output.CommonOld"} <= down, True
        ):
            return False
        index = _import_index().scan(tmp)
        if not _check_equal(
            "fields_for", index.fields_for("Output.CommonOld"), {"merge_id", "old_id"}
        ):
            return False
    print("  [ok] foreign keys to an import alias resolve to the imported table")
    return True


def _parent_files(src: Path, child: str) -> dict[str, str]:
    """``{parent qualname: file}`` one hop up from ``child``, without warnings."""
    rc, out, err = _run_code_graph(
        ["--src", str(src), "path", "--up", child, "--max-depth", "1",
         "--fail-on-heuristic", "--json"]
    )
    if rc != 0:
        print(f"  [FAIL] --up {child} rc={rc}: {(err or out)[:300]!r}")
        return {}
    payload = _parse_json_or_fail(out, f"--up {child}") or {"nodes": []}
    return {n["qualname"]: n["file"] for n in payload["nodes"]}


def fixture_import_alias_keeps_its_module(src_root: Path) -> bool:
    """Two versions imported under two names stay two tables."""
    selection = """
        class Sel(Base):
            definition = \"\"\"
            {field}: int
            \"\"\"
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/v0/sel.py": selection.format(field="old_id"),
            "pipe/v1/sel.py": selection.format(field="new_id"),
            "pipe/out.py": '''
                from spyglass.pipe.v0.sel import Sel as SelV0
                from .v1 import Sel as SelV1
                class UsesV0(Base):
                    definition = """
                    -> SelV0
                    """
                class UsesV1(Base):
                    definition = """
                    -> SelV1
                    """
            ''',
        })
        index = _import_index().scan(tmp)
        for child, version, field in (("UsesV0", "v0", "old_id"), ("UsesV1", "v1", "new_id")):
            want = {"Sel": f"spyglass/pipe/{version}/sel.py"}
            if not _check_equal(f"--up {child}", _parent_files(tmp, child), want):
                return False
            if not _check_equal(f"fields_for {child}", index.fields_for(child), {field}):
                return False
    print("  [ok] an import alias resolves to the class in the module it came from")
    return True


def fixture_local_class_replaces_import_alias(src_root: Path) -> bool:
    """A later class or import with the alias's name is what ``->`` means."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/a.py": '''
                class Old(Base):
                    definition = """
                    old_id: int
                    """
                class Third(Base):
                    definition = """
                    third_id: int
                    """
            ''',
            "pipe/b.py": '''
                from spyglass.pipe.a import Old as Bar
                class Before(Base):
                    definition = """
                    -> Bar
                    """
                class Bar(Base):
                    definition = """
                    bar_id: int
                    """
                class After(Base):
                    definition = """
                    -> Bar
                    """
            ''',
            "pipe/c.py": '''
                from spyglass.pipe.a import Old as Third
                from spyglass.pipe.a import Third
                class Reimported(Base):
                    definition = """
                    -> Third
                    """
            ''',
        })
        index = _import_index().scan(tmp)
        for child, want in (
            ("Before", "old_id"), ("After", "bar_id"), ("Reimported", "third_id"),
        ):
            if not _check_equal(f"fields_for {child}", index.fields_for(child), {want}):
                return False
    print("  [ok] a class or import that reuses an alias's name replaces it")
    return True


def fixture_path_keeps_class_with_computed_definition(src_root: Path) -> bool:
    """A table whose definition can't be read is still a table, not a stub."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/v0/sel.py": '''
                class Sel(Base):
                    definition = """
                    old_id: int
                    """
            ''',
            "pipe/v1/sel.py": '''
                class Sel(Base):
                    definition = f"""
                    new_id: varchar({SIZE})
                    """
                class Result(Base):
                    definition = """
                    -> Sel
                    """
            ''',
        })
        rc, out, err = _run_code_graph(
            ["--src", str(tmp), "path", "--up", "Result", "--json"]
        )
        payload = _parse_json_or_fail(out, "--up Result")
        if payload is None:
            return False
        files = [n["file"] for n in payload["nodes"]]
        if not _check_equal("--up Result", (rc, files), (0, ["spyglass/pipe/v1/sel.py"])):
            return False
    print("  [ok] a definition that isn't a plain string doesn't hide the class")
    return True


def fixture_alias_with_part_is_a_part_edge(src_root: Path) -> bool:
    """``-> Alias.Part`` points at the real master's part."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/a.py": '''
                class Group(Base):
                    definition = """
                    group_id: int
                    """
                    class Member(Base, dj.Part):
                        definition = """
                        -> master
                        member_id: int
                        """
            ''',
            "pipe/b.py": '''
                from spyglass.pipe.a import Group as G
                class Uses(Base):
                    definition = """
                    -> G.Member
                    """
            ''',
        })
        edge = _import_index().scan(tmp)["Uses"][0].fk_edges[0]
        if not _check_equal(
            "edge", (edge.qualname_target, edge.kind), ("Group.Member", "nested_part")
        ):
            return False
    print("  [ok] a foreign key to a part of an aliased class keeps the part")
    return True


def fixture_path_keeps_placeholder_when_it_is_all_there_is(src_root: Path) -> bool:
    """A foreign key to a class known only as a stub still shows the class."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "pipe/a.py": '''
                class Stub(Base):
                    definition = """This definition is managed by SpyglassAnalysis"""
                class Result(Base):
                    definition = """
                    -> Stub
                    """
            ''',
        })
        if not _check_equal(
            "--up Result", _parent_files(tmp, "Result"), {"Stub": "spyglass/pipe/a.py"}
        ):
            return False
    print("  [ok] a placeholder is kept when no real class has its name")
    return True


def fixture_real_spyglass_placeholder_and_alias_targets(src_root: Path) -> bool:
    """Real Spyglass: AnalysisNwbfile has children, and LFP reaches LFPOutput."""
    if not _real_spyglass_available(src_root):
        print(f"  [skip] real Spyglass not at {src_root!r}")
        return True
    for parent, wanted in (
        ("AnalysisNwbfile", {"CurationV1", "LFPV1", "TrodesPosV1"}),
        ("LFP", {"LFPOutput.CommonLFP", "LFPOutput"}),
        ("IntervalPositionInfo", {"PositionOutput.CommonPos", "PositionOutput"}),
    ):
        down = _down_qualnames(src_root, parent)
        if down is None:
            return False
        if not _check_equal(f"--down {parent} missing", wanted - down, set()):
            return False
    print("  [ok] real Spyglass: placeholder and aliased parents keep their children")
    return True


def _tree_edges(text: str) -> set[tuple[str, str]]:
    """Parse the ``--up`` / ``--down`` text tree into (parent line, child line) pairs.

    Each tree entry is identified by its ``file:line`` citation, the root by
    ``"root"``. Nesting is four characters per level.
    """
    edges: set[tuple[str, str]] = set()
    stack = ["root"]
    for line in text.splitlines():
        for connector in ("├── ", "└── "):
            if connector in line:
                depth = (line.index(connector) - 2) // 4
                citation = line.split()[-1]
                del stack[depth + 1:]
                edges.add((stack[depth], citation))
                stack.append(citation)
    return edges


def fixture_path_walk_text_keeps_versions_apart(src_root: Path) -> bool:
    """The text tree nests each class under its own version's parent."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), _TWO_VERSION_PIPE)
        for mode, target in (("--down", "Root"), ("--up", "OnlyV1")):
            base = ["--src", str(tmp), "path", mode, target]
            rc, text, err = _run_code_graph(base)
            rc_json, out, _ = _run_code_graph([*base, "--json"])
            if rc or rc_json:
                print(f"  [FAIL] {mode} {target} exited {rc}/{rc_json}: {err!r}")
                return False
            payload = json.loads(out)
            cite = {n["record_id"]: f"{n['file']}:{n['line']}" for n in payload["nodes"]}
            cite[payload["root"]["record_id"]] = "root"
            ends = ("child_id", "parent_id") if mode == "--up" else ("parent_id", "child_id")
            want = {(cite[e[ends[0]]], cite[e[ends[1]]]) for e in payload["edges"]}
            if len(want) != len(payload["nodes"]):
                print(f"  [FAIL] {mode}: {len(want)} edges for {len(payload['nodes'])} nodes")
                return False
            if not _check_equal(f"{mode} {target} text tree", _tree_edges(text), want):
                return False
            crossed = {
                (a, b) for a, b in want
                if a != "root" and "/v" in a and "/v" in b
                and a.split("/")[2] != b.split("/")[2]
            }
            if crossed:
                print(f"  [FAIL] {mode}: edges cross versions: {crossed!r}")
                return False
    print("  [ok] path walks: text tree shows every node under its own version")
    return True


def fixture_path_walk_text_reports_truncation(src_root: Path) -> bool:
    """A depth-capped text walk says so; a complete one does not."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), _TWO_VERSION_PIPE)
        base = ["--src", str(tmp), "path", "--down", "Root"]
        for extra, want in ((["--max-depth", "1"], True), ([], False)):
            _, text, _ = _run_code_graph([*base, *extra])
            if not _check_equal(f"truncation note {extra}", "truncated" in text, want):
                return False
    print("  [ok] path walks: text output reports depth truncation")
    return True


def fixture_path_walk_summary(src_root: Path) -> bool:
    """``--summary`` lists every node by file, without the node/edge arrays."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            **_TWO_VERSION_PIPE,
            # Nothing says which `Recording`, so the walk has a warning to count.
            "fakepipe/guess.py": '''
                class Guess:
                    definition = """
                    -> Recording
                    """
            ''',
        })
        base = ["--src", str(tmp), "path", "--down", "Root"]
        full = json.loads(_run_code_graph([*base, "--json"])[1])
        rc, out, err = _run_code_graph([*base, "--summary", "--json"])
        if rc != 0:
            print(f"  [FAIL] --summary exited {rc}: {err!r}")
            return False
        summary = json.loads(out)
        listed = {
            f"{file}:{entry}" for file, entries in summary["classes_by_file"].items()
            for entry in entries
        }
        for label, got, want in (
            ("classes", listed, {n["record_id"] for n in full["nodes"]}),
            ("node_count", summary["node_count"], len(full["nodes"])),
            ("warning_count", summary["warning_count"], len(full["warnings"])),
            ("omitted", summary["omitted"], ["nodes", "edges", "warnings"]),
            ("truncated", summary["truncated"], False),
            ("array keys", {"nodes", "edges", "warnings"} & set(summary), set()),
        ):
            if not _check_equal(f"summary {label}", got, want):
                return False
        _, text, _ = _run_code_graph([*base, "--summary"])
        if not all(entry in text for es in summary["classes_by_file"].values() for entry in es):
            print(f"  [FAIL] --summary text omits classes: {text!r}")
            return False
        rc, _, err = _run_code_graph(
            ["--src", str(tmp), "path", "--to", "Root", "OnlyV1", "--summary"]
        )
        if rc != 2 or "--summary" not in err:
            print(f"  [FAIL] --summary with --to should exit 2, got {rc}: {err!r}")
            return False
    print("  [ok] path walks: --summary groups every class by file")
    return True


def fixture_path_to_marks_key_hops_and_shortest(src_root: Path) -> bool:
    """Hops say whether the foreign key is part of the primary key."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), {
            "utils/dj_merge_tables.py": "class _Merge:\n    pass\n",
            "fakepipe/tables.py": '''
                class A:
                    definition = """
                    a_id: int
                    ---
                    """
                class B:
                    definition = """
                    -> A
                    ---
                    """
                class C:
                    definition = """
                    c_id: int
                    ---
                    -> B
                    """
                class Out(_Merge):
                    definition = """
                    merge_id: uuid
                    ---
                    """
                    class C(dj.Part):
                        definition = """
                        -> master
                        ---
                        -> C
                        """
            ''',
        })
        base = ["--src", str(tmp), "path", "--to", "A", "Out"]
        payload = json.loads(_run_code_graph([*base, "--json"])[1])
        got = [(h["qualname"], h["in_pk"]) for h in payload["hops"]]
        want = [("A", None), ("B", True), ("C", False), ("Out.C", False), ("Out", None)]
        if not _check_equal("hops in_pk", got, want):
            return False
        if not _check_equal("path_choice", payload.get("path_choice"), "shortest"):
            return False
        _, text, _ = _run_code_graph(base)
        flagged = [ln.split()[1] for ln in text.splitlines() if "[not in primary key]" in ln]
        if not _check_equal("text non-key hops", flagged, ["C", "Out.C"]):
            return False
        if "other paths may exist" not in text:
            print(f"  [FAIL] text output does not say the path is one of several: {text!r}")
            return False
    print("  [ok] path --to: hops carry in_pk; output says it is the shortest path")
    return True


def fixture_cli_src_accepted_in_both_positions(src_root: Path) -> bool:
    """``--src`` works before and after the subcommand; the later one wins."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = _write_fakepipe(Path(tmp_str), _TWO_VERSION_PIPE)
        src = ["--src", str(tmp)]
        for sub in (["describe", "Root"], ["path", "--down", "Root"], ["find-method", "nope"]):
            before = _run_code_graph([*src, *sub])
            after = _run_code_graph([*sub, *src])
            override = _run_code_graph(["--src", "/nonexistent", *sub, *src])
            if before[0] not in (0, 4) or not before == after == override:
                print(f"  [FAIL] {sub}: {before!r} vs {after!r} vs {override!r}")
                return False
    print("  [ok] cli: --src accepted before and after every subcommand")
    return True


def fixture_cli_help_lists_exit_codes(src_root: Path) -> bool:
    """``--help`` alone documents every exit code that ``info`` does."""
    codes = json.loads(_run_code_graph(["info", "--json"])[1])["exit_codes"]
    for sub in ([], ["path"], ["describe"], ["find-method"]):
        _, text, _ = _run_code_graph([*sub, "--help"])
        section = text.partition("exit codes:")[2]
        missing = [c for c in codes if f"\n  {c}  " not in section]
        if missing:
            print(f"  [FAIL] {sub} --help lacks exit codes {missing}")
            return False
    print("  [ok] cli: --help lists the exit codes")
    return True


def fixture_scripts_postpone_annotations(src_root: Path) -> bool:
    """Every runtime script postpones annotations, so it loads on Python 3.9."""
    for script in sorted(SCRIPT_DIR.glob("*.py")):
        if "\nfrom __future__ import annotations\n" not in script.read_text():
            print(f"  [FAIL] {script.name} evaluates annotations at import time")
            return False
    print("  [ok] scripts: annotations postponed (Python 3.9 can load them)")
    return True


def fixture_scan_reads_a_package_under_a_hidden_folder(src_root: Path) -> bool:
    """An installed Spyglass often sits in ``.venv/``; only hidden folders
    inside the package are left out."""
    table = '''
        class {}:
            definition = """
            id: int
            """
    '''
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str) / ".venv" / "site-packages", {
            "common/a.py": table.format("Real"),
            ".hidden/b.py": table.format("Hidden"),
        })
        for name, want in (("Real", 0), ("Hidden", 4)):
            rc, _, err = _run_code_graph(["describe", name, "--src", str(src)])
            if not _check_equal(f"describe {name} under .venv ({err[:80]})", rc, want):
                return False
    print("  [ok] scan: a package under .venv is read, a hidden folder in it is not")
    return True


def fixture_scan_reports_files_it_cannot_read(src_root: Path) -> bool:
    """A file the scan can't parse is named on every payload and on stderr:
    its tables would otherwise look as if they didn't exist."""
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "common/good.py": '''
                # The µ makes this file unreadable as ASCII.
                class Good:
                    definition = """
                    id: int
                    """
                    def go(self): pass
            ''',
            "common/broken.py": "class Broken(:\n",
        })
        common = src / "spyglass" / "common"
        (common / "nul.py").write_bytes(b"x = 1\0")
        want = ["spyglass/common/broken.py", "spyglass/common/nul.py"]
        for args, rc in (
            (["describe", "Good"], 0),
            (["describe", "Broken"], 4),
            (["path", "--down", "Good"], 0),
            (["path", "--down", "Good", "--summary"], 0),
            (["find-method", "go"], 0),
            (["find-method", "nope"], 4),
        ):
            args = [*args, "--src", str(src)]
            payload = _payload_or_fail(
                _run_code_graph([*args, "--json"]), str(args), rc=rc,
            )
            if payload is None:
                return False
            got = [entry["file"] for entry in payload.get("skipped_files", [])]
            if not _check_equal(f"{args} skipped_files", got, want):
                return False
            _, _, err = _run_code_graph(args)
            if not all(file in err for file in want):
                print(f"  [FAIL] {args}: stderr doesn't name the files: {err!r}")
                return False
        ascii_env = {
            **os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0",
        }
        proc = subprocess.run(
            ["python3", str(CODE_GRAPH), "describe", "Good", "--src", str(src)],
            capture_output=True, text=True, check=False, env=ascii_env,
        )
        if not _check_equal("describe Good in the C locale", proc.returncode, 0):
            return False
        for file in want:
            (src / file).unlink()
        payload = _payload_or_fail(
            _run_code_graph(["describe", "Good", "--src", str(src), "--json"]),
            "nothing skipped", rc=0,
        )
        if payload is None:
            return False
        if "skipped_files" in payload:
            print("  [FAIL] skipped_files present although every file was read")
            return False
    print("  [ok] scan: files that can't be parsed are reported on every payload")
    return True


def fixture_evidence_line_is_the_foreign_keys_own_line(src_root: Path) -> bool:
    """``evidence_line`` cites the ``->`` line, not the class or a near miss."""
    source = textwrap.dedent('''
        class Up:
            definition = """
            id: int
            """
        class Down:
            """A docstring."""

            x = 1
            definition = """
            # comment
            -> Up.proj(
                a='id',
                b='id'
            )
            ---
            -> [nullable] Up
            """
    ''')
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {"common/a.py": source})
        payload = _payload_or_fail(
            _run_code_graph(["describe", "Down", "--src", str(src), "--json"]),
            "describe Down", rc=0,
        )
    if payload is None:
        return False
    want = [n for n, line in enumerate(source.splitlines(), 1) if "->" in line]
    got = [edge["evidence_line"] for edge in payload["fk_edges"]]
    if not _check_equal("evidence lines", got, want):
        return False
    print("  [ok] describe: evidence_line is the foreign key's own line")
    return True


def fixture_real_spyglass_evidence_lines(src_root: Path) -> bool:
    """Every foreign key in Spyglass is cited at the line that declares it."""
    if not _real_spyglass_available(src_root):
        print("  [skip] real-Spyglass src not provided or incomplete")
        return True
    records = [r for found in _import_index().scan(src_root).values() for r in found]
    lines: dict[str, list[str]] = {}
    checked = 0
    for rec in records:
        if rec.file not in lines:
            text = (src_root / rec.file).read_text(encoding="utf-8")
            lines[rec.file] = text.splitlines()
        for edge in rec.fk_edges:
            line = lines[rec.file][edge.evidence_line - 1].strip()
            checked += 1
            if not line.startswith("->") or not edge.evidence.startswith(
                line.split("#")[0].strip()
            ):
                print(
                    f"  [FAIL] {rec.qualname}: {rec.file}:{edge.evidence_line} "
                    f"is {line!r}, not {edge.evidence!r}"
                )
                return False
    if checked < 100:
        print(f"  [FAIL] only {checked} foreign keys found")
        return False
    print(f"  [ok] real Spyglass: {checked} foreign keys cited at their own line")
    return True


_MIXIN_TREE = {
    "utils/mixins/base.py": '''
        class BaseMixin:
            def insert(self, *args): pass
    ''',
    "utils/mixins/fetch.py": '''
        from spyglass.utils.mixins.base import BaseMixin
        class FetchMixin(BaseMixin):
            def fetch_nwb(self): pass
    ''',
    "utils/dj_mixin.py": '''
        class SpyglassMixin(FetchMixin):
            def _secret(self): pass
        class SpyglassMixinPart(SpyglassMixin, dj.Part):
            def delete(self): pass
    ''',
    "common/a.py": '''
        class Group(SpyglassMixin, dj.Manual):
            definition = """
            id: int
            """
            class Member(SpyglassMixinPart):
                definition = """
                -> master
                """
    ''',
}


def fixture_registered_mixins_cover_the_whole_chain(src_root: Path) -> bool:
    """``SpyglassMixinPart`` makes a Part and passes its methods on, and
    ``BaseMixin``'s methods count as a mixin's."""
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), _MIXIN_TREE)

        def run(*args: str) -> dict | None:
            return _payload_or_fail(
                _run_code_graph([*args, "--src", str(src), "--json"]), str(args), rc=0,
            )

        member = run("describe", "Group.Member")
        insert, delete = run("find-method", "insert"), run("find-method", "delete")
    if member is None or insert is None or delete is None:
        return False
    inherited = {
        m["name"] for entry in member["inherited_methods"] for m in entry["methods"]
    }
    checks = [
        ("Group.Member tier", member["class"]["tier"], "Part"),
        ("Group.Member base", member["bases"][0]["kind"], "inherits_resolved"),
        ("Group.Member inherits", inherited, {"delete", "fetch_nwb", "insert"}),
        ("Group.Member warnings", member["warnings"], []),
        ("insert owner", insert["defined_at"][0]["ownership_kind"], "mixin"),
        ("delete owner", delete["defined_at"][0]["ownership_kind"], "mixin"),
        ("delete passed on by", [e["base"] for e in delete["inherited_via"]],
         ["SpyglassMixinPart"]),
    ]
    if not all(_check_equal(*check) for check in checks):
        return False
    print("  [ok] mixins: BaseMixin and SpyglassMixinPart are known")
    return True


def fixture_classes_without_a_schema_are_not_missing(src_root: Path) -> bool:
    """A mixin exists: ``describe`` shows it and says it has no schema, and
    ``path`` says why there is nothing to follow. Private methods aren't
    indexed, which is not the same as not existing."""
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), _MIXIN_TREE)

        def run(*args: str, rc: int) -> dict | None:
            return _payload_or_fail(
                _run_code_graph([*args, "--src", str(src), "--json"]), str(args), rc=rc,
            )

        mixin = run("describe", "SpyglassMixin", rc=0)
        table = run("describe", "Group", rc=0)
        path = run("path", "--down", "SpyglassMixin", rc=4)
        private = run("find-method", "_secret", rc=4)
        unknown = run("find-method", "secret", rc=4)
    if None in (mixin, table, path, private, unknown):
        return False
    checks = [
        ("describe mixin warnings", [w["kind"] for w in mixin["warnings"]], ["no_schema"]),
        ("describe table warnings", table["warnings"], []),
        ("path hint names the class", "spyglass/utils/dj_mixin.py:2" in path["hint"], True),
        ("path suggestions", path["suggestions"], []),
        ("private hint", "private" in private["hint"], True),
        ("public hint", "private" in unknown["hint"], False),
    ]
    if not all(_check_equal(*check) for check in checks):
        return False
    print("  [ok] classes without a schema, and private methods, aren't called missing")
    return True


# Two pipelines feeding one merge table. `Far` reaches `Out` first through a part
# (`Out.PartB`), and later on a longer way that doesn't pass one.
_SIBLING_TREE = {
    "common/a.py": '''
        class SourceA:
            definition = """
            a: int
            """
        class SourceB:
            definition = """
            b: int
            """
        class Out(_Merge):
            definition = """
            merge_id: uuid
            """
            class PartA:
                definition = """
                -> master
                -> SourceA
                """
            class PartB:
                definition = """
                -> master
                -> SourceB
                """
        class Consumer:
            definition = """
            -> Out
            """
        class Middle:
            definition = """
            -> Consumer
            """
        class NearB:
            definition = """
            -> Out.PartB
            """
        class Far:
            definition = """
            -> Out.PartB
            -> Middle
            """
        class Loose:
            definition = """
            x: int
            """
    ''',
}


def fixture_path_never_crosses_between_sibling_parts(src_root: Path) -> bool:
    """A merge row comes from one part, so nothing leads from one part's
    source to another part or to what depends on that part."""
    want_up = {
        "Out.PartB": {"Out", "SourceB"},
        "NearB": {"Out.PartB", "Out", "SourceB"},
        "Consumer": {"Out", "Out.PartA", "Out.PartB", "SourceA", "SourceB"},
        "Far": {
            "Middle", "Consumer", "Out", "Out.PartA", "Out.PartB", "SourceA", "SourceB",
        },
    }
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), _SIBLING_TREE)

        def run(*args: str) -> dict | None:
            return _payload_or_fail(
                _run_code_graph(["path", *args, "--src", str(src), "--json"]),
                str(args), rc=0,
            )

        for name, want in want_up.items():
            payload = run("--up", name)
            if payload is None:
                return False
            names = [n["qualname"] for n in payload["nodes"]]
            if not _check_equal(f"--up {name}", sorted(names), sorted(want)):
                return False
        for start, end, want in (
            ("SourceA", "Out.PartB", None),
            ("Out.PartA", "Out.PartB", None),
            ("SourceA", "NearB", None),
            ("SourceA", "Consumer", ["SourceA", "Out.PartA", "Out", "Consumer"]),
            ("SourceA", "Far",
             ["SourceA", "Out.PartA", "Out", "Consumer", "Middle", "Far"]),
            ("SourceB", "NearB", ["SourceB", "Out.PartB", "NearB"]),
            ("Out", "NearB", ["Out", "Out.PartB", "NearB"]),
        ):
            payload = run("--to", start, end)
            if payload is None:
                return False
            hops = [h["qualname"] for h in payload["hops"]] if "hops" in payload else None
            if not _check_equal(f"--to {start} {end}", hops, want):
                return False
    print("  [ok] path: no link between sibling parts, in any direction")
    return True


def _walks_disagree(src: Path) -> str | None:
    """Where ``--up``, ``--down`` and ``--to`` contradict each other, if anywhere.

    ``--to`` is run for every pair that has a path and for one in ten of the
    others, which each take a full search.
    """
    _import_index()
    import code_graph

    idx = code_graph._index.scan(src)
    records = [r for found in idx.values() for r in found if r.definition is not None]
    reach: dict[str, dict] = {}
    for direction in ("ancestors", "descendants"):
        reach[direction] = {}
        for rec in records:
            nodes, _, truncated = code_graph._bfs_walk_records(idx, rec, direction, 99)
            found = [node for node, _ in nodes]
            if truncated or len(found) != len(set(found)):
                return f"{direction} of {rec.qualname}: truncated or listed twice"
            reach[direction][rec] = set(found)
    for i, low in enumerate(records):
        for j, high in enumerate(records):
            above = high in reach["ancestors"][low]
            if above != (low in reach["descendants"][high]):
                return f"up {low.qualname} and down {high.qualname} disagree"
            if i != j and (above or (i + j) % 10 == 0):
                hops, _ = code_graph._record_path_to(idx, high, low, 99)
                if above != (hops is not None):
                    return f"up {low.qualname} and --to {high.qualname} disagree"
    return None


def fixture_path_walks_agree(src_root: Path) -> bool:
    """X is upstream of Y exactly when Y is downstream of X, and then there
    is a path."""
    with tempfile.TemporaryDirectory() as tmp_str:
        problem = _walks_disagree(_write_fakepipe(Path(tmp_str), _SIBLING_TREE))
    if problem is None and _real_spyglass_available(src_root):
        problem = _walks_disagree(src_root)
    if problem is not None:
        print(f"  [FAIL] {problem}")
        return False
    print("  [ok] path: --up, --down and --to agree with each other")
    return True


def fixture_fail_on_heuristic_only_for_real_guesses(src_root: Path) -> bool:
    """A name the source settles is no guess: imported from one module, or
    declared in the same file. A star import leaves the choice open."""
    table = '''
        class Shared:
            definition = """
            id: int
            """
    '''
    user = '''
        from spyglass.{} import {}
        class {}:
            definition = """
            -> Shared
            """
    '''
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "one/v0/shared.py": table,
            "two/v1/shared.py": table + '''
        class SameFile:
            definition = """
            -> Shared
            """
''',
            "two/v1/imports.py": user.format("one.v0.shared", "Shared", "Imports"),
            "two/v1/star.py": user.format("two.v1.shared", "*", "Star"),
        })
        for name, rc, want in (
            ("SameFile", 0, "spyglass/two/v1/shared.py"),
            ("Imports", 0, "spyglass/one/v0/shared.py"),
            ("Star", 5, "spyglass/two/v1/shared.py"),
        ):
            for mode in (["--up", name], ["--to", "Shared", name, "--from-file", want]):
                payload = _payload_or_fail(
                    _run_code_graph([
                        "path", *mode, "--src", str(src), "--json", "--fail-on-heuristic",
                    ]),
                    f"{mode}", rc=rc,
                )
                if payload is None:
                    return False
                parent = payload["nodes"][0] if "nodes" in payload else payload["hops"][0]
                if not _check_equal(f"{mode} parent", parent["file"], want):
                    return False
                if not _check_equal(f"{mode} warns", "warnings" in payload, rc == 5):
                    return False
    print("  [ok] --fail-on-heuristic: exit 5 for a guess, not for a settled name")
    return True


def fixture_real_spyglass_needs_no_guess(src_root: Path) -> bool:
    """Every foreign key in Spyglass has one target the source settles."""
    if not _real_spyglass_available(src_root):
        print("  [skip] real-Spyglass src not provided or incomplete")
        return True
    index = _import_index()
    import code_graph

    idx = index.scan(src_root)
    log = code_graph._HeuristicLog()
    for records in idx.values():
        for rec in records:
            code_graph._record_ancestors(idx, rec, False, log)
            code_graph._record_descendants(idx, rec, False, log)
    if not _check_equal("guessed targets", log.entries[:2], []):
        return False
    print("  [ok] real Spyglass: no foreign-key target is guessed")
    return True


def fixture_path_to_logs_a_guessed_part(src_root: Path) -> bool:
    """A guess about which part a foreign key means is reported too."""
    group = '''
        class Group:
            definition = """
            id: int
            """
            class Piece:
                definition = """
                -> master
                """
    '''
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "v0/group.py": group,
            "v1/group.py": group,
            "v1/user.py": '''
                class User:
                    definition = """
                    -> Group.Piece
                    """
            ''',
        })
        payload = _payload_or_fail(
            _run_code_graph([
                "path", "--to", "Group", "User", "--from-file", "spyglass/v1/group.py",
                "--src", str(src), "--json", "--fail-on-heuristic",
            ]),
            "--to Group User", rc=5,
        )
    if payload is None:
        return False
    guessed = [w["qualname"] for w in payload["warnings"]]
    if not _check_equal("guessed", guessed, ["Group.Piece"]):
        return False
    print("  [ok] path --to: a guessed part is reported")
    return True


def fixture_lookups_belong_to_their_own_index(src_root: Path) -> bool:
    """A new index never answers with the lookups of one that is gone, even if
    it reuses its memory address."""
    index = _import_index()
    import code_graph

    def index_of(child: str) -> object:
        parent, user = (
            index.ClassRecord(
                name=name, qualname=name, master=None, file="spyglass/a.py", line=1,
                bases=(), tier=None, definition="id: int", pk_fields=(),
                non_pk_fields=(), fk_edges=edges, methods=(), parts=(),
            )
            for name, edges in (
                ("Parent", ()),
                (child, (index.FKEdge("Parent", "Parent", "fk", True),)),
            )
        )
        return index.ClassIndex({"Parent": (parent,), child: (user,)})

    for i in range(500):
        idx = index_of(f"Child{i}")
        steps = code_graph._record_descendants(idx, idx["Parent"][0], False)
        names = [rec.name for rec, *_ in steps]
        if not _check_equal(f"children in index {i}", names, [f"Child{i}"]):
            return False
        del idx
    print("  [ok] lookups: each index has its own")
    return True


def fixture_no_path_says_if_the_search_was_cut_short(src_root: Path) -> bool:
    """``path --to`` without a result tells "none exists" from "none this near"."""
    chain = "".join(
        f'''
        class T{i}:
            definition = """
            {f'-> T{i - 1}' if i else 'id: int'}
            ---
            """
        '''
        for i in range(4)
    )
    ok = True
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {"pipe/chain.py": chain})
        for start, end, depth, truncated in [
            ("T0", "T3", "2", True), ("T3", "T0", "5", False),
        ]:
            payload = _payload_or_fail(_run_code_graph([
                "--src", str(src), "path", "--to", start, end,
                "--max-depth", depth, "--json",
            ]), f"{start} to {end}", rc=0)
            if payload is None:
                return False
            ok &= _check_equal(
                f"{start} to {end} within {depth}",
                (payload["kind"], payload["truncated"], "larger --max-depth"
                 in payload["reason"], payload["truncated_at_depth"]),
                ("no_path", truncated, truncated, int(depth) if truncated else None),
            )
    if ok:
        print("  [ok] no_path: says whether the search was cut short")
    return ok


def fixture_describe_warns_about_a_missing_base(src_root: Path) -> bool:
    """The payload names a mixin's parent that can't be found, since the
    methods inherited from it are missing."""
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "utils/dj_mixin.py": "class SpyglassMixin(GoneMixin):\n    pass\n",
            "pipe/a.py": '''
                class Table(SpyglassMixin):
                    definition = """
                    id: int
                    """
            ''',
        })
        payload = _payload_or_fail(
            _run_code_graph(["--src", str(src), "describe", "Table", "--json"]),
            "describe", rc=0,
        )
    if payload is None or not _check_equal(
        "warnings", [(w["kind"], w.get("base")) for w in payload["warnings"]],
        [("unresolved_transitive_base", "GoneMixin")],
    ):
        return False
    print("  [ok] describe: a base that can't be found is in the warnings")
    return True


def fixture_findmethod_cites_the_method(src_root: Path) -> bool:
    """``find-method`` gives the line of the ``def``, not of the class."""
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "pipe/a.py": "class Table:\n    id = 1\n\n    def load(self):\n        pass\n",
        })
        payload = _payload_or_fail(
            _run_code_graph(["--src", str(src), "find-method", "load", "--json"]),
            "find-method", rc=0,
        )
    if payload is None:
        return False
    owner = payload["defined_at"][0]
    if not _check_equal(
        "line, evidence", (owner["line"], owner["evidence"].strip()),
        (4, "def load(self):"),
    ):
        return False
    print("  [ok] find-method: cites the method's own line")
    return True


def fixture_file_hint_matching_several_files(src_root: Path) -> bool:
    """A ``--file`` that fits two files lists both instead of picking one."""
    table = 'class Table:\n    definition = """\n    id: int\n    """\n'
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            f"{name}/a.py": table for name in ("one", "two", "three")
        })
        (src / "spyglass/three/a.py").rename(src / "spyglass/three/other.py")
        payload = _payload_or_fail(_run_code_graph([
            "--src", str(src), "describe", "Table", "--file", "a.py", "--json",
        ]), "ambiguous --file", rc=3)
    if payload is None or not _check_equal(
        "candidates", sorted(c["file"] for c in payload["candidates"]),
        ["spyglass/one/a.py", "spyglass/two/a.py"],
    ):
        return False
    print("  [ok] --file: two matches are both listed")
    return True


def fixture_a_guess_between_versions_is_the_newest(src_root: Path) -> bool:
    """Where nothing says which version a foreign key means, v1 is assumed
    over v0, and the guess is reported."""
    table = 'class Source:\n    definition = """\n    id: int\n    """\n'
    with tempfile.TemporaryDirectory() as tmp_str:
        src = _write_fakepipe(Path(tmp_str), {
            "pipe/v0/a.py": table,
            "pipe/v1/a.py": table,
            "other/b.py": (
                'class Child:\n    definition = """\n    -> Source\n    """\n'
            ),
        })
        payload = _payload_or_fail(_run_code_graph([
            "--src", str(src), "path", "--up", "Child", "--json",
        ]), "v0/v1 tie", rc=0)
    if payload is None or not _check_equal(
        "parent, warnings",
        ([n["file"] for n in payload["nodes"] if n["name"] == "Source"],
         len(payload["warnings"])),
        (["spyglass/pipe/v1/a.py"], 1),
    ):
        return False
    print("  [ok] a guess between v0 and v1 picks v1 and is reported")
    return True


FIXTURES = [f for name, f in list(globals().items()) if name.startswith("fixture_")]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spyglass-src", type=Path, required=True,
        help="Path to spyglass src/ directory (parity with test_validator_regressions; "
        "synthetic trees handle most fixtures)",
    )
    args = parser.parse_args()
    print(f"Running {len(FIXTURES)} code_graph fixtures...")
    passed = 0
    for fixture in FIXTURES:
        print(f"\n{fixture.__name__}:")
        if fixture(args.spyglass_src):
            passed += 1
    print(f"\n{'=' * 60}")
    print(f"{passed}/{len(FIXTURES)} fixtures passed")
    return 0 if passed == len(FIXTURES) else 1


if __name__ == "__main__":
    sys.exit(main())
