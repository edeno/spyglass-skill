<!-- pipeline-version: v1 -->

# Destructive Operations — Inspect Before Destroy

Follow [Required workflow](#required-workflow) for anything that removes rows or files. The data is often irreplaceable and shared, and one restriction typo can cascade across sessions, so an extra confirmation round is always worth it.

## Contents

- [Required workflow](#required-workflow)
- [Merge-table deletes](#merge-table-deletes)
- [Session-wide deletes](#session-wide-deletes)
- [When a delete is refused](#when-a-delete-is-refused)
- [When a user explicitly asks to bypass](#when-a-user-explicitly-asks-to-bypass)
- [File and orphan cleanup](#file-and-orphan-cleanup)
- [Counterfactual / recovery / parameter-swap cascade template](#counterfactual--recovery--parameter-swap-cascade-template)
- [`update1` on params with downstream rows](#update1-on-params-with-downstream-rows)

## Required workflow

Inspect, show, confirm, act, verify, in that order. Show and act belong in different messages, so the user has time to read.

**1. Inspect.** Nothing here writes.

```python
import datajoint as dj
from datajoint.utils import get_master
from spyglass.common.common_nwbfile import schema as nwb_schema


def preview_delete(target):
    """Count the rows that target.delete() would remove, per table. Only reads."""
    conn = target.connection
    for name in dj.list_schemas():      # include custom and colleagues' schemas
        dj.Schema(name, create_schema=False, create_tables=False)
    conn.dependencies.load(force=True)
    found, todo = {}, [(target.full_table_name, target.fetch("KEY"))]
    master = get_master(target.full_table_name)
    if master:                          # Spyglass deletes a part from its master
        start = dj.FreeTable(conn, master) & target.restriction
        todo.append((master, start.fetch("KEY")))
    while todo:
        name, keys = todo.pop()
        seen = found.setdefault(name, set())
        new = [k for k in keys if tuple(k.values()) not in seen]
        if not new:
            continue
        seen.update(tuple(k.values()) for k in new)
        table = dj.FreeTable(conn, name) & new
        for child, fk in table.children(as_objects=True, foreign_key_info=True):
            renamed = {c: p for c, p in fk["attr_map"].items() if c != p}
            rows = child & table.proj(**renamed)
            todo.append((child.full_table_name, rows.fetch("KEY")))
            master = get_master(child.full_table_name)
            if master:                  # a part row takes its master, e.g. a merge entry
                above = dj.FreeTable(conn, master) & rows.proj()
                todo.append((master, above.fetch("KEY")))
    return {name: len(rows) for name, rows in found.items() if rows}


target = Table() & key
print("ignored key fields:", set(key) - set(target.heading.names))  # must be empty
print(len(target), "rows")
print(target.fetch(as_dict=True, limit=5))
for name, n in preview_delete(target).items():
    print(n, name)

# Files that the delete will also remove from disk
for store in ("raw", "analysis"):
    unused = nwb_schema.external[store].unused()
    print(store, len(unused), [str(p) for _, p in unused.fetch_external_paths(limit=20)])
```

- **An ignored key field** means the restriction is wider than it looks: DataJoint drops dict fields the table doesn't have. Fix the key first.
- **Zero rows** means the key is wrong. Stop. **More rows than expected** also means stop and ask.
- **Use `preview_delete`, not `Table.descendants()`.** `descendants()` stops at a merge table's part, but the delete goes on through the merge master to linearization, ripple, decoding and custom tables. It also takes the whole group when one member goes, so another session's results can be in the list.
- **`.delete()` on a group's part table deletes the group.** `(SortedSpikesGroup.Units & group_key).delete()` runs from the master, so the group and every result built on it go. With a field only the part has, such as `spikesorting_merge_id`, it is refused, and the preview raises `Attribute ... is not found`. Don't use the `force=True` that the refusal suggests: it changes the members under results already computed from them. To change the members, make a new group.
- **A custom table can lose more rows than the preview shows.** If it has a short name and renames a multi-column key, such as `-> IntervalList.proj(my_interval='interval_list_name')`, a DataJoint bug also deletes its rows for the session's *other* intervals. Step 4 catches this.
- **Never delete with `dj.Top`.** The delete ignores the limit and removes every matching row; the preview counts only the limited ones.
- **It only sees schemas this account can read.** An admin sees everything. For anyone else, rows in a hidden schema make the delete fail and roll back. On a large database the preview can take minutes.
- **The file preview is not optional.** After the row delete, `.delete()` on a `SpyglassMixin` table physically removes *every* unused tracked file in the common raw and analysis stores, lab-wide (`cautious_delete.py`, `CautiousDeleteMixin.cautious_delete`). Files released by this delete go too. If the list holds files the user doesn't recognize, stop and ask whoever runs the database.
- `delete(dry_run=True)` is not a preview: it returns `None`. `cautious_delete(dry_run=True)` returns only the unused-file lists, never the rows.

**2. Show.** In one message: the table and restriction, row count, sample rows, the `preview_delete` counts, files, and the exact call you propose. `target.get_table_storage_usage(human_readable=True)` adds disk size if the table has `analysis_file_name`; on other tables it reports 0 regardless.

**3. Confirm.** Wait for a clear yes to that specific call ("yes, delete", "go ahead"). Silence, hedging, or a bare "ok" with no sign the user read the preview is not confirmation; ask again and name the call.

**4. Act.**

```python
target.delete()
```

DataJoint logs the rows deleted per table, then asks `Commit deletes?`. Have the user compare those counts with the preview. **If any count is higher than the preview, answer "no".** Lower counts can be a merge entry left behind; see [Session-wide deletes](#session-wide-deletes). Leave `safemode` on, because that prompt is the last check. (`RecordingRecompute.delete()` in v1 is different: it asks only `Delete attempt files?`, then deletes the rows without another prompt.) It needs an interactive session; if yours isn't, give the user the call to run. Answering **"no" restores the rows, but the unused-file removal still runs**, so settle the file question before calling, not at the prompt. Files behind the restored rows are still referenced, so they stay; what goes is files that were already unused, possibly someone else's.

**5. Verify.**

```python
print(len(Table() & key))              # 0
print(len(Table() & neighbor_key))     # unchanged: something that should survive
```

`drop()` (removes a whole table) and `delete_quick()` (no cascade, prompt, permission check, or file cleanup) are schema-maintenance tools, not ways to delete rows. Offer `.delete()` instead, or send the user to the schema owner.

## Merge-table deletes

`merge_delete` is a classmethod whose restriction defaults to `True`. `(PositionOutput & merge_key).merge_delete()` therefore ignores the `&` and targets **every** entry. Pass the restriction as the argument:

```python
part = PositionOutput.merge_get_part(key)      # None means no match: stop
print(part.fetch(as_dict=True))
merge_key = part.fetch1("KEY")                 # raises unless exactly one row
# Show, confirm, then:
# PositionOutput.merge_delete(merge_key)
```

This removes the merge entry and leaves the source row (e.g. `TrodesPosV1`). Resolve `SpikeSortingOutput` IDs as described in [merge_methods.md](merge_methods.md); a session filter misses v1 sorts.

- **`TypeError: ... unexpected keyword argument 'force_parts'`**: nothing was deleted. It is a bug in Spyglass, and upgrading may not help. Tell the user, and suggest they report it with the traceback and their Spyglass and DataJoint versions. Don't switch to `super_delete`, `force_permission`, or `delete_quick`. If only the merge entry should go, the safe course is to wait for a fix and make sure nobody populates with its `merge_id`.
- **The source result should go too**: delete the source row, e.g. `(TrodesPosV1 & source_key).delete()`, through the full workflow. The cascade takes the merge entry and everything downstream of it.
- **Avoid `merge_delete_parent(..., dry_run=False)`.** It can stop with `AttributeError: 'FreeTable' object has no attribute 'cautious_delete'` after the merge rows are gone, leaving the source rows. Its dry run can also list a whole source table when the restriction names a field the part lacks. Delete the source row instead.

## Session-wide deletes

`target = Nwbfile() & {"nwb_file_name": f}` is the root of everything for a session. One `.delete()` cascades through every pipeline, including merge entries. **It can leave some behind**: when the session reaches one merge table through two sources, such as `TrodesPosV1` and `DLCPosV1`, only the first source's merge entries go, and the second's stay with the results computed from them. To avoid that, first delete the session's rows in all but one of the sources, e.g. `(DLCPosV1 & {"nwb_file_name": f}).delete()`, each as its own previewed and confirmed step. Import the merge masters first ([merge_methods.md](merge_methods.md#import-merge-masters-before-cascade-deleting-upstream-keys)) and run the workflow above. In addition to step 5, check that no merge master was left without a part:

```python
# Run before and after: the numbers should not go up
for Master in (LFPOutput, PositionOutput, SpikeSortingOutput,
               LinearizedPositionOutput, DecodingOutput):
    print(Master.__name__, len(Master() - Master().parts(as_objects=True)))
```

`insert_sessions(..., reinsert=True)` performs this same delete with the prompt turned off. Inspect and confirm before running it.

## When a delete is refused

**`PermissionError: User '...' is not on a team with '...'`** means another lab member owns the session. The query is fine; the fix is to talk to the person named in the error, or to a lab admin if they have left. Don't bypass the check.

`.delete()` finds the sessions behind the rows, collects their experimenters, and requires the user to share a `LabTeam` with each one. Admins skip the check. Two setup gaps look similar and need a fix, not a bypass:

- `Please ensure all Sessions have an experimenter`: add the missing `Session.Experimenter` row.
- `Could not find exactly 1 datajoint user <name> in common.LabMember.LabMemberInfo` (`ValueError`): add the user's row, or remove the duplicate. See [setup_troubleshooting.md](setup_troubleshooting.md).

**The check does not protect everything.** It only warns, then proceeds, for tables with no path to `Session` (shared lookups such as `FirFilterParameters`) and for tables that carry the lab-member key themselves. `delete_orphans(dry_run=False)` skips it entirely. In those cases your inspection is the only safeguard.

### Cascade stops on a foreign key or missing grant

Symptoms: `Cascading deletes failed because the error message is missing foreign key information`, an `IntegrityError`, `Insufficient privileges`, or on older DataJoint `'NoneType' object has no attribute 'groupdict'`. Usually a dependent row sits in a schema this account cannot read or delete from. The transaction is rolled back. Confirm with:

```python
dj.conn().query("SHOW GRANTS FOR CURRENT_USER()").fetchall()
```

Ask the owner of the dependent rows to delete them, or ask an admin for the missing grant. Don't loop over rows swallowing exceptions: that leaves a partial delete nobody reviewed.

## When a user explicitly asks to bypass

Enter this section only when the user names `super_delete` or `force_permission=True`. A `PermissionError` alone is not such a request. Legitimate cases are narrow: an admin cleaning up after someone who left, or the data owner when the check misfires for a known reason. The full workflow still applies, including confirmation.

- **`(Table & key).delete(force_permission=True)`** skips only the team check. The prompt and file cleanup still run. Prefer this one.
- **`(Table & key).super_delete()`** also skips file cleanup. It records the bypass in `common_usage.CautiousDelete`; `warn=False` suppresses that record, so leave it on. On a merge master it bypasses nothing, despite its warning: the team check and file cleanup still run.

**Reclaiming files after `super_delete`.** The files and their tracking rows remain. What to do depends on what was deleted:

- **A computed row**, such as `TrodesPosV1`: its `AnalysisNwbfile` row is still there and still claims the file, so the snippet below won't list it. Remove the orphaned `AnalysisNwbfile` row first, with the first cleanup in the next section.
- **A `Nwbfile` or `AnalysisNwbfile` row**: the file is now unused. Run the step that was skipped:

```python
from spyglass.common.common_nwbfile import schema as nwb_schema

ext = nwb_schema.external["analysis"]      # "raw" if Nwbfile rows were deleted
unused = ext.unused().fetch_external_paths()
print(len(unused), [str(p) for _, p in unused[:20]])
# The list covers the whole lab. Compare it with what was deleted and confirm, then:
# ext.delete(delete_external_files=True)
```

`AnalysisNwbfile().cleanup()` does not reclaim the second kind: it still counts them as tracked files.

## File and orphan cleanup

These act on the whole lab, not on one user's data, so treat them as admin operations. Pass `dry_run` explicitly every time; the defaults differ.

| Call | Removes | Preview |
| --- | --- | --- |
| `AnalysisNwbfile().cleanup(dry_run=False)` (the default) | `AnalysisNwbfile` rows nothing references, and `.nwb` files with no tracking row. Includes every team's custom `AnalysisNwbfile` table. Blocks analysis inserts database-wide while it runs. | `dry_run=True` logs counts and sizes, not file names. List the rows with `AnalysisNwbfile().get_orphans()`, and with `t.get_orphans()` for each `t` in `AnalysisRegistry().all_classes` (both in `spyglass.common.common_nwbfile`). Files without a row are only counted |
| `DecodingOutput().cleanup(dry_run=False)` (the default) | **Every** `.nc` and `.pkl` under the analysis directory that has no `DecodingOutput` entry. That includes other tools' files and the results of decoding rows whose merge entry was deleted | `dry_run=True` logs each path. Compare them with `results_path` and `classifier_path` in `ClusterlessDecodingV1` and `SortedSpikesDecodingV1` |
| `Nwbfile.cleanup(delete_files=...)` | Unused raw tracking rows, plus the files if `True` | None. See below |
| `Table().delete_orphans(dry_run=False)` | Rows with no children; no team check, no record | `dry_run=True` (the default) returns them |

Deleting a computed row leaves its `AnalysisNwbfile` row and file behind; those are the orphans the first call is for. It drops the row, and the now-unused file goes with the next external-store delete.

`Nwbfile.cleanup` is destructive with either argument. Preview the store, then make **one** call:

```python
from spyglass.common.common_nwbfile import schema as nwb_schema

print(nwb_schema.external["raw"].unused().fetch_external_paths())
# Show, confirm, then:
# Nwbfile.cleanup(delete_files=True)
```

Calling it first with `delete_files=False` drops the tracking rows, after which no later call can find those files to remove them.

## Counterfactual / recovery / parameter-swap cascade template

For "what changes if I re-run with new params?", "what cascades if I delete X?", or "how do I recover from an in-place edit?", answer five things. The third is the one most often missed.

1. **The changed row.** Swapping a parameter set means a *new* row under a *new* name; old results stay under the old name. If the branch ends in a merge table, re-populating adds an entry with a new `merge_id`. For a delete: which rows go. For an in-place edit: the key is unchanged, so existing downstream rows now have wrong provenance.
2. **What must be redone.** For each affected branch, name the selection table to insert into, the computed table to populate, and the merge table that gains an entry, if there is one (ripple and MUA have none). Name tables, not "downstream pipelines".
3. **What is unaffected.** List sibling and upstream results the user can keep. For a `RippleParameters` swap: `LFPV1`, `LFPBandV1`, position, and spike sorting.
4. **How to verify the scope.** For a delete, `preview_delete` from [step 1](#required-workflow). For structure, use the commands below. They follow foreign keys, so they stop at a merge table's part; run them again from the merge master to see what lies beyond it.

   ```bash
   python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" path --down <Class>              # live database
   python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" path --down <Class> --summary  # source only
   ```

5. **What the change does to the results.** Direction and rough size, so the user can judge whether it is worth running. Raising `place_bin_size` from 2 to 5 cm gives about 2.5x fewer bins in 1D (6.25x in 2D): faster, coarser. Raising ripple `zscore_threshold` from 2 to 3 can only keep or reduce the number of events.

## `update1` on params with downstream rows

`update1()` rewrites a stored row in place. On a parameter table with populated results, those results keep the name but no longer match the values, and nothing records it. Insert a new named row instead:

```python
old, new = "default_trodes", "trodes_z3"
new_params = (RippleParameters & {"ripple_param_name": old}).fetch1("ripple_param_dict")
new_params["ripple_detection_params"]["zscore_threshold"] = 3.0
RippleParameters().insert1({"ripple_param_name": new, "ripple_param_dict": new_params})

# Recompute what existed under the old name. Add a session to the restriction to do less.
old_keys = (RippleTimesV1 & {"ripple_param_name": old}).fetch("KEY")
new_keys = [{**k, "ripple_param_name": new} for k in old_keys]
print(len(new_keys), "to compute")
if new_keys:
    RippleTimesV1.populate(new_keys)   # {"ripple_param_name": new} alone runs every combination
```

`update1()` is acceptable only when nothing downstream uses the row. Check first; any nonzero count means insert a new row:

```python
# preview_delete is defined in "Required workflow". It only reads.
preview_delete(RippleParameters() & {"ripple_param_name": "default_trodes"})
# only the RippleParameters row itself: nothing uses it
```

**If a row was already edited in place**, first establish the old values, from a notebook, a colleague, or the source defaults if the row was never customized.

- **Old values known:** put them back with `update1`, then insert the new values under a new name. Results computed between the edit and the restore used the *new* values, so they are now mislabelled: find them by the modification times of their analysis files, then delete and recompute them through the full workflow.
- **Old values unknown:** no result under that name can be trusted to match its parameters. Say so, and recompute what matters under a new name.

**Changing source defaults does not change stored rows.** `insert_default()` usually uses `skip_duplicates=True`, so an existing row stays as it is, for new sessions too. Don't edit installed Spyglass source to change an analysis setting; it affects every project in that environment.

**Verify any write before reporting it done.** Read the key back with `fetch1` or `len`. A skipped duplicate, a `PermissionError`, or a rolled-back transaction can all leave the table unchanged.
