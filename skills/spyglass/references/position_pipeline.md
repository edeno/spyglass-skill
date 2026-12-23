<!-- pipeline-version: v1 -->
# Position Tracking Pipeline

Animal position from several methods, all reached through the `PositionOutput`
merge table. This file covers the merge table, what each source returns, and pose
imported from NWB. The two computed sources have their own files:

- **Trodes (LEDs)**: [position_trodes_v1_pipeline.md](position_trodes_v1_pipeline.md)
- **DeepLabCut**: [position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md)

For the effects of re-running with new parameters, see
[destructive_operations.md](destructive_operations.md#counterfactual--recovery--parameter-swap-cascade-template).

## Contents

- [Overview](#overview)
- [Loading position](#loading-position)
- [Per-Source Method Matrix](#per-source-method-matrix)
- [Imported Pose (manual NWB import)](#imported-pose-manual-nwb-import)
- [Common Patterns](#common-patterns)

## Overview

| Part of `PositionOutput` | How rows are made | Added to the merge table |
| --- | --- | --- |
| `TrodesPosV1` | params → selection → populate | by `populate()` |
| `DLCPosV1` | pose estimation chain | by `populate()` |
| `CommonPos` (source `IntervalPositionInfo`) | legacy params → selection → populate | not by its own `populate()`; you insert it |
| `ImportedPose` | read from the NWB file at ingestion | **you insert it** |

**Trodes or DLC?** Trodes uses LED positions the acquisition system already
tracked, so it needs no model. Use it when head position, heading
and speed are enough. Use DLC when you need body parts (for example for MoSeq),
when there are no usable LEDs, or when LED tracking is poor. DLC needs the video
and a trained model. A session can have both; they are separate `PositionOutput`
entries, and downstream tables refer to one `merge_id`.

## Loading position

```python
from spyglass.position import PositionOutput

part = PositionOutput.merge_get_part(key)     # None when nothing matches
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
merge_key = {"merge_id": part.fetch1("merge_id")}
position_df = (PositionOutput & merge_key).fetch1_dataframe()
```

For a Trodes entry, `key` is `nwb_file_name`, `interval_list_name` and
`trodes_pos_params_name`. For DLC it is the DLC selection fields, without
`interval_list_name`. Fields for every source are listed in
[merge_methods.md](merge_methods.md#fields-you-can-restrict-by-per-source).

`merge_get_part` raises `ValueError` when a loose key matches several sources.
To see everything a session has:

```python
rows = PositionOutput.merge_restrict({"nwb_file_name": nwb_file})  # or None
```

## Per-Source Method Matrix

The `PositionOutput` methods call the method of the source, so the result depends
on which source the entry came from.

| Method on `PositionOutput & merge_key` | `TrodesPosV1` | `DLCPosV1` | `CommonPos` | `ImportedPose` |
| --- | --- | --- | --- | --- |
| `fetch1_dataframe()` | `video_frame_ind`, `position_x`, `position_y`, `orientation`, `velocity_x`, `velocity_y`, `speed` | same columns as Trodes | same quantities with a `head_` prefix: `head_position_x`, `head_speed`, ... | not implemented |
| `fetch_video_path()` | path | path | path | not implemented |
| `fetch_pose_dataframe()` | `NotImplementedError` | body part poses | `NotImplementedError` | body part poses |

- `video_frame_ind` is missing for Trodes params with `is_upsampled=1`.
- Positions are in cm and speeds in cm/s, except for `ImportedPose`, which returns the
  NWB file's own units, often pixels. The index is time in seconds.
- Code that expects `speed` or `position_x` must handle the `head_` names of
  `CommonPos`.

## Imported Pose (manual NWB import)

`ImportedPose` (`spyglass.position.v1.imported_pose`) reads pose estimates already
stored in the NWB file. There is no parameter table, selection table or
`populate()`: its `make()` raises `NotImplementedError`. Standard session
ingestion imports it; run the import yourself only if the rows are missing.

```python
from spyglass.position import PositionOutput
from spyglass.position.v1.imported_pose import ImportedPose

session = {"nwb_file_name": nwb_file}
if not (ImportedPose & session):
    ImportedPose().insert_from_nwbfile(nwb_file)

# One row per PoseEstimation object in the file, named
# "pose_<object name>_valid_intervals". List them, then choose one.
print((ImportedPose & session).fetch("interval_list_name"))
pose_key = {**session,
            "interval_list_name": f"pose_{object_name}_valid_intervals"}
if len(ImportedPose & pose_key) != 1:
    raise ValueError(f"no single imported pose for {pose_key}")

pose_df = (ImportedPose & pose_key).fetch_pose_dataframe()
```

To use it in a table that refers to `PositionOutput`, publish it once:

```python
if not (PositionOutput.ImportedPose & pose_key):
    PositionOutput.insert([pose_key], part_name="ImportedPose")
```

Imported pose has no speed or video path, so ripple, MUA and MoSeq steps that need
those cannot use it.

## Common Patterns

### Plot a trajectory

```python
import matplotlib.pyplot as plt

prefix = "" if "position_x" in position_df else "head_"    # head_ for CommonPos
fig, ax = plt.subplots()
ax.plot(position_df[f"{prefix}position_x"], position_df[f"{prefix}position_y"],
        linewidth=0.5)
ax.set(xlabel="x (cm)", ylabel="y (cm)", aspect="equal")
```
