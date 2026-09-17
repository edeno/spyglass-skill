# skills/spyglass/scripts/

Small CLI utilities shipped alongside the skill. Split by audience:

## User-facing (called from SKILL.md / references)

Set `SPYGLASS_SKILL_DIR` to the absolute directory containing the installed
`SKILL.md` (use the skill's supplied location, wherever it is installed).
Invoke helpers with quoted paths such as
`python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" info --json`.
Keep the user's project as the working directory so config discovery still
finds its `dj_local_conf.json`. `SPYGLASS_SRC` is separate: it points to the
directory containing the Spyglass Python package, usually a checkout's
`src/` directory, not the checkout root where `scripts/install.py` lives.

Both are `Bash`-invoked by Claude when the skill is active (skill frontmatter grants `Bash` for this purpose). Users run them directly too; exit codes are CI-friendly.

- **`scrub_dj_config.py`** — reads a DataJoint config JSON and prints it with sensitive leaves masked (`password`, `secret`, `token`, `credential`, `access_key`, `api_key`, `auth`). Enforces SKILL.md Core Directive #6 ("never `Read`/`cat` a DataJoint config raw"). Stdlib-only.
- **`verify_spyglass_env.py`** — one-shot environment-readiness check: seven named checks covering DataJoint config, base-dir resolution + writability, subdir layout, DB connection (with a hard timeout), and version-pin drift. `--check NAME` to run one check; `--json` for structured output; `--strict` to promote warns to non-zero. Depends on `datajoint` (required) and `packaging` (optional — enables version-pin checks).
- **`code_graph.py`** — source-only code-graph traversal; four subcommands (`describe`, `path`, `find-method`, `info`) anchored at the code graph (vs. DB-resolved tools that need a live `import spyglass`). `info --json` dumps the full machine-readable contract (subcommand purposes, exit codes, enums, payload envelopes) so an agent can introspect without parsing prose. `describe X` prints tier, bases, structured PK/non-PK/FK with projected-rename dicts, methods inherited from `SpyglassMixin` / `_Merge`, and parts. `path --to A B` walks FK edges + master-part containment (BFS bridges containment in both directions). `path --up X` is a containment-ancestor walk: it follows FK edges plus master→parts (parts-as-upstream-contributors so `--up Master` surfaces upstream pipelines through its parts). `path --down X` is an FK-impact cascade ("what breaks if I modify X?"): it follows FK consumers, plus a part→master bridge so a part's downstream consumers via the master are reachable. The descendant walk threads a `skip_parts` flag through the bridge so a master reached via the bridge does NOT fan out to its sibling parts (modifying one merge contributor doesn't propagate to independent sibling pipelines). `find-method Y` lists every class that defines method `Y` at body level. Stdlib-only; no `import spyglass` or `import datajoint`. JSON output via `--json` (`schema_version: 1`); each node carries a stable `record_id` (`<file>:<line>:<qualname>`) and every payload stamps top-level `graph: "code"`, `authority: "source-only"`, `source_root`. A top-level `warnings` block lists same-qualname collisions resolved by same-package preference; pass `--fail-on-heuristic` (exit code 5) to refuse to guess. Exit codes: 0 ok, 2 usage, 3 user-input ambiguous, 4 not found, 5 heuristic required. Routing in [../references/feedback_loops.md](../references/feedback_loops.md) "Three graphs, three primitive families." Run with plain `python3 …` or, for an isolated Python env, `uv run python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" --src $SPYGLASS_SRC <subcommand> …` (no third-party deps so `uv run` is just env isolation, not dependency resolution).
- **`_index.py`** — shared module imported by `code_graph.py`'s three subcommands. Single AST scan of `$SPYGLASS_SRC/spyglass/` (~0.3s for 260 unique class names / 310 records, since multi-file classes like `BodyPart` produce one record per declaration). `lru_cache`-d per process; returns a frozen, tuple-backed `ClassIndex` (Mapping interface plus `parent_map` / `child_map` / `reverse_methods` / `resolve_base` / `by_qualname` methods). Not a CLI; running it directly executes a two-line smoke (class count + scan time) for sanity-checking the AST walk.
- **`db_graph.py`** — read-only DB-resolved Spyglass inspection. Sibling to `code_graph.py`: where the code graph answers "what does the checked-out source declare?", the DB graph answers "what rows / runtime DataJoint tables exist in this configured session?" Four subcommands. `info --json` is the static contract dump — `subcommands` / `exit_codes` / `payload_envelopes` / `result_shapes` / `security_profile` / `null_policy` plus a `comparison` block listing the deltas vs `code_graph.py`. Does NOT import DataJoint or Spyglass, so an LLM can introspect the surface even when the DB environment is broken. `find-instance` covers bounded row lookup, count, merge-key resolution (`--merge-master M --part P` — routes restrictions through the part via the structural `part.master` link, with no shared-PK fallback), conservative set ops (`--intersect` / `--except` / `--join` along `L & R.proj()` / `L - R.proj()` / `L * R`; restrictions route narrowest-owner-first; zero-shared-attribute ops refused), and grouped counts (`--group-by` via `dj.U(*fields).aggr(C, ...)`; `--group-by-table G` via `G.aggr(C * G.proj(), ...)`). `describe CLASS` returns the runtime heading (PK / secondary / per-attribute type+nullable+in_primary_key) plus parent/child/part adjacency, with a `relationship_metadata_status` block that distinguishes "confirmed empty" (`status: "ok"`, list `[]`) from "metadata unavailable" (method missing) and "metadata error" (call raised). `path` does runtime BFS over DataJoint adjacency: `--to A B` finds a parent→child chain (with `incomplete: true` plus an `errors` list when neighbor lookups fail — distinct from "no path exists"); `--up CLASS` / `--down CLASS` walk parents()/children() bounded by `--max-depth`, returning nodes + edges keyed on full table names. Read-only by construction: never inserts, deletes, drops, populates, alters, or executes raw SQL — pinned by AST checks in [../tests/test_db_graph.py](../tests/test_db_graph.py). JSON output via `--json` (`schema_version: 1`, shared with `code_graph.py`); every payload stamps top-level `graph: "db"`, `authority: "runtime-db"`. Exit codes diverge from `code_graph.py` only at `5` (DB/session error here vs heuristic refusal there) and source-root resolution adds an installed-package fallback (`Path(spyglass.__file__).resolve().parent.parent`) ahead of `$SPYGLASS_SRC`; both divergences are flagged in `info --json.comparison`. Lazy-imports DataJoint/Spyglass — `info --json` runs on a Python without either installed, and parser-level errors (`--key field=null`, malformed `=`, unknown fields) skip the cold-import cost too. Routing in [../references/feedback_loops.md](../references/feedback_loops.md) "Three graphs, three primitive families."

## Maintainer-only

- **`validate_skill.py`** — the drift validator. Runs on every commit via pre-commit and in CI against a live LorenFrankLab/spyglass checkout. See [../README.md](../README.md) and the top-level [CLAUDE.md](../../../CLAUDE.md).
- **`validate_all.sh`** — thin wrapper around `validate_skill.py`, the validator-regression fixtures, the `code_graph.py` and `db_graph.py` tool-contract fixtures, and the runnable-example import harness. Takes `--baseline-warnings N` and `--python-env PATH` (the interpreter passed to fixtures that need DataJoint, e.g. `db_graph.py` integration paths). Steps 1-4 are gated; step 5 (import harness) is informational.

## Lifecycle — "prototype here → upstream → retire"

User-facing scripts in this directory are explicitly prototypes. Each one names an upstream migration target in its module docstring (usually a candidate function or module in `spyglass.settings` / `spyglass.utils.*`). The intended lifecycle:

1. **Prototype here.** Ship with tests under [../tests/](../tests/) and reference-file routing.
2. **Propose upstream** via a draft PR to `LorenFrankLab/spyglass` once the script's behavior stabilizes.
3. **Retire locally** when upstream merges. Update reference files to route at `python -m spyglass.xxx.yyy` (or wherever upstream put it), remove the prototype script and its tests, and — if the script had structurally prevented a footgun (e.g. `scrub_dj_config` retires Core Directive #6 from manual compliance to automation) — revisit whether the corresponding SKILL.md directive can be tightened or removed.

| Script | Upstream candidate |
| --- | --- |
| `scrub_dj_config.py` | `spyglass.settings.scrub_config()` + `python -m spyglass.settings` entry point |
| `verify_spyglass_env.py` | `spyglass.utils.diagnostics` (supersedes Spyglass's current `scripts/validate.py` + this wrapper) |
| `code_graph.py` (+ `_index.py`) | `spyglass.utils.code_graph` (or `spyglass.cli.code_graph`); upstream merge would also fold in `KNOWN_CLASSES` auto-derivation |
| `db_graph.py` | `spyglass.utils.db_graph` (or `spyglass.cli.db_graph`); upstream merge should preserve `info --json` and read-only/no-write guarantees |

Lifecycle / upstream-merge intent for each prototype is captured in the script's own top-level docstring (open the script and read the "Lifecycle" paragraph). Branch-life design plans for these scripts are not retained in the repo once the script lands.

## Adding a new user-facing script — checklist

1. Put it here. Top-line docstring must include a "Lifecycle" paragraph naming its upstream target.
2. Add tests under [../tests/](../tests/). Prefer stdlib + `pytest` monkeypatching over live fixtures.
3. Wire it into the skill:
   - If it addresses a Core Directive, update SKILL.md (watch the 1200-word hard cap).
   - Cite it from every reference where a user landing there would benefit — not just the primary one. Discoverability review has found gaps twice already; audit explicitly.
   - If behavior overlaps with an existing eval, update the eval's expected output.
4. Update this README: add it to the "User-facing" list and the lifecycle table.
5. Run `./validate_all.sh --baseline-warnings 3` and `ruff check .` before committing.
