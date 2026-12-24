<!-- pipeline-version: v1 -->
# Wrong Row Counts: fetch1, Joins, and Intervals

Use this when a query returns zero, too many, or silently wrong rows. The question behind almost every case: does this relation have the number of rows the next line assumes?

## Contents

- [Expected one row, got zero or many](#expected-one-row-got-zero-or-many)
- [A restriction returns too much](#a-restriction-returns-too-much)
- [A join multiplies rows](#a-join-multiplies-rows)
- [A join is refused](#a-join-is-refused)
- [Interval names don't match](#interval-names-dont-match)

## Expected one row, got zero or many

`{"nwb_file_name": f}` alone usually matches every interval, parameter set, and pipeline version for the session. Look before fetching:

```python
rel = SomeTable & key
print(len(rel))
print(rel.fetch("KEY", limit=20))     # shows which primary-key fields still vary
```

If more than one row matches, add the primary-key fields that vary. If none match, drop fields one at a time to find the wrong value. A restriction on the full primary key needs no check.

The same mistake surfaces differently by method:

| Call | On several matches | On zero |
| --- | --- | --- |
| `fetch1()` | `DataJointError` | `DataJointError` |
| `fetch1_dataframe()` (tables using `ensure_single_entry`) | `KeyError` | `KeyError` |
| `Master.merge_get_part(key)` | `ValueError` only if they span several *sources*; several rows in one source pass silently | `None` |
| `DecodingOutput.fetch_results(key)` | `ValueError: Ambiguous entry` | raises; check for the row first |
| `fetch_nwb()` | **no error**: returns a list, so `[0]` is an arbitrary row | check for rows first |

Check `len()` before `merge_get_part(...).fetch1("KEY")` and before indexing `fetch_nwb()`.

## A restriction returns too much

DataJoint **ignores dict fields the table doesn't have**. So a wrong field *name* gives too many rows, up to the whole table, while a wrong *value* gives zero.

```python
print(set(key) - set(Table.heading.names))    # anything printed is being ignored
```

Spyglass tables log `Restriction had no effect` when *every* field is ignored. If only some are, nothing is logged. A string restriction such as `"nwb_file_name = 'x'"` raises on an unknown column instead.

Common cases:

- `Electrode & {"region_name": "CA1"}` returns all electrodes: `region_name` belongs to `BrainRegion`. Use `Electrode & (BrainRegion & {"region_name": "CA1"})`.
- `LFPOutput & {"nwb_file_name": f}` returns all entries: merge masters hold only `merge_id` and `source`. See [merge_methods.md](merge_methods.md#silent-wrong-count-footgun).

To find which table owns a field, see [datajoint_api.md](datajoint_api.md#field-ownership).

## A join multiplies rows

One side has several rows per key: parameter sets, intervals, or merge parts. Count each side, then reduce the side that multiplies:

```python
print(len(A & key), len(B & key), len(A * B & key))
one_param = (TrodesPosParams & {"trodes_pos_params_name": "default"}).fetch1("KEY")
(A & key) * (B & one_param)
```

Use `.aggr()` if you want a rollup. Inside `make()`, check `len(rel) == 1` and raise with the key in the message, so the failure appears where the assumption breaks.

## A join is refused

`Cannot join query expressions on dependent attribute '<name>'` means both tables carry that attribute as a *secondary* field. They may have inherited it by different routes, so DataJoint won't assume the values agree. In Spyglass it is nearly always `nwb_file_name` or `interval_list_name` on two selection tables, for example `SpikeSortingSelection * SpikeSortingRecordingSelection`.

Project one side to its key plus the field that links them:

```python
((SpikeSortingSelection & {"sorting_id": sid}).proj("recording_id")
 * SpikeSortingRecordingSelection
 * SortGroup.SortGroupElectrode * Electrode * BrainRegion
).fetch("region_name")
```

Or split it in two, which is easier to inspect:

```python
recording_id = (SpikeSortingSelection & {"sorting_id": sid}).fetch1("recording_id")
(SpikeSortingRecordingSelection * SortGroup.SortGroupElectrode * Electrode * BrainRegion
 & {"recording_id": recording_id}).fetch("region_name")
```

Before a long `*` chain, compare `heading.secondary_attributes` on each pair.

## Interval names don't match

There is no single interval field. Each pipeline names its own, and two tables can both have rows for a session yet refer to different intervals.

| Table | Interval field |
| --- | --- |
| `IntervalList`, `TrodesPosSelection`, v1 `SpikeSortingRecordingSelection`, v1 `SpikeSortingSelection` | `interval_list_name` |
| `LFPSelection`, `LFPV1`, `LFPBandSelection`, `LFPBandV1`, `RippleLFPSelection`, `RippleTimesV1` | `target_interval_list_name` |
| `LFPArtifactRemovedIntervalList` | `artifact_removed_interval_list_name` |
| `MuaEventsV1` | `detection_interval` |
| Decoding v1 selections | `encoding_interval` **and** `decoding_interval` |
| v0 `SpikeSortingRecordingSelection` | `sort_interval_name` |
| v0 `SpikeSortingRecording` | `sort_interval_name` and `sort_interval_list_name` |
| DLC position selections | none of their own; inherited from the pose-estimation chain |

```python
print(DownstreamSelection.heading.names)                                     # which field applies
print((IntervalList & {"nwb_file_name": f}).fetch("interval_list_name"))     # which values exist
print((DownstreamSelection & {"nwb_file_name": f}).fetch(as_dict=True, limit=5))
```

Re-insert the selection with the right name. If the epochs truly differ, intersect them with `Interval` ([Interval arithmetic](workflows.md#interval-arithmetic)) and insert the result as a new `IntervalList` row.

- `"02_r1"` and `"02_r1_valid"` are different rows even if their times overlap.
- `encoding_interval` and `decoding_interval` often differ on purpose. Confirm intent before aligning them.
- In your own tables, inherit the name rather than retyping it: `-> IntervalList.proj(my_interval='interval_list_name')`.
