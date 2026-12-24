# Export Pipeline

Export records which tables and files an analysis used, then packages them for a paper. For an interactive browser view, see [figurl.md](figurl.md). For sharing single files with collaborators, see [setup_config.md § Data Sharing Tables (Kachery)](setup_config.md#data-sharing-tables-kachery).

## Contents

- [Before you start](#before-you-start)
- [Workflow](#workflow)
- [Key Tables and Methods](#key-tables-and-methods)
- [Common errors](#common-errors)
- [Preparing an export for DANDI](#preparing-an-export-for-dandi)

## Before you start

1. **Only what runs between start and stop is recorded.** Restart the kernel and run the whole analysis from the top, so that nothing comes from a variable loaded earlier.
2. **Only tables with `SpyglassMixin` are recorded.** A direct fetch from a plain `dj.Manual` or `dj.Computed` table leaves no entry and no error. Such a table is exported only if it is upstream of a recorded one.
3. **Chained restrictions are recorded as OR.** `Table & a & b` can export every row matching `a` or `b`. Combine them first: `Table & "a AND b"`, or `Table & dj.AndList([a, b])`.
4. **One export at a time per Python process.** Starting a second one ends the first.
5. **Use one Spyglass version for the whole paper**, including the final `populate_paper`. Mixed versions raise an error.
6. **Re-running replaces results.** `start_export` with a `paper_id` and `analysis_id` that were already exported deletes that `Export` entry, and `populate_paper` replaces the paper's earlier package. Tell the user before doing either on a finished paper.

## Workflow

```python
from spyglass.common.common_usage import Export, ExportSelection
from spyglass.position import PositionOutput

paper_key = {"paper_id": "smith2024"}

# 1. Record. One analysis_id per figure or analysis.
ExportSelection().start_export(**paper_key, analysis_id="fig2")
position = (PositionOutput & merge_key).fetch1_dataframe()
# ... the rest of the analysis ...
ExportSelection().stop_export()

# 2. Review before packaging: are these the tables, rows, and files you expect?
for table in ExportSelection().preview_tables(**paper_key):
    print(table.full_table_name, len(table))
print(ExportSelection().list_file_paths(paper_key, as_dict=False))

# 3. Package.
Export().populate_paper(**paper_key)
```

Too many rows in step 2 usually means an unrestricted fetch or a chained restriction. Pass `log_export=False` to a call that shouldn't be recorded, for example `Table().fetch(log_export=False)`.

Step 3 adds everything upstream of the recorded rows. A file that links to other files is replaced in the list by the files it links to. It writes a dump script under the Spyglass export directory for that paper and lists the files in `Export.File`. The script runs `mysqldump`; it doesn't copy the NWB files.

**Every analysis under a `paper_id` goes into one package.** There is no way to export one `analysis_id` alone; use a separate `paper_id` for that.

## Key Tables and Methods

`ExportSelection` (what was recorded):

- `start_export(paper_id, analysis_id)`, `stop_export()`
- `preview_tables(paper_id=...)`: recorded tables, restricted to the recorded rows
- `show_all_tables(paper_id=...)`: the same, plus everything upstream
- `list_file_paths(key, as_dict=True)`: recorded files. `Export.File` can list more, because it includes upstream and linked files.
- `paper_export_id(paper_id, return_all=False)`

`Export` (the package):

- `populate_paper(paper_id, included_nwb_files=None, n_processes=1)`: `included_nwb_files` limits the export to those sessions.
- `prepare_files_for_export(key)`: edits files for DANDI; see below.

`ExportErrorLog` lists files that failed during preparation.

## Common errors

- **`contains N restriction(s) matching the whole table`**: a shared table was fetched with no restriction. Inspect the entries with the query in the message. Then either remove them and record the fetch again with a restriction, or replace them with the exact keys. Confirm with the user before deleting entries.
- **`Multiple versions in ExportSelection`** or **`Must use same Spyglass version`**: record every analysis for the paper again with the installed version.

## Preparing an export for DANDI

`populate_paper` lists files but doesn't fix older formatting that DANDI rejects. `prepare_files_for_export` does, by **editing the stored raw and analysis files in place**. It needs a Spyglass admin, and there's no undo.

1. **List** exactly what will change:

   ```python
   export_key = (Export & paper_key & ExportSelection().paper_export_id("smith2024")).fetch1("KEY")
   files = (Export.File & export_key).fetch("file_path")
   print(len(files), *files, sep="\n")
   ```

2. **Validate** first; if nothing fails, skip the edit:

   ```python
   import pynwb

   for path in files:
       errors = pynwb.validate(path=path)
       print(path, errors or "ok")
   ```

3. **Confirm** the file list with the data owner, and copy the files somewhere safe. Other analyses use the same files.
4. **Check the subject's age and weight.** If age is missing, the default writes `P4M/P8M`; if weight has no unit, it writes grams. Pass the true values: `age="P6M"` (or a dict of `subject_id` to age) and `weight_unit=...`.
5. **Edit**, starting with a paper that has few files:

   ```python
   Export().prepare_files_for_export(export_key, age={"rat1": "P6M"}, weight_unit="g")
   ```

6. **Validate again** with the loop from step 2, and check that `fetch_nwb()` still loads one of the files.

The edit gives files that share an `object_id` new ones, and fixes sex and species codes, missing age, weight units, float16 data, missing table IDs, and the missing `source_script` file name, then updates the stored checksum. It does not fix unused cached extension specs, old multi-LED `SpatialSeries` layouts, or other errors from `pynwb.validate`.

**If it stops with an error, the current file may be partly edited and its checksum out of date.** Restore that file from the copy before doing anything else, then check that `fetch_nwb()` loads it. If it fails the checksum, the file had already been given a new `object_id`, and an admin has to reset the stored checksum. Two causes:

- `Unexpected value for sex` or a species message: the stored value isn't one it can convert.
- `The truth value of an array with more than one element is ambiguous`: the file has more than one experimenter, which the name formatting step can't handle. Stop and tell the user this is an upstream bug. Names in files with one experimenter are also left unchanged.

With `n_processes` above 1, errors don't stop the run; check `ExportErrorLog`.

**Don't edit these files by hand with `h5py`.** The checksum in the database won't match, and later fetches of the file fail.
