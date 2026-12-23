# Position Pipeline — DeepLabCut (DLC v1)

Position and body part poses from video with a trained DeepLabCut model. For the
merge table and the other sources, see
[position_pipeline.md](position_pipeline.md). For LED tracking, see
[position_trodes_v1_pipeline.md](position_trodes_v1_pipeline.md). Tutorials:
`21_DLC.ipynb`, and `22_DLC_Loop.ipynb` for several epochs.

## Contents

- [Pipeline Flow](#pipeline-flow)
- [Canonical Example](#canonical-example)
- [DLC Parameter Tables](#dlc-parameter-tables)
- [DLC Data Access](#dlc-data-access)
- [Gotcha — pose estimation hangs on existing video](#gotcha--pose-estimation-hangs-on-existing-video)
- [Gotcha — empty PositionIntervalMap](#gotcha--empty-positionintervalmap-on-old-ingestions-or-dlc-only-sessions)
- [Gotcha — DLC env vars must be set in the kernel](#gotcha--dlc-env-vars-must-be-set-in-the-kernel)
- [DLC: `test_mode` string vs bool gotcha](#dlc-test_mode-string-vs-bool-gotcha)

## Pipeline Flow

```text
DLCProject → DLCModelSource → DLCModelSelection → DLCModel      (model exists)
VideoFile ─┐                                         │
           └→ DLCPoseEstimationSelection → DLCPoseEstimation (+ BodyPart part)
                                                     ↓
     DLCSmoothInterpSelection → DLCSmoothInterp      one row per body part
                                                     ↓
     DLCSmoothInterpCohortSelection → DLCSmoothInterpCohort   collects body parts
                        ↓                            ↓
     DLCCentroidSelection → DLCCentroid    DLCOrientationSelection → DLCOrientation
                        └─────────────┬──────────────┘
                         DLCPosSelection → DLCPosV1 → PositionOutput.DLCPosV1
```

## Canonical Example

From a trained model to a `PositionOutput` entry. Every stage adds its own field
to the pose estimation key, so build each key from `pose_key` rather than from
the previous stage's key.

```python
from spyglass.common import VideoFile
from spyglass.position import PositionOutput
from spyglass.position.v1 import (
    DLCModel,
    DLCPoseEstimation, DLCPoseEstimationSelection,
    DLCSmoothInterp, DLCSmoothInterpParams, DLCSmoothInterpSelection,
    DLCSmoothInterpCohort, DLCSmoothInterpCohortSelection,
    DLCCentroid, DLCCentroidParams, DLCCentroidSelection,
    DLCOrientation, DLCOrientationParams, DLCOrientationSelection,
    DLCPosSelection, DLCPosV1,
)

def check_one(table, key):
    if len(table & key) != 1:
        raise RuntimeError(f"{table.__name__}: {len(table & key)} rows for {key}")

# 1. Params. get_default() inserts the row if it is missing. The centroid and
#    orientation defaults expect body parts "greenLED" and "redLED_C"; for
#    other names insert your own rows first (see DLC Parameter Tables).
DLCSmoothInterpParams.get_default()
DLCCentroidParams.get_default()
DLCOrientationParams.get_default()

# 2. Pose estimation: one video + one model
pose_key = {
    "nwb_file_name": nwb_file,
    "epoch": epoch,
    "video_file_num": video_file_num,
    "project_name": project_name,
    "dlc_model_name": dlc_model_name,
    "dlc_model_params_name": "default",
}
check_one(VideoFile, {k: pose_key[k]
                      for k in ("nwb_file_name", "epoch", "video_file_num")})
check_one(DLCModel, {k: pose_key[k]
                     for k in ("project_name", "dlc_model_name",
                               "dlc_model_params_name")})
# "trigger" runs DLC (GPU); "load" reads existing results. Ignore the return
# value: it adds task_mode, which the later tables do not accept.
DLCPoseEstimationSelection().insert_estimation_task(
    pose_key, task_mode="trigger", params={"videotype": "mp4"}
)
DLCPoseEstimation.populate(pose_key)
check_one(DLCPoseEstimation, pose_key)

# 3. Smooth each body part
bodyparts = ["greenLED", "redLED_C"]
for bodypart in bodyparts:
    si_key = {**pose_key, "bodypart": bodypart, "dlc_si_params_name": "default"}
    DLCSmoothInterpSelection.insert1(si_key, skip_duplicates=True)
    DLCSmoothInterp.populate(si_key)
    check_one(DLCSmoothInterp, si_key)

# 4. Collect them in a cohort
cohort_key = {**pose_key, "dlc_si_cohort_selection_name": "led_pair"}
DLCSmoothInterpCohortSelection.insert1(
    {**cohort_key,
     "bodyparts_params_dict": {bodypart: "default" for bodypart in bodyparts}},
    skip_duplicates=True,
)
DLCSmoothInterpCohort.populate(cohort_key)
check_one(DLCSmoothInterpCohort, cohort_key)

# 5. Centroid and orientation, both from the cohort
centroid_key = {**cohort_key, "dlc_centroid_params_name": "default"}
DLCCentroidSelection.insert1(centroid_key, skip_duplicates=True)
DLCCentroid.populate(centroid_key)
check_one(DLCCentroid, centroid_key)

orient_key = {**cohort_key, "dlc_orientation_params_name": "default"}
DLCOrientationSelection.insert1(orient_key, skip_duplicates=True)
DLCOrientation.populate(orient_key)
check_one(DLCOrientation, orient_key)

# 6. Combine. Here the cohort name has two renamed fields.
dlc_key = {
    **pose_key,
    "dlc_si_cohort_centroid": cohort_key["dlc_si_cohort_selection_name"],
    "dlc_centroid_params_name": "default",
    "dlc_si_cohort_orientation": cohort_key["dlc_si_cohort_selection_name"],
    "dlc_orientation_params_name": "default",
}
DLCPosSelection.insert1(dlc_key, skip_duplicates=True)
DLCPosV1.populate(dlc_key)            # also adds the PositionOutput entry
check_one(DLCPosV1, dlc_key)

# 7. Load
merge_key = {
    "merge_id": (PositionOutput.DLCPosV1 & dlc_key).fetch1("merge_id")
}
position_df = (PositionOutput & merge_key).fetch1_dataframe()
```

- **`KeyError: 'dlc_si_cohort_selection_name' is not in the table heading`** at
  step 6 means the cohort key was spread into `DLCPosSelection`. Use the two
  renamed fields.
- **`Mismatch: DLCSmoothInterp ...`** at step 4 means a body part in
  `bodyparts_params_dict` has no `DLCSmoothInterp` row with that params name.
- Do not reuse a cohort name for a different set of body parts.
  `skip_duplicates=True` would keep the old set without an error.

## DLC Parameter Tables

| Table | Key | Default assumes |
| --- | --- | --- |
| `DLCModelParams` | `dlc_model_params_name` | |
| `DLCSmoothInterpParams` | `dlc_si_params_name` | `likelihood_thresh` 0.95, 0.05 s moving average |
| `DLCCentroidParams` | `dlc_centroid_params_name` | `two_pt_centroid` of `greenLED` and `redLED_C` |
| `DLCOrientationParams` | `dlc_orientation_params_name` | `red_green_orientation`, same two LEDs |

The settings are inside a `params` blob, so `.describe()` does not show them.
Print `Table.get_default()["params"]` to see the keys, change a copy, and insert it
under a new name. `insert1` on the smoothing and centroid tables rejects invalid
values at that point.

For your own body parts, the names must match the model
(`(DLCModel.BodyPart & pose_key).fetch("bodypart")`), and the cohort must contain
every body part that the centroid and orientation rows use:

```python
params = DLCCentroidParams.get_default()["params"]
params["points"] = {"point1": "nose", "point2": "tailBase"}
params["max_LED_separation"] = max_separation_cm      # default 12 suits LEDs
DLCCentroidParams().insert1(
    {"dlc_centroid_params_name": "nose_tail", "params": params},
    skip_duplicates=True,
)
```

In `DLCOrientationParams`, `red_green_orientation` points from `bodypart2` to
`bodypart1`, so `bodypart1` must be the front one (here `nose`). Swapped, the heading
is off by 180° with no error.

`DLCSmoothInterpParams.get_nan_params()` provides `"just_nan"`, which removes
low-likelihood samples but leaves smoothing to the centroid step.

## DLC Data Access

```python
# Raw model output for one body part: video_frame_ind, x, y, likelihood
(DLCPoseEstimation.BodyPart & {**pose_key, "bodypart": "greenLED"}).fetch1_dataframe()

# After smoothing: video_frame_ind, x, y
(DLCSmoothInterp & si_key).fetch1_dataframe()

# Through the merge table
(PositionOutput & merge_key).fetch_pose_dataframe()   # all body parts
(PositionOutput & merge_key).fetch_video_path()
```

`fetch1_dataframe()` on the merge entry returns `video_frame_ind`, `position_x`,
`position_y`, `orientation`, `velocity_x`, `velocity_y`, `speed`.

## Gotcha — pose estimation hangs on existing video

If the session video isn't an `.mp4`, `insert_estimation_task` converts it in `dlc_video_dir`
(`from spyglass.settings import dlc_video_dir`). Check there for an `.mp4` with
the same name as the session video:

- **The call hangs.** On installs that do not log `already exists, skipping
  conversion`, ffmpeg can wait for an answer about overwriting the file.
- **The call succeeds but the results are cut short.** Installs that do log it
  reuse the file as it is, even if an interrupted conversion left it incomplete.

Compare the file's size and duration with the original. If it is stale, confirm
with the user, move it aside and run the call again.

## Gotcha — empty PositionIntervalMap on old ingestions or DLC-only sessions

**Symptom:** `IndexError: index 0 is out of bounds for axis 0 with size 0` from
`convert_epoch_interval_name_to_position_interval_name`.

`PositionIntervalMap` links an epoch interval to its position interval
(`pos N valid times`). The error means there is no row for the epoch.
`DLCPoseEstimation` already tries to create one, so calling the converter again
rarely helps. Find which input is missing instead:

```python
from spyglass.common import (
    IntervalList, PositionIntervalMap, PositionSource, RawPosition, TaskEpoch,
)

session = {"nwb_file_name": nwb_file}

# 1. The epoch must map to exactly one interval name
epoch_intervals = (TaskEpoch & {**session, "epoch": epoch}).fetch("interval_list_name")
print("epoch interval:", epoch_intervals)

# 2. That name must exist in IntervalList. Position intervals, if any, too
names = (IntervalList & session).fetch("interval_list_name")
print("missing:", set(epoch_intervals) - set(names))
print("position intervals:", [n for n in names if n.startswith("pos ")])

# 3. The map. An empty position_interval_name means "looked, found none".
#    Its key is nwb_file_name + interval_list_name, not epoch.
print(PositionIntervalMap & session)
print(len(PositionSource & session), len(RawPosition & session))
```

| Result | Meaning | Action |
| --- | --- | --- |
| Zero or several epoch intervals, or a missing name | the epoch cannot be mapped | fix the ingestion of `TaskEpoch` / `IntervalList` |
| Position data is in the NWB file but `PositionSource` / `RawPosition` are empty | position was not ingested | ingest it, then populate again |
| Position intervals exist but the map is empty | their times do not match one epoch (tolerance about 0.5 s) | compare `valid_times` of both intervals |
| No position data in the file | the session is DLC-only | not an error, see below |

**DLC-only sessions** work without `RawPosition`. The converter returns an empty
list (test with `if not result`), and `DLCPoseEstimation` uses the video
timestamps. `DLCCentroid` and `DLCOrientation` use `RawPosition` only for
metadata. If a later stage fails, look for a missing body part or cohort row. Do
not insert a made-up `RawPosition` row.

## Gotcha — DLC env vars must be set in the kernel

Paths such as `None/<video>.mp4`, or `TypeError` from `Path(None)`, mean the DLC
directories are not configured. IDE and SSH kernels often do not read the login
profile, so `export` lines there are missing.

```python
from spyglass.settings import dlc_project_dir, dlc_video_dir, dlc_output_dir
print(dlc_project_dir, dlc_video_dir, dlc_output_dir)
```

Set them in `dj.config["custom"]["dlc_dirs"]`, which every kernel reads. See
[setup_config.md](setup_config.md). The environment variables are
`DLC_PROJECT_DIR`, `DLC_VIDEO_DIR` and `DLC_OUTPUT_DIR`. `DLC_PROJECT_PATH` is
only a fallback for the base directory. Restart the kernel after a change.

HDF5 file locking must be off on shared file systems. Spyglass sets
`HDF5_USE_FILE_LOCKING=FALSE` by default when it loads.

## DLC: `test_mode` string vs bool gotcha

**Symptom:** `DLCModelTraining.populate()` finishes in minutes with an unusable
model, and the log shows a maximum of 2 iterations.

That limit applies when Spyglass runs in test mode:

```python
from spyglass.settings import test_mode
print(repr(test_mode))      # must be False (bool)
```

- `True`: remove `test_mode` from the `custom` section of the DataJoint config.
- `'false'` (a string, so it counts as true): the install does not convert the
  setting. Store the boolean `false` in the config, and update Spyglass.
- `False`: test mode is not the cause. Check `maxiters` in the
  `DLCModelTraining` params and the iteration limits in the DLC project's
  `config.yaml`.

Restart the kernel after changing the config.
