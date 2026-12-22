<!-- pipeline-version: v1 -->
# Checks Around Writes

Spyglass writes can succeed while doing the wrong thing, so check before and after. Use this alongside an ingest, a parameter or selection insert, or a `populate()`. Deletes have their own sequence in [destructive_operations.md](destructive_operations.md).

## Contents

- [Post-ingestion verification](#post-ingestion-verification)
- [Pre-insert check on parameter/selection tables](#pre-insert-check-on-parameterselection-tables)
- [Pre-`populate()` upstream check](#pre-populate-upstream-check)
- [Post-`populate()` verification](#post-populate-verification)

## Post-ingestion verification

`insert_sessions` logs per-table failures and carries on, so a finished run is not proof. Check before starting any pipeline:

```python
f = "j1620210710_.nwb"                                  # copy name: "_" before .nwb
print(len(Session & {"nwb_file_name": f}))              # 1
print(len(IntervalList & {"nwb_file_name": f}))         # > 0
print(len(Electrode & {"nwb_file_name": f}))            # matches the NWB file
print((InsertError & {"nwb_file_name": f}).fetch("table", "error_type", "error_raw", as_dict=True))
```

`InsertError` is in `spyglass.common.common_usage`. To act on a failure, see [populate_all_common_debugging.md](populate_all_common_debugging.md).

## Pre-insert check on parameter/selection tables

Look for a row that already says the same thing. Two names for one parameter set, or two spellings of one region (`CA1`, `ca1`, `HPC`), split the lab's data: later queries on either name silently miss the other half.

**Parameter sets**: compare contents, not names. Field names and blob shape differ per table, so read an existing row first. For ripples:

```python
wanted = {
    "speed_name": "head_speed",
    "ripple_detection_algorithm": "Kay_ripple_detector",
    "ripple_detection_params": {
        "speed_threshold": 4.0, "minimum_duration": 0.015, "zscore_threshold": 3.0,
        "smoothing_sigma": 0.004, "close_ripple_threshold": 0.0,
    },
}
same = [r["ripple_param_name"] for r in RippleParameters.fetch(as_dict=True)
        if r["ripple_param_dict"] == wanted]
print(same)     # not empty: reuse that name
```

If nothing matches, insert under a new name that states what is distinctive (`kay_speed4_zscore3`), not `test`, `v2`, or a shipped name such as `default`; with `skip_duplicates=True` an insert under an existing name silently does nothing. Never edit the existing row; see [`update1` on params](destructive_operations.md#update1-on-params-with-downstream-rows).

**Free-text keys** (region, electrode group, interval, filter, team, and group names): fetch what is in use and show the user:

```python
BrainRegion.fetch("region_name")
(IntervalList & {"nwb_file_name": f}).fetch("interval_list_name")
```

Follow the existing spelling unless the user has a reason not to; the convention is the lab's to decide. Don't rename shared rows.

**Copied parameters**: be able to say what each value does before inserting it. A wrong threshold raises no error; it just produces a plausible, wrong result. Sources: the consuming `make()`, the table's `insert_default`, or the algorithm's own package. A descriptive name isn't evidence either, so check the stored values.

## Pre-`populate()` upstream check

```python
print(set(key) - set(MyTable.key_source.heading.names))   # must be empty: ignored fields
print(len(MyTable.key_source & key))                      # how many keys will run
```

An ignored field makes `populate()` run far more than you asked for. Zero keys makes it do nothing, without an error. Both are explained in [populate_debugging.md](populate_debugging.md#key_source-what-drives-populate-iteration).

## Post-`populate()` verification

```python
MyTable.populate(key)
print(len(MyTable & key))                                 # equals the count above
print((MyTable & key).fetch(as_dict=True, limit=1))       # spot-check one result
```

If the counts differ, go to [populate_debugging.md](populate_debugging.md#populate-does-nothing). A selection row alone shows only that a run was configured, not that it finished.
