<!-- pipeline-version: v1 -->
# Multi-Unit Activity (MUA) Pipeline

Detects population bursts (multiunit high-synchrony events) from sorted spikes and
running speed, inside a chosen interval: `SortedSpikesGroup` + `PositionOutput` +
`IntervalList` + `MuaEventsParameters` → `MuaEventsV1`. There is no selection table
and no merge table.

## Contents

- [Pipeline Flow](#pipeline-flow)
- [Choosing inputs](#choosing-inputs)
- [Canonical Example](#canonical-example)
- [Key Tables](#key-tables)
- [Dependency: ripple_detection](#dependency-ripple_detection)

## Pipeline Flow

```text
MuaEventsParameters ────────────────────────────────┐
SortedSpikesGroup ──────────────────────────────────┤
PositionOutput (field renamed to pos_merge_id) ─────┼→ MuaEventsV1
IntervalList (field renamed to detection_interval) ─┘
```

## Choosing inputs

- **Spikes**: a `SortedSpikesGroup`. To make one, see
  [spikesorting_v1_analysis.md](spikesorting_v1_analysis.md#sortedspikesgroup).
- **Position**: an entry with a `speed` or `head_speed` column. `TrodesPosV1`,
  `DLCPosV1` and `CommonPos` work; `ImportedPose` does not.
- **Position sampling rate**: spikes are counted at the position timestamps, so
  events cannot be timed more finely than that. At 30 Hz a sample lasts 33 ms, more
  than the default `minimum_duration` of 15 ms. Use upsampled position, for example
  Trodes params with `is_upsampled=1` and `upsampling_sampling_rate=500`.
- **Detection interval**: the z-score baseline is estimated inside
  `detection_interval` only. A short interval, or one with few spikes, gives an
  unreliable threshold. Make sure it overlaps both the spikes and the position.

## Canonical Example

Tutorial: `50_MUA_Detection.ipynb`.

```python
from spyglass.common import IntervalList
from spyglass.mua.v1 import MuaEventsParameters, MuaEventsV1
from spyglass.position import PositionOutput
from spyglass.spikesorting.analysis.v1.group import SortedSpikesGroup

session = {"nwb_file_name": nwb_file}

# 1. Params. The row does not exist until this call.
MuaEventsParameters.insert_default()

# 2. Position, here from Trodes. See which entries the session has, then name
#    one exactly. For DLC, use PositionOutput.DLCPosV1 with the DLC key, which
#    has no interval_list_name.
print((PositionOutput.TrodesPosV1 & session).fetch(
    "interval_list_name", "trodes_pos_params_name", as_dict=True))
position = PositionOutput.TrodesPosV1 & {
    **session,
    "interval_list_name": position_interval_name,
    "trodes_pos_params_name": trodes_pos_params_name,    # upsampled params
}
if len(position) != 1:
    raise ValueError(f"need one position entry, got {len(position)}")

# 3. Spikes and interval
group_key = {**session,
             "sorted_spikes_group_name": sorted_spikes_group_name,
             "unit_filter_params_name": unit_filter_params_name}
if len(SortedSpikesGroup & group_key) != 1:
    raise ValueError(f"no such group; found {(SortedSpikesGroup & session).fetch('KEY')}")
assert len(IntervalList & {**session,
                           "interval_list_name": detection_interval}) == 1

# 4. Populate. There is no selection table, so the key must be complete.
mua_key = {
    **group_key,
    "mua_param_name": "default",
    "pos_merge_id": position.fetch1("merge_id"),
    "detection_interval": detection_interval,
}
MuaEventsV1.populate(mua_key)
assert len(MuaEventsV1 & mua_key) == 1, "populate did not complete"

# 5. Load
mua_df = (MuaEventsV1 & mua_key).fetch1_dataframe()    # start_time, end_time
```

To inspect the result, `(MuaEventsV1 & mua_key).create_figurl()` shows the events
with the firing rate and speed (see [figurl.md](figurl.md)). `get_speed(key)` and
`get_firing_rate(key, time)` return the inputs.

## Key Tables

**MuaEventsParameters** (Manual; key `mua_param_name`). `mua_param_dict` is flat:

```python
{
    "minimum_duration": 0.015,        # s
    "zscore_threshold": 2.0,          # standard deviations
    "close_event_threshold": 0.0,     # s
    "speed_threshold": 4.0,           # cm/s, keep events at or below this speed
}
```

To change a value, insert a new row and populate with its name. Do not edit a row
that results already refer to:

```python
params = (MuaEventsParameters & {"mua_param_name": "default"}
          ).fetch1("mua_param_dict")
MuaEventsParameters.insert1(
    {"mua_param_name": "z3", "mua_param_dict": {**params, "zscore_threshold": 3.0}}
)
```

**MuaEventsV1** (Computed; `mua/v1/mua.py`): `mua_param_name`, the
`SortedSpikesGroup` key, `pos_merge_id`, `detection_interval`.

## Dependency: ripple_detection

Detection uses `multiunit_HSE_detector` from the `ripple_detection` package. For a
different detector, write a Computed table in your own schema with the same inputs,
see [custom_pipeline_authoring.md](custom_pipeline_authoring.md). Do not edit or
subclass `MuaEventsV1`: its rows are shared, and a local change to the code would
mix results from two methods under one table.
