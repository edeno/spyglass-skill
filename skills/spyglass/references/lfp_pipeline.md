<!-- pipeline-version: v1 -->
# LFP Pipeline

Filters raw ephys to LFP (`LFPV1` → `LFPOutput`), then to frequency bands such as
theta or ripple (`LFPBandV1`), with optional artifact detection. For ripple events,
see [ripple_pipeline.md](ripple_pipeline.md). For the effects of re-running with
new parameters, see
[destructive_operations.md](destructive_operations.md#counterfactual--recovery--parameter-swap-cascade-template).

## Contents

- [Pipeline Flow](#pipeline-flow)
- [Canonical Example](#canonical-example)
- [Sampling rates and filters](#sampling-rates-and-filters)
- [Electrode IDs and columns](#electrode-ids-and-columns)
- [LFPOutput Merge Table](#lfpoutput-merge-table)
- [Band Analysis (Phase/Power)](#band-analysis-phasepower)
- [Artifact Detection (Optional)](#artifact-detection-optional)
- [Plotting LFP](#plotting-lfp)

## Pipeline Flow

```text
Electrode → LFPElectrodeGroup ─┐
IntervalList ──────────────────┼→ LFPSelection → LFPV1 → LFPOutput.LFPV1
FirFilterParameters ───────────┘                   │            ↓
                                                   │     LFPBandSelection → LFPBandV1
                                                   ↓     (+ its own band filter)
            LFPArtifactDetectionSelection → LFPArtifactDetection
```

`LFPV1` also reads the raw signal through `Raw` when it runs, although `Raw` does
not appear in its keys. The raw NWB file must therefore be available to make the
LFP again.

## Canonical Example

```python
import numpy as np
from spyglass.common import FirFilterParameters, IntervalList, Raw
from spyglass.lfp import LFPElectrodeGroup, LFPOutput
from spyglass.lfp.v1 import LFPSelection, LFPV1

session = {"nwb_file_name": nwb_file}

# 1. The filter must exist at the raw sampling rate. The standard filter ships
#    for 20 kHz and 30 kHz.
raw_sampling_rate = int(np.round((Raw & session).fetch1("sampling_rate")))
FirFilterParameters().create_standard_filters()
filter_key = {"filter_name": "LFP 0-400 Hz",
              "filter_sampling_rate": raw_sampling_rate}
if len(FirFilterParameters & filter_key) != 1:
    raise ValueError(f"no filter for {filter_key}; register one with add_filter")

# 2. Electrodes (IDs, not positions) and interval
group_key = {**session, "lfp_electrode_group_name": "CA1_tetrodes"}
if not (LFPElectrodeGroup & group_key):
    LFPElectrodeGroup.create_lfp_electrode_group(
        nwb_file_name=nwb_file,
        group_name=group_key["lfp_electrode_group_name"],
        electrode_list=electrode_ids,
    )
members = set((LFPElectrodeGroup.LFPElectrode & group_key).fetch("electrode_id"))
if members != set(electrode_ids):
    raise ValueError("this group name is taken by a different set of electrodes")
assert len(IntervalList & {**session, "interval_list_name": interval_name}) == 1

# 3. Selection + populate. target_sampling_rate is not part of the key, so keep
#    it out of lfp_key: merge_get_part would find nothing with it.
lfp_key = {**group_key, **filter_key, "target_interval_list_name": interval_name}
LFPSelection.insert1({**lfp_key, "target_sampling_rate": 1000},
                     skip_duplicates=True)
LFPV1.populate(lfp_key)
assert len(LFPV1 & lfp_key) == 1, "populate did not complete"

# 4. Load
part = LFPOutput.merge_get_part(lfp_key)
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
merge_key = {"merge_id": part.fetch1("merge_id")}
lfp_df = (LFPOutput & merge_key).fetch1_dataframe()    # time index in seconds
```

If a selection already exists with another `target_sampling_rate`,
`skip_duplicates=True` keeps the old rate. Check the result with
`(LFPV1 & lfp_key).fetch1("lfp_sampling_rate")`.

## Sampling rates and filters

A filter is identified by name **and** the rate of the signal it is applied to
(`filter_sampling_rate`). Two rules apply at each step, and they are about
different fields:

| Step | `filter_sampling_rate` must equal | Output rate |
| --- | --- | --- |
| `LFPV1` | raw rate, rounded (20000 or 30000) | `target_sampling_rate`, default 1000 |
| `LFPBandV1` | `LFPV1.lfp_sampling_rate` (1000) | `lfp_band_sampling_rate`, at most the LFP rate |

- **The filter lookup is an exact match**, not "at least". A band filter
  registered at `fs=30000` is not found for a 1000 Hz LFP.
- **The output rate must be more than twice the highest frequency kept.** Below
  that, higher frequencies fold back (alias) into the signal. The 0-400 Hz LFP
  filter needs more than 800 Hz, and a 150-250 Hz ripple band needs more than
  500 Hz. 1000 Hz covers both and is the usual choice.
- **Rates are reduced by whole-number steps.** If the requested rate does not
  divide the input rate evenly, the stored rate differs from the request. Read it
  back from `LFPV1.lfp_sampling_rate` or the `LFPBandSelection` key.

Only `"LFP 0-400 Hz"` is shipped. Register other filters once with
`add_filter`. See what exists with
`FirFilterParameters().fetch("filter_name", "filter_sampling_rate", as_dict=True)`.
`band_edges` for a bandpass are `[low_stop, low_pass, high_pass, high_stop]`: the
pass band is the middle pair, and the outer gaps are the transitions. For a
lowpass they are `[high_pass, high_stop]`, for example `[400, 425]`.

| Common name | `band_edges` | `fs` |
| --- | --- | --- |
| `Theta 5-11 Hz` | `[4, 5, 11, 12]` | 1000 |
| `Ripple 150-250 Hz` | `[140, 150, 250, 260]` | 1000 |

Ripple detection accepts a filter only if its name contains "ripple".

## Electrode IDs and columns

- `electrode_list` always means `Electrode.electrode_id` values, not column numbers
  in the NWB data or channel names.
- An LFP electrode group is one named set per session. A band can use a subset of
  the group and any group member as reference, but not an electrode outside it.
- **`fetch1_dataframe()` columns are numbered from 0, not named by electrode.**
  Column `i` is the `i`-th electrode in ascending ID order. Rename before use:

  ```python
  ids = np.sort((LFPElectrodeGroup.LFPElectrode & group_key).fetch("electrode_id"))
  lfp_df.columns = ids
  ```

  For a band, take the IDs from `LFPBandSelection.LFPBandElectrode & band_key`.
  `ImportedLFP` keeps the order of the NWB file, so read its `electrodes` instead.

## LFPOutput Merge Table

| Part | Source |
| --- | --- |
| `LFPOutput.LFPV1` | filtered from raw data |
| `LFPOutput.ImportedLFP` | LFP already in the NWB file |
| `LFPOutput.CommonLFP` | legacy LFP |

`fetch1_dataframe()` works on all three. Band filtering accepts `LFPV1` and
`ImportedLFP`, but `set_lfp_band_electrodes` rejects `CommonLFP`.

## Band Analysis (Phase/Power)

Continues from the example above. `RippleLFPSelection` takes `LFPBandV1` rows, so
this step is also required before ripple detection.

```python
from spyglass.lfp.analysis.v1.lfp_band import LFPBandSelection, LFPBandV1

# 1. Register the band filter at the LFP rate
lfp_rate = int((LFPV1 & lfp_key).fetch1("lfp_sampling_rate"))      # 1000
FirFilterParameters().add_filter(
    filter_name="Theta 5-11 Hz", fs=lfp_rate, filter_type="bandpass",
    band_edges=[4, 5, 11, 12], comments="theta for 1 kHz LFP",
)

# 2. Selection. This method inserts the master row and the electrode rows.
band_electrode_ids = sorted(electrode_ids)[:4]
LFPBandSelection().set_lfp_band_electrodes(
    nwb_file_name=nwb_file,
    lfp_merge_id=merge_key["merge_id"],
    electrode_list=band_electrode_ids,
    filter_name="Theta 5-11 Hz",
    interval_list_name=interval_name,
    reference_electrode_list=[-1],           # -1 = no reference
    lfp_band_sampling_rate=lfp_rate,
)

# 3. Populate with the full key. A shorter one could match other bands.
band_key = {
    "lfp_merge_id": merge_key["merge_id"],
    "filter_name": "Theta 5-11 Hz",
    "filter_sampling_rate": lfp_rate,
    "nwb_file_name": nwb_file,
    "target_interval_list_name": interval_name,
    "lfp_band_sampling_rate": lfp_rate,
}
LFPBandV1.populate(band_key)
assert len(LFPBandV1 & band_key) == 1, "populate did not complete"

# 4. Load
band = LFPBandV1 & band_key
band_df = band.fetch1_dataframe()
phase_df = band.compute_signal_phase(electrode_list=band_electrode_ids)   # 0 to 2π: 0 = trough, π = peak
power_df = band.compute_signal_power(electrode_list=band_electrode_ids)   # |analytic|²
```

- **Values are raw recording counts, not microvolts**, in `LFPV1` and `LFPBandV1`
  alike. Multiply by `Raw().nwb_object({"nwb_file_name": nwb_file}).conversion` for
  volts, and by its square for power. Do this before reporting amplitudes or comparing
  recording systems. `default_difference` artifact thresholds are in counts too.
  A band made from `ImportedLFP` has that series' scale instead: use
  `(LFPOutput & merge_key).fetch_nwb()[0]["lfp"].conversion`.
- **Pass `electrode_list` as a sorted list** to `compute_signal_phase`,
  `compute_signal_power` and `compute_analytic_signal`. The data come back in
  ascending electrode order, but the columns are named in the order you gave, so an
  unsorted list puts the wrong names on the columns.
- **`reference_electrode_list`**: one value (`-1`, `[-1]` or `[k]`) applies to every
  electrode. A longer list must have one entry per electrode, in the same order as
  `electrode_list`. References must belong to the LFP group but do not have to be
  in `electrode_list`.
- **Changing electrodes or references.** Neither is in the key. If the same selection
  exists with other electrodes, step 2 raises `ValueError: LFPBandSelection already
  exists`. With the same electrodes and other references, it **keeps the old references
  without an error**; check `LFPBandSelection.LFPBandElectrode & band_key`.
- **Changing a filter.** `add_filter` skips a name and rate that exist, even if the band
  edges differ. Give the new filter a new name.
- **`IntegrityError` at step 2** usually means `interval_list_name` is misspelled.
  The method's own interval check does not catch that, so check `IntervalList`
  yourself.

## Artifact Detection (Optional)

Runs on a populated `LFPV1` entry and uses the same key plus the params name. It
does not take a merge key.

```python
from spyglass.lfp.v1 import (
    LFPArtifactDetection, LFPArtifactDetectionParameters,
    LFPArtifactDetectionSelection,
)

LFPArtifactDetectionParameters().insert_default()   # rows do not exist before this
artifact_key = {**lfp_key, "artifact_params_name": "default_difference"}
LFPArtifactDetectionSelection.insert1(artifact_key, skip_duplicates=True)
LFPArtifactDetection.populate(artifact_key)
clean_times, clean_interval_name = (LFPArtifactDetection & artifact_key).fetch1(
    "artifact_removed_valid_times", "artifact_removed_interval_list_name"
)
```

`clean_interval_name` is a UUID and is also stored in `IntervalList`, so it can be
used as `interval_list_name` in a band selection. Detection does not change the LFP
itself.

| Preset | Method |
| --- | --- |
| `default_difference` | large changes in amplitude. Needs a proportion of electrodes above threshold (`proportion_above_thresh_1st` / `_2nd`) |
| `default_mad` | amplitude above `mad_thresh` times each electrode's median absolute deviation, on more than `proportion_above_thresh` of electrodes |
| `default_difference_ref` | as the first, with referencing. Its electrode lists are placeholders, so copy it and put in your own IDs |
| `none` | don't use: `populate` fails with `TypeError`. To skip detection, use the original interval in the band selection |

All electrodes of the LFP group take part, and the result is a list of times, not
of electrodes. To exclude an electrode from the vote, make an LFP group without it.

## Plotting LFP

```python
import matplotlib.pyplot as plt

segment = lfp_df.loc[lfp_df.index[0]:lfp_df.index[0] + 2.0].iloc[:, :4]
segment.plot(subplots=True, figsize=(12, 8), xlabel="time (s)")
plt.show()
```
