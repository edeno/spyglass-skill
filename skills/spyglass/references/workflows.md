<!-- pipeline-version: v1 -->
# Cross-Pipeline Recipes

Recipes that combine several pipelines' tables. For one pipeline, use its own reference; for query syntax, [datajoint_api.md](datajoint_api.md); for empty or unexpected results, [cardinality_debugging.md](cardinality_debugging.md).

## Contents

- [What exists for a session](#what-exists-for-a-session)
- [Find data by experimenter or brain region](#find-data-by-experimenter-or-brain-region)
- [Loop over many sessions](#loop-over-many-sessions)
- [Interval arithmetic](#interval-arithmetic)

## What exists for a session

```python
from spyglass.common import IntervalList
from spyglass.decoding import DecodingOutput
from spyglass.lfp import LFPOutput
from spyglass.position import PositionOutput
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput

sess = {"nwb_file_name": nwb_file}

print((IntervalList & sess).fetch("interval_list_name"))
for Master in (PositionOutput, LFPOutput, DecodingOutput):
    found = Master.merge_restrict(sess)               # None when nothing matches
    print(Master.__name__, 0 if found is None else len(found))

# Sorting needs its own helper: v1 curations carry no nwb_file_name, so
# merge_restrict(sess) silently leaves them out.
v1_ids = SpikeSortingOutput().get_restricted_merge_ids(
    sess, sources=["v1"], restrict_by_artifact=False)
print("SpikeSortingOutput v1", len(v1_ids))
```

`LinearizedPositionOutput.LinearizedPositionV1` also lacks a session field. Which fields each source accepts is in [merge_methods.md](merge_methods.md).

## Find data by experimenter or brain region

```python
from spyglass.common import BrainRegion, Electrode, Session
from spyglass.lfp import LFPElectrodeGroup, LFPOutput

sessions = (Session.Experimenter & {"lab_member_name": name}).fetch("nwb_file_name")

# LFP is keyed by LFP electrode group, so go region -> electrodes -> group.
# region_name lives on BrainRegion; Electrode & {"region_name": ...} is ignored.
ca1 = Electrode & (BrainRegion & {"region_name": "CA1"})
members = LFPElectrodeGroup.LFPElectrode & ca1.proj()
groups = (LFPElectrodeGroup & members.proj()).fetch("KEY")
for group in groups:
    found = LFPOutput.merge_restrict(group)
    if found is not None:
        print(group, len(found))
```

A group that contains a CA1 electrode may contain others too. Keep only the CA1 `electrode_id`s from `members` when you use the data.

## Loop over many sessions

Record what was skipped and why. A silent `continue` turns a missing session into a wrong average.

```python
results, skipped = {}, {}
for sess in (Session & {"subject_id": subject}).fetch("KEY"):
    key = {**sess, "interval_list_name": interval_name, "trodes_pos_params_name": params_name}
    part = PositionOutput.TrodesPosV1 & key
    if len(part) != 1:
        skipped[sess["nwb_file_name"]] = len(part)
        continue
    merge_key = part.fetch1("KEY")
    results[sess["nwb_file_name"]] = (PositionOutput & merge_key).fetch1_dataframe()
print(len(results), "loaded; skipped (matching rows):", skipped)
```

Naming the source part avoids mixing Trodes and DLC position in one analysis. If the source may vary, use `merge_get_part(key, multi_source=True) or []`: it returns a list of parts, or `None` when nothing matches.

## Interval arithmetic

Use the `Interval` class instead of writing loops; it handles overlaps and boundaries. It takes an `(N, 2)` array of start and stop times in seconds.

```python
from spyglass.common import IntervalList
from spyglass.common.common_interval import Interval
from spyglass.ripple.v1.ripple import RippleTimesV1

rel = RippleTimesV1 & ripple_key       # needs the full key: LFP band, ripple params, pos_merge_id
assert len(rel) == 1
ripples = rel.fetch1_dataframe()[["start_time", "end_time"]].to_numpy()
run = (IntervalList & {"nwb_file_name": nwb_file,
                       "interval_list_name": "run1"}).fetch1("valid_times")

long_ripples_in_run = Interval(ripples).intersect(run).by_length(min_length=0.050)
long_ripples_in_run.times              # back to an (N, 2) array
```

If importing `Interval` fails, the installed version is older and has module-level functions in the same module instead (`interval_list_intersect`, `interval_list_union`). If importing those fails, use the `Interval` methods.
