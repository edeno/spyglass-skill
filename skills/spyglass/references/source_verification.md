<!-- pipeline-version: v1 -->
# Verifying Names, Relationships, and Version Behavior

How to check a Spyglass fact: which tool answers which question, how to avoid inventing identifiers, and how to compare pipeline versions. Verify what is unresolved and would change the answer; reuse evidence you already have for that version.

## Contents

- [Tool routing for relationship and lookup questions](#tool-routing-for-relationship-and-lookup-questions)
- [Identifiers that sound right but don't exist](#identifiers-that-sound-right-but-dont-exist)
- [Verify behavior, trust identity](#verify-behavior-trust-identity)
- [Comparing pipeline versions](#comparing-pipeline-versions)
- [When source and database disagree](#when-source-and-database-disagree)

## Tool routing for relationship and lookup questions

`code_graph.py` reads source and needs no database. `db_graph.py` reads the live database and blocks writes through DataJoint. Run both as `python "$SPYGLASS_SKILL_DIR/scripts/<name>.py" <subcommand>`.

`code_graph.py` needs to know where the source is: add `--src <dir>` after the subcommand, or set `SPYGLASS_SRC=<dir>` in front of `python`. `<dir>` is the folder that contains `spyglass/`: `src` in a checkout, `site-packages` for a pip install. To find the installed one without importing Spyglass:

```bash
python -c "import importlib.util as u, os; print(os.path.dirname(os.path.dirname(u.find_spec('spyglass').origin)))"
```

| Question | Tool |
| --- | --- |
| How does X relate to Y? | `code_graph.py path --to X Y`. Edges are directed, so if there is no path, try `--to Y X` |
| What is up- or downstream of X? | `code_graph.py path --up X` / `--down X`; `db_graph.py path` for the live graph |
| What does X declare: keys, FKs, tier, methods? | `code_graph.py describe X` |
| Which class owns method M? | `code_graph.py find-method M` |
| What fields does X have at runtime? | `Table.heading`, or `db_graph.py describe X` |
| Which rows, values, or merge IDs exist? | `db_graph.py find-instance --class X --key f=v --count`; for merges `--merge-master M --part P` |
| Custom or lab tables outside the Spyglass source | `db_graph.py ... --import <module>` with the class given as `<module>:<Class>`. Put the module's directory on `PYTHONPATH`; the current directory isn't searched |
| What does `make()` read, and which blob keys does it use? | Read the `make()` body. No graph shows this |

- **Ambiguous class name.** Many names exist in both v0 and v1. Add `--file spyglass/<pipeline>/<version>/<file>.py` for `describe`, `--up`, and `--down`, or `--from-file` / `--to-file` with `--to`.
- **Give the user DataJoint, not a path.** Turn the path into a runnable restriction or join, including renamed foreign keys and the merge hops, which need `merge_restrict` or `merge_get_part`.
- **`describe` shows who declares a field; `heading` shows who exposes it.** An inherited key field appears downstream without being declared there. See [datajoint_api.md](datajoint_api.md#field-ownership).
- **A declared path is not everything `make()` needs.** `LFPV1.make()` reads the raw ElectricalSeries through `Raw`, which an LFP band path may not suggest. For "what do I need to recreate this?", read `make()` too.
- **No database access?** Give the user the query to run. Don't invent row values.

## Identifiers that sound right but don't exist

Names guessed from convention look correct and fail at runtime, or, for dict restriction fields, are silently ignored. Spyglass breaks its own conventions often:

| Tempting | Actual |
| --- | --- |
| `params_name` / `<pipeline>_params_name` everywhere | varies: `trodes_pos_params_name`, `ripple_param_name`, `unit_filter_params_name`, and `model_params_name` on `MoseqModelParams` |
| `artifact_params_name` on v1 sorting | `artifact_param_name`; the plural form is on v0 and on the LFP artifact table |
| `reference_electrodes=` on `set_lfp_band_electrodes` | `reference_electrode_list=` |
| `sampling_frequency` in `ripple_param_dict` | not stored; it comes from `LFPBandV1` at populate time |
| `delete_downstream_parts()` | not on current `SpyglassMixin` |

Before writing code that inserts, populates, or fetches, confirm:

1. **Table and fields**: `describe`, then use only names you have read.
2. **Methods and arguments**: `find-method`, then `inspect.signature(Cls.method)` or the source. `describe` doesn't show signatures.
3. **Keys inside a parameter blob**: an existing row or the consuming `make()`. `describe` can't see inside a blob, and the blob's own column name varies too (`ripple_param_dict`, `mua_param_dict`, `params`).
4. **Upstream rows**: `find-instance --count`, or `len(Upstream & key)`.

If you can't check something, label the code a template and list the names the user must confirm.

## Verify behavior, trust identity

Whether a class, field, or method exists is easy to check and fails loudly when wrong. How things *behave* is not: the call works, just not as described. Read the relevant `definition` or `make()` before claiming any of these:

- **Order of operations inside `make()`.** Names mislead. In `IntervalPositionInfo` (`common_position.py`), LED speeds are computed first, but only to reject outliers; the reported speed comes from position after smoothing.
- **Cascades across merge tables.** The merge table is its own hop: `LFPV1 → LFPOutput.LFPV1 → LFPOutput → LFPBandSelection → LFPBandV1`, not `LFPV1 → LFPBandV1`.
- **Declared or runtime.** Foreign keys and renames come from `definition`, even when the problem first shows up in `populate()`. The renamed cohort fields in `DLCPosSelection` are an example: the cause is the declaration, not `DLCPosV1.populate`.

## Comparing pipeline versions

Don't assume a helper in one version exists in another. v1 `SortGroup` has `set_group_by_shank` but not v0's `set_group_by_electrode_group`. For pipelines with one version directory, the older equivalent may live in `common/` under another class.

| What may differ | How to check | Example |
| --- | --- | --- |
| Method present or absent | `describe <Class> --file ... --json` on each version; compare `body_methods` and `inherited_methods` | `SortGroup` above |
| Signature | read both, or `inspect.signature` | v0 `Curation.insert_curation(sorting_key, ...)`; v1 `CurationV1.insert_curation(sorting_id, ...)` |
| Key or tier | `describe`: definition and tier | v0 `SpikeSortingRecordingSelection` has a multi-field key; v1 is keyed on `recording_id` only |
| Class renamed or split | `find-method` lists owners across versions; then read both | `Curation` → `CurationV1` |
| Same name, different behavior | read both method bodies | |
| Module-level helper | `grep -n "^def "` in each version; `code_graph.py` indexes classes only | |

Check only the rows your answer depends on. If one version isn't available, say so and give the conditional answer with the check to run.

## When source and database disagree

The database is authoritative for runtime facts. It can differ from source because of schema drift or a different installed version. For example, a field left out of an insert gets the database's default, which editing the source `definition` doesn't change. Each script's JSON says which it used (`"authority": "source-only"` or `"runtime-db"`); keep that distinction in the answer.

- **An empty result can mean a failed lookup.** In `db_graph.py path` output, `incomplete: true` means traversal failed. `path --down` also stops at the part of a merge table; continue from the merge master. In `describe`, check `relationship_metadata_status` before reporting no parents or children.
- **Exit code 5 differs.** In `db_graph.py` it is an environment, import, or database error (`error.kind` says which); fall back to code the user runs in their own session. Exit code 6 means it refused because the request would write. In `code_graph.py` it is a refusal to guess between same-named classes under `--fail-on-heuristic`.

`<script> --help` lists the subcommands and exit codes.
