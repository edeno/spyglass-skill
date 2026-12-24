<!-- pipeline-version: v1 -->
# Runtime Debugging for Spyglass Pipelines

Entry point for failures after Spyglass is installed and connected: match the traceback or symptom below and open the one file it names. Install, import, and connection errors belong in [setup_troubleshooting.md](setup_troubleshooting.md).

Spyglass passes DataJoint exceptions through unchanged, so the last frame is usually DataJoint and the cause is often in user code several frames up. Ask for the full traceback if you only have the last line.

## Contents

- [Failure signatures](#failure-signatures)
- [Evidence to gather](#evidence-to-gather)
- [Answering](#answering)

## Failure signatures

| Traceback or symptom | Go to |
| --- | --- |
| `fetch1 requires exactly one tuple in the input set` / `fetch1 should only return one tuple. N tuples found` | [Expected one row](cardinality_debugging.md#expected-one-row-got-zero-or-many) |
| `ValueError: Found N potential parts` / `Ambiguous entry. Data has mult rows in parent`, `KeyError: Please restrict ... to 1 entry` | [Expected one row](cardinality_debugging.md#expected-one-row-got-zero-or-many) |
| Far too many rows, or the whole table; warning `Restriction had no effect` | [A restriction returns too much](cardinality_debugging.md#a-restriction-returns-too-much) |
| Row count grows after a join | [A join multiplies rows](cardinality_debugging.md#a-join-multiplies-rows) |
| `Cannot join query expressions on dependent attribute` | [A join is refused](cardinality_debugging.md#a-join-is-refused) |
| Cross-pipeline join is empty although both sides have rows | [Interval names don't match](cardinality_debugging.md#interval-names-dont-match) |
| `populate()` finishes but adds nothing | [Populate does nothing](populate_debugging.md#populate-does-nothing) |
| `populate()` runs keys you didn't ask for, e.g. `The sorter kilosort2 is not installed` | [Populate runs the wrong keys](populate_debugging.md#populate-runs-the-wrong-keys) |
| One session or key fails, others succeed | [One key fails](populate_debugging.md#one-key-fails) |
| Job already reserved, failed keys never retried, parallel crash with no key named | [Reserved or errored jobs](populate_debugging.md#reserved-or-errored-jobs) |
| `Cannot add or update a child row: a foreign key constraint fails` | [Insert fails on a foreign key](populate_debugging.md#insert-fails-on-a-foreign-key) |
| No progress, no output | [Populate or a query hangs](populate_debugging.md#populate-or-a-query-hangs) |
| `Non-transaction populate no longer supported` | Remove `use_transaction=False` / `_use_transaction = False`. For long computations use a [tri-part make](datajoint_api.md#computed-tables-make-and-tri-part-make) |
| Common tables missing rows after `insert_sessions` | [populate_all_common_debugging.md](populate_all_common_debugging.md) |
| Duplicate contact positions at `SpikeSortingRecording.populate` | [spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md#step-1-recording-preprocessing): one sort group per shank |
| `IndexError` from `convert_epoch_interval_name_to_position_interval_name` | [position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md#gotcha--empty-positionintervalmap-on-old-ingestions-or-dlc-only-sessions) (empty `PositionIntervalMap`) |
| `Could not find exactly 1 datajoint user` | [setup_troubleshooting.md](setup_troubleshooting.md) |
| `downloaded but did not pass checksum` | [ingestion.md](ingestion.md#common-errors). Don't edit or `rm` the file |
| `NetworkXError: The node ... is not in the digraph`, `not found in graph. Please import this table` | [merge_methods.md](merge_methods.md#import-merge-masters-before-cascade-deleting-upstream-keys) |
| `unexpected keyword argument 'force_parts'` | [destructive_operations.md](destructive_operations.md#merge-table-deletes) |
| `.delete()` raises `PermissionError` or `IntegrityError` | [destructive_operations.md](destructive_operations.md#when-a-delete-is-refused) |

`The truth value of an array ... is ambiguous` inside `make()` is ordinary NumPy/pandas code: some key produced an array where a scalar was expected. Find that key with [One key fails](populate_debugging.md#one-key-fails).

## Evidence to gather

Gather this before asking the user to paste headings or counts:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" describe Cls --count --json
python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" find-instance --class Cls --key field=value --count --json
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe Cls --json   # source only, no database
```

You also need the exact `populate()` or fetch call with its restriction. If only some keys fail, one failing and one succeeding key are usually decisive.

## Answering

Give the likely cause and the evidence for it, one to three short checks that would confirm it, then the smallest fix. Keep refactors separate, so the user can tell what fixed the problem.
