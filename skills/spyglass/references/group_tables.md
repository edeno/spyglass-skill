# Group Tables

A group table gives a name to a set of upstream rows so that one downstream analysis can reference the set with a single key. Read this when a question involves a `*Group` table, or combining several units, electrodes or position streams into one input.

## Contents

- [How they work](#how-they-work)
- [Group tables in Spyglass](#group-tables-in-spyglass)
- [Group vs. merge](#group-vs-merge)
- [Semantic subsets before create_group](#semantic-subsets-before-create_group)
- [Worked example](#worked-example)

## How they work

A group is a `dj.Manual` master plus a part table with one row per member. Downstream tables reference the master only. **Members don't come along with the foreign key**: read them from the part (`SortedSpikesGroup.Units & group_key`) or with a helper such as `SortedSpikesGroup.fetch_spike_data(group_key)`.

`create_group(...)` inserts the master row and the member rows. It never appends: if the group already exists, its members stay as they were, and most versions of the method don't raise. Check first, then use a new name for different members. To replace a group, delete it, which also deletes the results built on it. Calling `.delete()` on the part table does the same; see [destructive_operations.md](destructive_operations.md).

## Group tables in Spyglass

| Group (part) | Primary key | Members | If it already exists | Used by |
| --- | --- | --- | --- | --- |
| `SortedSpikesGroup` (`.Units`) | `nwb_file_name`, `unit_filter_params_name`, `sorted_spikes_group_name` | `SpikeSortingOutput` merge IDs, as `spikesorting_merge_id` | raises `ValueError` | `SortedSpikesDecodingSelection`, `MuaEventsV1` |
| `UnitWaveformFeaturesGroup` (`.UnitFeatures`) | `nwb_file_name`, `waveform_features_group_name` | `UnitWaveformFeatures` rows | warns, unchanged | `ClusterlessDecodingSelection` |
| `PositionGroup` (`.Position`) | `nwb_file_name`, `position_group_name` | `PositionOutput` merge IDs, as `pos_merge_id` | logs, unchanged | both decoding selections |
| `PoseGroup` (`.Pose`) | `pose_group_name` only; not tied to a session | `PositionOutput` merge IDs for pose sources, as `pose_merge_id` | warns, unchanged | MoSeq selections |

`unit_filter_params_name` is easy to leave out of a `SortedSpikesGroup` key. It names a row in `UnitSelectionParams`, which filters units by curation label when the group is read. **Don't reuse a group name within a session, even with another filter**: `fetch_spike_data` looks up members by session and group name only, so it returns the units of both groups. Other tables also group rows, for example `SortGroup` and `LFPElectrodeGroup`; check the heading for their keys.

Full flows: [decoding_pipeline.md](decoding_pipeline.md), [mua_pipeline.md](mua_pipeline.md), [behavior_pipeline.md](behavior_pipeline.md).

## Group vs. merge

- **Merge table**: interchangeable *versions* of one result. Its key is an opaque `merge_id`. See [merge_methods.md](merge_methods.md).
- **Group table**: *different* rows that one analysis needs together. Its key includes a name the user chose.

## Semantic subsets before create_group

When a user asks for a group by semantic label, translate that label into concrete table keys before calling `create_group()`.

Examples of semantic labels: brain region, animal/session cohort, interval set, curation label, tetrode/shank subset, lab/team ownership.

Pattern:

1. Identify the semantic label in the prompt.
2. Find the table that owns that label or membership.
3. Walk/join from that owner table to the member rows being grouped.
4. Fetch the concrete keys or merge IDs expected by the group part table.
5. Pass only those keys to `create_group()`.

If the membership path is unresolved, inspect the declarations or use `code_graph.py`:

```bash
# Owner = table declaring the semantic label; member = table whose keys/merge_ids the group part stores.
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" path --to <OwnerTable> <GroupMemberTable>
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe <GroupMemberTable> --json
```

Do not pass all session rows or all session merge IDs and say "filter upstream if needed"; that creates the wrong group.

## Worked example

[spikesorting_v1_analysis.md § SortedSpikesGroup](spikesorting_v1_analysis.md#sortedspikesgroup) resolves the CA1 units of one session, checks that there is exactly one sort for each sort group, creates the group once and loads its spikes. Two points carry over to any group table:

- **Use the curation that has the labels.** `exclude_noise` drops units by label. The first curation (`curation_id` 0) usually has none, so grouping it keeps the noise.
- **Pass `group_key` to the downstream selection**, not the units.
