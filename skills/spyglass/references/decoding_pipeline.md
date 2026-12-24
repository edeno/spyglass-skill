<!-- pipeline-version: v1 -->
# Decoding Pipeline

Decodes position from neural activity with `non_local_detector` state space
models. There are two variants with the same shape: **clusterless**
(`ClusterlessDecodingV1`, from spike waveform features) and **sorted spikes**
(`SortedSpikesDecodingV1`). Both end in `DecodingOutput`.

Inputs: [spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md),
[spikesorting_v1_analysis.md](spikesorting_v1_analysis.md),
[position_pipeline.md](position_pipeline.md). For the effects of re-running with
new parameters, see
[destructive_operations.md](destructive_operations.md#counterfactual--recovery--parameter-swap-cascade-template).

## Contents

- [Pipeline Flow](#pipeline-flow)
- [User inputs vs `populate()` plumbing](#user-inputs-vs-populate-plumbing)
- [Canonical Example (Clusterless)](#canonical-example-clusterless)
- [Sorted Spikes Decoding Flow](#sorted-spikes-decoding-flow)
- [DecodingParameters](#decodingparameters)
- [PositionGroup](#positiongroup)
- [Results Structure (xarray.Dataset)](#results-structure-xarraydataset)
- [DecodingOutput Merge Table](#decodingoutput-merge-table)
- [JAX / XLA OOM on long sessions](#jax--xla-oom-on-long-sessions)
- [Storage](#storage)

## Pipeline Flow

```text
Clusterless                                       Sorted spikes
SpikeSortingOutput                                SpikeSortingOutput
    ↓                                                 ↓
UnitWaveformFeaturesSelection                     SortedSpikesGroup
    ↓                                                 │
UnitWaveformFeatures                                  │
    ↓                                                 │
UnitWaveformFeaturesGroup                             │
    ↓                                                 ↓
ClusterlessDecodingSelection                      SortedSpikesDecodingSelection
    ↓      ↑ PositionGroup, DecodingParameters, IntervalList (twice) ↑      ↓
ClusterlessDecodingV1 ────────→ DecodingOutput ←──────── SortedSpikesDecodingV1
```

## User inputs vs `populate()` plumbing

**You provide** (each must exist before the selection insert):

- **Spikes**: `UnitWaveformFeaturesGroup` for clusterless, `SortedSpikesGroup` for
  sorted spikes.
- **`PositionGroup`**, pointing to one or more `PositionOutput` entries.
- **A `DecodingParameters` row**.
- **`encoding_interval` and `decoding_interval`**, two `IntervalList` names. They
  can be the same. There is no speed threshold: `encoding_interval` is used as given.
  **For sorted spikes, an interval that leaves out part of the data biases the place
  fields** (`non_local_detector` 0.6.9). Spikes outside it are dropped, but the
  animal's time there still counts as occupancy, so rates come out too low wherever
  it spent that time. Clusterless models drop both.
- **`estimate_decoding_params`**: 0 uses the parameters as given; 1 (the table
  default) also fits the initial conditions and the discrete state transitions to
  the data. It is part of the key, so always set it.

**`populate()` does the rest**: aligning spikes to position, building the
environment, fitting the encoding model on `encoding_interval`, decoding
`decoding_interval`, and writing the result files. None of that is a row you
insert.

If `populate()` does nothing, check the selection row first:
`len(ClusterlessDecodingSelection & selection_key)`. The selection is the only
direct parent of `ClusterlessDecodingV1`, so an empty restricted `key_source` means
that row is missing or the key does not match it. If the *insert* fails on a
foreign key, one of the inputs above is missing.

## Canonical Example (Clusterless)

Start from curated sorts made with the sorter `clusterless_thresholder` and
published to `SpikeSortingOutput` (one per shank). Curation labels are not used,
but the `CurationV1` row is required. Tutorials:
`40_Extracting_Clusterless_Waveform_Features.ipynb`,
`41_Decoding_Clusterless.ipynb`.

```python
from spyglass.common import IntervalList
from spyglass.decoding import (
    ClusterlessDecodingSelection, ClusterlessDecodingV1,
    DecodingOutput, DecodingParameters, PositionGroup,
    UnitWaveformFeaturesGroup,
)
from spyglass.decoding.v1.waveform_features import (
    UnitWaveformFeatures, UnitWaveformFeaturesSelection,
)
from spyglass.position import PositionOutput
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput

session = {"nwb_file_name": nwb_file}

# 1. Clusterless sorts, one per sort group. This finds sorts that used an
#    artifact interval; see spikesorting_v1_pipeline.md § Finding merge IDs.
merge_ids = SpikeSortingOutput().get_restricted_merge_ids(
    {**session, "interval_list_name": sort_interval_name, "curation_id": 0,
     "sorter": "clusterless_thresholder",
     "sorter_param_name": "default_clusterless"},
    sources=["v1"],
)
if len(merge_ids) != n_expected_sort_groups:
    raise ValueError(f"found {len(merge_ids)} clusterless sorts")

# 2. Waveform features for each sort
feature_keys = [{"spikesorting_merge_id": merge_id,
                 "features_param_name": "amplitude"} for merge_id in merge_ids]
UnitWaveformFeaturesSelection.insert(feature_keys, skip_duplicates=True)
UnitWaveformFeatures.populate(feature_keys)
assert len(UnitWaveformFeatures & feature_keys) == len(feature_keys)

# 3. Group the features. create_group on an existing name changes nothing,
#    so check the members afterwards.
features_group_key = {**session, "waveform_features_group_name": "CA1_run1"}
if not (UnitWaveformFeaturesGroup & features_group_key):
    UnitWaveformFeaturesGroup().create_group(
        nwb_file_name=nwb_file, group_name="CA1_run1", keys=feature_keys)
members = UnitWaveformFeaturesGroup.UnitFeatures & features_group_key
if (len(members), len(members & feature_keys)) != (len(feature_keys),) * 2:
    raise ValueError("this group name is taken by other sorts or features")

# 4. Group the position. position_key is the full key of one source.
part = PositionOutput.merge_get_part(position_key)
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
position_group_key = {**session, "position_group_name": "run1_500Hz"}
if not (PositionGroup & position_group_key):
    PositionGroup().create_group(
        nwb_file_name=nwb_file, group_name="run1_500Hz",
        keys=[{"pos_merge_id": part.fetch1("merge_id")}],
        upsample_rate=500,        # Hz; matches the models' sampling_frequency
    )
members = PositionGroup.Position & position_group_key
if (set(members.fetch("pos_merge_id")) != {part.fetch1("merge_id")}
        or (PositionGroup & position_group_key).fetch1("upsample_rate") != 500):
    raise ValueError("this group name is taken by a different position group")

# 5. Parameters. Default names end in the non_local_detector version, so list
#    them and choose. "clusterless" is in the name of the clusterless models.
print(DecodingParameters().fetch("decoding_param_name"))
params_key = {"decoding_param_name": decoding_param_name}
assert len(DecodingParameters & params_key) == 1

# 6. Intervals
for name in (encoding_interval, decoding_interval):
    assert len(IntervalList & {**session, "interval_list_name": name}) == 1

# 7. Selection + populate. This also adds the DecodingOutput entry.
selection_key = {
    **features_group_key,
    **position_group_key,
    **params_key,
    "encoding_interval": encoding_interval,
    "decoding_interval": decoding_interval,
    "estimate_decoding_params": 0,
}
ClusterlessDecodingSelection.insert1(selection_key, skip_duplicates=True)
ClusterlessDecodingV1.populate(selection_key)
assert len(ClusterlessDecodingV1 & selection_key) == 1, "populate did not complete"

# 8. Load
part = DecodingOutput.merge_get_part(selection_key)
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
merge_key = {"merge_id": part.fetch1("merge_id")}
results = DecodingOutput.fetch_results(merge_key)
model = DecodingOutput.fetch_model(merge_key)
```

- Feature presets in `WaveformFeaturesParams`: `"amplitude"` and
  `"amplitude, spike_location"`.
- Clusterless decoding needs one sort group per shank. See
  [spikesorting_v1_pipeline.md § Step 1](spikesorting_v1_pipeline.md#step-1-recording-preprocessing).
- Imported spikes cannot be used here, because Spyglass has no recording to extract
  waveforms from.

## Sorted Spikes Decoding Flow

The same as above, with a `SortedSpikesGroup` instead of steps 1-3 (see
[spikesorting_v1_analysis.md § SortedSpikesGroup](spikesorting_v1_analysis.md#sortedspikesgroup))
and a parameter row for a sorted-spikes model (`contfrag_sorted_...`):

```python
from spyglass.decoding import (
    SortedSpikesDecodingSelection, SortedSpikesDecodingV1,
)

sorted_selection_key = {
    "nwb_file_name": nwb_file,
    "sorted_spikes_group_name": sorted_spikes_group_name,
    "unit_filter_params_name": unit_filter_params_name,
    "position_group_name": "run1_500Hz",
    "decoding_param_name": sorted_decoding_param_name,
    "encoding_interval": encoding_interval,
    "decoding_interval": decoding_interval,
    "estimate_decoding_params": 0,
}
SortedSpikesDecodingSelection.insert1(sorted_selection_key, skip_duplicates=True)
SortedSpikesDecodingV1.populate(sorted_selection_key)
```

`(SortedSpikesDecodingV1 & sorted_selection_key).spike_times_sorted_by_place_field_peak()`
orders neurons for plotting.

## DecodingParameters

One Lookup table for both variants (key `decoding_param_name`). Shipped rows, each
ending in the installed `non_local_detector` version:

| Name | Model |
| --- | --- |
| `contfrag_clusterless_{version}`, `contfrag_sorted_{version}` | states Continuous, Fragmented |
| `nonlocal_clusterless_{version}`, `nonlocal_sorted_{version}` | adds Local and No-Spike states |

If they are missing, `DecodingParameters.insert_default()` adds them. It fails if
`non_local_detector` cannot be imported, which is also why they would be missing.

**`decoding_params` and `decoding_kwargs` are two separate columns.**

- `decoding_params`: the model definition (states, transitions, environment).
  Passed to the model constructor.
- `decoding_kwargs`: options for the run, such as `n_chunks`. Passed to
  `fit`/`predict` when `estimate_decoding_params=0`, or to `estimate_parameters`
  when it is 1.

Putting `decoding_kwargs` inside `decoding_params` raises `TypeError: ...
unexpected keyword argument 'decoding_kwargs'`.

To change something, insert a new row. The spikes, features and position group do
not depend on this table, so only the decoding has to run again. Example: decoding
on a 1D track. By default the model decodes 2D position; for 1D it needs the track
geometry, which can be read from a `TrackGraph` row
([linearization_pipeline.md](linearization_pipeline.md#trackgraph-geometry)):

```python
from non_local_detector.environment import Environment
from non_local_detector.models import ContFragClusterlessClassifier
from spyglass.linearization.v1 import TrackGraph

graph_row = TrackGraph & {"track_graph_name": track_graph_name}
edge_order, edge_spacing = graph_row.fetch1(
    "linear_edge_order", "linear_edge_spacing")
environment = Environment(
    place_bin_size=2.0,             # cm. Larger = fewer bins, faster, coarser
    track_graph=graph_row.get_networkx_track_graph(),
    edge_order=edge_order,
    edge_spacing=edge_spacing,
)
DecodingParameters.insert1({
    "decoding_param_name": "contfrag_clusterless_t_track_2cm",
    "decoding_params": ContFragClusterlessClassifier(environments=environment),
    "decoding_kwargs": {},
})
```

## PositionGroup

Key `nwb_file_name`, `position_group_name`; part `PositionGroup.Position` with
`pos_merge_id`. Several members are allowed and are joined in time order.

**`position_variables` must be columns of the position dataframe.** The default
`["position_x", "position_y"]` is right for Trodes and DLC, so leave it out.
`KeyError: 'head_position_x'` in `_upsample` or later in the decoding means the
group was created with names the source does not have. Compare them:

```python
print((PositionGroup & position_group_key).fetch1("position_variables"))
for pos_merge_id in (PositionGroup.Position & position_group_key).fetch("pos_merge_id"):
    df = (PositionOutput & {"merge_id": pos_merge_id}).fetch1_dataframe()
    print(pos_merge_id, list(df.columns))
```

The position data are fine in that case. Create a new group with the right names
and a new selection row; the position does not have to be computed again. Only
legacy `CommonPos` entries use the `head_position_x` / `head_position_y` names.

**`upsample_rate`** sets the time bins of the decoding. Without it, the decoder
uses the rate of the position data (about 30 Hz for video), which is too coarse for
events such as replay. The shipped models assume `sampling_frequency=500`; if you
use another rate, set the same value in the model.

**`fetch1` error inside `fetch_position_info()`** means the key did not match
exactly one `PositionGroup` row, so pass both key fields. It is not about the number
of `PositionOutput` rows in the session, and several members in a group are fine.

## Results Structure (xarray.Dataset)

- `acausal_posterior` `(time, state_bins)`: smoothed posterior, uses all data.
- `acausal_state_probabilities` `(time, states)`: probability of each state. There is no
  causal posterior in the results.
- `interval_labels` `(time,)`: 0, 1, 2, ... for each decoding interval with position
  samples. Empty intervals are skipped, so a label can differ from the row in
  `valid_times`. With `estimate_decoding_params=1`, -1 marks times outside every
  interval, and intervals with no position sample between them share a label.
- `states`: state names. `initial_conditions` and `discrete_state_transitions` are
  the model values used.

**`state_bins` is a combined (state, position) index, not position.** Plotting it or
taking its maximum directly mixes the states. Unstack it and sum over states first:

```python
import pandas as pd

in_interval = results.interval_labels.values == 0      # first decoding interval
posterior = (
    results.acausal_posterior.isel(time=in_interval)
    .unstack("state_bins")
    .drop_sel(state=["Local", "No-Spike"], errors="ignore")   # no position content
    .sum("state")
)
# 1D models have "position"; 2D models have "x_position" and "y_position"
spatial_dims = [d for d in ("position", "x_position", "y_position")
                if d in posterior.dims]

# Most likely position at each time. For the nonlocal_* models, only given that the
# state is non-local; see below.
best = posterior.argmax(dim=spatial_dims)
decoded = pd.DataFrame(
    {d: posterior[d].values[index.values] for d, index in best.items()},
    index=posterior.time.values,
)

# The animal's actual position. For a 1D model, use fetch_linear_position_info.
# It covers the encoding interval too, so select the decoded times.
position_df, position_names = DecodingOutput.fetch_position_info(merge_key)
actual = position_df.loc[decoded.index, position_names]
```

**The `nonlocal_*` models need one more check.** `Local` means "at the animal's
position", so dropping it removes information. When `Local` is likely, `decoded` is
the peak of a small remainder. Report how likely it is alongside `decoded`, or use the
animal's position at those times:

```python
p_local = results.acausal_state_probabilities.isel(time=in_interval).sel(states="Local")
```

To plot a 1D posterior, normalize over position and draw time against position:

```python
normalized = posterior / posterior.sum(spatial_dims)
normalized.plot(x="time", y="position", robust=True)     # 1D models only
```

For 2D, plot one time point (`normalized.isel(time=i)`), or use the interactive
view: `DecodingOutput.create_decoding_view(merge_key).url(label="Decoding")` returns
its link and handles both cases (see [figurl.md](figurl.md)).

## DecodingOutput Merge Table

Parts: `ClusterlessDecodingV1` and `SortedSpikesDecodingV1`. These classmethods take
a key that identifies one entry, and raise `ValueError: Ambiguous entry` for a
partial key:

| Method | Returns |
| --- | --- |
| `fetch_results(key)` | results dataset |
| `fetch_model(key)` | fitted `non_local_detector` model |
| `fetch_environments(key)` | list of `Environment` objects (`.track_graph`, `.edge_order`, `.edge_spacing`), not `TrackGraph` rows |
| `fetch_position_info(key)` | (dataframe, position column names) |
| `fetch_linear_position_info(key)` | dataframe with 1D position; needs a model with a track graph |
| `fetch_spike_data(key, filter_by_interval=True)` | spike times, plus features for clusterless |
| `create_decoding_view(key)` | view object; `.url(label="...")` gives the link |

To list a session's decodings: `DecodingOutput.merge_restrict({"nwb_file_name":
nwb_file})`, which is `None` when there are none.

`(ClusterlessDecodingV1 & selection_key).get_ahead_behind_distance(time_slice=
slice(start, end))` gives the signed distance from the animal to its decoded position
along the track, positive when ahead. It can be wrong without an error:

- **Always pass a `time_slice` that lies inside one decoding interval.** Decoded and
  actual positions are paired by row, not by time, and the actual ones also cover the
  encoding interval and any gap between decoding intervals.
- **Use it only with 1D `contfrag_*` models.** For `nonlocal_*` models it counts the
  `Local` and `No-Spike` probability at the last position bin, so the animal looks far
  from its decoded position exactly when `Local` is likely. 2D models raise
  `TypeError: 'NoneType' object is not iterable`.

For the other models, compare `decoded` with `actual` from the section above.

## JAX / XLA OOM on long sessions

**Symptom:** `RESOURCE_EXHAUSTED: Out of memory while trying to allocate ...`
during `populate()`, for an array of shape `(n_time, n_state_bins)`.

Split the computation into chunks. Copy the parameter row that failed under a new
name, and set the run options in `decoding_kwargs`:

```python
row = (DecodingParameters & params_key).fetch1()
DecodingParameters.insert1({
    **row,
    "decoding_param_name": f"{decoding_param_name}_chunked",
    "decoding_kwargs": {**(row["decoding_kwargs"] or {}),
                        "n_chunks": 10, "cache_likelihood": False},
})
```

Use the new name in a new selection row. Increase `n_chunks` if it still fails.

Also let JAX use more of the GPU. Set this before importing Spyglass or JAX:

```python
import os
os.environ["XLA_PYTHON_CLIENT_MEM_FRACTION"] = "0.95"
```

Larger position bins or a shorter decoding interval also reduce memory, but they
change the analysis.

If the log says these options are ignored, look at the installed package with
`inspect.signature(model.predict)`. Update `non_local_detector` if `n_chunks` is not
there. Do not switch to `estimate_decoding_params=1` to get around it: that fits
parameters to the data, which is a different analysis.

## Storage

Results are files under the analysis directory, in a folder named after the
session: `.nc` (results) and `.pkl` (model). The table stores their paths.

**`AttributeError: 'Graph' object has no attribute '_adj'` from `fetch_model`**: the
model file contains a networkx graph saved with another networkx version. Use an
environment with the version it was saved with, or run the decoding again.
`fetch_results` reads a different file.

**`DecodingOutput().cleanup()` deletes files, and `dry_run` is `False` by
default.** It removes every `.nc` and `.pkl` file under the analysis directory that
`DecodingOutput` does not list, for all users, including files that other tools put
there. Always run it like this first:

```python
DecodingOutput().cleanup(dry_run=True)
```

The log says "Removing ..." even though nothing is removed. Show the user that
list, and run it with `dry_run=False` only after they confirm. See
[destructive_operations.md](destructive_operations.md).
