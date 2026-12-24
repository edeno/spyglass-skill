# Spyglass Common Tables Reference

Spyglass-managed common-ingest tables — sessions/files, intervals, electrodes/devices, brain regions, task/lab metadata, and video/DIO registries (`VideoFile`, `CameraDevice`, `DIOEvents`). For DataJoint operators on these tables, see [datajoint_api.md](datajoint_api.md).

## Contents

- [Session and File Management](#session-and-file-management)
- [Time Intervals](#time-intervals)
- [Subject and Lab](#subject-and-lab)
- [Hardware and Devices](#hardware-and-devices)
- [Electrophysiology](#electrophysiology)
- [Filtering](#filtering)
- [Position Tracking](#position-tracking)
- [Behavior and Task](#behavior-and-task)
- [Brain Regions](#brain-regions)
- [Table Relationship Summary](#table-relationship-summary)
- [Discovery Patterns](#discovery-patterns)

Import these from `spyglass.common`. In the database they live in separate schemas (`common_ephys`, `common_behav`, `common_task`, ...). All pipelines depend on them.

This is an overview, not a full schema copy. When a query depends on a column
not listed here, check it as described in [Discovery Patterns](#discovery-patterns).
To write your own table, see
[custom_pipeline_authoring.md](custom_pipeline_authoring.md).

**Adjacent concepts.** Group tables (`SortedSpikesGroup`, `PositionGroup`, `UnitSelectionParams`) live in pipeline-specific schemas, not in `common`, but the shape recurs across pipelines — see [group_tables.md](group_tables.md). Merge tables similarly live in pipeline schemas — see [merge_methods.md](merge_methods.md).

```python
from spyglass.common import (
    Session, Nwbfile, AnalysisNwbfile, IntervalList,
    Subject, LabMember, LabTeam, Institution, Lab,
    ElectrodeGroup, Electrode, Raw,
    DataAcquisitionDevice, CameraDevice, Probe, ProbeType,
    RawPosition, PositionSource, VideoFile, DIOEvents,
    PositionInfoParameters, IntervalPositionInfoSelection, IntervalPositionInfo,
    Task, TaskEpoch, BrainRegion, SensorData,
    FirFilterParameters,
)
```

## Session and File Management

### `Nwbfile`

- **Primary Key**: `nwb_file_name`
- Registry of every raw NWB file. All pipelines trace back here.

### `AnalysisNwbfile`

- **Primary Key**: `analysis_file_name`
- Tracks derived NWB files created by pipeline computations.

### `Session`

- **Primary Key**: `nwb_file_name` (FK to Nwbfile)
- One row per recording session. The most common starting point for queries.
- Links to `Subject`, `Institution`, `Lab`
- **Part Tables**: `Session.Experimenter` (maps sessions to lab members), `Session.DataAcquisitionDevice`

```python
# List all sessions
Session.fetch(limit=20)

# Sessions for a specific subject
Session & {'subject_id': 'J16'}

# Check exact schema
Session.describe()
```

## Time Intervals

### `IntervalList`

- **Primary Key**: `nwb_file_name`, `interval_list_name`
- Time windows that gate every analysis. Every pipeline uses intervals.
- `valid_times` attribute: array of [start, stop] timestamps

```python
# All intervals for a session
IntervalList & {'nwb_file_name': nwb_file}

# Get interval times
times = (IntervalList & {
    'nwb_file_name': nwb_file,
    'interval_list_name': '02_r1'
}).fetch1('valid_times')
```

**Interval operations** — the `Interval` class (from `spyglass.common`):

Construct it from a `valid_times` array (or an `IntervalList` key), call a
method, and read `.times` for the raw `(N, 2)` NumPy array. If older code fails
with an `ImportError` on `interval_list_intersect`, `interval_list_contains` or
similar functions, replace the call with the matching method.

```python
from spyglass.common import Interval

Interval(interval1).intersect(interval2).times    # intersection -> (N, 2) array
Interval(interval1).union(interval2).times          # union -> (N, 2) array
Interval(intervals).by_length(min_length=5.0).times # keep intervals > 5 s
Interval(intervals).contains(timestamps)            # timestamps inside the intervals
Interval(intervals).excludes(timestamps)            # timestamps outside the intervals
```

- `intersect`, `union`, and `by_length` return a new `Interval` — chain
  `.times` for the underlying array.
- `by_length` uses strict bounds: intervals equal to `min_length` or
  `max_length` are excluded.
- `contains` / `excludes` return a NumPy array of the matching timestamps
  directly (pass `as_indices=True` for their indices instead).

## Subject and Lab

### `Subject`

- **Primary Key**: `subject_id`
- Animal metadata: sex, species, genotype, description

### `LabMember`

- **Primary Key**: `lab_member_name`
- Used in `Session.Experimenter` and for permissions.

### `LabTeam`

- **Primary Key**: `team_name`
- Groups members for data access control. Part table: `LabTeam.LabTeamMember`.

### `Institution` / `Lab`

Simple lookup tables referenced by Session.

## Hardware and Devices

### `DataAcquisitionDevice`

- **Primary Key**: `data_acquisition_device_name`
- Amplifier/digitizer catalog.

### `CameraDevice`

- **Primary Key**: `camera_name`
- Camera hardware referenced by TaskEpoch.

### `ProbeType`

- **Primary Key**: `probe_type`
- Defines probe category, manufacturer, shank count.
- Use `ProbeType.describe()` for exact fields.

### `Probe`

- **Primary Key**: `probe_id`
- Physical probe instances linked to ProbeType.
- **Part tables**: `Probe.Shank`, `Probe.Electrode` (channel-level metadata, populated by ingestion).

## Electrophysiology

### `ElectrodeGroup`

- **Primary Key**: `nwb_file_name`, `electrode_group_name`
- Groups channels on a probe. Links to `BrainRegion` and optionally `Probe`.
- Use `ElectrodeGroup.describe()` for exact fields — includes region, hemisphere, description.

### `Electrode`

- **Primary Key**: `nwb_file_name`, `electrode_group_name`, `electrode_id` (inherits `nwb_file_name`, `electrode_group_name` from `ElectrodeGroup`; adds own `electrode_id`).
- Channel-level metadata (coordinates, region, probe position).
- Use `Electrode.heading` to see all available fields.

### `Raw`

- **Primary Key**: `nwb_file_name` (inherited from Session). `interval_list_name` is a **dependent FK** to `IntervalList` (below the `---` divider), not part of the PK.
- Entry point for raw ElectricalSeries. Upstream of LFP and spike sorting.
- Use `Raw.describe()` for exact schema.

## Filtering

### `FirFilterParameters`

- **Primary Key**: `filter_name`, `filter_sampling_rate`
- Library of FIR filter kernels used by LFP pipeline.

```python
# See available filters
FirFilterParameters.fetch('filter_name')

# Theta filters
FirFilterParameters & 'filter_name LIKE "Theta%"'
```

## Position Tracking

### `PositionSource`

- **Primary Key**: `nwb_file_name`, `interval_list_name` (FKs to `Session` and `IntervalList`).
- Non-PK: `source` (e.g. `"trodes"`, `"dlc"`, `"imported"`), `import_file_name`.
- Part table: `PositionSource.SpatialSeries` — one row per spatial series in the NWB file.
- Filled by `insert_sessions()`, which also creates the matching `RawPosition` rows. To run that step alone: `PositionSource().insert_from_nwbfile(nwb_file_name)`. Sessions with only DLC video may have no rows here; see [position_dlc_v1_pipeline.md](position_dlc_v1_pipeline.md).

### `RawPosition`

- Raw position data from hardware (LEDs, sensors). Upstream of position pipelines.

### `IntervalPositionInfoSelection` / `IntervalPositionInfo`

- `IntervalPositionInfoSelection` (Lookup): FK to `PositionInfoParameters` + `IntervalList`. Insert here before `IntervalPositionInfo.populate()`.
- `IntervalPositionInfo` (Computed): stores smoothed head position, orientation, and velocity (`head_position_object_id`, `head_orientation_object_id`, `head_velocity_object_id`).

## Behavior and Task

### `Task`

- **Primary Key**: `task_name`
- Lookup of behavioral task definitions.

### `TaskEpoch`

- **Primary Key**: `nwb_file_name`, `epoch`
- Maps each epoch to its task, environment, and camera.

### `VideoFile` / `DIOEvents`

- Video file registry and digital I/O events (TTL pulses, sync lines).
- `DIOEvents` is keyed by `nwb_file_name`, `dio_event_name`. To get the times when a line changed state:

```python
print((DIOEvents & {"nwb_file_name": nwb_file}).fetch("dio_event_name"))
dio = (DIOEvents & {"nwb_file_name": nwb_file, "dio_event_name": name}).fetch_nwb()[0]["dio"]
on_times = dio.timestamps[:][dio.data[:] == 1]    # seconds, same clock as the session
```

- `VideoFile` is keyed by `-> TaskEpoch` + `video_file_num`. Its `camera_name` is a plain attribute, not a foreign key to `CameraDevice`, so no dependency path links the two. Join on the shared name instead:

```python
VideoFile * CameraDevice & {"nwb_file_name": nwb_file}
```

- `CameraDevice` has no `nwb_file_name`, so restricting it by session returns every camera.
- `TaskEpoch` does have a nullable `-> CameraDevice` key, plus a `camera_names` list for epochs with several cameras.

## Brain Regions

### `BrainRegion`

- **Primary Key**: `region_id`
- Standardized anatomical labels (`region_name`, `subregion_name`, `subsubregion_name`).
- Both `ElectrodeGroup` and `Electrode` carry a secondary `-> BrainRegion` FK. For one contact, use the electrode-level region.

**Region of a single contact.** The region is set at ingest on `Electrode`. LFP filtering, spike sorting, and other pipeline steps don't change it, so you don't need a merge ID to look it up:

```python
from spyglass.common import BrainRegion, Electrode

rows = Electrode * BrainRegion & {"nwb_file_name": nwb_file, "electrode_id": 7}
print(len(rows))  # Electrode's key also includes electrode_group_name
rows.fetch("electrode_group_name", "region_name", as_dict=True)
```

Go through a pipeline's electrode list (`LFPElectrodeGroup.LFPElectrode`, `SortGroup.SortGroupElectrode`) only when the question is which contacts that analysis used.

## Table Relationship Summary

```text
Nwbfile
└── Session (1:1)
    ├── Subject (many:1)
    ├── Session.Experimenter → LabMember
    ├── IntervalList (1:many)
    ├── ElectrodeGroup (1:many) → BrainRegion
    │   └── Electrode (1:many) → BrainRegion
    ├── Raw (1:1)
    ├── TaskEpoch (1:many) → Task, IntervalList, CameraDevice
    ├── RawPosition (1:many)
    ├── VideoFile (1:many)
    └── DIOEvents (1:many)
```

## Discovery Patterns

For exact columns and keys outside the user's session, use the bundled scripts:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe <Class> --json          # from source
python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" describe <Class> --count --json    # from the database
```

In a Python session:

```python
# View full schema definition
Session.describe()

# View all columns
Session.heading

# Primary key fields only
Session.heading.primary_key

# Find common keys between tables for joining
common = set(Table1.heading.names) & set(Table2.heading.names)

# Find relationship path
Table1.parents()
Table2.children()
```

### Common Query Patterns

```python
# Find sessions by experimenter
sessions = (Session.Experimenter & {'lab_member_name': 'Name'}).fetch('nwb_file_name')

# Find a session's electrodes in a brain region. region_name is on BrainRegion;
# in a dict on Electrode it is silently ignored and you get every electrode.
electrodes = Electrode & {'nwb_file_name': nwb_file} & (BrainRegion & {'region_name': 'CA1'})

# Find electrode groups for a session
ElectrodeGroup & {'nwb_file_name': nwb_file}

# Get valid time intervals matching a pattern
IntervalList & {'nwb_file_name': nwb_file} & 'interval_list_name LIKE "%r1%"'
```
