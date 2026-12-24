<!-- pipeline-version: v1 -->
# FigURL Interactive Visualization

FigURL gives a shareable browser link for curating a spike sorting or viewing decoding and MUA results. The link is a temporary view, not a record of the analysis; for a paper, use [export.md](export.md).

## Contents

- [Prerequisites](#prerequisites)
- [Spike Sorting Curation via FigURL](#spike-sorting-curation-via-figurl)
- [Decoding Visualization](#decoding-visualization)
- [Common Gotchas](#common-gotchas)

## Prerequisites

- `kachery-cloud`, which Spyglass doesn't install by default. It is imported only when a link is made or read, so a missing package appears as `No module named 'kachery_cloud'` at that point. Install the `kachery-legacy` extra: `pip install 'spyglass-neuro[kachery-legacy]'`. Versions without that extra call it `kachery-cloud`.
- A configured Kachery zone; see [setup_config.md](setup_config.md#data-sharing-tables-kachery).
- Internet access. **Making a link uploads the data to Kachery's cloud**, so check with the user first if it's unpublished or restricted.

## Spike Sorting Curation via FigURL

The browser saves the user's decisions to `curation_uri`. Ask the user for a `gh://` path to a `curation.json` in a GitHub repository they can write to. If you leave it out, `insert_selection` generates a URI holding the current labels. That URI has fixed content, so reading it later returns the starting labels, not the user's edits.

```python
from spyglass.spikesorting.v1 import (
    CurationV1,
    FigURLCuration,
    FigURLCurationSelection,
)

curation_key = {"sorting_id": sorting_id, "curation_id": curation_id}
curation_uri = "gh://<owner>/<repo>/main/<session>/<sort_group>/curation.json"

# insert_selection adds a new row every time, so look for an existing one.
existing = FigURLCurationSelection & curation_key
print(existing.fetch("figurl_curation_id", "curation_uri", as_dict=True))

row = FigURLCurationSelection.insert_selection({
    **curation_key,
    "curation_uri": curation_uri,
    "metrics_figurl": [],       # or names of metric columns saved with this curation
})
sel_key = {"figurl_curation_id": row["figurl_curation_id"]}
FigURLCuration.populate(sel_key)
print((FigURLCuration & sel_key).fetch1("url"))
```

After the user has curated and saved, read the result and store it as a new curation:

```python
labels = FigURLCuration.get_labels(curation_uri)              # {unit_id: [labels]}
merge_groups = [[int(unit) for unit in group]                 # IDs may be text
                for group in FigURLCuration.get_merge_groups(curation_uri)]
print(labels, merge_groups)                                   # check before inserting

CurationV1.insert_curation(
    sorting_id=sorting_id,
    parent_curation_id=curation_id,
    labels=labels,
    merge_groups=merge_groups or None,                        # [] would break BurstPair
    description="manual curation via FigURL",
)
```

Pass the URI string itself; the methods load it. This records merge groups without applying them. `CurationV1.get_sorting(key, as_dataframe=True)` shows them: its `merge_groups` column lists, as text, the units to merge with each unit. `get_merged_sorting` and a link generated from that curation can't use them. To use the merges, apply them; see [spikesorting_v1_pipeline.md](spikesorting_v1_pipeline.md) for `apply_merge` and for registering the curation in `SpikeSortingOutput`.

### `Sorting object must have a 'curation_label' column`

Raised when Spyglass generates the URI from a curation with no unit labels; `labels=None` and `labels={}` both store none. Pass a `curation_uri` as above, or first add a child curation with at least one label:

```python
CurationV1.insert_curation(
    sorting_id=sorting_id,
    parent_curation_id=curation_id,
    labels={unit_id: ["accept"]},       # unlisted units get no label
    description="labeled for FigURL",
)
```

Keep `parent_curation_id`. Without it, the new row is recorded as another first curation, not as a child.

## Decoding Visualization

```python
from spyglass.decoding import DecodingOutput

view = DecodingOutput.create_decoding_view(
    key,                                     # must match one decoding result
    head_direction_name="head_orientation",  # position column, 2D views only
    interval_idx=None,                       # or an int for one interval
)
print(view.url(label="Decoding"))            # uploads the data and returns the link
```

It picks a 1D or 2D view from the decoder. If the orientation column isn't found, it tries to detect one, and otherwise leaves head direction out; both log a warning.

**This returns a view, not a link**, so call `.url(label="...")`; the label is required. The ripple and MUA figure methods differ: they return the URL string itself.

For MUA events, see [mua_pipeline.md](mua_pipeline.md).

## Common Gotchas

- **A link stopped working**: the uploaded data may have expired. `populate()` won't make a new link while the `FigURLCuration` row exists. Deleting that row is needed first; [inspect and confirm](destructive_operations.md#required-workflow).
- **Upload is slow**: large recordings can take minutes. Try a short sort interval first.
- **`get_labels` returns the original labels**: the user hasn't saved to that URI, or it was generated rather than a `gh://` path.
- **Only a v0 sorting exists**: v0 has separate FigURL tables; see [spikesorting_v0_legacy.md](spikesorting_v0_legacy.md). For new work use v1.
