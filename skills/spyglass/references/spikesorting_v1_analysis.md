<!-- pipeline-version: v1 -->
# Spike Sorting Analysis (v1)

Tables used after a curated sort is in `SpikeSortingOutput`: grouping units for
decoding and MUA detection, firing rates, and unit annotations. To produce the
sort, see [spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md). Tutorial:
`notebooks/11_Spike_Sorting_Analysis.ipynb`.

## Contents

- [SortedSpikesGroup](#sortedspikesgroup)
- [Common Patterns](#common-patterns)
- [Unit Annotations](#unit-annotations)
- [Cross-references](#cross-references)

## SortedSpikesGroup

A named set of sorts, plus a label filter. Decoding and MUA tables take the group
as their spike input.

- Key: `nwb_file_name`, `unit_filter_params_name`, `sorted_spikes_group_name`.
- Part `SortedSpikesGroup.Units` holds one `spikesorting_merge_id` per sort (the
  renamed `merge_id` of `SpikeSortingOutput`).
- The group name does not select anything. A group called `"CA1"` contains
  whatever you put in it, so work out the members first. The general method is in
  [group_tables.md § Semantic subsets before create_group](group_tables.md#semantic-subsets-before-create_group).

Example: group the CA1 units of one session and load their spikes.

```python
from spyglass.common import BrainRegion, Electrode
from spyglass.spikesorting.v1 import SortGroup
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput
from spyglass.spikesorting.analysis.v1.group import (
    SortedSpikesGroup, UnitSelectionParams,
)

# 1. Which sort groups have electrodes in the region?
sort_group_ids = set((
    (SortGroup.SortGroupElectrode & {"nwb_file_name": nwb_file})
    * Electrode
    * (BrainRegion & "region_name LIKE '%CA1%'")
).fetch("sort_group_id"))

# 2. One curated sort for each. interval_name is the recording interval.
merge_ids = []
for sort_group_id in sort_group_ids:
    found = SpikeSortingOutput().get_restricted_merge_ids(
        {"nwb_file_name": nwb_file, "interval_list_name": interval_name,
         "sort_group_id": sort_group_id, "curation_id": curation_id},
        sources=["v1"],
    )
    if len(found) != 1:
        raise ValueError(f"sort group {sort_group_id}: {len(found)} sorts found")
    merge_ids.extend(found)
if not merge_ids:
    raise ValueError("no sorts to group")

# 3. Create the group once
UnitSelectionParams().insert_default()
group_key = {"nwb_file_name": nwb_file,
             "sorted_spikes_group_name": "CA1_run1",
             "unit_filter_params_name": "exclude_noise"}
if not (SortedSpikesGroup & group_key):
    SortedSpikesGroup().create_group(
        group_name=group_key["sorted_spikes_group_name"],
        nwb_file_name=nwb_file,
        unit_filter_params_name=group_key["unit_filter_params_name"],
        keys=[{"spikesorting_merge_id": mid} for mid in merge_ids],
    )
assert len(SortedSpikesGroup.Units & group_key) == len(merge_ids)

# 4. Load
spike_times, unit_ids = SortedSpikesGroup().fetch_spike_data(
    group_key, return_unit_ids=True
)   # one array and one {"spikesorting_merge_id", "unit_id"} dict per unit
```

- **Zero sorts found** does not mean the sort is missing. The lookup defaults to
  `restrict_by_artifact=True`; see
  [spikesorting_v1_pipeline.md § Finding merge IDs](spikesorting_v1_pipeline.md#finding-merge-ids).
- **More than one found** means several parameter sets or teams match. Add
  `sorter_param_name`, `artifact_param_name` or `team_name`.
- `create_group` raises `ValueError` when the group exists. It does not add
  members, so use a new name for a different set.
- Keep group names unique within a session. `fetch_spike_data` selects members by
  session and group name only, so two groups that differ only in
  `unit_filter_params_name` return each other's units.

**UnitSelectionParams** (Manual; key `unit_filter_params_name`). Rows exist only
after `insert_default()`; without it `create_group` fails on the foreign key.

| Name | Drops units labeled |
| --- | --- |
| `all_units` | nothing |
| `exclude_noise`, `default_exclusion` | `noise` or `mua` |

Filters act on the labels stored in the grouped curation. `reject` alone is not
dropped by any default. A curation without labels keeps every unit, so group the
labeled curation. To change a filter, insert a new row with your own
`include_labels` / `exclude_labels`, or `unit_criteria` to filter on a metric (format:
docstring of `SortedSpikesGroup.filter_units_by_criteria`).

## Common Patterns

### Spikes in a time window, spike counts and rates

```python
SortedSpikesGroup().fetch_spike_data(group_key, time_slice=slice(t0, t1))
SortedSpikesGroup().get_spike_indicator(group_key, time)     # (n_time, n_units)
SortedSpikesGroup().get_firing_rate(
    group_key, time, multiunit=False, smoothing_sigma=0.015  # sigma in seconds
)
```

`time_slice` is `[start, stop]` in seconds, not a time vector.

### Mean firing rate over valid intervals

Use the same merged intervals for the count and for the duration. Overlapping
intervals would otherwise count time or spikes twice.

```python
import numpy as np
from spyglass.common import Interval, IntervalList

valid_times = (IntervalList & {
    "nwb_file_name": nwb_file, "interval_list_name": interval_name,
}).fetch1("valid_times")
if len(valid_times) == 0:
    raise ValueError("no valid intervals")
valid = Interval(valid_times, no_overlap=True)
duration = np.sum(valid.times[:, 1] - valid.times[:, 0])

for unit_id, spikes in zip(unit_ids, spike_times):
    n_spikes = len(np.unique(valid.contains(spikes, as_indices=True)))
    print(unit_id, f"{n_spikes / duration:.2f} Hz")
```

### SpikeInterface objects

```python
recording = SpikeSortingOutput().get_recording({"merge_id": merge_id})
sorting = SpikeSortingOutput().get_sorting({"merge_id": merge_id})
```

These work for v1 `CurationV1` and v0 `CuratedSpikeSorting`. For a v0 entry,
`get_sorting` includes units labeled `reject`, which `get_spike_times` leaves out. They raise
`NotImplementedError` for `ImportedSpikeSorting`; read that NWB units table with
`(SpikeSortingOutput & {"merge_id": merge_id}).fetch_nwb()` instead. The sorting
does not carry labels. For labels use
`CurationV1.get_sorting(curation_key, as_dataframe=True)`.

## Unit Annotations

`UnitAnnotation` (`spyglass.spikesorting.analysis.v1.unit_annotation`) stores
labels or numbers per unit, such as a cell type.

- Key: `spikesorting_merge_id`, `unit_id`. Part `UnitAnnotation.Annotation` adds
  `annotation` (the kind), with `label` and `quantification`.
- `unit_id` is the unit's position in that sort's units table, the same number
  `fetch_spike_data(..., return_unit_ids=True)` returns. **It is not the unit ID**
  that `labels`, `get_metrics` and `get_sorting` use: those can start at 1 and have
  gaps. Look the ID up in the index of `CurationV1.get_sorting(curation_key,
  as_dataframe=True)`.

```python
from spyglass.spikesorting.analysis.v1.unit_annotation import UnitAnnotation

UnitAnnotation().add_annotation(
    {**unit_ids[0], "annotation": "cell_type", "label": "pyramidal"},
    skip_duplicates=True,
)
pyramidal = UnitAnnotation.Annotation & {
    "annotation": "cell_type", "label": "pyramidal",
}
spike_times, unit_ids = pyramidal.fetch_unit_spikes(return_unit_ids=True)
```

## Cross-references

- [group_tables.md](group_tables.md): how `*Group` tables work.
- [decoding_pipeline.md](decoding_pipeline.md) and
  [mua_pipeline.md](mua_pipeline.md): consumers of `SortedSpikesGroup`.
