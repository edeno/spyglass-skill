# Group Tables

Group tables aggregate many upstream rows under one stable key, often user-named, so downstream pipelines can foreign-key the *group* instead of the underlying rows. Different shape from merge tables; different problem solved. This file is the landing target when a question references a `*Group` table or talks about "grouping units / electrodes / position streams together for one downstream analysis."

## Contents

- [What is a group table?](#what-is-a-group-table)
- [Why they exist](#why-they-exist)
- [Concrete examples in Spyglass](#concrete-examples-in-spyglass)
- [Group vs. merge — quick comparison](#group-vs-merge--quick-comparison)
- [Semantic subsets before create_group](#semantic-subsets-before-create_group)
- [Worked example](#worked-example)
- [Cross-references](#cross-references)

## What is a group table?

A group table is a `dj.Manual` (occasionally `dj.Lookup`) paired with a `dj.Part` table whose rows reference the upstream entities being grouped. The most common PK shape is a user-supplied name plus the session it belongs to, but exceptions exist: `PoseGroup` is **global** and keyed only on `pose_group_name` (`behavior/v1/core.py:19-23`), and `SortGroup` keys on `(nwb_file_name, sort_group_id)` — an integer ID, not a user name (`spikesorting/v1/recording.py:34-42`). Don't assume `<name> + nwb_file_name` for every group table; look at the heading. The general shape:

```
class FooGroup(SpyglassMixin, dj.Manual):
    definition = """
    -> Session
    foo_group_name: varchar(80)
    """

    class Member(SpyglassMixinPart):
        definition = """
        -> master
        -> SomeUpstreamTable
        """
```

Downstream tables foreign-key `FooGroup` (the master). The part rows do **not** "come along automatically" — a downstream table that FKs the master sees the master's PK fields and gets the natural join with the part only when something explicitly references the part table. Most groups expose a helper method on the master that materializes the membership list when needed (`SortedSpikesGroup.fetch_spike_data` at `spikesorting/analysis/v1/group.py:288-296` queries `SortedSpikesGroup.Units` directly), or the consumer joins the part table inline (`*Group * Group.Member`) inside `make()`. The user picks the group name; the framework manages the cardinality of the master row, but accessing members is an explicit step.

## Why they exist

Many analyses operate on a *set* of upstream rows that are conceptually one input but live in many DataJoint rows. Concrete cases:

- A decoding run consumes spike times from a chosen subset of sorted units across multiple sort groups. Without grouping, the decoding selection table would need a multi-row primary key with one row per unit — every fetch would have to re-aggregate.
- The same decoding run uses one or more position streams (head, body, nose). Each is a separate row in `PositionOutput`; the analysis treats them as one position vector.

A group table assigns the user's chosen subset a single name. Downstream selection rows then carry one foreign key (the group name) instead of N (one per upstream row), which keeps the dependency graph readable and the `populate()` call cardinality sane.

## Concrete examples in Spyglass

| Group table | Part table | Upstream entities grouped | Downstream consumers |
|-------------|------------|---------------------------|----------------------|
| `SortedSpikesGroup` (`spyglass/spikesorting/analysis/v1/group.py`) | `SortedSpikesGroup.Units` | merge keys from `SpikeSortingOutput` (one row per sorted unit set) | `SortedSpikesDecodingSelection`, `MuaEventsV1` (FKs `SortedSpikesGroup` directly at `mua/v1/mua.py:66`; no `MuaEventsV1.Selection` part exists) |
| `UnitWaveformFeaturesGroup` (`spyglass/decoding/v1/clusterless.py:45-55`) | `UnitWaveformFeaturesGroup.UnitFeatures` | merge keys from `UnitWaveformFeatures` (one row per per-unit waveform-feature set) | `ClusterlessDecodingSelection` (full clusterless flow → [decoding_pipeline.md](decoding_pipeline.md)) |
| `PositionGroup` (`spyglass/decoding/v1/core.py`) | `PositionGroup.Position` | merge keys from `PositionOutput` (one row per position stream) | `SortedSpikesDecodingSelection`, `ClusterlessDecodingSelection` |
| `PoseGroup` (`spyglass/behavior/v1/core.py:16-29`) | `PoseGroup.Pose` | merge keys from `PositionOutput` for pose-bearing parts (DLCPosV1 etc.) — global, *not* session-scoped (PK is just `pose_group_name`) | `MoseqModelSelection`, `MoseqSyllableSelection` (full MoSeq flow → [behavior_pipeline.md](behavior_pipeline.md)) |
| `UnitSelectionParams` (`spyglass/spikesorting/analysis/v1/group.py`) | — | label-filter parameters (e.g. `all_units`, `exclude_noise`) referenced from `SortedSpikesGroup`'s primary key | `SortedSpikesGroup` |

`UnitSelectionParams` is a parameter table referenced *from* `SortedSpikesGroup`'s PK rather than a group itself; it's listed here because it's part of the same end-to-end "group some units for decoding" flow — picking a label filter is one of the inputs the group is built from.

## Group vs. merge — quick comparison

Same suffix conventions live nearby (`*Group` vs. `*Output`), and both involve a master + part shape, but the problem they solve is different.

| | Merge table | Group table |
|---|---|---|
| Rows aggregated | Different *versions* of one analysis (v0 vs v1, sorter A vs sorter B). One row per version per upstream input. | Multiple upstream entities grouped into one named set. One row per member. |
| PK shape on master | `merge_id` only | Per-table; user-supplied. `SortedSpikesGroup` keys on `(nwb_file_name, unit_filter_params_name, sorted_spikes_group_name)` (`spikesorting/analysis/v1/group.py:95-97` — note the `-> UnitSelectionParams` FK in the PK). `PositionGroup` keys on `(nwb_file_name, position_group_name)` only (`decoding/v1/core.py:130`). Downstream-FK or `create_group(...)` callers must supply the right tuple — `unit_filter_params_name` is required for SortedSpikesGroup and is a common omission. |
| Downstream FK target | The master's `merge_id` (opaque UUID) | The group name (semantic, user-readable) |
| Helper methods | `merge_get_part`, `merge_restrict`, `merge_get_parent`, `merge_delete` | `create_group()` instance method on the master |
| Common landmines | Classmethod-discard on restricted relations, silent-no-op on `& {nwb_file_name: ...}` (see [merge_methods.md](merge_methods.md)) | Re-creating an existing group has different per-table behavior — must delete first or pick a new name; downstream-name reuse not enforced. Source-verified split: `SortedSpikesGroup.create_group` raises; `PositionGroup.create_group` logs and returns; `UnitWaveformFeaturesGroup.create_group` warns and returns; `PoseGroup.create_group` warns and returns. None of these are append-like (see SortedSpikesGroup section below for the full pattern). |

Use a merge when you have *interchangeable* implementations of one analysis. Use a group when you have *several distinct entities* that one downstream analysis needs as a unit.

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

Group a session's v1 sorted-unit sets at a selected curation into one `SortedSpikesGroup`, then point a sorted-spikes decoding run at it. This example applies a unit-label filter; it does not select a brain region or cell type.

```python
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput
from spyglass.spikesorting.analysis.v1.group import (
    SortedSpikesGroup,
    UnitSelectionParams,
)

# 1. Resolve through the v1 selection tables: the CurationV1 merge part
#    has sorting_id + curation_id, but no nwb_file_name. A bare
#    merge_restrict session filter therefore cannot find these rows.
nwb_file = "j1620210710_.nwb"
curation_id = 0  # Initial curation; choose the intended curation for your analysis.
merge_ids = SpikeSortingOutput().get_restricted_merge_ids(
    {"nwb_file_name": nwb_file, "curation_id": curation_id},
    sources=["v1"],
    restrict_by_artifact=False,  # Session-wide lookup, no artifact-interval filter.
)
# The group part uses the renamed FK; pass only the member identifier.
candidate_units = [{"spikesorting_merge_id": mid} for mid in merge_ids]
print(len(candidate_units), "candidate unit sets")
if not candidate_units:
    raise ValueError("No matching v1 unit sets; inspect the selection before creating a group")

# 2. Pick a parameter row that tells the group how to filter labels.
#    UnitSelectionParams ships defaults like "all_units" and "exclude_noise".
UnitSelectionParams().insert_default()  # Ensure defaults exist on a fresh database.
filter_name = "exclude_noise"

# 3. Inspect before write — is the group name already taken?
group_name = "session_units_exclude_noise"
existing = SortedSpikesGroup & {
    "nwb_file_name": nwb_file,
    "sorted_spikes_group_name": group_name,
    "unit_filter_params_name": filter_name,
}
print(len(existing), "existing rows for this group key")

# 4. Create the group. create_group() inserts the master row and all
#    part rows in one call; it raises if a row with the same
#    (nwb_file_name, unit_filter_params_name, sorted_spikes_group_name)
#    triple already exists (`spikesorting/analysis/v1/group.py:119-125`).
#    The same group_name CAN coexist under a different
#    unit_filter_params_name — they're distinct rows by PK
#    (`spikesorting/analysis/v1/group.py:95-97`). HOWEVER:
#    `SortedSpikesGroup.fetch_spike_data` only restricts the Units
#    part by (`nwb_file_name`, `sorted_spikes_group_name`)
#    (`spikesorting/analysis/v1/group.py:318-322`) — it does NOT filter
#    by `unit_filter_params_name`. If two rows share a group_name
#    under different filter params, fetch_spike_data merges their
#    units silently. Keep `sorted_spikes_group_name` unique per
#    session unless you've verified the helper behavior matches
#    your intent.
SortedSpikesGroup().create_group(
    nwb_file_name=nwb_file,
    group_name=group_name,
    unit_filter_params_name=filter_name,
    keys=candidate_units,
)

# 5. Downstream: a decoding selection FKs the group, not the units.
group_key = {
    "nwb_file_name": nwb_file,
    "sorted_spikes_group_name": group_name,
    "unit_filter_params_name": filter_name,
}
print((SortedSpikesGroup & group_key).fetch1())
print(len(SortedSpikesGroup.Units & group_key), "units in the group")
```

The decoding-selection insert then takes `group_key` as one foreign-key block; `SortedSpikesDecodingSelection` declares `-> SortedSpikesGroup`. The part rows are *not* implicitly carried by the master FK — the decoding `make()` materializes them by calling `SortedSpikesGroup.fetch_spike_data(key, return_unit_ids=True)` (the second positional is `time_slice`, an optional interval defaulting to `None`, not a time vector — for a time-vector API use `get_spike_indicator(key, time)` / `get_firing_rate(key, time)`), which queries `SortedSpikesGroup.Units` explicitly (`spikesorting/analysis/v1/group.py:318`).

## Cross-references

- [merge_methods.md](merge_methods.md) — sister concept. Classmethod-discard is the merge-table footgun where a restricted relation is silently dropped because the method is a `@classmethod` that ignores `self`. Group-master methods need to be checked individually: `SortedSpikesGroup.fetch_spike_data(key, ...)` is a `@classmethod`, but it takes `key` as an explicit argument and routes through `get_fully_defined_key(key)` (`spikesorting/analysis/v1/group.py:288, 313`), so the merge-style classmethod-discard footgun doesn't apply there. The general rule still holds: don't rely on relation restrictions reaching the method body unless the method is documented as instance- or restriction-aware.
- [common_tables.md](common_tables.md) — `Session`, the common upstream FK for most session-scoped group masters; check the per-table heading for exceptions (e.g. `PoseGroup` is global and does not FK `Session`; `UnitSelectionParams` is a parameter table referenced from `SortedSpikesGroup`'s PK, not a group master).
- [spyglassmixin_methods.md](spyglassmixin_methods.md) — `cautious_delete` semantics apply to groups; deleting a group cascades to its part rows.
- [decoding_pipeline.md](decoding_pipeline.md) — `SortedSpikesDecodingSelection` and `ClusterlessDecodingSelection` are the canonical downstream consumers.
- [mua_pipeline.md](mua_pipeline.md) — `MuaEventsV1` consumes `SortedSpikesGroup` directly (no `Selection` part).
