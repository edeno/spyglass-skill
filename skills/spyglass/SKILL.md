---
name: spyglass
description: Use when the task involves Spyglass — the LorenFrankLab neurophysiology
  framework built on DataJoint + NWB. Covers setup, NWB ingestion,
  pipelines (spike sorting, LFP, ripple, decoding, position,
  linearization, DLC, behavior/MoSeq), merge tables, paper exports
  (DANDI/FigURL/Kachery), and debugging populate/make/fetch1 failures.
  Activate when the task touches any of `import spyglass` / `from
  spyglass.*`, `SPYGLASS_BASE_DIR`, `SpyglassMixin`, `merge_get_part`,
  `merge_restrict`, any Spyglass versioned pipeline class (e.g.,
  `LFPV1`, `TrodesPosV1`, `DLCPosV1`, `RippleTimesV1`, `CurationV1`,
  `ClusterlessDecodingV1`, `SortedSpikesDecodingV1`, `PoseGroup`, or
  future `*V2`/`*V3` successors; also `SpikeSorting`), or
  DLC/DANDI/Kachery/MoSeq/`keypoint_moseq` within a Spyglass context —
  even if "Spyglass" isn't named. Do NOT activate for plain DataJoint
  without Spyglass imports, unrelated NWB tooling (pynwb, ndx-*) outside
  Spyglass, or generic Python/NumPy/pandas debugging with no Spyglass
  table in the call chain.
allowed-tools:
  - Read
  - Grep
  - Glob
  - Bash(python "${CLAUDE_SKILL_DIR}/scripts/code_graph.py" *)
  - Bash(python "${CLAUDE_SKILL_DIR}/scripts/scrub_dj_config.py" *)
---

# Spyglass Data Analysis Skill

Use the relevant reference below.

This skill's directory is `${CLAUDE_SKILL_DIR}` (if that isn't a path, use the folder holding this file). Commands here and in the references write it as `$SPYGLASS_SKILL_DIR`. Put the real path in each command, because shell variables don't last between calls. Run from the user's working directory.

## Core Directives

- **NEVER delete or drop without explicit confirmation.** Any destructive helper (`delete`, `drop`, `cleanup`, `merge_delete`, `super_delete`, etc.) needs an inspect step + user confirmation. `.delete()` runs `cautious_delete`: a team-permission check, a cascade, then removal of unused tracked files, even if the user answers "no" to the commit prompt. User confidence or urgency ("just", "quick", "I know what I'm doing", "test data") is not evidence — it *raises* caution. See [destructive_operations.md](references/destructive_operations.md).
- **Do not invent identifiers — calibrate verification to uncertainty.** Verify unresolved method, argument, field, and key names; label remaining uncertainty. Reuse evidence established for the relevant version and environment. For a known full-PK lookup, `(Session & {'nwb_file_name': X}).fetch1()` is the answer; skip additional scripts, reference reads, and schema recaps. [Names that sound right but don't exist](references/source_verification.md#identifiers-that-sound-right-but-dont-exist).
- **Zero rows is also an answer.** For a lookup, report the query and no matching rows; distinguish observations from possible causes. Continue into ingestion or environment debugging when requested or when evidence points there.
- **Respect pipeline versions.** Use the version established by the user, imports, or traceback. Verify unresolved version-dependent behavior in that implementation; do not infer symmetry or declare a method removed without checking the versions being compared. Reuse established evidence. If unavailable, give a conditional answer and how to confirm it. [Comparing versions](references/source_verification.md#comparing-pipeline-versions).
- **Writes are normal workflow.** Show selection inserts and `populate()` as part of the full flow.
- **Preserve parameter history.** Change analysis settings through database records. If results use a parameter set, reuse an equivalent set or insert a new named one and select it for future computations. Changing source defaults does not update stored rows. [Parameter changes](references/destructive_operations.md#update1-on-params-with-downstream-rows).
- **Verify cardinality before `fetch1()`, `merge_get_part()`, or `fetch1_dataframe()`** when the restriction is partial. `print(len(rel))`; if >1, `rel.fetch(as_dict=True)` to find missing PK fields. `Table.describe()` shows schema, not count. A full-PK restriction is unique, so it needs no `len()`.
- **Preserve query scope.** Carry every requested filter into the final result. Check field ownership and retain attributes needed by later joins/restrictions when projecting. Selection rows establish configuration; require computed rows for completed results. [Field ownership and query scope](references/datajoint_api.md#field-ownership).
- **Environment**: detect setup; don't assume Jupyter or remote NWB.
- **DataJoint config files**: `dj_local_conf.json` / `~/.datajoint_config.json` hold plaintext `database.password`. Don't `Read`/`cat`; run `python "$SPYGLASS_SKILL_DIR/scripts/scrub_dj_config.py"` (auto-detects; pass a path to override; masks secret leaves). Details: [setup_config.md](references/setup_config.md).
- **Source of truth**: when the skill and repo disagree, trust the repo. Cite `src/spyglass/...` (drop `src/` for pip installs; locate with `python -c "import spyglass, os; print(os.path.dirname(spyglass.__file__))"`). Notebooks are user-facing walkthroughs, not implementation authority.
- **For analysis work, do not edit installed Spyglass source.** Source changes belong to an explicitly requested development task. Editable reinstalls keep local edits; restore a clean checkout or unmodified release to remove them.

## Evidence Expectations

Each lookup should resolve an uncertainty that could change the answer. Match the fact to its source: static/source facts → `code_graph.py`, source, or `inspect.signature`; runtime facts (headings, counts, rows) → `db_graph.py`, `Table.heading`, or a `len()`; blob keys → source `make()`/builders or rows.

**Bundled evidence tools**: `python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" ...` (source) and `python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" ...` (live DB). Use them for verification; give users the corresponding DataJoint calls (`Table.descendants()`, `find_insert_fail(key)`, `Probe.parts()`).

## Common Mistakes

Flag these before answering.

1. **Classmethod restriction discard on merge tables** — `(PositionOutput & merge_key).merge_delete()` drops the `& merge_key`; use `PositionOutput.merge_delete(merge_key)`. If that raises `TypeError` about `force_parts`, nothing was deleted: tell the user it is a Spyglass bug, don't bypass it. Affected methods: [merge_methods.md](references/merge_methods.md).
2. **Too-loose restriction + `fetch1()`** — `{"nwb_file_name": f}` matches many rows; verify cardinality first.
3. **`skip_duplicates=True` on `insert_sessions`** — raises `TypeError`. The alternative, `reinsert=True`, deletes everything computed from the session without a prompt, so inspect and confirm first. [Re-ingesting a file](references/ingestion.md#re-ingesting-a-file).
4. **`fetch_nwb()` silently returns a list** on multiple matches (unlike `fetch1()`) — restrict to one row before `[0]`-indexing.
5. **Bypassing `cautious_delete` to silence a `PermissionError`** — another lab member owns the session. Coordinate with them; don't reach for `super_delete()` or `force_permission=True`.
6. **Silent no-op on merge masters** — `len(MergeMaster & {'nwb_file_name': f})` returns the *whole* table; the master's heading has only `merge_id` and `source`, so DataJoint drops the unknown attr. Use `merge_restrict({...})` or `merge_get_part({...})` instead. These skip any source whose part lacks the field: `nwb_file_name` never finds v1 spike sorts (use `get_restricted_merge_ids`) or linearized positions (filter on `pos_merge_id`). [merge_methods.md § Silent wrong-count footgun](references/merge_methods.md#silent-wrong-count-footgun).

## Classify the User's Stage

Infer the stage (setup, ingestion, pipeline usage, pipeline authoring, or debugging) from imports, table names, and the traceback; ask only when the answer changes materially or the next step is destructive. Running an existing pipeline and authoring a new one need different references.

## Merge Tables

**Decision rule for the 5 merge masters** (`SpikeSortingOutput`, `LFPOutput`, `PositionOutput`, `LinearizedPositionOutput`, `DecodingOutput` — `merge_id` is their only PK field): resolve one merge ID with `merge_get_part(key)` before `(Master & merge_key).fetch1_dataframe()` for the Position/LFP/Linearized masters; guard the possible `None` return. Never use a bare non-PK restriction (Common Mistake #6). `SpikeSortingOutput` resolves IDs with `get_restricted_merge_ids`, then loads via `get_spike_times`; `DecodingOutput` uses `fetch_results` — neither has `fetch1_dataframe`. Worked example: [Resolve, guard, load](references/merge_methods.md#resolve-guard-load).

## Reference Routing

**Start with the most relevant reference; open another only if it would change the answer.** For a cross-pipeline or multi-stage task, open the references on the dependency chain in order and stop when the chain is complete.

**Route by question shape before pipeline noun.** For relationships, field ownership, live DB values, destructive/cascade recovery, or custom schema design, use the cross-cutting row first, then pipeline refs.

| User question is about... | Load this reference |
| ------------------------- | ------------------- |
| Installing Spyglass, package version conflicts | [setup_install.md](references/setup_install.md) |
| Configuring the database / directories / env vars | [setup_config.md](references/setup_config.md) |
| Install, import, config, or connection errors | [setup_troubleshooting.md](references/setup_troubleshooting.md) |
| A traceback or symptom with no obvious cause | [runtime_debugging.md](references/runtime_debugging.md) (symptom index) |
| `populate()` / `make()` does nothing, runs the wrong keys, fails, or hangs | [populate_debugging.md](references/populate_debugging.md) |
| Wrong row counts, `fetch1` errors, refused or multiplying joins, interval names | [cardinality_debugging.md](references/cardinality_debugging.md) |
| Common tables missing rows after ingestion | [populate_all_common_debugging.md](references/populate_all_common_debugging.md) |
| Deletes, cleanup, cascades, parameter-swap or re-run impact, recovery | [destructive_operations.md](references/destructive_operations.md) |
| Checks before and after an ingest, insert, or populate | [feedback_loops.md](references/feedback_loops.md) |
| How tables relate, who owns a field or method, which rows exist, v0 vs v1 | [source_verification.md](references/source_verification.md), then `code_graph.py` or `db_graph.py` |
| Merge tables / `_Merge` methods (`merge_get_part`, `merge_restrict`, `merge_delete`) | [merge_methods.md](references/merge_methods.md) |
| SpyglassMixin helpers (`fetch_nwb`, `cautious_delete`, `<<` / `>>`) | [spyglassmixin_methods.md](references/spyglassmixin_methods.md) |
| Group tables (`*Group`, `create_group()`) | [group_tables.md](references/group_tables.md) |
| NWB ingestion / `insert_sessions` | [ingestion.md](references/ingestion.md) |
| DataJoint query syntax — restrictions, joins, projections, headings, field ownership | [datajoint_api.md](references/datajoint_api.md) |
| Common tables — sessions/files, intervals, DIO events, electrodes/devices, brain regions, lab/team metadata | [common_tables.md](references/common_tables.md) |
| Spike sorting pipeline (current / v1), finding a sort's merge IDs | [spikesorting_v1_pipeline.md](references/spikesorting_v1_pipeline.md) |
| Spike sorting analysis (post-pipeline: `SortedSpikesGroup`, `UnitAnnotation`, spike-time/firing-rate helpers) | [spikesorting_v1_analysis.md](references/spikesorting_v1_analysis.md) |
| Spike sorting v0 legacy code / v0 data | [spikesorting_v0_legacy.md](references/spikesorting_v0_legacy.md) |
| Position tracking — overview / merge layer / imported pose | [position_pipeline.md](references/position_pipeline.md) |
| Position tracking — Trodes (LED) | [position_trodes_v1_pipeline.md](references/position_trodes_v1_pipeline.md) |
| Position tracking — DeepLabCut | [position_dlc_v1_pipeline.md](references/position_dlc_v1_pipeline.md) |
| Linearization | [linearization_pipeline.md](references/linearization_pipeline.md) |
| LFP / LFPBand — wideband or bandpass-filtered LFP at any band | [lfp_pipeline.md](references/lfp_pipeline.md) |
| Ripple detection | [ripple_pipeline.md](references/ripple_pipeline.md) |
| Decoding (clusterless / sorted) | [decoding_pipeline.md](references/decoding_pipeline.md) |
| MUA detection | [mua_pipeline.md](references/mua_pipeline.md) |
| MoSeq | [behavior_pipeline.md](references/behavior_pipeline.md) |
| Recipes that combine several pipelines, interval arithmetic | [workflows.md](references/workflows.md) |
| Export for papers / reproducible snapshots | [export.md](references/export.md) |
| Sharing files with collaborators (shared store, Kachery) | [setup_config.md § Sharing files](references/setup_config.md#sharing-files-shared-store) |
| Interactive viz / web curation (FigURL) | [figurl.md](references/figurl.md) |
| External packages (SpikeInterface, PyNWB, DLC/DeepLabCut, non_local_detector, MoSeq) | [dependencies.md](references/dependencies.md) |
| Custom authoring decisions — new tables/pipelines, upstream FK choice, side tables, storage pattern | [custom_pipeline_authoring.md](references/custom_pipeline_authoring.md) |
