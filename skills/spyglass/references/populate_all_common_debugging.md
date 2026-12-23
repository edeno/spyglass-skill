# Debugging `populate_all_common`

Use this when `insert_sessions` finished but common tables are missing rows. For a failing pipeline `populate()`, see [runtime_debugging.md](runtime_debugging.md).

`insert_sessions` calls `populate_all_common`, which by default (`raise_err=False`) catches each table's exception, records it in `InsertError`, logs one summary line, and continues. The error is recorded, but the traceback is lost.

## 1. See what failed

```python
from spyglass.common.common_usage import InsertError

nwb_copy = "my_session_.nwb"       # copy name: "_" before .nwb
(InsertError & {"nwb_file_name": nwb_copy}).fetch(
    "table", "error_type", "error_raw", as_dict=True)
```

`error_raw` holds the full message, which is often enough. A new attempt by the same user on the same connection clears its own earlier rows, so read them before retrying.

## 2. Get the traceback

Run only the table that `InsertError` names, with the **copy** name:

```python
from spyglass.common import PositionSource

PositionSource().insert_from_nwbfile(nwb_copy, config={})
```

- `config` is the merged `{TableName: [rows]}` mapping from the lab's `entries.yaml` and the file's `_spyglass_config.yaml`, with the file's own values winning. Pass the real mapping if either affects this table.
- Don't use `.make()`: several ingestion tables raise `NotImplementedError` and point to `insert_from_nwbfile`.
- `PositionSource` also fills `RawPosition`.
- Once the cause is fixed, the same call fills in the missing rows. If it stops with a duplicate-key error instead, the first attempt left some rows behind, often in `IntervalList`. Find out which before going on; the duplicate is not the original cause.

Don't rerun the whole driver (`populate_all_common(nwb_copy, raise_err=True)`) on a partly ingested session. It stops with a duplicate-key error at the first table that already has rows, usually `Session`. For a first ingest, `insert_sessions(..., raise_err=True)` stops at the real error; rows inserted before it stay.

## 3. Fix the cause

- **Foreign-key error**: a parent table failed first. Fix the earliest failure in the list. See [Insert fails on a foreign key](populate_debugging.md#insert-fails-on-a-foreign-key).
- **Probe, device, or subject mismatch, or a missing NWB extension object**: see [ingestion.md](ingestion.md).
- **Task epochs missing with no error**: see [ingestion.md § TaskEpoch](ingestion.md#taskepoch-silently-drops-epochs-on-tag-format-mismatch).
- **Missing pipeline parameters** such as `TrodesPosParams` are not part of common ingestion; insert that pipeline's defaults.

Then run the [post-ingestion checks](feedback_loops.md#post-ingestion-verification). Re-ingesting with `reinsert=True` deletes everything downstream of the session first, so [inspect and confirm](destructive_operations.md#session-wide-deletes) before using it.
