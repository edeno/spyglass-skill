# External Dependencies Reference

How Spyglass uses its main external packages, and what to check when a version mismatch breaks something. For installing or creating an environment, see [setup_install.md](setup_install.md).

## Contents

- [Which packages come with Spyglass](#which-packages-come-with-spyglass)
- [NWB files](#nwb-files)
- [SpikeInterface](#spikeinterface)
- [Decoding and analysis packages](#decoding-and-analysis-packages)

## Which packages come with Spyglass

The installed version's own requirements are the source of truth. Read them rather than guessing:

```bash
python - <<'PY'
from importlib.metadata import requires, version
print(version("spyglass-neuro"))
print(*requires("spyglass-neuro"), sep="\n")
PY
```

| Installed by | Packages |
| --- | --- |
| Core | `datajoint`, `pynwb`, `hdmf`, `spikeinterface`, `probeinterface`, `sortingview`, `non-local-detector`, `track-linearization`, `position-tools`, `ripple-detection`, and the NWB extensions `ndx-franklab-novela`, `ndx-optogenetics`, `ndx-ophys-devices`, `ndx-pose` |
| `[dlc]` | `deeplabcut`, `ffmpeg` |
| `[moseq-cpu]` or `[moseq-gpu]` | `keypoint-moseq`, `jax-moseq`, `jax` |
| `[kachery-legacy]` (deprecated), or `[kachery-cloud]` on versions without it | `kachery-cloud` and related packages, needed for Kachery sharing and [FigURL](figurl.md) |
| Not installed by Spyglass | `pynapple`, needed for `fetch_pynapple()` |

Several pins are deliberate: SpikeInterface 0.99 needs `numpy<2` and `scipy<1.13`, and optogenetics ingestion reads the `ndx-ophys-devices` 0.3 layout. If installing something else upgrades one of these, reinstall Spyglass's requirements or use a separate environment instead of patching Spyglass.

## NWB files

Most raw and computed data live in NWB files, and tables store the object IDs. `fetch_nwb()` works only on tables that reference `Nwbfile` or `AnalysisNwbfile` (or set `_nwb_table`); others raise `NotImplementedError`. It returns a list with one dict per row.

```python
rel = LFPV1 & key
assert len(rel) == 1
lfp = rel.fetch_nwb()[0]["lfp"]        # an NWB ElectricalSeries
data, timestamps = lfp.data[:1000], lfp.timestamps[:1000]
```

Slice large series before loading them. Parameter, selection and interval tables have no NWB file to fetch.

**Decoding results are not NWB.** They are `xarray` netCDF files with a pickled classifier; use `DecodingOutput.fetch_results(key)` and `DecodingOutput.fetch_model(key)`.

## SpikeInterface

Used for preprocessing, sorting, waveforms, metrics and curation. Spyglass returns SpikeInterface objects:

```python
recording = SpikeSortingOutput().get_recording({"merge_id": merge_id})
sorting = SpikeSortingOutput().get_sorting({"merge_id": merge_id})

traces = recording.get_traces(start_frame=0, end_frame=1000)
unit_ids = sorting.get_unit_ids()
spike_train = sorting.get_unit_spike_train(unit_id=unit_ids[0])
```

**A parameter row doesn't mean the sorter is installed.** `SpikeSorterParameters` gets a `default` row for every sorter SpikeInterface has a wrapper for. List what this environment can run:

```python
import spikeinterface.sorters as sis

print(sis.installed_sorters())     # available_sorters() lists wrappers only
```

**Check the version before debugging sorter or metric errors.** SpikeInterface changes its API between minor releases, and Spyglass supports a narrow range. These usually mean the installed version is outside it:

- `module 'spikeinterface' has no attribute 'WaveformExtractor'`
- `NumpySorting` has no attribute `from_unit_dict`
- `got an unexpected keyword argument` or `got multiple values for keyword argument` from a SpikeInterface function

```bash
python -c 'import spikeinterface; print(spikeinterface.__version__)'
```

Compare it with the requirement printed by the command in the first section, and reinstall within that range. If the version is in range, check the parameter row being passed instead.

## Decoding and analysis packages

Prefer the Spyglass table methods. Import these packages directly only for work outside the pipeline.

| Package | Used for | Reach it through |
| --- | --- | --- |
| `non_local_detector` | State-space decoding | [decoding_pipeline.md](decoding_pipeline.md) |
| `track_linearization` | 2D to 1D position (`make_track_graph`, `plot_track_graph`) | [linearization_pipeline.md](linearization_pipeline.md) |
| `position_tools` | Speed, distance, smoothing, interpolation | [position_pipeline.md](position_pipeline.md) |
| `ripple_detection` | Ripples and multiunit events | [ripple_pipeline.md](ripple_pipeline.md), [mua_pipeline.md](mua_pipeline.md) |
| `deeplabcut` | Pose estimation | [position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md) |
| `keypoint_moseq` | Behavioral syllables | [behavior_pipeline.md](behavior_pipeline.md) |

Decoding results are `xarray` datasets. Posteriors have a stacked `state_bins` dimension:

```python
results = DecodingOutput.fetch_results(key)
interval_0 = results.where(results.interval_labels == 0, drop=True)
position_posterior = results.acausal_posterior.unstack("state_bins").sum("state")
```
