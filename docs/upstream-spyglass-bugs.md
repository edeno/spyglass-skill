# Upstream Spyglass bugs

Bugs in [LorenFrankLab/spyglass](https://github.com/LorenFrankLab/spyglass) found while checking this skill against the source. **None of these has been reported upstream.**

Checked against Spyglass `master` at 9e1b7360c (2026-12-17) with DataJoint 0.14.9. Nothing was run against a lab database. "How we know" says what the evidence is:

- **Run**: the Spyglass code was executed with the database mocked, or on throwaway files.
- **MySQL**: the same steps were run on a throwaway MySQL server with small tables shaped like the Spyglass ones.
- **Read**: found by reading the source, not executed.

When one is fixed, delete its entry and the advice in the skill that works around it.

## Deleting

| # | Where | What happens | How we know | Skill advice that depends on it |
| --- | --- | --- | --- | --- |
| 1 | `utils/dj_merge_tables.py`, `Merge.delete` (also reached by `merge_delete`) | Passes `force_parts=True` to `Part.delete`, which doesn't accept it: `TypeError: ... unexpected keyword argument 'force_parts'`. Nothing is deleted | Run | `SKILL.md`, `destructive_operations.md`, `merge_methods.md` |
| 2 | same file, `merge_delete_parent(dry_run=False)` | After deleting the merge rows, calls the Spyglass delete on a plain `FreeTable`: `AttributeError: 'FreeTable' object has no attribute 'cautious_delete'`. The source rows stay | Run | `destructive_operations.md` |
| 3 | same file, `merge_delete_parent` → `_merge_restrict_parents` | Uses the default `add_invalid_restrict=True`, so a restriction on a field a part lacks selects every row of that source | Restriction run, rest read | `destructive_operations.md` |
| 4 | same file, `_merge_restrict_parts` | Pops `source` from the caller's dict. `merge_delete_parent` then reuses that dict without it, so its second lookup can match every source | Removal run, effect read | none |
| 5 | `utils/mixins/cautious_delete.py`, `cautious_delete` | After the delete returns, removes every unused tracked file in the raw and analysis stores, even if the user answered "no" | Read | `SKILL.md`, `destructive_operations.md` |
| 6 | same file, `delete` | Drops the return value of `cautious_delete`, so `delete(dry_run=True)` returns `None`. `cautious_delete(dry_run=True)` returns unused files but never the rows | First part run, second read | `destructive_operations.md` |
| 7 | `utils/dj_merge_tables.py`, `Merge.super_delete` | `super().delete` resolves to `CautiousDeleteMixin.delete`, so it doesn't bypass the check as its warning says | Run (method resolution order) | `destructive_operations.md` |
| 8 | `decoding/decoding_merge.py`, `DecodingOutput.cleanup` | Deletes every `.nc` and `.pkl` under the analysis directory that decoding tables don't register, including files from other tools. `dry_run` defaults to `False`, and a dry run still logs "Removing ..." | Read | `destructive_operations.md`, `decoding_pipeline.md` |
| 25 | `utils/dj_merge_tables.py`, `merge_delete` | With a key that matches nothing, `merge_restrict` returns `None` and the next call fails: `AttributeError: 'NoneType' object has no attribute 'fetch'`. Nothing is deleted | Read | none |
| 37 | DataJoint 0.14.9 and 0.14.10, `table.py`, `Table.delete` → `cascade` (not Spyglass) | Splits the key columns in MySQL's foreign-key error on `","` and leaves a space before every column after the first. A renamed column then drops out of the restriction, so the delete takes sibling rows too, or stops with `Exceeded maximum number of delete attempts.` It needs an error text short enough that MySQL doesn't cut it off (190 characters or so), so only short-named tables with a renamed multi-column key are affected. Two tables in one schema shorten the text. No Spyglass table is affected | MySQL: deleting 1 event removed all 6 rows of a custom table instead of 2 | `destructive_operations.md` |
| 38 | same function, `visited_masters` | Visits each master table once. When a delete reaches one merge table more than once, the later part rows go but their merge entries and everything computed from them stay. Two sources are enough, or one source by two paths, such as an interval used for encoding in one decode and for decoding in another | MySQL, with the Spyglass table definitions: deleting a session left entries in `DecodingOutput` | `destructive_operations.md` |
| 39 | same function, restriction passed to children | Reuses the target's restriction for a child whose primary key has the same field name. If the field is secondary in the target, it can mean something else in the child: the delete takes the wrong rows or stops with `Exceeded maximum number of delete attempts.` Restricting the target by its primary key avoids it | MySQL: the delete stopped; the same rows by key were deleted correctly | `destructive_operations.md` |
| 40 | `utils/mixins/cautious_delete.py`, `_check_delete_permission` | Checks only the sessions of the delete's target, not those the cascade reaches. The owner of a sort can delete a colleague's decoding that uses it | MySQL, with the Spyglass table definitions | `destructive_operations.md` |
| 41 | same function and `_get_exp_summary` | The path from `Session` can go through a table that doesn't lead to the row's session. For `LFPBandV1` and `LFPBandSelection` it goes through the v0 `LFP` table and a shared filter. When no experimenter is found, the result is empty but still counts as true, so the "Could not find a connection" warning is skipped and the delete goes ahead. `LinearizationSelection`, `LinearizedPositionV1`, `PositionOutput` and `LinearizedPositionOutput` pass through `MuaEventsV1`, and `SpikeSortingOutput` and the common `AnalysisNwbfile` pass the same way. There may be others | MySQL, with the Spyglass table definitions and no v0 `LFP` rows: a user outside the team deleted another session's `LFPBandV1` rows, and with no MUA rows another's `LinearizedPositionV1` rows | `destructive_operations.md` |

Compact check for #1, no database needed:

```python
import inspect
import datajoint as dj

print(inspect.signature(dj.Part.delete))    # no force_parts
```

## Ingestion and configuration

| # | Where | What happens | How we know |
| --- | --- | --- | --- |
| 9 | `common/populate_all_common.py`, `rollback_on_fail=True` | Rolls back with `super_delete`, which leaves the raw file's tracking row. Retrying with a corrected file of the same name should then fail with "A different version of ... has already been placed" | Read |
| 10 | `config/dj_config.py` | Passes `filename=` to `save_dj_config`, whose parameter is `output_filename`. A custom name raises `ValueError`, or is ignored for the local and global cases. With no arguments the script sets `os.environ["SPYGLASS_BASE_DIR"] = None`, a `TypeError` | Read |

## Fetching and populating

| # | Where | What happens | How we know |
| --- | --- | --- | --- |
| 11 | `spikesorting/analysis/v1/group.py`, `SortedSpikesGroup.fetch_spike_data` | Looks up group members by session and group name only, ignoring `unit_filter_params_name`. Two groups with the same name and different filters are pooled | Read |
| 12 | `spikesorting/spikesorting_merge.py`, `get_restricted_merge_ids` | For v0, renames `interval_list_name` to `sort_interval`, but the key field is `sort_interval_name`. The interval filter is silently dropped | Read |
| 13 | `utils/dj_merge_tables.py`, `merge_populate` | With no `keys`, populates the source table's whole `key_source`, ignoring any restriction on the merge table, and inserts without naming the part | Read |
| 14 | same file, `Merge.fetch_nwb` | Accepts `multi_source` and never uses it. With `return_merge_ids=True` it loops over the files of all sources so far, not just the current one | Read |
| 15 | `position/position_merge.py`, `PositionOutput.fetch1_dataframe` | Fails for `ImportedPose` entries, which have `fetch_pose_dataframe` but no `fetch1_dataframe` | Read |

## Export

| # | Where | What happens | How we know |
| --- | --- | --- | --- |
| 16 | `common/common_usage.py`, `Export.make` | Clears stale `Export.Table` rows twice and `Export.File` rows never. The second call was probably meant for `self.File` | Read |
| 17 | `utils/mixins/export.py`, `ExportMixin.is_restr` | `bool(restr) and not restr and ...` is always `False`, so during an export, chained restrictions are never combined and only the last one is logged | Run on six restriction types |
| 18 | `utils/dandi_file_updates.py`, `format_experimenter_names` | Compares two arrays with `!=` in an `if`: `ValueError` with two or more experimenters. With one, the name is never reformatted | Run on temporary HDF5 files |

## Pipelines

| # | Where | What happens | How we know | Skill advice that depends on it |
| --- | --- | --- | --- | --- |
| 19 | `spikesorting/v1/curation.py`, `CurationV1.insert_curation` | The duplicate check looks for `curation_id == -1`, a value never assigned, instead of `parent_curation_id`. Every rerun with the default parent adds another curation | Read | `spikesorting_v1_pipeline.md` |
| 20 | `lfp/analysis/v1/lfp_band.py`, `LFPBandSelection.set_lfp_band_electrodes` | The interval check restricts on `interval_name`, which `IntervalList` doesn't have. A misspelled interval passes and fails later on the foreign key | Read | `lfp_pipeline.md` |
| 21 | same file, `LFPBandV1.compute_analytic_signal`, also phase and power | Columns are named in the caller's `electrode_list` order, but the data are in band order, so an unsorted list mislabels electrodes without an error. A numpy array with several elements raises `ValueError` | Read | `lfp_pipeline.md` |
| 22 | same method | Compares `band_electrodes`, which are row numbers in the NWB electrode table, with electrode IDs. The two differ when IDs aren't 0 to N-1 | Read | none |
| 23 | `position/v1/dlc_utils.py`, `infer_output_dir` | `all([file_name, dlc_model_name, epoch])` rejects epoch 0 as missing | Read | none |
| 24 | `ripple/v1/ripple.py`, `RippleLFPSelection.set_lfp_electrodes` | The docstring says it removes existing electrodes first, but it only inserts with `replace=True`. A second call with a shorter list keeps the old electrodes | Read | `ripple_pipeline.md` |
| 26 | `spikesorting/v1/curation.py`, `CurationV1.get_merged_sorting` | Treats the merge groups read from the file as a dict: `AttributeError: 'list' object has no attribute 'items'` on any curation with stored merge groups | Read | `spikesorting_v1_pipeline.md` |
| 27 | `lfp/v1/lfp_artifact.py`, preset `none` | Sets every value to `None`. Detection computes `local_window_ms / 2` before it checks whether the threshold is `None`: `TypeError`. The preset can't be used | Read | `lfp_pipeline.md` |
| 28 | `spikesorting/v1/metric_curation.py`, `MetricCuration._compute_metric` | Passes custom parameters on only for the metrics that take `peak_sign`. Settings for the others are ignored without a warning, also in the shipped `franklab_default` row: `isi_threshold_ms` says 1.5, the metric uses 2.0 | Read | `spikesorting_v1_pipeline.md` |
| 29 | `decoding/v1/sorted_spikes.py` and `clusterless.py`, `get_ahead_behind_distance` | (a) Sums the posterior over states without dropping `Local` and `No-Spike`. Unstacking puts their probability in the last position bin, so distances for `nonlocal_*` models are wrong. (b) Pairs decoded and actual positions by row, but the actual ones also cover the encoding interval and gaps between decoding intervals. (c) For 2D models passes no `edges`: `TypeError: 'NoneType' object is not iterable` | Run: the same steps on a simulated 100 cm track gave a median position error of 47 cm, and 1.4 cm with the two states dropped. (b) 67.6 cm without a `time_slice`, 1.2 cm with one. (c) raises | `decoding_pipeline.md` |
| 30 | `spikesorting/v1/curation.py`, `_write_sorting_to_nwb_with_curation` | With `apply_merge=True`, concatenates the spike times of merged units without sorting them. `MetricCuration` then undercounts ISI violations: a negative interval is counted only once where the trains meet | Run with SpikeInterface 0.99.1: 63 short intervals unsorted, 113 sorted | `spikesorting_v1_pipeline.md` |
| 31 | same file, `_reverse_associations` (also used by `generate_curation_uri` and `MetricCuration.get_merge_groups`) | Computes `[key] + values` with an array read from the file. Stored pairs come back as `[]` when the IDs are text and raise `TypeError` when they are numbers; groups of three or more raise `ValueError`. `CurationV1.get_merged_sorting` passes a list instead of a dict and raises `AttributeError` for any stored groups, also `[]` | Run on the helper functions | `figurl.md`, `spikesorting_v1_pipeline.md` |
| 32 | `spikesorting/utils.py`, `get_group_by_shank` | Builds a `ValueError` without `raise` when a shank's reference electrodes disagree. The previous shank's reference is then used; for the first shank it raises `UnboundLocalError` | Read | `spikesorting_v1_pipeline.md` |
| 33 | `spikesorting/v1/sorting.py`, `SpikeSorterParameters` | The two `mountainsort4` presets differ only in `freq_min`, which has no effect because both set `filter` to `False` | Read | `spikesorting_v1_pipeline.md` |
| 34 | `spikesorting/v1/burst_curation.py`, `BurstPair.make` | Indexes the correlograms with `unit_id - 1`, so unit IDs that start at 0 or have gaps give the wrong pair or an `IndexError`. `plot_burst_xcorrel` in `utils_burst.py` does the same | Read | `spikesorting_v1_pipeline.md` |
| 35 | `spikesorting/v1/recording.py`, `SpikeSortingPreprocessingParameters` | `margin_ms` and `seed` are never used | Read | `spikesorting_v1_pipeline.md` |
| 36 | `common/common_filter.py`, `filter_data_nwb`, and `LFPBandV1` | Write the filtered `ElectricalSeries` without the raw series' `conversion`, so the file says volts but holds raw counts | Read | `lfp_pipeline.md` |

## Outdated documentation

- `docs/src/ForDevelopers/Management.md` says each delete call removes orphaned `IntervalList` entries. It doesn't.
- The `AnalysisRegistry` docstring in `common/common_nwbfile.py` lists `get_all_classes()`; the actual name is the `all_classes` property.
- Notebooks `02_Insert_Data` and `04_Merge_Tables` mention `delete_downstream_parts`, which no longer exists.
