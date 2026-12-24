# SpyglassMixin Method Reference

Methods on every class that inherits `SpyglassMixin` or `SpyglassMixinPart`
(selection, computed, manual, merge master, merge part). Plain DataJoint tables,
free tables and lab tables without the mixin do not have them. For `merge_*`
methods see [merge_methods.md](merge_methods.md); for `*Group.create_group()` see
[group_tables.md](group_tables.md).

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

Returns one dict per matching row: the row's fields plus each loaded NWB object,
keyed by its column name without `_object_id` (`lfp_object_id` → `"lfp"`). It does
not check for a single row, so confirm `len(rel) == 1` before indexing `[0]`.

```python
nwb_objs = (LFPV1 & key).fetch_nwb()
lfp = nwb_objs[0]["lfp"]
```

It works only on NWB-backed tables: those with an `Nwbfile` / `AnalysisNwbfile`
foreign key or an `_nwb_table` attribute (`LFPV1`, `TrodesPosV1`, `Raw`, ...).
Selection, parameter and interval tables raise `NotImplementedError`. Files that
are not on local disk are requested from the configured remote sources.

- Merge masters override it; see
  [merge_methods.md § Data Fetching](merge_methods.md#data-fetching).
- Decoding tables store netCDF and a pickled model, not NWB. Use
  `fetch_results()` and `fetch_model()`.
- If the table has `close_nwb()`, call it on the same restriction when finished
  with many files, after copying lazy data into memory.

### `fetch_pynapple(*attrs, **kwargs)`

Same tables as `fetch_nwb()`; returns pynapple objects. Raises `ImportError`
when pynapple is not installed.

## Upstream/Downstream Restriction

### `restrict_by(restriction, direction='up', return_graph=False, verbose=False)`

Filters a table by a field that lives elsewhere in the dependency chain.
`T() << r` is `restrict_by(r, direction="up")`; `T() >> r` is `direction="down"`.
Call them on instances.

```python
PositionOutput() << "nwb_file_name = 'j1620210710_.nwb'"   # field is upstream
Session() >> 'trodes_pos_params_name = "default"'          # field is downstream
```

- Returns `None` when no table in the search accepts the restriction.
- The path is found by searching the graph, so it can be slow, and with several
  possible paths it may pick an unintended one. Good for exploration. For code
  that fetches, populates or deletes, use an explicit join or the merge recipe.
- `ban_search_table(T)`, `unban_search_table(T)` and `see_banned_tables()`
  steer the search away from a wrong path.

## Deletion (Mixin)

Inspect, confirm, then delete: the workflow, previews and bypass rules are in
[destructive_operations.md](destructive_operations.md).

### `delete(*args, **kwargs)` / `cautious_delete(force_permission=False, dry_run=False, ...)`

`delete` is an alias for `cautious_delete`. It checks that the user is an admin
or shares a team with every affected session's experimenter, runs the DataJoint
cascade with its confirmation prompt, then removes unused files from the `raw`
and `analysis` external stores. That last step runs even if the user answers "no"
to the prompt.

- The team check already passes for admins, so an admin never needs
  `force_permission=True`. Use it only when the user asks for that bypass by
  name; a `PermissionError` means the data belongs to someone else.
- `NetworkXError: ... not in the digraph` means a descendant class is not
  imported. See
  [merge_methods.md § Import merge masters](merge_methods.md#import-merge-masters-before-cascade-deleting-upstream-keys).

### `super_delete(warn=True, *args, **kwargs)`

Goes straight to DataJoint's delete: no team check and no file cleanup (except on
a merge master, where both still run), so
analysis files and their tracking rows stay behind. Admin cleanup only, on
explicit request. Reclaiming the files is covered in
[destructive_operations.md § When a user explicitly asks to bypass](destructive_operations.md#when-a-user-explicitly-asks-to-bypass).

## Helper Methods

| Method | Does |
| --- | --- |
| `dict_to_pk(key)` | Keeps only this table's primary-key fields |
| `dict_to_full_key(key)` | Keeps only fields in this table's heading |
| `camel_name` (property) | Table name in CamelCase |
| `file_like(name)` | `LIKE '%name%'` on the first field containing "file"; pass the bare substring, no `%` |
| `restrict_by_list(field, values)` | Rows whose `field` is in `values` |
| `find_insert_fail(key)` | Lists each parent and whether it has a matching row; use it on an `IntegrityError` |
| `get_fully_defined_key(key, required_fields=None)` | Completes a partial key; `KeyError` unless it matches one row |
| `ensure_single_entry(key=True)` | `KeyError` unless exactly one row matches |
| `load_shared_schemas(additional_prefixes=None)` | Loads shared schemas so graph searches can see them |

```python
print(LFPSelection().find_insert_fail(key))   # "<Parent>: MISSING" names the gap
```

## Population (Mixin)

### `populate(*restrictions, **kwargs)`

DataJoint's `populate` plus support for `make()` methods that start their own
worker processes. Restrictions are applied to the table's `key_source`.

- `processes=N`: number of workers.
- `reserve_jobs=True`: needed when several `populate()` calls run against the
  same table at once, so they do not compute the same key twice.
- `suppress_errors=True`: log failures and continue. Read them with
  `schema.jobs & {"status": "error"}`.
- `display_progress=True`, `limit=N`: progress bar; process at most N keys.
- `use_transaction=False` raises `NotImplementedError`. For a long computation,
  use a [tri-part make](datajoint_api.md#computed-tables-make-and-tri-part-make).

## Table Inspection

`describe()`, `heading`, `parents()`, `children()`, `ancestors()` and
`descendants()` come from DataJoint. See
[datajoint_api.md § Table Inspection Commands](datajoint_api.md#table-inspection-commands).

## Storage

### `get_table_storage_usage(human_readable=False, show_progress=False)`

Total size on disk of the analysis files this relation references. Tables without
an `analysis_file_name` field return 0 with a warning, which does not mean they
use no space.

### `delete_orphans(dry_run=True, **kwargs)`

Returns rows that have no child rows. With `dry_run=False` it removes them through
`super_delete`, so neither the team check nor the file cleanup runs. Treat that
form as admin cleanup: show the dry-run result and confirm first.

## Parameters

### `get_params_blob_from_key(key, default="default") -> dict`

Returns the params blob a key points to. It uses the `default` entry only when the
key has no name; an unknown name raises.

```python
TrodesPosParams().get_params_blob_from_key({"trodes_pos_params_name": "default"})
```

## Thread Safety

### `check_threads(detailed=False, all_threads=False) -> DataFrame`

Shows database locks, for a query or `populate()` that appears to hang.
