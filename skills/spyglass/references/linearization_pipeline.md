<!-- pipeline-version: v1 -->
# Linearization Pipeline

Projects 2D position onto a track graph to give a 1D position along the track:
`PositionOutput` + `TrackGraph` + `LinearizationParameters` →
`LinearizedPositionV1` → `LinearizedPositionOutput`. For 2D position, see
[position_pipeline.md](position_pipeline.md). Decoding on a track uses its own
copy of the geometry, see [decoding_pipeline.md](decoding_pipeline.md).

## Contents

- [Canonical Example](#canonical-example)
- [TrackGraph geometry](#trackgraph-geometry)
- [Key Tables](#key-tables)
- [LinearizedPositionOutput Merge Table](#linearizedpositionoutput-merge-table)
- [Dependency: track_linearization](#dependency-track_linearization)

## Canonical Example

```python
import numpy as np
from spyglass.linearization.merge import LinearizedPositionOutput
from spyglass.linearization.v1 import (
    LinearizationParameters, LinearizationSelection,
    LinearizedPositionV1, TrackGraph,
)
from spyglass.position import PositionOutput

# 1. Track geometry: a T-shaped track, coordinates in cm, in the same frame as
#    position_x / position_y. Replace with coordinates read from your own plot.
track_graph_key = {"track_graph_name": "t_track_room1"}
if not (TrackGraph & track_graph_key):
    TrackGraph.insert1({
        **track_graph_key,
        "environment": "t_track",
        "node_positions": np.array([
            (100.0, 20.0),     # 0: end of the stem
            (100.0, 100.0),    # 1: junction
            (40.0, 100.0),     # 2: left arm end
            (160.0, 100.0),    # 3: right arm end
        ]),
        "edges": np.array([(0, 1), (1, 2), (1, 3)]),
        "linear_edge_order": [(0, 1), (1, 2), (1, 3)],
        "linear_edge_spacing": 15,          # cm between edges in 1D
    })

# 2. Params. The table has no rows until you insert one. These are the column
#    defaults: nearest-edge projection, no HMM.
LinearizationParameters.insert1(
    {"linearization_param_name": "default"}, skip_duplicates=True
)

# 3. The position to linearize, as one merge_id. position_key is the full key of
#    one source, such as a TrodesPosV1 row.
part = PositionOutput.merge_get_part(position_key)
if part is None or len(part) != 1:
    raise ValueError(f"need one entry, got {0 if part is None else len(part)}")
pos_merge_id = part.fetch1("merge_id")

# 4. Check the graph against the data BEFORE populating
position_df = (PositionOutput & {"merge_id": pos_merge_id}).fetch1_dataframe()
ax = position_df.plot(x="position_x", y="position_y", linewidth=0.3)
(TrackGraph & track_graph_key).plot_track_graph(ax=ax)

# 5. Selection + populate. This also adds the merge table entry. The field is
#    pos_merge_id, a renamed merge_id.
selection_key = {
    "pos_merge_id": pos_merge_id,
    **track_graph_key,
    "linearization_param_name": "default",
}
LinearizationSelection.insert1(selection_key, skip_duplicates=True)
LinearizedPositionV1.populate(selection_key)
assert len(LinearizedPositionV1 & selection_key) == 1, "populate did not complete"

# 6. Load
merge_key = {"merge_id": (
    LinearizedPositionOutput.LinearizedPositionV1 & selection_key
).fetch1("merge_id")}
linear_df = (LinearizedPositionOutput & merge_key).fetch1_dataframe()
# linear_position, track_segment_id, projected_x_position, projected_y_position
```

- The position source must be `TrodesPosV1` or `DLCPosV1`. `LinearizedPositionV1`
  reads an NWB object named `position`, which `CommonPos` and `ImportedPose` do
  not have.
- There is no interval field. The time range is that of the position entry.

## TrackGraph geometry

| Column | Shape | Meaning |
| --- | --- | --- |
| `node_positions` | `(n_nodes, 2)` | node coordinates in cm |
| `edges` | `(n_edges, 2)` | pairs of node indices that are connected |
| `linear_edge_order` | `(n_edges, 2)` | the edges in the order they are laid out in 1D. Reversing a pair reverses that segment |
| `linear_edge_spacing` | one number or `(n_edges - 1,)` | gap between consecutive edges in 1D |
| `edge_map` | optional | merges edges, for example two arms treated as one |

Use a gap so that positions on different arms do not touch in 1D. Without it,
smoothing or binning mixes the end of one arm with the start of the next.

Check the 1D layout with
`(TrackGraph & track_graph_key).plot_track_graph_as_1D()`. If a graph turns out
wrong, insert a corrected one under a new name. Editing a graph that results
already refer to makes those results no longer match their inputs.

`track_segment_id` identifies the edge a sample was assigned to. To see the numbers
on the track, use `plot_track_graph(draw_edge_labels=True)`. If the animal seems to
jump between arms near a junction, the arms are too close for nearest-edge projection.
Insert a `LinearizationParameters` row with `use_hmm=1`, which also uses the
previous position.

## Key Tables

- **TrackGraph** (Manual): key `track_graph_name`.
- **LinearizationParameters** (Lookup, no shipped rows): key
  `linearization_param_name`; `use_hmm` (0), `route_euclidean_distance_scaling`
  (1.0), `sensor_std_dev` (5.0 cm), `diagonal_bias` (0.5). The last three apply
  only with the HMM.
- **LinearizationSelection**: `pos_merge_id`, `track_graph_name`,
  `linearization_param_name`.
- **LinearizedPositionV1** (Computed): same key.

`spyglass.linearization.v0` also defines `TrackGraph` and
`LinearizationParameters`. Check the import path when reading someone's code.

Decoding tables have no foreign key to `TrackGraph`. The decoder takes the
geometry from the `environments` in its `DecodingParameters` row, so it has to be
given there as well.

## LinearizedPositionOutput Merge Table

Parts: `LinearizedPositionV1` (current) and `LinearizedPositionV0` (legacy).

The v1 part has no `nwb_file_name`, so filtering the merge table by session finds
only v0 rows. Resolve the position entry first (step 3), then filter by
`pos_merge_id` (step 6). See
[merge_methods.md](merge_methods.md#fields-you-can-restrict-by-per-source).

## Dependency: track_linearization

`LinearizedPositionV1` calls `track_linearization.get_linearized_position`.
`make_track_graph` builds the networkx graph, and `plot_track_graph` and
`plot_graph_as_1D` draw it. The `TrackGraph` methods above wrap these.
