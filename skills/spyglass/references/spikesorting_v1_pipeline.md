<!-- pipeline-version: v1 -->
# Spike Sorting Pipeline (v1)

Raw ephys to curated spike times: `SpikeSortingRecording` → `ArtifactDetection`
→ `SpikeSorting` → `CurationV1` → `SpikeSortingOutput`. Use v1 for new work.

- Tables used after curation (`SortedSpikesGroup`, `UnitAnnotation`, firing
  rates): [spikesorting_v1_analysis.md](spikesorting_v1_analysis.md).
- Effects of re-running with new parameters, or recovery from an in-place edit:
  [destructive_operations.md](destructive_operations.md#counterfactual--recovery--parameter-swap-cascade-template).
- If the user's imports, traceback or install show `spyglass/spikesorting/v2/`,
  this file does not apply. Read that source; do not map v1 table names onto it.

## Contents

- [v0 Legacy Pointer](#v0-legacy-pointer)
- [V1 Pipeline Flow](#v1-pipeline-flow)
- [Canonical Example (v1)](#canonical-example-v1)
- [Finding merge IDs](#finding-merge-ids)
- [SpikeSortingOutput Merge Table](#spikesortingoutput-merge-table)
- [Step 1: Recording Preprocessing](#step-1-recording-preprocessing)
- [Step 2: Artifact Detection (Optional)](#step-2-artifact-detection-optional)
- [Step 3: Spike Sorting](#step-3-spike-sorting)
- [Step 4: Curation](#step-4-curation)
- [Step 5: Quality Metrics (Optional)](#step-5-quality-metrics-optional)
- [Step 6: Burst-Pair Curation (Optional)](#step-6-burst-pair-curation-optional)
- [Imported Spike Sorting](#imported-spike-sorting)
- [Recomputing Deleted Recording Files](#recomputing-deleted-recording-files)

## v0 Legacy Pointer

v0 and v1 share many class names with different schemas and insert conventions.
To read v0 code or query existing v0 sorts, see
[spikesorting_v0_legacy.md](spikesorting_v0_legacy.md).

## V1 Pipeline Flow

```text
SortGroup (electrode grouping)
    ↓
SpikeSortingRecordingSelection → SpikeSortingRecording
    ↓                                  ↓
    ↓            ArtifactDetectionSelection → ArtifactDetection
    ↓                                  ↓ (writes an IntervalList row named str(artifact_id))
SpikeSortingSelection → SpikeSorting
    ↓
CurationV1 ──→ MetricCurationSelection → MetricCuration ──→ BurstPairSelection → BurstPair
    │    ↑                                    │
    │    └── next curation, made from metric labels
    ├──→ FigURLCurationSelection → FigURLCuration (manual curation UI)
    ↓
SpikeSortingOutput.CurationV1 (merge; you insert this row yourself)
    ↓
SortedSpikesGroup
```

After `SpikeSorting.populate` the next step is always a `CurationV1` row. An
initial curation with no edits is required before metrics, FigURL or the merge
table can be reached.

## Canonical Example (v1)

The three selection tables have a UUID key that `insert_selection()` creates.
Pass only the fields that table defines: DataJoint raises `KeyError: '<field>'
is not in the table heading` if you spread a full upstream key into it.

```python
from spyglass.common import IntervalList, LabTeam
from spyglass.spikesorting.v1 import (
    SortGroup,
    SpikeSortingRecordingSelection, SpikeSortingRecording,
    ArtifactDetectionSelection, ArtifactDetection,
    SpikeSortingSelection, SpikeSorting,
    CurationV1,
)
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput

def select_one(table, key):
    """Insert a selection row, or reuse the matching one; return its key.

    insert_selection() returns a dict on a new insert but usually a list of
    dicts on a rerun, so read the key back from the table instead.
    """
    table.insert_selection(dict(key))
    return (table & key).fetch1("KEY")

# 0. Upstream rows this example refers to
assert len(IntervalList & {"nwb_file_name": nwb_file,
                           "interval_list_name": interval_name}) == 1
assert len(LabTeam & {"team_name": team_name}) == 1

# 1. Sort groups, one per shank. When the session already has groups,
#    set_group_by_shank deletes them, and that cascades to their sorts.
if not (SortGroup & {"nwb_file_name": nwb_file}):
    SortGroup.set_group_by_shank(nwb_file_name=nwb_file)
print((SortGroup & {"nwb_file_name": nwb_file}).fetch(
    "sort_group_id", "sort_reference_electrode_id"))     # -1 = no reference; see Step 1

# 2. Filter and reference the recording
recording_key = select_one(SpikeSortingRecordingSelection, {
    "nwb_file_name": nwb_file,
    "sort_group_id": sort_group_id,
    "interval_list_name": interval_name,
    "preproc_param_name": "default",
    "team_name": team_name,
})
SpikeSortingRecording.populate(recording_key)

# 3. Artifact detection writes an IntervalList row named str(artifact_id)
artifact_key = select_one(ArtifactDetectionSelection, {
    "recording_id": recording_key["recording_id"],
    "artifact_param_name": "default",       # "none" keeps the whole interval
})
ArtifactDetection.populate(artifact_key)

# 4. Sort. The interval is the artifact-free one from step 3. Passing
#    interval_name here would sort straight through the artifacts.
sort_key = select_one(SpikeSortingSelection, {
    "recording_id": recording_key["recording_id"],
    "sorter": "mountainsort4",
    "sorter_param_name": "franklab_tetrode_hippocampus_30KHz",
    "nwb_file_name": nwb_file,
    "interval_list_name": str(artifact_key["artifact_id"]),
})
SpikeSorting.populate(sort_key)
assert len(SpikeSorting & sort_key) == 1, "sort did not complete"

# 5. Initial curation. insert_curation adds another row on every call, so
#    check first.
curation_key = {"sorting_id": sort_key["sorting_id"], "curation_id": 0}
if not (CurationV1 & curation_key):
    CurationV1.insert_curation(
        sorting_id=sort_key["sorting_id"], description="initial"
    )

# 6. Publish to the merge table: a list of dicts, plus the part name.
#    Safe to rerun.
SpikeSortingOutput.insert([curation_key], part_name="CurationV1")

# 7. Load through the exact curation
merge_id = (SpikeSortingOutput.CurationV1 & curation_key).fetch1("merge_id")
spike_times = SpikeSortingOutput().get_spike_times({"merge_id": merge_id})
```

`populate()` with nothing to do is silent, so keep the row-count check. If it is
0, see
[populate_debugging.md § key_source](populate_debugging.md#key_source-what-drives-populate-iteration).

## Finding merge IDs

`SpikeSortingOutput.CurationV1` has only `sorting_id` and `curation_id`, so a
session filter needs the helper, which walks the v1 selection tables:

```python
merge_ids = SpikeSortingOutput().get_restricted_merge_ids(
    {"nwb_file_name": nwb_file, "interval_list_name": interval_name,
     "sort_group_id": sort_group_id},
    sources=["v1"],
)
```

- **`restrict_by_artifact=True` (the default)** returns only sorts whose
  `interval_list_name` is a `str(artifact_id)`, as in step 4 above.
  `interval_list_name` in your key is then the *recording* interval.
- **`restrict_by_artifact=False`** matches `interval_list_name` against both the
  recording and the sort, so it finds sorts run directly on that interval. Use it
  when artifact detection was skipped.
- An empty list therefore does not prove there is no sort. Try the other setting,
  then check `CurationV1` for the row and `SpikeSortingOutput.CurationV1` for a
  missing merge insert.
- Every published curation of a sort has its own `merge_id`. Add `curation_id` to
  the key when you want one version.
- With no `interval_list_name` in the key, `False` returns everything `True` does,
  plus sorts run without artifact detection. Use it to list a whole session.
- `key` is a single dict (a list raises `TypeError`). Loop over sort groups.

The helper returns bare IDs. To see which sort and curation each one is, and which
curations were never published:

```python
curations = (
    CurationV1.proj("description")
    * SpikeSortingSelection.proj(
        "recording_id", "sorter", "sorter_param_name",
        sort_interval="interval_list_name")          # renamed: both tables have it
    * SpikeSortingRecordingSelection.proj(
        "nwb_file_name", "sort_group_id", "interval_list_name")
) & {"nwb_file_name": nwb_file}
SpikeSortingOutput.CurationV1 * curations            # has a merge_id
curations - SpikeSortingOutput.CurationV1.proj("sorting_id", "curation_id")   # has none
```

## SpikeSortingOutput Merge Table

| Part table | Source | Contents |
| --- | --- | --- |
| `SpikeSortingOutput.CurationV1` | `CurationV1` | v1 curated sorts |
| `SpikeSortingOutput.CuratedSpikeSorting` | v0 `CuratedSpikeSorting` | legacy sorts |
| `SpikeSortingOutput.ImportedSpikeSorting` | `ImportedSpikeSorting` | units read from the NWB file |

| Method (`key` = `{"merge_id": ...}`) | Returns |
| --- | --- |
| `get_spike_times(key)` | list of arrays, one per unit |
| `get_spike_indicator(key, time)` | `(n_time, n_units)` spike counts |
| `get_firing_rate(key, time, multiunit, smoothing_sigma)` | smoothed rates |
| `get_recording(key)`, `get_sorting(key)` | SpikeInterface objects. Both raise `NotImplementedError` for `ImportedSpikeSorting` |
| `get_sort_group_info(key)` | query joining `merge_id` to electrode and brain region |
| `get_restricted_merge_ids(key, sources, restrict_by_artifact, as_dict)` | see above |

### Brain region of a sort

Region belongs to the electrode (`Electrode` → `BrainRegion`), not to a unit or
a curation. All units in a sort group share the same electrodes, so `unit_id`
does not change the answer.

`get_sort_group_info(key)` returns one row per electrode of the sort group, so
collect the regions rather than calling `fetch1`:

```python
info = SpikeSortingOutput.get_sort_group_info({"merge_id": merge_id})
regions = set(info.fetch("region_name"))
```

A sort group on a polymer probe can span several regions, and then `regions` has
more than one entry. Some installs return a single sampled electrode per sort
group, which hides this. If `len(info)` is 1 for a multi-channel group, walk the
keys instead:

```python
rows = (
    (CurationV1 & curation_key).proj()
    * SpikeSortingSelection.proj("recording_id")
    * SpikeSortingRecordingSelection.proj("nwb_file_name", "sort_group_id")
    * SortGroup.SortGroupElectrode * Electrode * BrainRegion   # last two: spyglass.common
)
regions = set(rows.fetch("region_name"))
```

## Step 1: Recording Preprocessing

**SortGroup** (Manual; key `nwb_file_name`, `sort_group_id`; part
`SortGroup.SortGroupElectrode`)

**Use one sort group per shank.** Electrodes on different shanks can share the
same `(x, y)` contact position, and `SpikeSortingRecording.populate` then raises
a `ValueError` such as `Contact positions must be unique within a probe`. This
affects clusterless sorting and every other waveform-based sorter.

- `set_group_by_shank(nwb_file_name=...)` is the only grouper on v1 `SortGroup`
  (`SortGroup` in `spikesorting/v1/recording.py`). It omits bad channels.
- `set_group_by_electrode_group` exists only in v0
  (`spikesorting/v0/spikesorting_recording.py`). It makes one group per
  `electrode_group_name`, which merges the shanks of a multi-shank probe.
- **A `sort_group_id` from a v0 script may be a different tetrode in v1.** That v0
  method uses the electrode group's name as the ID; `set_group_by_shank` counts up
  from 0. It also skips groups with one good electrode unless you pass
  `omit_unitrode=False`. Check the mapping with the query below.
- **Check `sort_reference_electrode_id` before sorting**: -1 means no reference, -2
  the median of the group's channels, and 0 or more that electrode. The default comes
  from the NWB file ([how to set it](ingestion.md#original_reference_electrode-is--1)). If a shank's electrodes disagree there, it can silently get the
  previous shank's reference. To set it, pass
  `references={electrode_group_name: electrode_id}` with every group.
- To inspect existing groups, list the shanks in each one. A `sort_group_id` that
  appears on more than one line spans several shanks and needs regrouping:

  ```python
  import datajoint as dj
  from spyglass.common import Electrode

  dj.U("sort_group_id", "electrode_group_name", "probe_shank") & (
      (SortGroup.SortGroupElectrode & {"nwb_file_name": nwb_file}) * Electrode
  )
  ```

- Regrouping deletes the session's sort groups and everything computed from
  them. Follow the inspect-and-confirm steps in
  [destructive_operations.md](destructive_operations.md) before calling
  `set_group_by_shank` on a session that already has groups.

**SpikeSortingPreprocessingParameters** (Lookup; key `preproc_param_name`)
ships `"default"`: `frequency_min` 300, `frequency_max` 6000 and
`min_segment_length`. Its `margin_ms` and `seed` have no effect.

**SpikeSortingRecording** (Computed) applies the bandpass filter and
referencing only. **Whitening happens later**, and is set in two places:

- `SpikeSorterParameters`: `whiten` in `sorter_params`, default `True` for the
  MountainSort presets. `SpikeSorting` whitens the recording itself, then turns
  off the sorter's own whitening. `clusterless_thresholder` ignores the setting.
- `WaveformParameters`: `whiten` in the waveform params. Presets
  `default_not_whitened` and `default_whitened`. Choose deliberately, because it
  changes the scale of the waveforms and metrics.

**Error `Can't read data (wrong B-tree signature)`** (an `OSError` from
h5py/HDF5) is typical of parallel reads of one NWB file. Retry with one process,
then update `h5py`, `pynwb` and `hdmf` together.

## Step 2: Artifact Detection (Optional)

**ArtifactDetectionParameters** (Lookup; key `artifact_param_name`) ships
`"default"` and `"none"`. To see the fields inside the `artifact_params` blob,
fetch a row: `(ArtifactDetectionParameters & key).fetch1("artifact_params")`.
`.describe()` shows only the outer column.

The step is optional in the schema, but recommended even when you want no
artifact removal: `"none"` still creates the artifact interval that the default
merge lookup matches on. If you skip it, use the original `interval_name` in
`SpikeSortingSelection` and pass `restrict_by_artifact=False` when looking up
merge IDs.

## Step 3: Spike Sorting

**SpikeSorterParameters** (Lookup; key `sorter`, `sorter_param_name`). Pairs that
ship by default include:

- `mountainsort4` / `franklab_tetrode_hippocampus_30KHz`
- `mountainsort4` / `franklab_probe_ctx_30KHz`. They give the same
  sort: they differ only in `freq_min`, which is ignored because `filter` is `False`.
  The band comes from `SpikeSortingPreprocessingParameters`, 300-6000 Hz by default;
  insert a row there for 600 Hz
- `clusterless_thresholder` / `default_clusterless`

Parameters belong to one sorter and cannot be reused for another. List what is
available with `SpikeSorterParameters.fetch("KEY", as_dict=True)`.

**SpikeSorting** (Computed) runs the sorter. `get_sorting(key)` returns the
SpikeInterface sorting.

A different interval, preprocessing setting or sorter setting means a new
selection row with a new `recording_id` or `sorting_id`, and new rows for every
later stage. Old curations do not carry over, because the labels refer to unit
numbers of the old sort. Do not `update1` a selection row.

## Step 4: Curation

**CurationV1** (Manual; key `sorting_id`, `curation_id`). Each row is one version
of the curation and points to its parent through `parent_curation_id` (-1 for the
first).

`insert_curation(sorting_id, parent_curation_id=-1, labels=None,
merge_groups=None, apply_merge=False, metrics=None, description="")`

- `labels`: `{unit_id: ["noise", "reject"], ...}`. The names Spyglass tools
  recognize are `reject`, `noise`, `artifact`, `mua` and `accept` (`valid_labels`
  in `spikesorting/v1/curation.py`). Other strings are stored without an error
  but filters and viewers ignore them.
- `merge_groups`: `[[unit_a, unit_b], ...]`. They are recorded as suggestions
  unless `apply_merge=True`, which gives each merged unit a new ID (highest ID + 1).
  To read suggestions back, use the `merge_groups` column of `CurationV1.get_sorting(key,
  as_dataframe=True)`; `get_merged_sorting` raises `AttributeError` on them.
- **Merged units have spike times out of order.** Use `np.sort` on each train from
  `fetch_spike_data`, `get_spike_times` or the unit table before computing intervals
  or using `np.searchsorted`. `MetricCuration` doesn't sort them, so its
  `isi_violation` is too low for merged units; compute it from the sorted train.
- **A child inherits nothing from its parent.** It starts from the original sort's
  units, so labels and earlier merges are lost unless you pass them again, including
  a label for each new merged ID. `exclude_noise` keeps every unit that has no label.
- `metrics`: `{metric_name: {unit_id: value}}`, stored as unit columns.
- Every call adds a row with the next `curation_id`, including a repeat of the
  initial curation. Check for the row first when a script may be rerun.

| Method | Returns |
| --- | --- |
| `get_sorting(key)` | SpikeInterface sorting, **without** labels |
| `get_sorting(key, as_dataframe=True)` | unit table, with `curation_label` if labels were stored |
| `get_merged_sorting(key)` | fails with `AttributeError: 'list' object has no attribute 'items'` if merge groups are stored. Use `apply_merge=True` instead |
| `get_recording(key)`, `get_sort_group_info(key)` | as for the merge table |

**FigURL needs at least one label.** `FigURLCurationSelection.generate_curation_uri`
raises `ValueError: Sorting object must have a 'curation_label' column` when the
curation has none. The column is written only when at least one unit has a
non-empty label, so `labels={}` or empty lists do not create it. Generate the URI
from a labeled curation, such as the one in Step 5, or label at least one unit
that you have reviewed (for example `["accept"]`). Metrics are not required. For
the viewer itself, see [figurl.md](figurl.md).

## Step 5: Quality Metrics (Optional)

`MetricCuration` computes metrics on an existing curation and proposes labels. It
does not change that curation. To use the result, insert a child curation and
publish it.

```python
from spyglass.spikesorting.v1 import MetricCurationSelection, MetricCuration

metric_key = select_one(MetricCurationSelection, {
    "sorting_id": sort_key["sorting_id"],
    "curation_id": 0,
    "waveform_param_name": "default_not_whitened",
    "metric_param_name": "franklab_default",
    "metric_curation_param_name": "default",
})
MetricCuration.populate(metric_key)
assert len(MetricCuration & metric_key) == 1, "metrics did not complete"

child = {"sorting_id": sort_key["sorting_id"], "parent_curation_id": 0,
         "description": "metric labels"}
if not (CurationV1 & child):
    CurationV1.insert_curation(
        **child,
        labels=MetricCuration.get_labels(metric_key),
        merge_groups=MetricCuration.get_merge_groups(metric_key) or None,
        metrics=MetricCuration.get_metrics(metric_key),
    )
labeled_key = (CurationV1 & child).fetch1("KEY")
SpikeSortingOutput.insert([labeled_key], part_name="CurationV1")
```

- **Publish the curation you want used downstream.** The initial curation has no
  labels, so `UnitSelectionParams` filters such as `exclude_noise` remove nothing
  from it.
- `CurationV1.insert_metric_curation(metric_key)` is a shortcut that copies the
  labels and merge groups but not the metric values. It also adds a row per call.
- All parameter tables here are Lookups with shipped rows. `"default"` in
  `MetricCurationParameters` labels units with `nn_noise_overlap` above 0.1 as
  `["noise", "reject"]`; `"none"` adds no labels.
- Metrics available to `MetricParameters`: `snr`, `isi_violation`,
  `nn_isolation`, `nn_noise_overlap`, `peak_offset`, `peak_channel`,
  `num_spikes` (`MetricParameters().show_available_metrics()`).
- `MetricParameters` settings take effect only for `snr`, `peak_offset` and
  `peak_channel`. Others are ignored without a warning, also in the shipped row: it
  says `isi_threshold_ms` 1.5, but `isi_violation` always uses 2.0. Keep `nn_isolation` in the row; without it `populate` raises
  `KeyError`.

**Error `The sorting object has spikes exceeding the recording duration`.**
`CurationV1.get_sorting` trims these spikes. If `MetricCuration.populate` still
raises it, look for `spike_times_to_valid_samples` in the installed
`spikesorting/v1/curation.py`. If it is missing, the install needs updating.

## Step 6: Burst-Pair Curation (Optional)

`BurstPair` scores unit pairs that may be one neuron split in two, using waveform
similarity, ISI violations and cross-correlogram asymmetry. It only suggests; you
decide which pairs to merge. Run it on a curation made with `merge_groups=None`, such
as the initial one: stored groups, even an empty list, raise `AttributeError`, and it
needs unit IDs 1 to N, which applied merges break. Tutorial: `12_Burst_Merge_Curation.ipynb`.

```python
from spyglass.spikesorting.v1.burst_curation import BurstPairSelection, BurstPair

burst_key = {**metric_key, "burst_params_name": "default"}
BurstPairSelection().insert_by_curation_id(**burst_key)
BurstPair.populate(burst_key)     # both fields, or every params row runs
pairs = (BurstPair.BurstPairUnit & burst_key).fetch(format="frame")
# unit1, unit2, wf_similarity, isi_violation, xcorrel_asymm
```

The `"default"` `BurstPairParams` row is for `mountainsort4`; insert a row with
the matching `sorter` for another one. Inspect candidates with
`BurstPair().plot_by_sort_group_ids`, `investigate_pair_xcorrel`,
`investigate_pair_peaks` and `plot_peak_over_time`. Then record the merges in a
new curation: `insert_curation(..., labels=labels, merge_groups=[[1, 5]],
apply_merge=True)`. Pass the labels again, as explained in Step 4.

## Imported Spike Sorting

`ImportedSpikeSorting` (`spyglass.spikesorting.imported`) reads units that
already exist in the NWB `units` table.

- `ImportedSpikeSorting().insert_from_nwbfile(nwb_file_name)` imports the units
  and also inserts the `SpikeSortingOutput` entry.
- `add_annotation(key, id, label, annotations)` stores labels per unit in
  `ImportedSpikeSorting.Annotations`.
- `get_spike_times` works through the merge table. `get_recording` and
  `get_sorting` raise `NotImplementedError`.

## Recomputing Deleted Recording Files

`SpikeSortingRecording` writes large preprocessed files. They can be deleted to
free space, because `SpikeSortingRecording.get_recording` rebuilds a missing file
from the raw NWB and the stored selection row.

The rebuild can fail or differ if the environment has changed, so test it
**before** deleting. The tables in `spyglass.spikesorting.v1.recompute` do that:

1. `RecordingRecomputeVersions` (populate it first) records the NWB versions each
   file was made with.
   `RecordingRecomputeVersions().this_env` lists files that match the current
   environment.
2. `RecordingRecomputeSelection().attempt_all(restriction)` queues attempts.
3. `RecordingRecompute.populate(...)` rebuilds a copy and compares it with the
   original. `matched=1` means they agree, **or that the file was logged when it was
   created and never tested** (`logged_at_creation` in `RecordingRecomputeSelection`).
   Test those with `RecordingRecompute().recheck(key)`: `True` means they agree. It
   doesn't update the row, so `delete_files` still lists files that returned `False`
   or `None`. Restrict it to the keys that returned `True`.
4. `RecordingRecompute().delete_files(restriction, dry_run=True)` lists the
   originals it would remove: matched rows only, older than 7 days by default. It
   prints only the first 10 names, so also show the number of rows.
   Show the list and get confirmation before `dry_run=False`.

Recompute restores the same file. To change preprocessing, insert a new selection
row and run the later stages again.
