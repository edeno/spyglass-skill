# SpyglassMixin Method Reference

Spyglass tables and merge parts inherit from `SpyglassMixin` /
`SpyglassMixinPart`; these methods are available on those classes,
not on arbitrary DataJoint tables, free tables, or unrelated
lab-defined tables in the same database. For merge-table-specific
methods (`merge_get_part`, `merge_restrict`, `merge_delete`, etc.)
see [merge_methods.md](merge_methods.md); for the *group-table*
shape (`SortedSpikesGroup`, `PositionGroup`, `*Group.create_group()`)
see [group_tables.md](group_tables.md). This file covers the
methods that live on the mixin itself and therefore apply to any
mixin-inheriting Spyglass table — merge master, merge part,
selection, computed, or manual.

## Contents

- [NWB Data Access](#nwb-data-access)
- [Upstream/Downstream Restriction](#upstreamdownstream-restriction)
- [Deletion (Mixin)](#deletion-mixin)
- [Helper Methods](#helper-methods)
- [Population (Mixin)](#population-mixin)
- [Table Inspection](#table-inspection)
- [Storage](#storage)
- [Parameters](#parameters)
- [Thread Safety](#thread-safety)

## NWB Data Access

### `fetch_nwb(*attrs, **kwargs) -> list[dict]`
Fetch NWB file objects for table entries. Defined at `src/spyglass/utils/mixins/fetch.py:284`. Resolves only on **NWB-backed tables** — `FetchMixin._nwb_table_tuple` (`fetch.py:79`) raises `NotImplementedError` when the table has no `Nwbfile` / `AnalysisNwbfile` FK and no `_nwb_table` attribute. Concretely: data tables (`LFPV1`, `TrodesPosV1`, `Raw`, `MetricCuration`, ...) work; selection / parameter / interval / config tables (`LFPSelection`, `LFPElectrodeGroup`, `IntervalList`, `SortInterval`, `LFPBandSelection`, `WaveformParameters`, ...) do NOT — they have no NWB to fetch. Decoding tables (`ClusterlessDecodingV1`, the SortedSpikes decoding equivalents) also do not use `fetch_nwb` — their analysis output is xarray netCDF (`.nc`) + a pickled classifier at a `filepath@analysis` external store; they expose `fetch_results()` (`xr.Dataset`), `fetch_model()`, `fetch_environments()` instead. See `decoding/v1/clusterless.py:99` and the surrounding fetchers. Handles both raw `Nwbfile` and analysis `AnalysisNwbfile` sources, and downloads missing files from Dandi / Kachery if needed. Merge masters (`PositionOutput`, `LFPOutput`, ...) override this with an extended signature that takes `restriction`, `multi_source`, and `return_merge_ids` kwargs — see [merge_methods.md § Data Fetching](merge_methods.md#data-fetching).

```python
nwb_data = (LFPV1 & key).fetch_nwb()
# Returns list of dicts with NWB object fields
```

### `fetch_pynapple(*attrs, **kwargs)`
Convert NWB data to pynapple objects for time series analysis. Same NWB-backed-table gate as `fetch_nwb()` — same `NotImplementedError` from `FetchMixin._nwb_table_tuple` on selection / parameter / interval tables.

```python
pynapple_obj = (Table & key).fetch_pynapple()
```

## Upstream/Downstream Restriction

**Performance caveat**: `<<`, `>>`, and `restrict_by()` traverse the dependency graph heuristically and can be ~10x slower than direct joins on long chains. They also may warn or return ambiguous results if the graph has multiple paths between tables. Use them for interactive exploration and debugging; prefer explicit joins or merge-table methods for production code and long-running scripts.

### `restrict_by(restriction=True, direction='up', return_graph=False, verbose=False) -> QueryExpression`
Restrict table by searching up or down the dependency chain for matching fields.

```python
# Exploratory: find position outputs for a session by graph search.
# For copyable merge-table code, prefer PositionOutput.merge_restrict(...).
PositionOutput().restrict_by("nwb_file_name = 'file.nwb'", direction="up")

# Find sessions with specific params (searches down)
Session().restrict_by('trodes_pos_params_name="default"', direction="down")
```

### `__lshift__(restriction)` (operator `<<`)
Shorthand for `restrict_by(restriction, direction="up")`.

```python
# Exploratory on merge masters; prefer PositionOutput.merge_restrict(...)
# when building a key for fetch/populate/delete.
PositionOutput() << "nwb_file_name = 'file.nwb'"
```

### `__rshift__(restriction)` (operator `>>`)
Shorthand for `restrict_by(restriction, direction="down")`.

```python
Session() >> 'trodes_pos_params_name="default"'
```

### `ban_search_table(table)` / `unban_search_table(table)` / `see_banned_tables()`
Control which tables are excluded from restrict_by graph traversal.

## Deletion (Mixin)

### `cautious_delete(force_permission=False, dry_run=False, *args, **kwargs)`
Permission-checked deletion. Checks that the user is an admin or on a team with the session's experimenter(s). Walks the DataJoint dependency graph to cascade the delete — if any descendant class (especially a merge master) is not imported in the current session, the walk fails with `NetworkXError: ... not in the digraph`. See [merge_methods.md § Import merge masters before cascade-deleting](merge_methods.md#import-merge-masters-before-cascade-deleting-upstream-keys).

`force_permission=True` skips just the team-permission check (`cautious_delete.py:226`) — the cascade and the per-store external-file cleanup at `cautious_delete.py:238-241` still run. Use this when you're an admin or genuinely the data owner and the team check is misfiring.

### `delete(*args, **kwargs)`
Alias for `cautious_delete`.

### `super_delete(warn=True, *args, **kwargs)`
Bypass permission checks **and** Spyglass's analysis-file cleanup — aliases straight to `datajoint.Table.delete` (`cautious_delete.py:249-254`); the external-file cleanup loop is NOT executed because the call never enters cautious_delete's body. DB rows are removed but `.nwb` files and their external tracking rows stay. Follow up with the external-store delete `cautious_delete` would have run: preview `schema.external["analysis"].unused().fetch_external_paths()`, then `.delete(delete_external_files=True)`. `AnalysisNwbfile().cleanup()` won't reclaim these files (see [destructive_operations.md § When a user explicitly asks to bypass](destructive_operations.md#when-a-user-explicitly-asks-to-bypass)). Use only for legitimate admin cleanup, not to silence permission errors (the right fix there is wiring the user into `LabMember.LabMemberInfo`). Contrast with `force_permission=True` above, which skips only the team check and still cleans external files.

## Helper Methods

### `dict_to_pk(key) -> dict`
Extract only primary key fields from a dictionary.

```python
Session().dict_to_pk({'nwb_file_name': 'file.nwb', 'extra_field': 'ignored'})
# Returns: {'nwb_file_name': 'file.nwb'}
```

### `dict_to_full_key(key) -> dict`
Extract all fields that match the table's heading from a dictionary.

### `camel_name` (property)
Returns table name in CamelCase format.

### `file_like(name=None, **kwargs) -> QueryExpression`
Wildcard search on the first table field whose name contains "file" (`utils/mixins/helpers.py:44-56`). The helper wraps the input in `%...%` itself — pass the *core* substring, not a SQL wildcard pattern.

```python
Session().file_like('j16')
# Wraps internally → %j16% → finds Session rows whose nwb_file_name
# (the first "file"-named field on Session) contains 'j16'.
```

### `restrict_by_list(field: str, values: list, return_restr=False) -> QueryExpression`
Restrict table by a list of values for a specific field.

```python
Session().restrict_by_list('nwb_file_name', ['file1.nwb', 'file2.nwb'])
```

### `find_insert_fail(key)`
Identifies which parent table is causing an IntegrityError on insert. Useful for debugging.

### `get_fully_defined_key(key=None, required_fields=None) -> dict`
Resolves a complete primary key from a unique partial restriction (`utils/mixins/helpers.py:92-111`). Returns the key as-is if already full; otherwise restricts the table by the partial key and returns the single matching row's PK. Raises `KeyError` if the partial key matches zero rows or more than one. **Does not prompt** — there's no interactive fallback.

### `ensure_single_entry(key=True)`
Validates that a key corresponds to exactly one table entry.

### `load_shared_schemas(additional_prefixes=None)`
Loads shared schemas for graph traversal (needed for `restrict_by` across schemas).

## Population (Mixin)

### `populate(*restrictions, **kwargs)`
Populate computed table entries. Defined at `src/spyglass/utils/mixins/populate.py:14` as a superset of `datajoint.Table.populate` that adds parallel-process support and enforces transaction-protected populate (non-transaction populate is no longer supported).

Kwargs the mixin handles directly (popped before delegating to DataJoint):
- `processes` (default `1`) — number of worker processes. Routes two ways depending on the class flag at `populate.py:20`:
  - **`_parallel_make = False` (the default), transaction mode on** → passed through to `datajoint.Table.populate` via `kwargs["processes"] = processes`; DataJoint's own pool runs the parallelism. (Confirmed at `populate.py:40-42`.)
  - **`_parallel_make = True`, `processes > 1`** → mixin uses its own `NonDaemonPool` so child processes can themselves spawn pools (needed when `make()` calls multiprocessing internally). Always runs under transaction protection (non-transaction populate is unsupported).
- `use_transaction` (default: class `_use_transaction`, `True`) — wraps each `make()` in a DB transaction so a mid-populate failure rolls back cleanly. Non-transaction populate is no longer supported: passing `use_transaction=False` or setting `_use_transaction = False` raises `NotImplementedError` (`populate.py:22-31`). For a `make()` too long to hold a transaction, use a DataJoint **tri-part make** instead of disabling the transaction.

Kwargs passed through to `datajoint.Table.populate`:
- `reserve_jobs=True` — acquire a row in the `~jobs` table before each `make()` so parallel workers don't duplicate work. Required when running multiple `populate()` processes in different terminals against the same table.
- `suppress_errors=True` — continue on `make()` exceptions, logging into `~jobs` instead of raising. Inspect failures via DataJoint's job-table API: `(schema.jobs & {"table_name": "<table>", "status": "error"})` (no `Table().fetch_jobs(...)` helper exists in Spyglass).
- `display_progress=True` — show a tqdm bar over the key set.
- `limit=N` — process at most N keys from the key source.
- Positional `*restrictions` — each is applied to `key_source` before fetching keys to populate.

Class attributes that shape populate behavior: `_use_transaction` (default transaction choice), `_parallel_make` (enable multi-process), `_allow_insert` (allow `make()` to insert into tables other than itself).

## Table Inspection

### `describe()`
View schema definition with primary and foreign keys.

### `heading`
View all columns as a heading object.

### `parents()` / `children()`
View parent/child table relationships.

For LLM-facing answers, prefer `code_graph.py path` for source-declared
dependency walks and `db_graph.py path` for runtime DB walks. Inside the
user's Python session, DataJoint's `descendants()` / `ancestors()` are the
direct equivalents — defined on `dj.Table` and inherited by every
`SpyglassMixin`. See [datajoint_api.md § Table Inspection Commands](datajoint_api.md#table-inspection-commands) for the full topology-commands block.

## Storage

### `get_table_storage_usage(human_readable=False, show_progress=False)`
Gets total size of analysis files referenced by this table.

### `delete_orphans(dry_run=True, **kwargs)`
Find and delete entries that have no child-table rows. **Default is `dry_run=True`** — preview first; the result is the candidate set. With `dry_run=False`, the helper calls `orphans.super_delete(warn=False, **kwargs)` (`utils/mixins/helpers.py:167-188`), which **bypasses `cautious_delete`** — the team check does not run, and the per-`ext_type` external-file cleanup loop is skipped (same skip pattern as a bare `super_delete()`; see [destructive_operations.md](destructive_operations.md)). Treat `dry_run=False` as **admin cleanup only**: dry-run first, inspect the candidate set, then reclaim the files explicitly afterward with the external-store delete described under `super_delete` above.

## Parameters

### `get_params_blob_from_key(key: dict, default="default") -> dict`
Gets the params blob from a parameter table using a key.

```python
params = TrodesPosParams().get_params_blob_from_key({'trodes_pos_params_name': 'default'})
```

## Thread Safety

### `check_threads(detailed=False, all_threads=False) -> DataFrame`
Check for locked threads in the database.
