<!-- pipeline-version: v1 -->
# MoSeq Pipeline

Groups body part poses, trains a motion-sequencing (MoSeq) model on them, then
uses the model to label behavioral syllables. To make the pose rows, see
[position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md). For how group tables
work, see [group_tables.md](group_tables.md).

## Contents

- [Overview](#overview)
- [Pipeline Flow](#pipeline-flow)
- [Example](#example)
- [Key Tables](#key-tables)
- [Dependency: keypoint_moseq](#dependency-keypoint_moseq)

## Overview

There are two phases, always in this order: **train** a model on a group of poses,
then **apply** it to one pose entry, which can be in or outside the training set.

The pose source must provide both `fetch_pose_dataframe()` and
`fetch_video_path()`. Of the `PositionOutput` sources, only `DLCPosV1` does.
`TrodesPosV1` and `CommonPos` have no pose, and `ImportedPose` has no video path.

## Pipeline Flow

```text
PositionOutput.DLCPosV1 → PoseGroup (+ PoseGroup.Pose, one row per merge_id)
                              ↓
MoseqModelParams ───→ MoseqModelSelection → MoseqModel (training)
                                                ↓
PositionOutput (pose to label) ──→ MoseqSyllableSelection → MoseqSyllable
```

## Example

Tutorial: `60_MoSeq.ipynb`.

```python
from spyglass.position import PositionOutput
from spyglass.behavior.v1.core import PoseGroup
from spyglass.behavior.v1.moseq import (
    MoseqModel, MoseqModelParams, MoseqModelSelection,
    MoseqSyllable, MoseqSyllableSelection,
)

# --- Train ---

# 1. The DLC pose to train on. The full DLC key also has cohort, centroid and
#    orientation fields, so a video + model key can match several rows.
candidates = PositionOutput.DLCPosV1 & {
    "nwb_file_name": nwb_file, "epoch": epoch, "dlc_model_name": dlc_model_name,
}
if len(candidates) != 1:
    raise ValueError(f"need one DLC entry, got {len(candidates)}:\n{candidates}")
pose_merge_id = candidates.fetch1("merge_id")

# 2. Group. Group names are global, not per session, so make them specific.
#    List the body parts explicitly: MoseqSyllableSelection raises TypeError on None.
bodyparts = ["nose", "forelimbL", "forelimbR",
             "spine1", "spine3", "spine5", "tailBase"]
group_key = {"pose_group_name": "ratA_run1_v1"}
pose_merge_ids = [pose_merge_id]        # add more to train across epochs
if not (PoseGroup & group_key):
    PoseGroup().create_group(
        group_name=group_key["pose_group_name"],
        merge_ids=pose_merge_ids,
        bodyparts=bodyparts,
    )
members = set((PoseGroup.Pose & group_key).fetch("pose_merge_id"))
if members != set(pose_merge_ids):
    raise ValueError("this group name is taken by a different set of poses")

# 3. Params
params_key = {"model_params_name": "kappa1e4_v1"}
MoseqModelParams().insert1({
    **params_key,
    "model_params": {
        "skeleton": [["nose", "spine1"], ["spine1", "forelimbL"],
                     ["spine1", "forelimbR"], ["spine1", "spine3"],
                     ["spine3", "spine5"], ["spine5", "tailBase"]],
        "kappa": 1e4,               # higher = longer syllables
        "num_ar_iters": 50,
        "num_epochs": 50,
        "anterior_bodyparts": ["nose"],
        "posterior_bodyparts": ["tailBase"],
        "target_variance": 0.9,
    },
}, skip_duplicates=True)         # keeps the old values if the name exists

# 4. Train
model_key = {**group_key, **params_key}
MoseqModelSelection().insert1(model_key, skip_duplicates=True)
MoseqModel.populate(model_key)
assert len(MoseqModel & model_key) == 1, "training did not complete"

# --- Apply ---

# 5. Label one pose entry
label_key = {**model_key, "pose_merge_id": pose_merge_id}
MoseqSyllableSelection().insert1(label_key, skip_duplicates=True)
MoseqSyllable.populate(label_key)
assert len(MoseqSyllable & label_key) == 1, "labeling did not complete"

# 6. Load: one row per video frame
syllable_df = (MoseqSyllable & label_key).fetch1_dataframe()
# syllable, centroid x, centroid y, heading, and latent states if present
```

`kappa` and the number of epochs need tuning for your data. Compare the syllable
durations and the grid movies before using the labels.

**Use a new `model_params_name` for every change.** With the old name, the insert
keeps the stored values, `populate` finds nothing to do, and you read the old model's
syllables. Check with `(MoseqModelParams & params_key).fetch1("model_params")`.

## Key Tables

**PoseGroup** (Manual; key `pose_group_name`; part `PoseGroup.Pose` with
`pose_merge_id`)

- `create_group` on an existing name warns and returns **without adding
  anything**. Use a new name for a different set of poses.
- `fetch_pose_datasets(key)` returns a dict of dataframes keyed by video name.
  With `format_for_moseq=True` it returns a tuple of two dicts, coordinates and
  confidences.
- `fetch_video_paths(key)` returns the video paths.

**MoseqModelParams** (Lookup, no shipped rows; key `model_params_name`). To
continue training a model, use
`make_training_extension_params(model_key, num_epochs=...)`. It inserts a new
params row that starts from the trained model.

**MoseqModel** (Computed). `fetch_model(key)` returns the model. For checking it:
`analyze_pca()`, `generate_trajectory_plots()`, `generate_grid_movies()`.

**MoseqSyllableSelection** (Manual; key `pose_merge_id` plus the model key;
`num_iters`, default 500). The tutorial uses `num_iters=3` to run fast. Keep the
default for real labels. `num_iters` is not in the key, so an existing row keeps its
value; check `(MoseqSyllableSelection & label_key).fetch1("num_iters")`. The insert raises `ValueError` when the pose lacks a body
part the model was trained on.

**MoseqSyllable** (Computed). `fetch1_dataframe()`.

## Dependency: keypoint_moseq

`keypoint_moseq` is optional. `PoseGroup` works without it; training and labeling
do not. Install it with an extra, quoted because zsh expands brackets:
`pip install 'spyglass-neuro[moseq-cpu]'` or `'spyglass-neuro[moseq-gpu]'`. See
[setup_install.md](setup_install.md) and [dependencies.md](dependencies.md).

If it is missing, `ImportError: keypoint_moseq is required for MoSeq operations`
appears at `populate()`, or `ModuleNotFoundError: keypoint_moseq` already at
import, depending on the install. You do not normally call `kpms` yourself.
