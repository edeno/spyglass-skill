# Merge Table Method Reference

Covers the `_Merge`-base methods that live on merge master tables
(`PositionOutput`, `LFPOutput`, `SpikeSortingOutput`, `DecodingOutput`,
`LinearizedPositionOutput`), plus the projected-FK-rename pattern that
merge tables force on downstream computed tables. For mixin-level
methods (`cautious_delete`, `restrict_by`, `<<`/`>>`, `file_like`,
`dict_to_pk`, ...) plus the **NWB-backed-table-only** `fetch_nwb` /
`fetch_pynapple` (which raise `NotImplementedError` on tables without
an `Nwbfile` / `AnalysisNwbfile` FK), see
[spyglassmixin_methods.md](spyglassmixin_methods.md).

## Contents

- [Is this a merge table?](#is-this-a-merge-table)
- [Silent wrong-count footgun](#silent-wrong-count-footgun)
- [Classmethod Restriction Discard (Read First)](#classmethod-restriction-discard-read-first)
- [Import merge masters before cascade-deleting](#import-merge-masters-before-cascade-deleting-upstream-keys)
- [Merge-table methods — discovery, finding, fetching](#merge-table-methods--discovery-finding-fetching)
- [Merge-table methods — lifecycle (parts, deletion, population)](#merge-table-methods--lifecycle-parts-deletion-population)
- [Per-master method availability](#per-master-method-availability)
- [Projected FK rename pattern](#projected-fk-rename-pattern)

## Is this a merge table?

Before reaching for any of the methods below, confirm the table actually
inherits from `_Merge`. The skill's most common merge-related mistake is
treating a lookalike class as a merge table — e.g., calling
`MuaEventsV1.merge_get_part(...)` (no such method; `MuaEventsV1` is
`dj.Computed`).

**The five merge masters in Spyglass** — these are the tables that
inherit `class Foo(_Merge, SpyglassMixin)` and carry `merge_id` as their
only primary-key column:

| Merge master (source) | Import path | Purpose |
|-----------------------|-------------|---------|
| `SpikeSortingOutput` (`src/spyglass/spikesorting/spikesorting_merge.py:34`) | `spyglass.spikesorting.spikesorting_merge` | Unifies v0 + v1 sorting outputs |
| `LFPOutput` (`src/spyglass/lfp/lfp_merge.py:16`) | `spyglass.lfp.lfp_merge` | Unifies `LFPV1`, `ImportedLFP`, etc. |
| `PositionOutput` (`src/spyglass/position/position_merge.py:24`) | `spyglass.position.position_merge` | Unifies `TrodesPosV1`, `DLCPosV1`, `CommonPos`, `ImportedPose` |
| `LinearizedPositionOutput` (`src/spyglass/linearization/merge.py:13`) | `spyglass.linearization.merge` | Unifies linearization pipeline outputs |
| `DecodingOutput` (`src/spyglass/decoding/decoding_merge.py:39`) | `spyglass.decoding.decoding_merge` | Unifies `ClusterlessDecodingV1` + `SortedSpikesDecodingV1` |

**Common lookalikes that are NOT merge tables.** All of these are
`dj.Computed` or `dj.Manual` — they have their own PKs and respond to
normal `& {"nwb_file_name": f}` restrictions; do not call `merge_*`
methods on them:

- `MuaEventsV1` (`dj.Computed` at `src/spyglass/mua/v1/mua.py:63`)
- `CurationV1` (`dj.Manual` at `src/spyglass/spikesorting/v1/curation.py:30`)
- `SpikeSorting`, `LFPV1`, `TrodesPosV1`, `DLCPosV1`, `RippleTimesV1`, `ClusterlessDecodingV1`, `SortedSpikesDecodingV1` — all `dj.Computed`
- `SpikeSortingSelection`, `SpikeSortingRecordingSelection`, `LFPSelection` and other `*Selection` tables — ordinary DataJoint tables with their own PKs (most are `dj.Manual`; some are `dj.Lookup`, e.g. `LinearizationSelection` at `linearization/v1/main.py:101` and v0 decoding selection tables — verify the tier on a specific selection class before assuming). The point is: not merge masters.

**Quick check in Python:**

```python
from spyglass.utils.dj_merge_tables import Merge
isinstance(SomeTable(), Merge)   # True only for the five masters above
```

## Silent wrong-count footgun

Restricting a merge master by a field that lives on its **part tables**
produces a silent no-op — not an error, not zero rows. The merge
master's only PK is `merge_id`, so a restriction like
`{"nwb_file_name": "j1620210710_.nwb"}` references a field the master
doesn't have. DataJoint silently drops the restriction and the `&`
returns the full table.

```python
# ❌ Silently wrong — returns every row in DecodingOutput, not the
#    rows for this session.
len(DecodingOutput & {"nwb_file_name": "j1620210710_.nwb"})
# 2735   (the entire table)

# ❌ Also silently wrong for the same reason, even though it looks
#    like a "multi-session" restriction:
files = ["a_.nwb", "b_.nwb", "c_.nwb", "d_.nwb"]
len(DecodingOutput & [{"nwb_file_name": f} for f in files])
# 2735   (still the entire table)

# ✅ Correct — merge_restrict walks the part tables to resolve
#    attributes that aren't on the master. No matches returns None.
rows = DecodingOutput.merge_restrict(
    {"nwb_file_name": "j1620210710_.nwb"}
)
count = 0 if rows is None else len(rows)
# 7   (actual rows for this session)

# ✅ Canonical "count rows across a set of sessions" pattern:
total = 0
for f in files:
    rows = DecodingOutput.merge_restrict({"nwb_file_name": f})
    total += 0 if rows is None else len(rows)
```

The same silent no-op happens with `.fetch()`, `.fetch1()`, `len()`,
and any operation that consumes the `&`-restricted relation. The
failure shape is uniform: a *plausibly sized* number or set of rows,
no exception, no warning. Pairing the bad pattern with the correct one
in the same diff is the only reliable way to catch it in review.

**When the field really is on the master.** `source` is an attribute
of the master (it names the part table). `DecodingOutput & {"source":
"SortedSpikesDecodingV1"}` is fine. The footgun is specifically
upstream-session / upstream-interval attributes.

## Classmethod Restriction Discard (Read First)

Most `_Merge` methods you reach for are **classmethods** whose restriction parameter defaults to `True` (= every row). Python dispatches classmethod calls to the class regardless of instance context, so `(Table & key).method()` silently discards the `& key` and the method runs with the default — i.e., on the entire table.

**High-impact examples** from `src/spyglass/utils/dj_merge_tables.py`:

| Method | Shape | What silent discard does |
|--------|-------|--------------------------|
| `merge_delete(restriction=True)` (line 444) | `@classmethod`, destructive | Deletes master + all parts across the whole merge table |
| `merge_delete_parent(restriction=True, dry_run=True)` (line 468) | `@classmethod`, destructive (dry_run=True is the only safety net on default) | Same as above plus deletes all part-parent rows |
| `merge_restrict(restriction=True)` (line 424) | `@classmethod`, read-only | Returns a view across the whole table |
| `merge_get_part(restriction=True, ...)` (line 580) | `@classmethod`, read-only (raises on multi-source) | Returns wrong part or raises |
| `merge_get_parent(restriction=True, ...)` (line 657) | `@classmethod`, read-only | Same |
| `merge_view(restriction=True)` (line 400) | `@classmethod`, read-only | Prints the whole table |
| `merge_html(restriction=True)` (line 418) | `@classmethod`, read-only | HTML of whole table |

Plus the staticmethod `Nwbfile.cleanup(delete_files=False)` at `src/spyglass/common/common_nwbfile.py:140` — same shape, same footgun.

**`restriction` parameter type.** The annotations in source read `restriction: str = True` (e.g. `dj_merge_tables.py:469` for `merge_delete_parent`). The `str` annotation is misleading — you can pass:

- a DataJoint restriction **dict** (e.g. `{"nwb_file_name": f}`) — most common;
- a **SQL WHERE string** (e.g. `"nwb_file_name = 'j1620210710_.nwb'"`);
- a **table/query expression** whose restriction is valid on the merge master or parts (e.g. `PositionOutput & {"merge_id": merge_id}`); be careful here — a query expression built with an *upstream* field like `nwb_file_name` (which isn't on the master's heading) silently no-ops at the `&` step and reduces to the whole table, exactly the silent-wrong-count footgun above;
- or the literal default `True` — which restricts to the whole table and is what makes the classmethod-discard shape so dangerous.

**Always pass the restriction as an argument:**

```python
# ❌ Wrong (shown as a comment so nobody copies it by accident):
#   (PositionOutput & merge_key).merge_delete()
# The `& merge_key` is silently dropped and this call deletes every row.

# ✅ Correct — restriction is the first positional arg:
PositionOutput.merge_delete(merge_key)
PositionOutput.merge_delete_parent(merge_key, dry_run=True)
PositionOutput.merge_restrict(merge_key)
PositionOutput.merge_get_part(merge_key)
PositionOutput.merge_view(merge_key)
```

**Instance methods preserve a valid relation restriction** — `(Table & key).method()` works as expected for `merge_fetch`, `merge_populate`, `fetch_nwb`, `delete` (the mixin override), `delete_orphans`, `fetch1`, `fetch`. They do **not**, however, rescue an *upstream-key* restriction on the merge master: `(MergeMaster & {"nwb_file_name": f}).fetch1()` has already silently no-oped at the `&` step (the master's heading carries only `merge_id`, not `nwb_file_name`), so the instance method is operating on a relation that points at the entire master. For upstream fields, route through `merge_restrict` / `merge_get_part` (which dispatch into the parts where those fields actually live). Note also that `merge_restrict_class` and `merge_get_parent_class` are *not* simple `self.restriction`-respecting helpers — they require an explicit `key` argument; pass the restriction in.

If you are uncertain whether a method is a classmethod, read the source or err on the side of passing the restriction as an argument.

## Import merge masters before cascade-deleting upstream keys

When describing a cascade chain that traverses a merge master, write the merge hop explicitly — `LFPV1 → LFPOutput.LFPV1 → LFPBandSelection → LFPBandV1`, not `LFPV1 → LFPBandV1`. The Output-named master sits between the Computed table and its downstream consumers; eliding it produces a chain that looks plausible but doesn't match `Table.descendants()`. See [feedback_loops.md § Verify behavior, trust identity](feedback_loops.md#verify-behavior-trust-identity) for the full pattern.

`SpyglassMixin.cautious_delete` walks the DataJoint dependency graph to
cascade deletes and check permissions. The graph only contains tables
whose Python classes have been **imported in the current session**.
None of the five merge masters (`LFPOutput`, `SpikeSortingOutput`,
`PositionOutput`, `LinearizedPositionOutput`, `DecodingOutput`) are
auto-imported by `spyglass.common` — deleting from `Nwbfile`,
`Session`, or `IntervalList` without first importing them raises:

- `NetworkXError: The node \`<schema>.<table>\` is not in the digraph`
- `ValueError: Table <schema>.<name> not found in graph. Please import this table and rerun`

**Fix.** Import all relevant merge masters (and any custom
merge-extending modules in your lab) before the delete:

```python
from spyglass.spikesorting.spikesorting_merge import SpikeSortingOutput
from spyglass.lfp.lfp_merge import LFPOutput
from spyglass.position.position_merge import PositionOutput
from spyglass.linearization.merge import LinearizedPositionOutput
from spyglass.decoding.decoding_merge import DecodingOutput
# plus any lab-specific merge-extending modules
```

The sibling error `ValueError: Please import <merge>.<part> and try
again` (or `DataJointError: Attempt to delete part table ... before
deleting from its master first`) means you're deleting from a part-
table row directly. Always restrict via the master using
`merge_get_part(key)` and delete through `merge_delete(key)`.

## Merge-table methods — discovery, finding, fetching

Read-only methods inherited from `_Merge` for exploring merge contents, resolving a merge entry to its part table, and fetching data through the merge. All five merge masters (`PositionOutput`, `LFPOutput`, `SpikeSortingOutput`, `DecodingOutput`, `LinearizedPositionOutput`) share these.

### When to pick `merge_restrict` vs `merge_get_part`

Both accept the same restriction shapes and both are classmethods — they differ in what they return:

| Method | Returns | Use when |
| --- | --- | --- |
| `merge_restrict(restriction)` | `dj.U` — a unified view across all parts (secondary attrs become `NULL` where a part lacks them) | You don't know which part the entry lives in, or you want a single query over the whole merge. After confirming one row, `.fetch1('merge_id')` resolves the master identifier. |
| `merge_get_part(restriction)` | The specific part-table query (one of `PositionOutput.TrodesPosV1`, `.DLCPosV1`, etc.) | You need part-specific attributes or a merge ID for loading through the master. The part does not inherit the upstream source's data loaders. |

**For discovering a `merge_id` from fields exposed on the parts, both work** — after checking for one matching row, use `.fetch1('merge_id')`. A unified view can promote other attributes into its key, so `.fetch1('KEY')` is not guaranteed to contain only `merge_id`.

**Failure modes differ:**

- `merge_restrict` on an over-broad restriction returns many rows (no raise); always check `len(...)` before `.fetch1(...)`. On a zero-match restriction it returns `None` (after a `No parts found. Try adjusting restriction.` warning), **not** an empty query — guard for `None` before chaining `.fetch1(...)`.
- `merge_get_part` on a restriction that matches entries in multiple parts raises `ValueError: Found multiple potential parts: [...]` unless `multi_source=True`.
- `merge_get_part` on a restriction that matches zero parts returns `None` (**not** a raise) — usually because the upstream was populated but never inserted into the merge (see the zero-match note below and common_mistakes.md for the explicit insert fix). Guard with `if part is None:`; a later `.fetch1('KEY')` on the `None` return raises `AttributeError`, not `ValueError`.

### Data Discovery

#### `merge_view(restriction=True)`
Preview the merged structure with null entries for unique columns. Good for exploration.

```python
PositionOutput.merge_view()
# Shows all entries across all part tables with their source
```

#### `merge_restrict(restriction=True) -> dj.U`
Returns restricted merged view as a DataJoint Union. Unlike `merge_view()`, this returns a query object you can further restrict.

```python
# All position data for a session
PositionOutput.merge_restrict({'nwb_file_name': nwb_file})

# Chain further restrictions
PositionOutput.merge_restrict({'nwb_file_name': nwb_file}) & 'source = "TrodesPosV1"'
```
**Do not restrict the merge master directly with upstream keys for
data access.** The master's only primary-key column is `merge_id`;
fields like `nwb_file_name` live on the part tables. A query like
`(LFPOutput & {'nwb_file_name': f}).fetch()` silently ignores the
session restriction and returns unrestricted master rows. Use
`merge_get_part`, `merge_restrict`, or `merge_fetch` instead:

```python
# Find all merge rows for a session, with part-table columns:
LFPOutput.merge_get_part(restriction={'nwb_file_name': f},
                         join_master=True).fetch(as_dict=True)

# Preview unified rows across parts (Nones fill missing columns):
LFPOutput.merge_view(restriction={'nwb_file_name': f})

# Fetch a specific attribute across parts:
LFPOutput().merge_fetch('filter_name', restriction={'nwb_file_name': f})
```

### Finding Part Tables

#### `merge_get_part(restriction, join_master=False, restrict_part=True, multi_source=False, return_empties=False) -> dj.Table`
Returns the part table(s) containing entries matching the restriction. This is the key method for the merge workflow.

**Raises `ValueError`** only when *multiple* sources match and `multi_source=False` (default) — pass `multi_source=True` (or add a restriction) to allow multiple. A **zero-match returns `None`**, not a raise; guard with `if part is None:` before chaining (a later `.fetch1('KEY')` on the `None` return raises `AttributeError`, not `ValueError`).

**Zero-match note.** A zero-match returns `None`, not a raise
(`utils/dj_merge_tables.py:640-641`). The "Found N potential parts"
message (`utils/dj_merge_tables.py:635`) renders **only** when two or
more sources match — it can never print "Found 0". The usual cause of
a `None` return is that the upstream source table (e.g.
`IntervalPositionInfo`) has rows but they were never inserted into
the merge part table (e.g. `PositionOutput.CommonPos`).

Check:

```python
len(PositionOutput.CommonPos & restriction)    # zero means not inserted
```

Fix by running the merge insert path (e.g. `PositionOutput.insert(...)`
with the correct `part_name`) before retrying the fetch.

```python
# Single source (default): None on zero sources; ValueError on multiple sources.
# One source may still contain multiple rows.
part = PositionOutput.merge_get_part(key)

# Multiple sources allowed
parts = PositionOutput.merge_get_part(key, multi_source=True)

# Join with master table to include merge_id in result
part = PositionOutput.merge_get_part(key, join_master=True)
```

**Common pattern:**
```python
part = PositionOutput.merge_get_part(key)
if part is None:
    print("No matching position output")
elif len(part) != 1:
    raise ValueError("Select one position output before loading its data")
else:
    merge_key = {"merge_id": part.fetch1("merge_id")}
    data = (PositionOutput & merge_key).fetch1_dataframe()
```

#### `merge_get_parent(restriction, join_master=False, multi_source=False) -> dj.FreeTable`
Returns the parent table(s) of part tables matching restriction. Goes one level further than `merge_get_part` — returns the actual source table, not the part table.

```python
parent = PositionOutput.merge_get_parent({'merge_id': merge_id})
```

#### `merge_get_parent_class(source: str) -> dj.Table`
Returns the parent table class for a given source name (CamelCase).

```python
cls = PositionOutput().merge_get_parent_class("TrodesPosV1")
# Returns the TrodesPosV1 table class
```

### Data Fetching

#### `merge_fetch(*attrs, restriction=True, **kwargs)` — return shape varies

Fetch data across all part tables. Similar to `fetch()` but works across the union of all parts. **Instance method** — call on a restricted relation or an instance, not the bare class.

**Return-shape footgun.** `merge_fetch` extends one result list with each part's `fetch(...)` output, then returns `results[0]` when that combined list has one item (`utils/dj_merge_tables.py`, `merge_fetch`). With `as_dict=True`, zero rows returns `[]`, one row returns a dict, and multiple rows return a flat list of dicts, even when they all come from one part. Normalize that explicit format as below. Other fetch formats iterate differently (for example, fetching multiple attributes returns column arrays); do not infer nesting from the number of source parts or apply the dict-row normalization to arbitrary formats. For a stable native fetch shape, resolve a single part, guard `None`, then call its `.fetch(...)` directly.

```python
# Explicit dict-row format and restriction, normalized to a list of rows:
out = PositionOutput().merge_fetch(
    restriction={'nwb_file_name': nwb_file}, as_dict=True
)
rows = [out] if isinstance(out, dict) else out

# Or resolve through the right part directly when you know which one:
data = (PositionOutput.TrodesPosV1 & {'nwb_file_name': nwb_file}).fetch(...)
```

**Footgun.** Don't write `(PositionOutput & {'nwb_file_name': nwb_file}).merge_fetch()`. The merge master's heading is just `(merge_id, source)` (`position/position_merge.py:31`), so the `&` step looks like the silent-no-op pattern this skill warns about elsewhere — even though `merge_fetch` happens to re-route the attached restriction to the parts internally (via `_merge_restrict_parts(restriction=self.restriction)` at `utils/dj_merge_tables.py:811-826`). The behavior works, but reading the line, you can't tell whether the restriction is being applied or silently ignored — the misreading is the bug. Prefer the explicit `restriction=` kwarg, or resolve through `PositionOutput.<Part>` / `merge_get_part(restriction)` when you know which source you want.

#### `fetch1_dataframe()` — per-master, **not** inherited from `_Merge`
Fetch a single entry as a pandas DataFrame by routing to the source part table's own `fetch1_dataframe`. Unlike the methods above, this is **not** a base `_Merge` method (absent from `dj_merge_tables.py`) — each master defines its own with a divergent signature: `PositionOutput` (`position/position_merge.py:81`) and `LinearizedPositionOutput` (`linearization/merge.py:34`) take **no** positional args (passing attrs raises `TypeError`); `LFPOutput` (`lfp/lfp_merge.py:46`) accepts `*attrs, **kwargs`; `SpikeSortingOutput` and `DecodingOutput` define none, so `.fetch1_dataframe()` on those masters raises `AttributeError`.

```python
df = (PositionOutput & {'merge_id': merge_id}).fetch1_dataframe()
```

#### `fetch_nwb(restriction=None, multi_source=False, return_merge_ids=False, *attrs, **kwargs)`
Fetch NWB file objects from the source tables. This is the merge-table override of the base-mixin `fetch_nwb` at `src/spyglass/utils/dj_merge_tables.py:507` — merge tables need the extra `restriction`, `multi_source`, and `return_merge_ids` kwargs to resolve through the part tables. For the base-mixin signature and behavior on non-merge tables, see [spyglassmixin_methods.md § NWB Data Access](spyglassmixin_methods.md#nwb-data-access).

```python
nwb_objs = (PositionOutput & merge_key).fetch_nwb()
```

## Merge-table methods — lifecycle (parts, deletion, population)

Methods that introspect part-table structure, delete rows, or populate from sources. Same `_Merge` inheritance — available on all five merge masters.

### Part Table Management

#### `parts(camel_case=False) -> list`
Returns list of part table objects.

```python
PositionOutput().parts()
# Returns: [PositionOutput.TrodesPosV1, PositionOutput.DLCPosV1, ...]

PositionOutput().parts(camel_case=True)
# Returns part names in CamelCase
```

#### `source_class_dict` (property)
Dictionary mapping part names to their parent classes.

```python
PositionOutput().source_class_dict
# {'TrodesPosV1': TrodesPosV1, 'DLCPosV1': DLCPosV1, ...}
```

#### Stale / orphan merge-part tables

`Merge.source_class_dict` introspects DB part names via
`parts(camel_case=True)` and resolves each to its Python class with
`getattr(module, part_name)` — but only `if hasattr(module, part_name)`
(`utils/dj_merge_tables.py:718-722`). If a previous Spyglass version
declared a part class (e.g. `ImportedLFPV1`, `ImportedPose`) that has
since been removed from the code, the DB still has the part table but
the Python class is gone. The orphan is **skipped** (never resolved),
and the master logs a warning rather than raising:

```
WARNING: Missing code for <PartClass>
```

(`utils/dj_merge_tables.py:723-725`). The absent class typically
surfaces later as a downstream `KeyError` / `TypeError` when something
tries to route through the missing part.

Find the orphan:

```python
# Substitute the real merge module for your pipeline on the import line,
# e.g. `import spyglass.lfp.lfp_merge as merge_module`.
import spyglass.lfp.lfp_merge as merge_module  # noqa: F401

db_parts = set(MergeMaster.parts(camel_case=True))
py_parts = set(n for n in dir(merge_module))
orphans = db_parts - py_parts
```

**Admin-only destructive repair.** Dropping an orphan part table removes it from the schema and is **not reversible without a backup**. Before running the snippet below: (a) confirm with an admin / lab owner that the orphan part is genuinely abandoned (no other lab member's checkout still references it); (b) take a schema backup; (c) coordinate with anyone still on the old Spyglass version so their client doesn't re-declare the part on next import. This sits in the same risk class as the `drop()` calls covered in [destructive_operations.md](destructive_operations.md) — the inspect → confirm → destroy phase ordering applies here too.

```python
# Admin only; run after the confirmation/backup steps above.
dj.FreeTable(
    MergeMaster.connection,
    f'`{schema}`.`{master_table}__{orphan_part_name}`',
).drop_quick()
```

### Deletion

#### `merge_delete(restriction=True, **kwargs)`
Deletes entries from master and parts matching restriction.

#### `merge_delete_parent(restriction=True, dry_run=True, **kwargs) -> list`
Deletes merge entries, parts, AND parent table entries. Use `dry_run=True` first.

### Population

#### `merge_populate(source: str, keys=None)`
Populates merge table from a source table.

```python
PositionOutput().merge_populate("TrodesPosV1")
```

### Utility

#### `extract_merge_id(restriction) -> Union[dict, list]`
Extracts merge_id from various restriction formats.

#### `get_source_from_key(key: dict) -> str`
Returns the source name for a given key.

---

## Per-master method availability

Merge routing lives on `_Merge`; `fetch1_dataframe()` is defined separately by the Position/LFP/Linearized masters. Resolve the part's merge ID, then call the supported master loader.

| Method | Defined on | NOT available on | Replacement for the other masters |
|--------|-----------|------------------|-----------------------------------|
| `get_restricted_merge_ids(key, sources=..., restrict_by_artifact=..., as_dict=...)` | `SpikeSortingOutput` only (`src/spyglass/spikesorting/spikesorting_merge.py:111`) | `PositionOutput`, `LFPOutput`, `DecodingOutput`, `LinearizedPositionOutput` | Resolve with `merge_restrict(...)` or `merge_get_part(...)`; guard the possible `None` return, then `.fetch("merge_id")` |
| `fetch_results(key)` | `DecodingOutput` only (`src/spyglass/decoding/decoding_merge.py:94`) | `PositionOutput`, `LFPOutput`, `SpikeSortingOutput`, `LinearizedPositionOutput` | Position/LFP/Linearized masters: `(Master & merge_key).fetch1_dataframe()` after resolving one merge ID. Spike sorting: `SpikeSortingOutput().get_spike_times(merge_key)` for spike times. |

The base-`_Merge` methods (`merge_view`, `merge_restrict`, `merge_get_part`, `merge_get_parent`, `merge_fetch`, `merge_populate`, `merge_delete`, `merge_delete_parent`, `extract_merge_id`, `get_source_from_key`) are the portable way to work across all five masters — reach for a per-master helper only when you are on that specific master and want its convenience shape.

**Why the convenience helpers exist.** `SpikeSortingOutput.get_restricted_merge_ids` wraps the common "resolve session + sort-group + artifact filter → merge_ids" flow that is specific to sorted data. `DecodingOutput.fetch_results` wraps the decoding-specific "load the xarray result set for one decode" flow (the V1 tables `ClusterlessDecodingV1` and `SortedSpikesDecodingV1` also define their own `fetch_results` — those are downstream computed tables, not merge masters). Neither pattern generalizes to the other four masters, which is why the helper isn't on the base.

**`fetch_results` has a merge-aware cardinality check — but the diagnostic is not bare `&`.** `DecodingOutput.fetch_results(key)` delegates through `cls().merge_restrict_class(key).fetch_results()` (`src/spyglass/decoding/decoding_merge.py:94-96`). `merge_restrict_class` (`src/spyglass/utils/dj_merge_tables.py:770-789`) does `parent.fetch("KEY", as_dict=True)` and raises `ValueError: Ambiguous entry. Data has mult rows in parent` when the key resolves to more than one parent row (not the `fetch1()` "expected one tuple" error). **Don't** precheck with `len(DecodingOutput & key) == 1` — that's subject to the silent-no-op footgun above because the master only has `merge_id` in its heading. Resolve first, then treat `None` as zero before taking `len()`:

```python
part = DecodingOutput.merge_get_part(key)
count = 0 if part is None else len(part)
```

The same guard is required with `merge_restrict(key)`. See [common_mistakes.md](common_mistakes.md) Common Mistake #2 for the general too-loose-restriction pattern.

## Projected FK rename pattern

When a Computed table needs two foreign keys that would collide on a shared primary-key slot, Spyglass uses `.proj(new_name='old_name')` in the table definition to rename one of them. At insert/populate time, pass the *renamed* field — not the original.

Examples in the wild:

- `RippleTimesV1` (ripple.py:186): `-> PositionOutput.proj(pos_merge_id='merge_id')`. Build populate key with `pos_merge_id`, not `merge_id`, because `RippleTimesV1`'s own primary FK into `RippleLFPSelection` already uses a `merge_id` slot via `LFPBandV1`.
- `MuaEventsV1` (mua.py:67–68): *two* renames at once — `PositionOutput.proj(pos_merge_id='merge_id')` and `IntervalList.proj(detection_interval='interval_list_name')`. Populate keys must use both renamed fields.

The pattern is widespread — other carriers include `LFPBandSelection` (`lfp/analysis/v1/lfp_band.py:26`), `PoseGroup.Pose` (`behavior/v1/core.py:28`), `UnitAnnotation` (`spikesorting/analysis/v1/unit_annotation.py:17`), and `SortedSpikesGroup.Units` (`spikesorting/analysis/v1/group.py:100-103`). (The rename lives on the *selection* / group table, not on the downstream `*V1` computed table — e.g. it is `LFPBandSelection`, not `LFPBandV1`, that carries it.) Grep `.proj(` inside `definition = """` blocks to find them in your own pipeline.

**How to detect it.** Read the target table's `definition`. If you see `.proj(foo='bar')` inside an FK line, `foo` is what your populate key needs, not `bar`. `Table.heading.primary_key` also lists the renamed names, not the originals.
