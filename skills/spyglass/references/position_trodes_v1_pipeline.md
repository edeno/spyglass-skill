# Position Pipeline — Trodes (LED tracking)

Position, heading and speed from LEDs tracked by SpikeGadgets/Trodes. For the
merge table and the other sources, see
[position_pipeline.md](position_pipeline.md). For DeepLabCut, see
[position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md).

## Contents

- [Pipeline Flow](#pipeline-flow)
- [Canonical Example](#canonical-example)
- [Tables](#tables)
- [Custom parameters](#custom-parameters)

## Pipeline Flow

```text
RawPosition (common) → TrodesPosSelection → TrodesPosV1 → PositionOutput.TrodesPosV1
                               ↑
                        TrodesPosParams
```

## Canonical Example

```python
from spyglass.common import RawPosition
from spyglass.position import PositionOutput
from spyglass.position.v1 import TrodesPosParams, TrodesPosSelection, TrodesPosV1

# 1. Params
TrodesPosParams.insert_default()

# 2. Selection. The interval is a position interval ("pos N valid times"),
#    not the epoch name. List them:
print((RawPosition & {"nwb_file_name": nwb_file}).fetch("interval_list_name"))
key = {
    "nwb_file_name": nwb_file,
    "interval_list_name": "pos 0 valid times",
    "trodes_pos_params_name": "default",
}
TrodesPosSelection.insert1(key, skip_duplicates=True)

# 3. Populate. This also adds the PositionOutput entry.
TrodesPosV1.populate(key)
assert len(TrodesPosV1 & key) == 1, "populate did not complete"

# 4. Load
part = PositionOutput.merge_get_part(key)
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
merge_key = {"merge_id": part.fetch1("merge_id")}
position_df = (PositionOutput & merge_key).fetch1_dataframe()
video_path = (PositionOutput & merge_key).fetch_video_path()
```

Columns: `video_frame_ind`, `position_x`, `position_y`, `orientation`,
`velocity_x`, `velocity_y`, `speed`. `video_frame_ind` is left out for upsampled
params.

`IntegrityError` at step 2 means there is no `RawPosition` row for that interval.
Check the printed names.

## Tables

- **TrodesPosParams** (Manual): key `trodes_pos_params_name`, blob `params`.
- **TrodesPosSelection** (Manual): `nwb_file_name`, `interval_list_name`,
  `trodes_pos_params_name`.
- **TrodesPosV1** (Computed): same key. `fetch1_dataframe(add_frame_ind=True)`,
  `fetch_video_path()`.

## Custom parameters

`.describe()` shows only the `params` column, not the keys inside it. To see the
keys, read `TrodesPosParams().default_params` or fetch an existing row with
`(TrodesPosParams & params_key).fetch1("params")`:

| Key | Default | Effect |
| --- | --- | --- |
| `max_LED_separation` | 9.0 cm | replace samples with LEDs farther apart, by linear interpolation |
| `max_plausible_speed` | 300.0 cm/s | the same for samples that imply a faster jump. Long gaps become straight lines |
| `position_smoothing_duration` | 0.125 s | moving average of LED positions, before position and speed are computed |
| `speed_smoothing_std_dev` | 0.100 s | Gaussian smoothing of velocity and speed |
| `orient_smoothing_std_dev` | 0.001 | smoothing of heading |
| `led1_is_front` | 1 | which LED is at the front |
| `is_upsampled`, `upsampling_sampling_rate`, `upsampling_interpolation_method` | 0, `None`, `"linear"` | resample to a fixed rate |

Reducing either smoothing value gives a noisier speed trace. Ripple, MUA and
decoding steps threshold on speed, so a noisy trace crosses those thresholds more
often. The values are used in `IntervalPositionInfo.calculate_position_info`
(`common/common_position.py`).

Start from the defaults and insert the result under a new name. Never edit a row
that existing results refer to.

```python
params_name = "speed_smooth_500ms"
TrodesPosParams.insert1(
    {"trodes_pos_params_name": params_name,
     "params": {**TrodesPosParams().default_params,
                "speed_smoothing_std_dev": 0.5}},
    skip_duplicates=True,
)
```

Then use `params_name` in the key of the example above.
`TrodesPosSelection.insert_with_default(key, edit_defaults={...}, edit_name="...")`
does both inserts in one call. On a rerun it raises a duplicate error unless you pass
`skip_duplicates=True`.

`skip_duplicates=True` also skips a row that has the same name but *different*
values. If the name might already be in use, compare the stored `params` first.
