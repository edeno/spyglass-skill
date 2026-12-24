# Spike Sorting v0 (Legacy)

For reading v0 code or querying sorts that were made with v0. Run new work in the
v1 pipeline ([spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md)); do not
populate v0 tables for new sessions. Existing v0 sorts do not need to be redone,
because they are available through `SpikeSortingOutput.CuratedSpikeSorting`.

If the user's imports or install show `spyglass/spikesorting/v2/`, read that
source. Neither the v0 nor the v1 names here apply to it.

## Contents

- [v0 vs v1 API Divergences](#v0-vs-v1-api-divergences)
- [Class-name Collisions to Watch For](#class-name-collisions-to-watch-for)
- [Querying Existing v0 Sortings](#querying-existing-v0-sortings)
- [`Curation.get_curated_sorting` does not filter rejected units](#curationget_curated_sorting-does-not-filter-rejected-units)

## v0 vs v1 API Divergences

| | v0 (`spyglass.spikesorting.v0.*`) | v1 (`spyglass.spikesorting.v1.*`) |
| --- | --- | --- |
| Selection inserts | `Table.insert1(key)` | `Table.insert_selection(key)`, which creates the UUID and reuses a matching row. `insert1` skips both |
| Keys | descriptive fields (`nwb_file_name`, `sort_group_id`, ...) | UUIDs (`recording_id`, `artifact_id`, `sorting_id`) |
| Interval of a sort | `sort_interval_name` (from `SortInterval`) and `artifact_removed_interval_list_name` | `interval_list_name` |
| Sort grouping | `set_group_by_shank`, `set_group_by_electrode_group` | `set_group_by_shank` only |
| Curation | `Curation`, `WaveformSelection`, `Waveforms`, `MetricSelection`, `QualityMetrics`, `AutomaticCurationSelection`, `AutomaticCuration`, `CuratedSpikeSortingSelection`, `CuratedSpikeSorting` | `CurationV1`, `MetricCurationSelection`, `MetricCuration` |

## Class-name Collisions to Watch For

These names exist in both versions as different tables with different schemas.
Check the import path before reasoning about a table.

| Class name | v1 import | v0 import |
| ------------------------------- | ---------------------------------------------------- | ---------------------------------------------------------------- |
| `SortGroup` | `spyglass.spikesorting.v1.recording` | `spyglass.spikesorting.v0.spikesorting_recording` |
| `SpikeSortingPreprocessingParameters` | `spyglass.spikesorting.v1.recording` | `spyglass.spikesorting.v0.spikesorting_recording` |
| `SpikeSortingRecordingSelection` | `spyglass.spikesorting.v1.recording` | `spyglass.spikesorting.v0.spikesorting_recording` |
| `SpikeSortingRecording` | `spyglass.spikesorting.v1.recording` | `spyglass.spikesorting.v0.spikesorting_recording` |
| `ArtifactDetectionParameters` | `spyglass.spikesorting.v1.artifact` | `spyglass.spikesorting.v0.spikesorting_artifact` |
| `ArtifactDetectionSelection` | `spyglass.spikesorting.v1.artifact` | `spyglass.spikesorting.v0.spikesorting_artifact` |
| `ArtifactDetection` | `spyglass.spikesorting.v1.artifact` | `spyglass.spikesorting.v0.spikesorting_artifact` |
| `SpikeSorterParameters` | `spyglass.spikesorting.v1.sorting` | `spyglass.spikesorting.v0.spikesorting_sorting` |
| `SpikeSortingSelection` | `spyglass.spikesorting.v1.sorting` | `spyglass.spikesorting.v0.spikesorting_sorting` |
| `SpikeSorting` | `spyglass.spikesorting.v1.sorting` | `spyglass.spikesorting.v0.spikesorting_sorting` |
| `WaveformParameters` | `spyglass.spikesorting.v1.metric_curation` | `spyglass.spikesorting.v0.spikesorting_curation` |
| `MetricParameters` | `spyglass.spikesorting.v1.metric_curation` | `spyglass.spikesorting.v0.spikesorting_curation` |
| `BurstPairParams` | `spyglass.spikesorting.v1.burst_curation` | `spyglass.spikesorting.v0.spikesorting_burst` |
| `BurstPairSelection` | `spyglass.spikesorting.v1.burst_curation` | `spyglass.spikesorting.v0.spikesorting_burst` |
| `BurstPair` | `spyglass.spikesorting.v1.burst_curation` | `spyglass.spikesorting.v0.spikesorting_burst` |
| `RecordingRecomputeVersions` | `spyglass.spikesorting.v1.recompute` | `spyglass.spikesorting.v0.spikesorting_recompute` |
| `RecordingRecomputeSelection` | `spyglass.spikesorting.v1.recompute` | `spyglass.spikesorting.v0.spikesorting_recompute` |
| `RecordingRecompute` | `spyglass.spikesorting.v1.recompute` | `spyglass.spikesorting.v0.spikesorting_recompute` |

## Querying Existing v0 Sortings

```python
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput

merge_ids = SpikeSortingOutput().get_restricted_merge_ids(
    {"nwb_file_name": nwb_file, "sort_interval_name": sort_interval_name},
    sources=["v0"],
)
for merge_id in merge_ids:
    spike_times = SpikeSortingOutput().get_spike_times({"merge_id": merge_id})
```

- **Filter by `sort_interval_name`, not `interval_list_name`.** v0 sorts have no
  `interval_list_name`, and the lookup drops it without an error, so you get the
  sorts for every interval in the session. List the choices with
  `(SortInterval & {"nwb_file_name": nwb_file}).fetch("sort_interval_name")`
  (`spyglass.spikesorting.v0.spikesorting_recording`).
- If you get several IDs, add v0 keys: `sort_group_id`, `sorter`,
  `sorter_params_name`, `curation_id`, `team_name`. Check them against
  `SpikeSortingOutput.CuratedSpikeSorting.heading.names`.
- For v0 and v1 sorts together, make one call per version, because the interval
  field differs.
- Loading works the same way as for v1. `get_recording`, `get_sorting` and
  `get_spike_times` all take a `merge_id`. One difference: for a v0 entry,
  `get_sorting` **includes units labeled `reject`**, while `get_spike_times` and
  `fetch_nwb` leave them out. Use those two for analysis.

## `Curation.get_curated_sorting` does not filter rejected units

`Curation` stores labels in its `curation_labels` column.
`Curation.get_curated_sorting` applies merges but still returns units labeled
`reject`. `CuratedSpikeSorting` leaves those units out when it is populated, so
read units from there. Units labeled only `noise` or `mua` are still included;
their labels are in `CuratedSpikeSorting.Unit`.

```python
from spyglass.spikesorting.v0.spikesorting_curation import CuratedSpikeSorting

rows = CuratedSpikeSorting & key
if len(rows) != 1:        # fetch_nwb() would return a list, not an error
    raise ValueError(f"need one curated sort, got {len(rows)}")
units = rows.fetch_nwb()[0]["units"]
```
