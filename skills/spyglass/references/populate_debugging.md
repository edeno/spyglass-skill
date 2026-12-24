<!-- pipeline-version: v1 -->
# Debugging `populate()` and `make()`

Use this when `populate()` does nothing, runs the wrong keys, fails on one key, or hangs. For wrong row counts in a query, see [cardinality_debugging.md](cardinality_debugging.md).

## Contents

- [`key_source`: what drives `populate()` iteration](#key_source-what-drives-populate-iteration)
- [Populate does nothing](#populate-does-nothing)
- [Populate runs the wrong keys](#populate-runs-the-wrong-keys)
- [One key fails](#one-key-fails)
- [Reserved or errored jobs](#reserved-or-errored-jobs)
- [Insert fails on a foreign key](#insert-fails-on-a-foreign-key)
- [Populate or a query hangs](#populate-or-a-query-hangs)

## `key_source`: what drives `populate()` iteration

`populate(key)` calls `make()` for every row of `MyTable.key_source & key` not already in the table. By default `key_source` is the join of the parent tables, **projected to their primary keys**; for many Spyglass tables that is just the selection table's key. A class can override it, so read the class if the behavior surprises you.

## Populate does nothing

```python
candidates = MyTable.key_source & key
pending = candidates - MyTable.proj()
print(len(candidates), len(pending), len(MyTable & key))
```

- **No candidates**: the selection row is missing or has a different value, often the [interval name](cardinality_debugging.md#interval-names-dont-match), or an upstream table isn't populated.
- **Candidates but none pending**: already populated.
- **Pending but nothing runs**: another worker reserved the key, or it errored earlier. See [Reserved or errored jobs](#reserved-or-errored-jobs).

## Populate runs the wrong keys

`key_source` holds only primary-key fields, and DataJoint ignores dict fields a table doesn't have. The v1 sorting tables are keyed on a single UUID, so `SpikeSorting.populate({"nwb_file_name": f, "sorter": "mountainsort4"})` ignores both fields and runs **every** unprocessed sort in the lab, including other users' and other sorters. That is why you can see `The sorter kilosort2 is not installed` after asking for mountainsort4. Restrict the selection table, which has those fields, and pass its key:

```python
sel = SpikeSortingSelection & {"nwb_file_name": f, "sorter": "mountainsort4"}
print(len(sel))                      # is this the set you meant?
SpikeSorting.populate(sel.proj())
```

Use the selection for the table you are populating: `SpikeSortingRecordingSelection` for `SpikeSortingRecording`, and so on. Before populating with a dict, check that `set(key) - set(MyTable.key_source.heading.names)` is empty.

A key with only valid fields can still be too wide. `key_source` pairs every parent row with every other, so a field you leave out runs all its values. `RippleTimesV1.populate({"nwb_file_name": f})` combines the session's electrode selections with every parameter set and every position entry in the database, because `pos_merge_id` isn't tied to a session. Pass the full key, or check `len(MyTable.key_source & key)` first.

## One key fails

Run the keys one at a time, so the failure names its key:

```python
for k in ((MyTable.key_source & key) - MyTable.proj()).fetch("KEY"):
    try:
        MyTable().populate(k, reserve_jobs=False)
    except Exception as e:
        print(k, type(e).__name__, e)
        break
```

Reproduce with `MyTable().populate(bad_key, reserve_jobs=False)`, not `MyTable().make(bad_key)`. DataJoint refuses the final insert outside `populate()`, and on a table with a tri-part make a direct `make()` returns a generator without running anything. For those, step through it:

```python
fetched = MyTable().make_fetch(bad_key)
result = MyTable().make_compute(bad_key, *fetched)
```

Then compare a good key with the bad one: shapes, dtypes, NaN fraction, empty intervals, number of electrodes or LEDs. The first field that differs is usually the cause. Fix it with an explicit guard at the top of `make()` that names the offending field, or keep the session out of the selection table.

## Reserved or errored jobs

With `reserve_jobs=True`, a failed key is recorded in the schema's `~jobs` table and skipped from then on. A worker that crashed can leave a `reserved` row with the same effect. Read the stored error first:

```python
from datajoint.hash import key_hash

jobs = dj.Schema(MyTable.database).jobs
mine = jobs & {"table_name": MyTable.table_name}
print(mine.fetch("status", "key", "error_message", as_dict=True))
```

To retry one key, clear only its job row. Select it by hash, because the jobs table doesn't have your key's fields and would ignore them, matching every job:

```python
job = mine & {"key_hash": key_hash(failing_key)}   # full key, as passed to make()
assert len(job) == 1
print(job.fetch1("status", "user", "host", "timestamp"))
# If "reserved", confirm that worker is dead. After the user confirms:
# job.delete_quick()
```

Then reproduce the failure serially (`processes=1, reserve_jobs=False`) and turn parallelism back on once it is fixed.

## Insert fails on a foreign key

`Cannot add or update a child row` means a row named in your key is missing from a *parent* table. Ask Spyglass which one:

```python
print(MySelection().find_insert_fail(key))   # returns text; look for "MISSING"
```

Insert or populate that parent, then retry.

## Populate or a query hangs

Check in this order:

1. **Connection**: `python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py" --check dj_connection --timeout 10`
2. **Size**: `len(rel)` and the columns. Thousands of rows of blobs is a slow transfer, not a hang; use `.proj()` or `limit=`.
3. **Locks**: `AnyTable().check_threads(detailed=True)` lists live threads and their lock status. It doesn't say who blocks whom, so read the lock-status and state columns. Talk to the thread's owner before anyone kills it.
