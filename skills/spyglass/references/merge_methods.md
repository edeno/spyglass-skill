# Merge Table Method Reference

How to load data through a merge master (`PositionOutput`, `LFPOutput`,
`LinearizedPositionOutput`, `SpikeSortingOutput`, `DecodingOutput`), which
fields each source can be filtered by, and what the `merge_*` methods return.
For methods shared by all Spyglass tables (`fetch_nwb`, `cautious_delete`,
`<<`/`>>`), see [spyglassmixin_methods.md](spyglassmixin_methods.md).

## Contents

- [Resolve, guard, load](#resolve-guard-load)
- [Fields you can restrict by, per source](#fields-you-can-restrict-by-per-source)
- [Silent wrong-count footgun](#silent-wrong-count-footgun)
- [Classmethod Restriction Discard](#classmethod-restriction-discard)
- [Is this a merge table?](#is-this-a-merge-table)
- [Import merge masters before cascade-deleting](#import-merge-masters-before-cascade-deleting-upstream-keys)
- [Finding and fetching methods](#finding-and-fetching-methods)
- [Parts, deletion, population](#parts-deletion-population)
- [Projected FK rename pattern](#projected-fk-rename-pattern)

## Resolve, guard, load

Every merge master has `merge_id` as its only primary key. Turn friendly fields
into exactly one `merge_id`, check that you got one, then load with the method
that master supports. The three families differ in how they resolve and load.

**Position, LFP, linearized position** load with `fetch1_dataframe()`:

```python
part = PositionOutput.merge_get_part(key)   # None when nothing matches
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
merge_key = {"merge_id": part.fetch1("merge_id")}
df = (PositionOutput & merge_key).fetch1_dataframe()
```

`LFPOutput` works the same way. For `LinearizedPositionOutput`, resolve the
upstream position first, because the v1 part has no session field:

```python
part = LinearizedPositionOutput.merge_get_part({
    "pos_merge_id": merge_key["merge_id"],       # from the position step above
    "track_graph_name": track_graph_name,
    "linearization_param_name": linearization_param_name,
})
# same guard, then (LinearizedPositionOutput & {"merge_id": ...}).fetch1_dataframe()
```

**Spike sorting** resolves with its own helper and loads spike times:

```python
merge_ids = SpikeSortingOutput().get_restricted_merge_ids(key, sources=["v1"])
if len(merge_ids) != 1:
    raise ValueError(f"need one sort, got {len(merge_ids)}")
spike_times = SpikeSortingOutput().get_spike_times({"merge_id": merge_ids[0]})
# list with one array of spike times per unit
```

An empty list does not prove there is no sort: the default
`restrict_by_artifact=True` changes how intervals are matched. See
[spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md).

**Decoding** loads an xarray Dataset:

```python
part = DecodingOutput.merge_get_part(key)
# same guard, then:
results = DecodingOutput.fetch_results({"merge_id": part.fetch1("merge_id")})
```

`SpikeSortingOutput` and `DecodingOutput` have no `fetch1_dataframe()`.
`get_restricted_merge_ids` exists only on `SpikeSortingOutput`, and
`fetch_results` / `fetch_model` only on `DecodingOutput` among the masters.
Calling them on another master raises `AttributeError`.

## Fields you can restrict by, per source

`merge_restrict` and `merge_get_part` skip any source whose part table lacks one
of the keys in a dict restriction. The skip is silent, so a session filter can
return some sources and quietly omit others. Part tables expose `merge_id` plus
the primary key of the source table:

| Master | Source part | Filter with | `nwb_file_name`? |
| --- | --- | --- | --- |
| `PositionOutput` | `TrodesPosV1` | `nwb_file_name`, `interval_list_name`, `trodes_pos_params_name` | yes |
| | `DLCPosV1` | `nwb_file_name`, `epoch`, DLC model and cohort fields (no `interval_list_name`) | yes |
| | `CommonPos` | `nwb_file_name`, `interval_list_name`, `position_info_param_name` | yes |
| | `ImportedPose` | `nwb_file_name`, `interval_list_name` | yes |
| `LFPOutput` | `LFPV1` | `nwb_file_name`, `lfp_electrode_group_name`, `target_interval_list_name`, `filter_name`, `filter_sampling_rate` | yes |
| | `ImportedLFP` | `nwb_file_name`, `lfp_electrode_group_name`, `interval_list_name` | yes |
| | `CommonLFP` | `nwb_file_name` | yes |
| `LinearizedPositionOutput` | `LinearizedPositionV1` | `pos_merge_id`, `track_graph_name`, `linearization_param_name` | **no** |
| | `LinearizedPositionV0` | `nwb_file_name`, `interval_list_name`, `position_info_param_name`, `track_graph_name`, `linearization_param_name` | yes |
| `SpikeSortingOutput` | `CurationV1` | `sorting_id`, `curation_id` | **no** |
| | `CuratedSpikeSorting` (v0) | `nwb_file_name`, `sort_group_id`, `sorter`, `curation_id`, other v0 keys | yes |
| | `ImportedSpikeSorting` | `nwb_file_name` | yes |
| `DecodingOutput` | `ClusterlessDecodingV1` | `nwb_file_name`, `waveform_features_group_name`, `position_group_name`, `decoding_param_name`, `encoding_interval`, `decoding_interval` | yes |
| | `SortedSpikesDecodingV1` | `nwb_file_name`, `sorted_spikes_group_name`, `position_group_name`, `decoding_param_name`, `encoding_interval`, `decoding_interval` | yes |

Confirm on the installed version with `Master.PartName.heading.names`.

Consequences:

- Filtering `SpikeSortingOutput` by `nwb_file_name` through `merge_restrict`
  omits every v1 sort. Use `get_restricted_merge_ids`.
- Filtering `LinearizedPositionOutput` by `nwb_file_name` finds v0 rows only.
  Go through `pos_merge_id`.
- No part carries `subject_id`. Fetch the sessions from
  `Session & {"subject_id": ...}`, then resolve each `nwb_file_name`.
- When a result is `None`, first check that every key is a field on the part.
  Only then suspect that the source was populated but never inserted into the
  merge table: `len(Master.PartName & key)` is 0 while the source table has the
  row.

## Silent wrong-count footgun

Restricting a master directly with a field it does not have leaves the relation
unrestricted. DataJoint ignores unknown keys in a dict restriction, and the
master has only `merge_id` and `source`.

```python
len(DecodingOutput & {"nwb_file_name": f})       # ❌ counts the whole table

rows = DecodingOutput.merge_restrict({"nwb_file_name": f})   # ✅
count = 0 if rows is None else len(rows)
```

- The result is plausible rather than an error. Recent versions log "Restriction
  had no effect" when *no* key matches. A dict that mixes a real key with an
  unknown one still drops the unknown one silently.
- Everything chained afterwards sees the full table: `len`, `fetch`,
  `merge_fetch`, and also `.delete()`.
- A list of dicts (`DecodingOutput & [{"nwb_file_name": f} for f in files]`)
  fails the same way. Loop over the files and sum the guarded counts.
- `source` is on the master, so `DecodingOutput & {"source":
  "SortedSpikesDecodingV1"}` is a valid restriction.

## Classmethod Restriction Discard

These methods are classmethods whose `restriction` defaults to `True`, meaning
every row. Python passes them the class, so `(Table & key).method()` loses the
`& key` and runs on the whole table:

| Classmethod | Effect when the restriction is lost |
| --- | --- |
| `merge_delete` | Offers to delete every merge entry |
| `merge_delete_parent` | Same, plus every source row (previews by default, `dry_run=True`) |
| `merge_restrict`, `merge_view`, `merge_html` | Whole table |
| `merge_get_part`, `merge_get_parent` | Wrong source, or `ValueError` for multiple sources |

Pass the restriction as the argument: `PositionOutput.merge_get_part(merge_key)`,
never `(PositionOutput & merge_key).merge_get_part()`.

The restriction can be a dict, a SQL string, or a query that is valid on the
parts. The `restriction: str` annotation in source is narrower than what works.
Pass a fresh dict when it contains `source`: the methods remove that key from
the dict you give them, so reusing it widens the next call to all sources.

`fetch`, `fetch1`, `fetch_nwb`, `fetch1_dataframe`, `merge_fetch`, `delete` and
`delete_orphans` are instance methods and do honor `(Table & merge_key)`.
`merge_populate` is an instance method that ignores it.

## Is this a merge table?

Only these five classes are merge masters:

| Merge master | Import from | Unifies |
|---|---|---|
| `SpikeSortingOutput` | `spyglass.spikesorting.spikesorting_merge` | v0, v1 and imported sorts |
| `LFPOutput` | `spyglass.lfp.lfp_merge` | `LFPV1`, imported and legacy LFP |
| `PositionOutput` | `spyglass.position.position_merge` | Trodes, DLC, legacy and imported pose |
| `LinearizedPositionOutput` | `spyglass.linearization.merge` | v0 and v1 linearization |
| `DecodingOutput` | `spyglass.decoding.decoding_merge` | clusterless and sorted-spikes decoding |

For any other class: `isinstance(SomeTable(), Merge)` with
`from spyglass.utils.dj_merge_tables import Merge`.

**Common lookalikes that are NOT merge tables.** They have their own primary
keys and no `merge_*` methods:

- `MuaEventsV1`, `RippleTimesV1`, `LFPV1`, `TrodesPosV1`, `DLCPosV1`,
  `SpikeSorting`, `ClusterlessDecodingV1`, `SortedSpikesDecodingV1` (computed)
- `CurationV1` (manual)
- every `*Selection` table

## Import merge masters before cascade-deleting upstream keys

Spyglass checks permissions through its own table graph, which only knows
imported classes, and `spyglass.common` does not import the merge masters.
**The delete itself reaches every dependent table in the database, imported or
not**, so a missing import protects nothing. (It can still
[leave merge entries behind](destructive_operations.md#merge-tables-reached-more-than-once).) Deleting from `Nwbfile`,
`Session` or `IntervalList` without them can raise `NetworkXError: The node ...
is not in the digraph` or `ValueError: ... not found in graph. Please import
this table and rerun`. Import them first, plus any lab module that extends a
merge table:

```python
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput
from spyglass.lfp.lfp_merge import LFPOutput
from spyglass.position.position_merge import PositionOutput
from spyglass.linearization.merge import LinearizedPositionOutput
from spyglass.decoding.decoding_merge import DecodingOutput
```

When describing a cascade, include the merge hop: `LFPV1 → LFPOutput.LFPV1 →
LFPBandSelection → LFPBandV1`.

`DataJointError: Attempt to delete part table ... before deleting from its
master` means the delete started at a part row, or that `super_delete` was called on a
source row that has a merge entry. Start from the master instead; see
[Deletion](#deletion).

## Finding and fetching methods

### `merge_get_part` and `merge_restrict`

| | `merge_get_part(restriction)` | `merge_restrict(restriction)` |
| --- | --- | --- |
| Returns | The one matching part table | A union across all matching parts |
| Use for | Resolving a `merge_id` to load data (default) | Counting, or listing entries when the source is unknown |
| No match | `None` | `None`, with a "No parts found" warning |
| Several sources match | `ValueError`, unless `multi_source=True` (returns a list) | Rows from all of them |
| Several rows in one source | Returned; check `len()` | Returned; check `len()` |

- From either result use `.fetch1("merge_id")`. `.fetch1("KEY")` on the union can
  include other columns.
- `join_master=True` on `merge_get_part` adds the `source` column.
- The part table has the source's key fields but not its data loaders. Load
  through the master.

### Other lookups

- `merge_view(restriction)` prints the union with missing columns filled in.
- `merge_get_parent(restriction)` returns the source table's rows as a
  `FreeTable`. Unlike `merge_get_part`, it raises `ValueError` on zero matches.
- `Master().merge_get_parent_class("TrodesPosV1")` returns the source class.
- `Master().merge_restrict_class(key)` returns the source class restricted to
  `key`, and raises `ValueError: Ambiguous entry` for more than one row.
  `DecodingOutput.fetch_results` and `fetch_model` go through it.

### Data Fetching

- **`fetch1_dataframe()`** takes no arguments on `PositionOutput` and
  `LinearizedPositionOutput`. `PositionOutput` also has `fetch_pose_dataframe()`
  for DLC and imported pose; an `ImportedPose` source supports only that one.
- **`(Master & merge_key).fetch_nwb()`** returns a list of dicts, one per
  source row. Add `return_merge_ids=True` to get `(nwb_list, merge_ids)`.
- **`merge_fetch(*attrs, restriction=...)`** fetches across parts and is meant
  for exploration. Call it on an instance: `LFPOutput().merge_fetch("filter_name",
  restriction={"nwb_file_name": f})`. An existing `&` restriction takes
  precedence over the keyword. When exactly one item results it returns the bare
  item instead of a list, so with `as_dict=True` normalize:

```python
out = PositionOutput().merge_fetch(restriction={"nwb_file_name": f}, as_dict=True)
rows = [out] if isinstance(out, dict) else out
```

## Parts, deletion, population

### Part tables

`Master().parts(camel_case=True)` lists part names. `Master().source_class_dict`
maps them to source classes and logs `Missing code for <PartClass>` when the
database has a part that the installed code no longer defines. That part's rows
cannot be loaded with this version. Dropping an orphaned part table is an
irreversible schema change for a database admin; report it instead of repairing it.

### Deletion

Resolve, show, confirm, then delete by `merge_id`:

```python
target = PositionOutput & {"merge_id": merge_id}
print(len(target), target.fetch(as_dict=True))
# After the user confirms:
# PositionOutput.merge_delete({"merge_id": merge_id})
```

This removes the merge entry and what depends on it, not the source row. The
full workflow, including the external files a delete also removes, is in
[destructive_operations.md](destructive_operations.md).

If `merge_delete` raises `TypeError: ... unexpected keyword argument
'force_parts'`, nothing was deleted. This is a Spyglass bug.
Tell the user, and do not switch to `super_delete`, `force_permission` or
`delete_quick`. The options are in
[destructive_operations.md](destructive_operations.md#merge-table-deletes).

`merge_delete_parent(restriction, dry_run=True)` also targets the source rows. Avoid `dry_run=False`: it can fail after the
merge rows are gone and leave the source rows. Delete the source row instead.

### Population

Position, LFP, linearization and decoding v1 tables insert into their merge table
when they populate. Spike sorting curations are inserted by hand. For a source row
that is missing from the merge table, insert that one key:

```python
source_key = (TrodesPosV1 & key).fetch1("KEY")
PositionOutput.insert([source_key], part_name="TrodesPosV1")
```

Avoid `merge_populate(source)` without `keys`. It ignores any `&` restriction and
runs the source table's `populate()` over its entire `key_source`, computing every
pending selection in the database.

## Projected FK rename pattern

When two foreign keys would both contribute `merge_id` or `interval_list_name`,
the definition renames one with `.proj(new_name='old_name')`. Keys for that table
must use the new name.

- `RippleTimesV1`: `-> PositionOutput.proj(pos_merge_id='merge_id')`, because
  `merge_id` is already taken by the LFP side.
- `MuaEventsV1`: `pos_merge_id` and `detection_interval`.
- `LinearizationSelection`: `pos_merge_id`.
- `LFPBandSelection`, `PoseGroup.Pose`, `UnitAnnotation` and
  `SortedSpikesGroup.Units` also rename. The rename is on the selection or group
  table, and computed tables inherit it.

`Table.heading.primary_key` lists the renamed fields; read it before building a
populate key.
