# Custom Pipeline Authoring

Use this to design and write new tables that plug into Spyglass. For calling methods on existing tables, see [spyglassmixin_methods.md](spyglassmixin_methods.md). For query syntax and field ownership, see [datajoint_api.md](datajoint_api.md).

## Contents

- [Schema Naming and Your Write Surface](#schema-naming-and-your-write-surface)
- [Adding a column to a core Spyglass table](#adding-a-column-to-a-core-spyglass-table)
- [Five-Step Decision Tree](#five-step-decision-tree)
- [Non-Negotiables](#non-negotiables)
- [Single Custom Table (Not a Pipeline)](#single-custom-table-not-a-pipeline)
- [Canonical Schema Skeleton](#canonical-schema-skeleton)
- [Extending an Existing Pipeline](#extending-an-existing-pipeline)
- [Building from Ingested Tables](#building-from-ingested-tables)
- [AnalysisNwbfile Storage Pattern](#analysisnwbfile-storage-pattern)
- [Merge Table Guardrail](#merge-table-guardrail)
- [Permissions and Roles](#permissions-and-roles)
- [Further Reading in Spyglass docs](#further-reading-in-spyglass-docs)

## Schema Naming and Your Write Surface

Name a personal schema `<database_user>_<suffix>`, where `<database_user>` is `dj.config["database.user"]`. MySQL grants enforce this, so another prefix usually fails with an access error at `dj.schema(...)`.

- For user `testuser`, use `testuser_theta_gamma`, not `spyglass_testuser_theta_gamma`. There is no `spyglass_` namespace.
- Lab-shared prefixes are reserved: `behavior`, `common`, `decoding`, `figurl`, `lfp`, `linearization`, `mua`, `position`, `ripple`, `sharing`, `spikesorting`.
- Another user's prefix is off-limits without `dj_admin`.

| Role | Read | Own prefix | Shared prefixes |
| --- | --- | --- | --- |
| `dj_guest` | all schemas | no | no |
| `dj_collab` | all schemas | full | no |
| `dj_user` | all schemas | full | write and alter rows/tables, but not `CREATE` |
| `dj_admin` | all schemas | full | full |

Only an admin can declare a new shared table. Labs can change these grants, so check the live ones ([Permissions and Roles](#permissions-and-roles)) when it matters.

## Adding a column to a core Spyglass table

Don't edit the schema of a core table (`Session`, `Electrode`, `IntervalList`, `LFPV1`, and so on). A local edit doesn't change the shared database, and a real change needs an upstream release and a migration. Put a companion table in the user's own schema with a foreign key to the core table:

- `dj.Manual` for annotations and labels
- `dj.Computed` for values derived from upstream rows
- `dj.Lookup` for a controlled vocabulary

The new field is then available as a join, `CoreTable * MyCompanion`, and can be dropped without affecting anyone else. If the user needs the core change itself, suggest an upstream issue or PR.

## Five-Step Decision Tree

Add only the tables the analysis needs:

1. **No new table.** A one-off analysis can just query existing tables.
2. **Group table** (`dj.Manual` with a part): one input is a named set of rows, such as chosen units or electrodes. Reuse a Spyglass group if one fits; see [group_tables.md](group_tables.md). Don't put a variable-length member list in a Selection key.
3. **Parameters table** (`dj.Lookup`, name ends in `Params` or `Parameters`): any tunable value.
4. **Selection table** (`dj.Manual`, name ends in `Selection`): pairs one input with one parameter row. This is what the user inserts before `populate`.
5. **Computed table** (`dj.Computed` with `make()`): runs the analysis for each Selection row and stores the result.

**Choose the narrowest upstream table that already holds what you consume.** For band-filtered LFP, reference `LFPBandV1`, not `LFPOutput`, which would make you filter again and drift from the stored result. For a set of units, reference `SortedSpikesGroup`.

## Non-Negotiables

1. **Put `SpyglassMixin` first** in the inheritance list, before the DataJoint tier. Its overrides (`fetch_nwb`, permission-checked delete, export logging) don't apply otherwise. Part tables inherit `SpyglassMixinPart` alone.
2. **Keep Parameters, Selection, and Computed tables separate.** A Computed table that references its inputs directly runs on every combination of them, and a parameter blob on the Computed table prevents running a second parameter set. To change a parameter, insert a new named row; don't edit one that has results.
3. **Write sizeable results to `AnalysisNwbfile`** and keep only small values in columns.
4. **Reference one `AnalysisNwbfile` table per table.** Two raise `ValueError: Tables cannot have multiple AnalysisNwbfiles`.
5. **Don't hide duplicates when `make()` inserts into `IntervalList`.** Interval rows stay behind when the computed row that made them is deleted, so a re-run can meet an old interval of the same name. You then either get `Found N rows with existing names, but different times`, or, on versions without that check, `skip_duplicates=True` silently keeps the old times. Insert without `skip_duplicates`, build the name from the full key so it's unique, and treat the error as a reason to inspect. `update=True` changes the interval for every other row that uses it.

## Single Custom Table (Not a Pipeline)

A standalone annotation or notes table needs only one class:

```python
import datajoint as dj

from spyglass.common import Session
from spyglass.utils import SpyglassMixin

schema = dj.schema("testuser_annotations")  # <database_user>_<suffix>

@schema
class SessionAnnotations(SpyglassMixin, dj.Manual):
    definition = """
    -> Session
    author: varchar(32)
    annotation_time: datetime
    ---
    note: varchar(2000)
    """
```

If it later needs tunable parameters, add the Parameters, Selection and Computed tables rather than a `params` column.

## Canonical Schema Skeleton

Replace `compute_metric` with the real analysis. Test it on one Selection key before populating more.

```python
import datajoint as dj

from spyglass.common import IntervalList, Session  # noqa: F401
from spyglass.common.common_nwbfile import AnalysisNwbfile
from spyglass.utils import SpyglassMixin, SpyglassMixinPart

schema = dj.schema("testuser_myanalysis")

@schema
class MyAnalysisParams(SpyglassMixin, dj.Lookup):
    definition = """
    myanalysis_params_name: varchar(32)
    ---
    myanalysis_params: blob
    """
    contents = [["default", {"window_s": 0.5, "threshold": 3.0}]]

@schema
class MyAnalysisSelection(SpyglassMixin, dj.Manual):
    definition = """
    -> Session
    -> IntervalList
    -> MyAnalysisParams
    """

@schema
class MyAnalysis(SpyglassMixin, dj.Computed):
    definition = """
    -> MyAnalysisSelection
    ---
    -> AnalysisNwbfile
    result_object_id: varchar(40)
    """

    class Unit(SpyglassMixinPart):
        definition = """
        -> master
        unit_id: int
        ---
        value: float
        """

    def make(self, key):
        params = (MyAnalysisParams & key).fetch1("myanalysis_params")

        # result_df: DataFrame or array for the NWB file
        # unit_values: {unit_id: float} for the part table
        result_df, unit_values = compute_metric(key, **params)

        with AnalysisNwbfile().build(key["nwb_file_name"]) as builder:
            result_object_id = builder.add_nwb_object(
                result_df, table_name="result"
            )
            analysis_file_name = builder.analysis_file_name

        # Master first: part rows have a foreign key to it. The master row
        # needs the key plus every field below the `---`.
        self.insert1({
            **key,
            "analysis_file_name": analysis_file_name,
            "result_object_id": result_object_id,
        })
        self.Unit().insert(
            [{**key, "unit_id": u, "value": v} for u, v in unit_values.items()]
        )
```

## Extending an Existing Pipeline

To consume a merge table, reference it from the **Selection** table. Reusing the schema, params table and imports above:

```python
from spyglass.position import PositionOutput

@schema
class PosAnalysisSelection(SpyglassMixin, dj.Manual):
    definition = """
    -> PositionOutput
    -> MyAnalysisParams
    """

@schema
class PosAnalysis(SpyglassMixin, dj.Computed):
    definition = """
    -> PosAnalysisSelection
    ---
    -> AnalysisNwbfile
    result_object_id: varchar(40)
    """

    def make(self, key):
        merge_key = {"merge_id": key["merge_id"]}
        source = (PositionOutput & merge_key).fetch1("source")
        if source not in ("TrodesPosV1", "DLCPosV1"):
            raise ValueError(f"Unsupported position source: {source}")
        position_df = (PositionOutput & merge_key).fetch1_dataframe()
        nwb_file_name = PositionOutput.merge_get_parent(merge_key).fetch1(
            "nwb_file_name"
        )
        # compute, then build() and insert as in the skeleton
```

Check the source because a foreign key to a merge table accepts every source, but the sources don't share one interface. The loader also differs by merge table:

| Merge table | Load one row with |
| --- | --- |
| `PositionOutput` | `(PositionOutput & merge_key).fetch1_dataframe()`; `ImportedPose` rows need `fetch_pose_dataframe()` |
| `LFPOutput` | `(LFPOutput & merge_key).fetch1_dataframe()` |
| `LinearizedPositionOutput` | `(LinearizedPositionOutput & merge_key).fetch1_dataframe()` |
| `SpikeSortingOutput` | `SpikeSortingOutput().get_spike_times(merge_key)`; it has no `fetch1_dataframe` |
| `DecodingOutput` | `DecodingOutput.fetch_results(merge_key)`; it has no `fetch1_dataframe` |

If a table references two merge tables, rename one key, for example `-> PositionOutput.proj(pos_merge_id='merge_id')`, and pass `{"merge_id": key["pos_merge_id"]}` to the merge methods. More on loading: [merge_methods.md](merge_methods.md).

## Building from Ingested Tables

Reference the common table directly: `Raw`, `RawPosition`, `Electrode`, `ElectrodeGroup`, `IntervalList`, `DIOEvents`. When the input is a set of rows, make a group table first:

```python
from spyglass.common import ElectrodeGroup, IntervalList, Session  # noqa: F401

@schema
class MyProbeSet(SpyglassMixin, dj.Manual):
    """A named set of electrode groups (probes or shanks) in one session."""

    definition = """
    -> Session
    probe_set_name: varchar(32)
    """

    class Member(SpyglassMixinPart):
        definition = """
        -> master
        -> ElectrodeGroup
        """

@schema
class ProbeAnalysisSelection(SpyglassMixin, dj.Manual):
    definition = """
    -> MyProbeSet
    -> IntervalList
    -> MyAnalysisParams
    """
```

The Computed table references `ProbeAnalysisSelection` as in the skeleton. Its `make()` reads the members explicitly with `(MyProbeSet.Member & key).fetch("electrode_group_name")`.

## AnalysisNwbfile Storage Pattern

Store arrays, posteriors, embeddings and time series in an `AnalysisNwbfile`, not a `longblob` column. A blob can't be loaded with `fetch_nwb`, cleaned up as a file, or shared on DANDI.

Use `AnalysisNwbfile().build(nwb_file_name)` as in the skeleton. It creates the file, lets you add objects, and registers the file and its checksum when the block ends.

- Pass `table_name` for each object. The default depends only on the type, so a second DataFrame or array without a name raises `Object with name '...' already exists`.
- Finish all writes inside the `with` block. Afterwards, the builder raises `Cannot call add_nwb_object() in state: REGISTERED`.
- If the block raises, the file isn't registered.

**Never write to a file after it's registered.** The older manual sequence has no guard:

```python
# WRONG: edits a registered file, so its stored checksum no longer matches
analysis_file_name = AnalysisNwbfile().create(nwb_file_name)
AnalysisNwbfile().add(nwb_file_name, analysis_file_name)
AnalysisNwbfile().add_nwb_object(analysis_file_name, data, "result")
```

This raises no error when it runs; the mismatch shows up later, when the file is fetched. In existing code of this form, move `add()` last.

To see which custom analysis-file tables exist, use `AnalysisRegistry().all_classes` (a property, from `spyglass.common`).

## Merge Table Guardrail

Add a merge table only when several interchangeable implementations must stay usable through one key, such as `MyAnalysisV1`, `MyAnalysisV2` and an imported version. For a single-source pipeline, reference the Computed table directly; a merge table only adds a UUID lookup.

If you need one, name it `{Pipeline}Output`, inherit `_Merge` then `SpyglassMixin`, and use `merge_id: uuid` as the primary key with `source: varchar(32)` below the `---`. Copy the shape of `LFPOutput`.

## Permissions and Roles

Two separate checks can stop a user, and they have different fixes.

**MySQL grants** decide what the connection can do. See them with:

```python
import datajoint as dj

for row in dj.conn().query("SHOW GRANTS FOR CURRENT_USER()").fetchall():
    print(row[0])
```

| Action | Needs |
| --- | --- |
| Declare a table | `CREATE` on its schema, `REFERENCES` on the parents' schemas |
| `Table().alter()` | `ALTER` |
| Drop a table or schema | `DROP` |
| `populate()` | `SELECT` upstream; `INSERT` where it writes |
| Delete | `DELETE` on every downstream schema; see [Cascade stops](destructive_operations.md#cascade-stops-on-a-foreign-key-or-missing-grant) |

**Spyglass team membership** decides whether a delete is allowed for a given session's data. The user's database name is on the part table; the same restriction on `LabMember` is ignored and matches everyone.

```python
from spyglass.common.common_lab import LabMember, LabTeam

info = LabMember.LabMemberInfo & {"datajoint_user_name": dj.config["database.user"]}
if len(info) != 1:
    raise ValueError(f"Expected one LabMemberInfo row, found {len(info)}")
member = {"lab_member_name": info.fetch1("lab_member_name")}
print((LabTeam.LabTeamMember & member).fetch("team_name"))
```

If there is no row, Spyglass raises `Could not find exactly 1 datajoint user`. An admin adds the row; don't bypass the check. See [setup_troubleshooting.md](setup_troubleshooting.md).

## Further Reading in Spyglass docs

In `docs/src/ForDevelopers/` of the Spyglass repository: `CustomPipelines.md` (worked example), `TableTypes.md` (tiers and naming), `Schema.md` (file layout and definition syntax), `Classes.md` (mixins). `docs/src/Features/AnalysisTables.md` covers analysis files.
