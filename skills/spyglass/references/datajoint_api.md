# DataJoint & Spyglass API Reference

DataJoint queries and Spyglass extensions: restrictions, joins, projections, fetches, `make()` shapes, `<<` / `>>`, and the field-ownership rules that decide which table a filter belongs on.

## Contents

- [DataJoint Core Operators](#datajoint-core-operators)
- [Database reads vs. disk reads](#database-reads-vs-disk-reads)
- [Computed Tables: `make()` and tri-part make](#computed-tables-make-and-tri-part-make)
- [Spyglass-Specific Operators](#spyglass-specific-operators)
- [Field Ownership](#field-ownership)
- [Table Inspection Commands](#table-inspection-commands)

## DataJoint Core Operators

### Restriction (`&`)

Filter rows by key dictionary, SQL string, or another table.

```python
# By key dictionary
Session & {'nwb_file_name': 'j1620210710_.nwb'}

# By SQL condition
Session & 'session_start_time > "2021-07-01"'

# Multiple conditions (AND)
Session & {'subject_id': 'J16'} & 'session_start_time > "2021-07-01"'

# By another table (natural join restriction)
Session & (IntervalList & 'interval_list_name LIKE "%r1%"')
```

### Negative Restriction (`-`)

Exclude rows matching a condition.

```python
# Exclude specific session
Session - {'nwb_file_name': 'bad_file.nwb'}

# Exclude sessions with specific intervals
Session - (IntervalList & 'interval_list_name = "sleep"')
```

### Join (`*`)

Combine tables on matching primary/foreign keys.

```python
# Simple join
Session * Subject

# When both sides share a secondary attribute, project it away on one side first
A.proj('needed_field') * B
```

`A * B` raises `DataJointError: Cannot join query expressions on dependent attribute '<name>'` when a shared attribute is secondary on both sides, as with `SpikeSortingSelection * SpikeSortingRecordingSelection` on `nwb_file_name`. The error comes when the query is built, not when it is fetched. Worked example: [A join is refused](cardinality_debugging.md#a-join-is-refused).

### Projection (`.proj()`)

Rename, compute, or select specific attributes.

```python
# Select specific columns. Primary-key fields are ALWAYS retained
# automatically — name only the secondary attributes you want kept.
# Here `nwb_file_name` is the PK and stays on the result without being
# named; `subject_id` is the secondary we explicitly keep.
Session.proj('subject_id')

# Rename attribute
Session.proj(session_date='session_start_time')

# Compute new attribute (MySQL expressions)
Session.proj(month='MONTH(session_start_time)')

# Empty projection (primary key only)
Session.proj()
```

### Fetch (`.fetch()` / `.fetch1()`)

Materialize query results.

```python
# Fetch all rows as recarray
(Session & key).fetch()

# Fetch specific attributes as arrays
names, times = (Session & key).fetch('nwb_file_name', 'session_start_time')

# Fetch as list of dicts
(Session & key).fetch(as_dict=True)

# Fetch as pandas DataFrame
(Session & key).fetch(format='frame')

# Fetch with limit
(IntervalList & key).fetch('valid_times', limit=10)

# Fetch single row as a dict (errors if not exactly one)
(Session & key).fetch1()

# Fetch primary key only
(Session & key).fetch('KEY')
# Returns list of dicts with only primary key fields
```

A restriction that matches more or fewer rows than expected fails differently in each method:

| Call | Under-specified key gives |
| --- | --- |
| `fetch1()` | `DataJointError` unless exactly one row matches |
| `fetch1_dataframe()` | An error on several rows; the class varies by table |
| `merge_get_part()` | `ValueError` only if several *sources* match; several rows in one source are returned |
| `DecodingOutput.fetch_results()` | `ValueError: Ambiguous entry` |
| `fetch_nwb()` | No error. Returns every match, so `[0]` picks an arbitrary row |

`{"nwb_file_name": f}` alone usually matches every interval and parameter set for the session. Print the loose relation, read off the primary-key fields that differ, and add them:

```python
SomeTable & {"nwb_file_name": nwb_file}          # discover
key = {"nwb_file_name": nwb_file, "interval_list_name": "02_r1",
       "trodes_pos_params_name": "default"}      # specify
```

### Aggregation (`.aggr()`)

On-the-fly aggregation across joined tables.

```python
# Count entries per group
Session.aggr(IntervalList, n='count(*)')

# Multiple aggregates
Session.aggr(IntervalList, n='count(*)', max_name='MAX(interval_list_name)')
```

### Universal Set (`dj.U()`)

Create virtual table with unique values.

```python
# Get unique values of an attribute
dj.U('subject_id') & Session

# Count unique values
dj.U().aggr(Session, n='count(*)')
```

### OR-Restriction

Restrict with list of dicts (OR logic).

```python
# Match any of these files
files = Session & [
    {'nwb_file_name': 'fileA.nwb'},
    {'nwb_file_name': 'fileB.nwb'},
]
```

## Database reads vs. disk reads

`fetch`, `fetch1`, restrictions and joins touch only MySQL. They are cheap, so use them to find the right key. These methods also open files, so they are slower and can fail when the query is correct:

| Method | Reads | If the file is not local |
| --- | --- | --- |
| `fetch_nwb()`, `fetch1_dataframe()`, `fetch_pynapple()` | NWB files | Tries the configured remote sources, then fails |
| `DecodingOutput.fetch_results(key)`, `.fetch_model(key)` | netCDF result, pickled model | Fails; no remote source is tried |

- **Check cardinality before a disk read.** `len(rel)` is a database read.
- **`FileNotFoundError` with an existing row** means the file is missing here, not that the restriction is wrong.
- **Prefer these accessors over building paths** from `$SPYGLASS_BASE_DIR`. They use the recorded location and handle remote files. For file management or debugging, ask for the path: `Nwbfile.get_abs_path(name)` or `AnalysisNwbfile.get_abs_path(name)`.

```python
rel = LFPV1 & key
if len(rel) != 1:
    raise ValueError(f"key matched {len(rel)} rows")
lfp = rel.fetch_nwb()[0]["lfp"]        # list of dicts, one per row
```

`fetch_nwb()` works only on NWB-backed tables; details are in [spyglassmixin_methods.md](spyglassmixin_methods.md#nwb-data-access). To load through a merge master, resolve one `merge_id` first: [merge_methods.md](merge_methods.md#resolve-guard-load).

## Computed Tables: `make()` and tri-part make

`dj.Computed` tables populate by defining either:

- **`make(self, key)`**: one method fetches, computes and inserts inside one transaction.
- **`make_fetch` + `make_compute` + `make_insert`** (tri-part): run in sequence, with the compute step outside any transaction.

```python
class MyComputedTable(SpyglassMixin, dj.Computed):
    definition = """
    -> UpstreamSelection
    ---
    result : blob
    """

    def make_fetch(self, key):
        return [(UpstreamSelection & key).fetch1(...)]

    def make_compute(self, key, upstream_data):
        result = do_the_math(upstream_data)
        return [result]

    def make_insert(self, key, result):
        self.insert1({**key, "result": result})
```

Long computations should not hold a transaction open, which is what the split avoids. Before inserting, DataJoint runs `make_fetch` again and stops if the inputs changed, so `make_fetch` must return the same values each time.

To see which form a table uses, look for `make_fetch` in its class body. `LFPV1` and `TrodesPosV1` use one `make()`; `ClusterlessDecodingV1` and v1 `SpikeSorting` are tri-part. In a tri-part failure, the phase that raised tells you where to look:

- `make_fetch`: missing or mismatched upstream rows ([populate_debugging.md](populate_debugging.md#one-key-fails)).
- `make_compute`: the computation itself; the database is not involved.
- `make_insert`: schema mismatch, foreign key, or inputs changed during the run.

For a custom table with heavy computation, prefer tri-part. See [custom_pipeline_authoring.md](custom_pipeline_authoring.md).

## Spyglass-Specific Operators

`T() << r` filters by a field on an upstream table and `T() >> r` by a field on a downstream table. `T().restrict_by(r, direction="up")` is the explicit form.

```python
PositionOutput() << "nwb_file_name = 'j1620210710_.nwb'"
SpikeSortingOutput() << "subject_id = 'J16'"
Session() >> 'trodes_pos_params_name = "default"'
```

They search the dependency graph for a table that has the field, so use them to explore. For keys that go into `fetch1`, `populate` or a delete, use an explicit join, or for merge tables the [resolve, guard, load recipe](merge_methods.md#resolve-guard-load). `merge_restrict` is not a drop-in replacement: it accepts only [fields on the part tables](merge_methods.md#fields-you-can-restrict-by-per-source), so it cannot filter by `subject_id`.

## Field Ownership

DataJoint queries depend on attributes living where you think they live. **Reused names** — `nwb_file_name`, `interval_list_name`, `merge_id`, `electrode_id`, `recording_id` — are introduced on many tables via different paths. A filter on the wrong one runs cleanly and returns the wrong rows, so trace every field in a join or restriction back to a table whose heading exposes it.

### What FK inheritance actually propagates

DataJoint FK inheritance propagates upstream **primary-key fields** into the downstream table's heading. Secondary attributes do *not* propagate just because the downstream table depends on the upstream table — they stay on the table that introduced them.

A candidate restriction field for a downstream table falls into one of:

1. Part of the downstream table's primary key (declared by the table or PK-inherited from a parent FK).
2. A secondary attribute the downstream table introduced itself — declared directly, or parent PK fields introduced as secondary attributes by an `-> Other` FK below the `---` divider.
3. Not exposed on the downstream heading at all — present only on an upstream / selection table.

The third case is the trap. DataJoint ignores unknown keys in a dict restriction, so `Downstream & {"that_field": ...}` returns the full table. (A SQL string raises instead, because the column is parsed.) Restrict the table that owns the field and project its primary key into the downstream restriction:

```python
# ❌ interval_list_name is only on MySelection: the filter is ignored
populated = MyComputed & {"interval_list_name": "02_r1"}

# ✅ restrict the owner, then project its primary key
populated = MyComputed & (
    MySelection & {"interval_list_name": "02_r1"}
).proj()
```

### Preserve scope through the final query

Carry each requested condition to the final result: session, interval, anatomical region, parameter set, and completion status are separate constraints. A selection row only records configuration; restrict by the computed table when the user asks for completed analyses.

Projection must retain the attributes needed by the *next* restriction or join. Bare `.proj()` keeps primary-key fields only. That works for the selection-to-computed restriction above, but can discard a secondary field needed to identify sessions afterward:

```python
# Generic schema: MySelection has analysis_id as its PK and
# nwb_file_name + interval_list_name as secondary attributes.
# MyComputed inherits analysis_id from MySelection.
completed_selections = (
    MySelection & {"interval_list_name": interval_name}
) & MyComputed

# Keep the session field explicitly when restricting Session.
sessions = Session & completed_selections.proj("nwb_file_name")
```

Here, `completed_selections.proj()` alone would lose `nwb_file_name`. With no shared attributes, a restriction by a nonempty relation keeps every row on the left. A query running without error is therefore insufficient evidence that it preserves the intended scope.

### Sub-restriction vs. join

To filter by a field on another table, use the sub-restriction above. It names the owning table once. `MyComputed * MySelection & {"that_field": "x"}` also works for two tables, but longer `*` chains tend to fail on shared secondary attributes.

Use `*` when you need columns from several tables, or to intersect them: `set((A * B).fetch("shared_key"))` gives the entities present in both.

### How to verify

If you cannot say where a field is exposed, treat the query as a hypothesis. Check `Table.heading` in a live session, or read the declared fields from source:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe <Table> --json
```

An `-> Other` line contributes only the primary-key fields of `Other`.

## Table Inspection Commands

```python
Table.describe()                    # definition, with keys
Table.heading                       # all columns
Table.heading.names
Table.heading.secondary_attributes
Table.primary_key

Table.parts()                       # part table names; Table.PartName for one
Table.parents(); Table.children()   # direct neighbors
Table.ancestors(); Table.descendants()   # full transitive walk

set(Table1.heading.names) & set(Table2.heading.names)   # shared fields
len(Table & restriction)
```

`parts`, `parents`, `children`, `ancestors` and `descendants` return table names, and only for schemas that are loaded: call `Table().load_shared_schemas()` first, or an incomplete list looks complete. Pass `as_objects=True` for tables you can query, and restrict each one in a loop; the returned list itself cannot be restricted with `&`.

For multi-hop foreign-key paths, use the bundled scripts: `python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" path --to A B` for source, or `python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" path --to A B` for the connected database.
