# NWB Ingestion

Loading NWB files into Spyglass with `insert_sessions`: file names, checks after ingestion, and re-ingesting. For the tables it fills, see [common_tables.md](common_tables.md).

## Contents

- [Overview](#overview)
- [Two Filename-Convention Rules (Read First)](#two-filename-convention-rules-read-first)
- [Prerequisites](#prerequisites)
- [The Standard Flow](#the-standard-flow)
- [insert_sessions Parameters](#insert_sessions-parameters)
- [Inspecting After Ingestion](#inspecting-after-ingestion)
- [Re-ingesting a File](#re-ingesting-a-file)
- [Common Errors](#common-errors)
- [Probe / electrode conflicts from the NWB](#probe--electrode-conflicts-from-the-nwb)
- [TaskEpoch silently drops epochs on tag-format mismatch](#taskepoch-silently-drops-epochs-on-tag-format-mismatch)

## Overview

`spyglass.data_import.insert_sessions` registers a file in `Nwbfile` and fills the common tables from it: `Session`, `Subject`, `ElectrodeGroup`, `Electrode`, `Raw`, `IntervalList`, `RawPosition`, `DIOEvents`, `TaskEpoch`, and others. Walkthrough: `notebooks/02_Insert_Data.ipynb`. Background: `docs/src/Features/Ingestion.md`.

## Two Filename-Convention Rules (Read First)

1. **Give `insert_sessions` the raw name; query with the copy name.** Spyglass copies `my_session.nwb` to `my_session_.nwb` and registers the copy, so every table uses the name with the trailing underscore. Use `get_nwb_copy_filename` to convert.
2. **`skip_duplicates=True` is not appropriate for raw data ingestion.** `insert_sessions` doesn't accept it and raises `TypeError`. It is for lookup rows such as `ProbeType`. To replace an ingested session, see [Re-ingesting a File](#re-ingesting-a-file).

## Prerequisites

1. Spyglass is installed and the base directory is set. See [setup_config.md](setup_config.md).
2. The NWB file is in the raw directory, usually `$SPYGLASS_BASE_DIR/raw/`.
3. Shared rows the file doesn't describe exist already. Custom probes are the usual case:

```python
from spyglass.common import ProbeType

ProbeType.insert1(
    {
        "probe_type": "128c-4s6mm",
        "probe_description": "128 channel polymer probe, 4 shanks, 6mm",
        "manufacturer": "Lawrence Livermore National Lab",
        "num_shanks": 4,
    },
    skip_duplicates=True,
)
```

Older tutorials import from paths that no longer work. Use `from spyglass.data_import import insert_sessions` and `from spyglass.spikesorting.v1 import SortGroup`.

## The Standard Flow

```python
import spyglass.data_import as sgi

sgi.insert_sessions("my_session.nwb")

# A wildcard is accepted if it matches exactly one file
sgi.insert_sessions("j1620210710_*.nwb")

# Several files
sgi.insert_sessions(["session_01.nwb", "session_02.nwb"])
```

- Pass a file name, not a path. Any directory part is dropped and the file is looked up in the raw directory.
- The result is a list with one entry per file processed. Files already in `Nwbfile` are skipped with a warning.
- After passing a list, check that every session is in `Session`. If only the first one is there, this install stops after one file, so call `insert_sessions` in a loop.

## insert_sessions Parameters

```python
insert_sessions(
    nwb_file_names,           # str or list of str
    rollback_on_fail=False,   # on any error, delete the Nwbfile row and everything under it
    raise_err=False,          # stop at the first error instead of logging it
    reinsert=False,           # DESTRUCTIVE: delete an existing ingestion first, with no prompt
)
```

By default errors are logged and ingestion carries on with the next table. A call that returns normally can therefore leave a partial session. Always [inspect afterwards](#inspecting-after-ingestion); [populate_all_common_debugging.md](populate_all_common_debugging.md) covers reading the logged errors.

- `raise_err=True` gives a full traceback, which is best for debugging. It takes priority: no rollback happens.
- `rollback_on_fail=True` suits a first ingestion, where nothing else depends on the session yet. It skips the permission check, still asks `Commit deletes?` (answering "no" leaves the partial session), and leaves the file's tracking entry behind (see "A different version" under [Common Errors](#common-errors)).

## Inspecting After Ingestion

```python
from spyglass.common import Electrode, IntervalList, Nwbfile, Raw, Session, TaskEpoch
from spyglass.utils.nwb_helper_fn import get_nwb_copy_filename

nwb_copy_file_name = get_nwb_copy_filename("my_session.nwb")  # "my_session_.nwb"
key = {"nwb_file_name": nwb_copy_file_name}

for table in (Nwbfile, Session, Session.Experimenter, IntervalList,
              Electrode, Raw, TaskEpoch):
    print(table.__name__, len(table & key))
```

Compare the counts with what the file should contain. `Session.Experimenter` matters even if nobody uses it: without a row there, only an admin can delete the session later.

## Re-ingesting a File

Re-ingesting means deleting the `Nwbfile` row first. That cascades to everything computed from the session, in every pipeline and for every user, and removes unused tracked files from disk. `insert_sessions(..., reinsert=True)` does it **without asking** or comparing it with a preview, so delete the session yourself:

1. **Inspect.** If the file was corrected, check that the correction is in the original file, not the `_` copy, which gets overwritten. [Import the merge masters](merge_methods.md#import-merge-masters-before-cascade-deleting-upstream-keys) so the permission check can run, and stay in that Python session. Then count what depends on the session, as in [destructive_operations.md § Required workflow](destructive_operations.md#required-workflow), with `Nwbfile() & {"nwb_file_name": nwb_copy_file_name}` as the target. That workflow also lists the files that would be removed.

2. **Show** the user the counts and files, and say that sorting, curation, and decoding results for the session will be lost.
3. **Wait for a clear yes** to this specific call.
4. **Run it.** `checked_delete` is imported in that workflow. If it raises an error, don't go on to `insert_sessions`; see [If a checked delete stops](destructive_operations.md#if-a-checked-delete-stops).

    ```python
    checked_delete(target, preview)
    # reached only if the delete was committed:
    sgi.insert_sessions("my_session.nwb")
    ```

5. **Verify** with the counts above.

What to expect:

- **The original raw file is kept.** Only the `_` copy is tracked, and it is rebuilt.
- **A refused delete changes nothing.** A `PermissionError` is raised before any row is removed. Fix the experimenter or team as described in [When a delete is refused](destructive_operations.md#when-a-delete-is-refused).
- **A failure after the delete is not undone.** If ingestion fails at that point, the old results are already gone. When the file itself was changed, test the new version under a different name first. That adds a real session to the shared database, so remove it afterwards through the same inspect-and-confirm steps.
- **Deleting only `Session` isn't enough.** The `Nwbfile` row stays, and the next `insert_sessions` skips the file as already present.

## Common Errors

- **`FileNotFoundError: File not found`**: the file isn't in the raw directory, or a wildcard matched none or several. The message lists the matches. Check the directory with `python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py" --check base_dir_resolved --check subdirs_exist_writable`.
- **"... is already in Nwbfile table"** (warning): nothing was done. If the session is complete, carry on. If it needs replacing, follow [Re-ingesting a File](#re-ingesting-a-file).
- **Partial ingestion**: calling `insert_sessions` again skips the file, so it won't fill the gaps. Find out what is missing and why. If the cause was in the database, such as a missing `ProbeType`, fix it and [insert each failed table by itself](populate_all_common_debugging.md#2-get-the-traceback), parents first; that deletes nothing. If the file has to change, follow [Re-ingesting a File](#re-ingesting-a-file).
- **`DuplicateError: Attempted entry in <Table> already exists with different values for ...`** or **`Data acquisition device properties ... do not match`**: the file describes a shared device, probe, or similar row differently from the database. Interactive sessions first ask whether to accept the difference; accepting keeps the database's version. If they are the same item, correct the file or accept. If they are different items, give the new one its own name. Don't delete the existing row, because other sessions use it.
- **"A different version of X.nwb has already been placed"**, when inserting: DataJoint still has a tracking entry for an earlier file of that name. Usually the session was removed with `super_delete` or `rollback_on_fail`, which leave that entry. If `Nwbfile` has no row for the file, clear the entry as described in [File and orphan cleanup](destructive_operations.md#file-and-orphan-cleanup), then ingest again.
- **"downloaded but did not pass checksum"**, when fetching: a tracked file was changed on disk. Restore the original if you can. If not, it depends on the file: for the raw `_` copy, follow [Re-ingesting a File](#re-ingesting-a-file). For an analysis file, delete and recompute only the row that owns it, through the [delete workflow](destructive_operations.md#required-workflow); don't re-ingest the session. Never edit a registered file or remove it with `rm`.
- **`ValueError: Name has unsupported format`**: experimenter names must be `First Last` or `Last, First`. Write three-part names with a comma: `Lee, Kyu Hyun`, not `Kyu Hyun Lee`.
- **`ValueError: ElementIdentifiers must contain integers`**, when saving a table to an analysis file: the DataFrame's index isn't integer, often because time was made the index. Use `df.reset_index()`.
- **An `ndx-*` extension can't be imported**: see [Env drift](setup_install.md#env-drift-and-upstream-breakages).

### `original_reference_electrode` is -1

Spyglass reads the reference from the `ref_elect_id` column of the NWB electrodes table and stores `-1` if there isn't one. Two ways to supply it:

- **In the NWB file**: add a `ref_elect_id` column holding the reference `electrode_id` for each electrode.
- **In a config file** next to the raw file, named `my_session_spyglass_config.yaml`:

  ```yaml
  Electrode:
    - electrode_id: 0
      original_reference_electrode: 12
    - electrode_id: 1
      original_reference_electrode: 12
  ```

Do this before the first ingestion. For a session already ingested, follow [Re-ingesting a File](#re-ingesting-a-file). Don't edit `Electrode` rows in place: results already computed with `-1` would stay as they are, with nothing to show the mismatch.

## Probe / electrode conflicts from the NWB

| Symptom | Cause | Fix |
|---|---|---|
| Two physical probes appear as one `Probe` | `probe_id` is taken from the device's `probe_type`, so probes that share a type share a row | Usually fine for identical probes. If their layouts differ, give each its own `probe_type` |
| `IntegrityError` naming `_electrode_ibfk_...` | An electrode points to a `Probe.Electrode` row that doesn't exist | Compare its (`probe_id`, `probe_shank`, `probe_electrode`) with `Probe.Electrode`; correct the file or add the probe |
| Error or `NaN` in a query on `Probe.Electrode` | `rel_x`, `rel_y`, or `rel_z` is NaN in the file | Write real coordinates |
| `AssertionError: ... channel ids are not all in parents` during sorting | The electrodes table has a `channel_name` column, which SpikeInterface uses in place of `electrode_id` | Current v1 sorting handles this; on an older install, update Spyglass or drop the column |

Check a file before ingesting it:

```python
import pynwb

with pynwb.NWBHDF5IO(path, "r", load_namespaces=True) as io:
    df = io.read().electrodes.to_dataframe()

print("columns:", list(df.columns))
print("duplicate electrode ids:", df.index.duplicated().sum())
probe_cols = [c for c in ("group_name", "probe_shank", "probe_electrode") if c in df]
print("duplicate probe positions:", df.duplicated(subset=probe_cols).sum())
geometry = [c for c in ("rel_x", "rel_y", "rel_z") if c in df]
print("missing geometry:", df[geometry].isna().sum().to_dict())
```

## TaskEpoch silently drops epochs on tag-format mismatch

Each number in a task's `task_epochs` is matched to an interval name, and those names come from the tags in the file's `epochs` table. If no single interval matches, Spyglass logs `No interval(s) found for epoch ...` or `Multiple interval(s) found for epoch ...` and leaves the row out. Nothing is raised, but `VideoFile` and other tables that need `TaskEpoch` then lack those epochs too.

Matching tries the exact name, then a name containing the two-digit form (`02`), then any name containing `2`, `02`, or `002`. So epoch 2 matches `02_r1`, but it is ambiguous if both `02_r1` and `s02_extra` exist.

**What the file needs:**

- Epoch tags that start with a two-digit number, each number used once: `01_s1`, `02_r1`.
- Integer `task_epochs`. `TaskEpoch.epoch` is an integer column, so text values are dropped or fail on insert.

One task row may list several epochs, so compare the number of epochs, not task rows, with the number of `TaskEpoch` rows.

```python
import pynwb

with pynwb.NWBHDF5IO(path, "r", load_namespaces=True) as io:
    nwb = io.read()
    print("epoch tags:", [list(tags) for tags in nwb.epochs["tags"][:]])
    for table in nwb.processing["tasks"].data_interfaces.values():
        print(table.to_dataframe()[["task_name", "task_epochs"]])
```

To correct a session already ingested, fix the tags in the original file and follow [Re-ingesting a File](#re-ingesting-a-file).
