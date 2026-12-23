<!-- pipeline-version: v1 -->
# Ripple Detection Pipeline

Detects sharp-wave ripples from ripple-band LFP and running speed:
`LFPBandV1` + `PositionOutput` + `RippleParameters` → `RippleTimesV1`. There is no
merge table. For the LFP steps, see [lfp_pipeline.md](lfp_pipeline.md).

## Contents

- [Pipeline Flow](#pipeline-flow)
- [Prerequisite: populate LFPBandV1 with a ripple-band filter](#prerequisite-populate-lfpbandv1-with-a-ripple-band-filter)
- [Canonical Example](#canonical-example)
- [Parameters](#parameters)
- [Key Tables](#key-tables)
- [Dependency: ripple_detection](#dependency-ripple_detection)

## Pipeline Flow

```text
LFPOutput → LFPBandV1 (ripple band) → RippleLFPSelection (+ RippleLFPElectrode)
                                              ↓
RippleParameters ─────────────────────→ RippleTimesV1
PositionOutput (as pos_merge_id) ─────────────↑
```

**Populate prerequisites checklist.** `RippleTimesV1.populate(key)` does nothing,
without an error, if one of these is missing (see
[populate_debugging.md § key_source](populate_debugging.md#key_source-what-drives-populate-iteration)):

- `LFPBandV1` populated for a ripple-band filter, and a `RippleLFPSelection` row
  made from it.
- A `RippleParameters` row with your `ripple_param_name`. The table is empty until
  someone runs `insert_default()`.
- A `PositionOutput` entry, given as `pos_merge_id`. Its dataframe needs a speed
  column, so `TrodesPosV1`, `DLCPosV1` and `CommonPos` work and `ImportedPose`
  does not.

If `populate({"nwb_file_name": f})` did nothing, look at the first two. Position
entries aren't matched to the session, so a missing one doesn't stop that call.
Don't repeat it after the fix: it would pair your electrodes with every position
entry in the database. Use the full key from step 5 below.

## Prerequisite: populate LFPBandV1 with a ripple-band filter

Follow [lfp_pipeline.md § Band Analysis](lfp_pipeline.md#band-analysis-phasepower)
with `filter_name="Ripple 150-250 Hz"` and `band_edges=[140, 150, 250, 260]`. The
name must contain "ripple"; otherwise `RippleLFPSelection` raises `ValueError:
Please use a ripple filter`. Set `band_electrode_ids` to every CA1 electrode you
want; that example keeps only the first four of the group.

**Use a long interval.** Thresholds are in standard deviations of the ripple signal
over the interval that was analyzed. A short or unusual segment gives a poor
estimate, and the events then look valid but are not. Use at least a full epoch,
even if you only need the events from part of it.

## Canonical Example

Tutorial: `32_Ripple_Detection.ipynb`.

```python
from spyglass.common import BrainRegion, Electrode
from spyglass.lfp.analysis.v1.lfp_band import LFPBandSelection, LFPBandV1
from spyglass.position import PositionOutput
from spyglass.ripple.v1 import RippleLFPSelection, RippleParameters, RippleTimesV1

# 1. Params: "default_trodes" reads the column "speed" (Trodes and DLC);
#    "default" reads "head_speed" (CommonPos)
RippleParameters().insert_default()

# 2. The ripple band. band_key is the full LFPBandV1 key from lfp_pipeline.md.
if len(LFPBandV1 & band_key) != 1:
    raise ValueError("populate LFPBandV1 with the ripple filter first")

# 3. Electrodes: one channel per tetrode in CA1
electrode_ids = sorted(set((
    (LFPBandSelection.LFPBandElectrode & band_key)
    * (Electrode & "probe_electrode = 0")
    * (BrainRegion & "region_name LIKE '%CA1%'")
).fetch("electrode_id")))
# n_ca1_tetrodes: how many you expect. On polymer probes, choose the channels yourself.
if len(electrode_ids) != n_ca1_tetrodes:
    raise ValueError(f"expected one per tetrode, got {electrode_ids}")
RippleLFPSelection.set_lfp_electrodes(
    band_key, electrode_list=electrode_ids, group_name="CA1"
)

# 4. Position, here from Trodes. Its interval has its own name ("pos N valid
#    times"), which differs from the LFP interval in band_key. For DLC, use
#    PositionOutput.DLCPosV1 with the DLC key, which has no interval_list_name.
position = PositionOutput.TrodesPosV1 & {
    "nwb_file_name": band_key["nwb_file_name"],
    "interval_list_name": position_interval_name,
    "trodes_pos_params_name": trodes_pos_params_name,
}
if len(position) != 1:
    raise ValueError(f"need one position entry, got {len(position)}")

# 5. Populate with every key field. With ripple_param_name alone, it would run
#    for every electrode selection combined with every position entry.
ripple_key = {
    **band_key,
    "group_name": "CA1",
    "ripple_param_name": "default_trodes",
    "pos_merge_id": position.fetch1("merge_id"),
}
RippleTimesV1.populate(ripple_key)
assert len(RippleTimesV1 & ripple_key) == 1, "populate did not complete"

# 6. Load
ripple_df = (RippleTimesV1 & ripple_key).fetch1_dataframe()   # start_time, end_time
```

- Detection covers the times where the LFP interval and the position data overlap.
  If they come from different epochs, there is nothing to detect.
- `KeyError: 'head_speed'` or `'speed'` means the params row does not match the
  position source (step 1).
- Use a new `group_name` for a different set of electrodes. Calling
  `set_lfp_electrodes` again under the same name adds electrodes but does not
  remove the earlier ones.

## Parameters

`ripple_param_dict` is nested. The `make()` reads these keys:

```python
{
    "speed_name": "speed",                     # or "head_speed"
    "ripple_detection_algorithm": "Kay_ripple_detector",  # or "Karlsson_ripple_detector"
    "ripple_detection_params": {
        "speed_threshold": 4.0,                # cm/s
        "minimum_duration": 0.015,             # s
        "zscore_threshold": 2.0,               # standard deviations
        "smoothing_sigma": 0.004,              # s
        "close_ripple_threshold": 0.0,         # s
    },
}
```

**`speed_threshold` is an upper limit.** An event is kept when the speed is at or
below the threshold at both its start and its end.

- Raising it (4 → 10 cm/s) keeps **more** events, including ones during movement
  that may not be sharp-wave ripples.
- Lowering it gives fewer events, more strictly during immobility.

**Change parameters by inserting a new `ripple_param_name`.** Editing a row that
`RippleTimesV1` already used leaves results whose recorded parameters are not the
ones they were computed with.

```python
import copy

base = (RippleParameters & {"ripple_param_name": "default_trodes"}
        ).fetch1("ripple_param_dict")
params = copy.deepcopy(base)
params["ripple_detection_params"]["zscore_threshold"] = 3.0
RippleParameters().insert1(
    {"ripple_param_name": "trodes_z3", "ripple_param_dict": params}
)
```

Then populate with a full key that contains the new name. For recomputing every
result of the old set, or if a row was already edited in place, see
[destructive_operations.md](destructive_operations.md#update1-on-params-with-downstream-rows).

## Key Tables

- **RippleLFPSelection** (Manual): `LFPBandV1` key + `group_name`. Part
  `RippleLFPElectrode`. `set_lfp_electrodes(key, electrode_list=None,
  group_name="CA1")` uses all band electrodes when the list is `None`, and raises
  `KeyError` for an electrode that is not in the band.
- **RippleParameters** (Lookup): key `ripple_param_name`. No rows until
  `insert_default()`.
- **RippleTimesV1** (Computed; `ripple/v1/ripple.py`): `RippleLFPSelection` key +
  `ripple_param_name` + `pos_merge_id`.

## Dependency: ripple_detection

`Kay_ripple_detector` and `Karlsson_ripple_detector` come from the
`ripple_detection` package and are listed in `RIPPLE_DETECTION_ALGORITHMS`. For
another detector, write your own table, see
[custom_pipeline_authoring.md](custom_pipeline_authoring.md).
