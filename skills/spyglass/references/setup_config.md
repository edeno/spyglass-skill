# Spyglass Configuration

Configuring an already-installed Spyglass: database connection, directory layout, environment variables, and file sharing. To install, see [setup_install.md](setup_install.md). For errors, see [setup_troubleshooting.md](setup_troubleshooting.md).

## Contents

- [Database Configuration](#database-configuration)
  - [Config File Location](#config-file-location)
  - [Config File Structure](#config-file-structure)
  - [Reading the config file safely](#reading-the-config-file-safely)
  - [Generating Config Programmatically](#generating-config-programmatically)
  - [Stores Configuration](#stores-configuration)
- [Directory Configuration](#directory-configuration)
  - [Setting the Base Directory](#setting-the-base-directory)
  - [Directory Tree](#directory-tree)
  - [Per-Directory Overrides](#per-directory-overrides)
  - [Accessing Directories at Runtime](#accessing-directories-at-runtime)
  - [Additional Environment Variables](#additional-environment-variables)
- [Sharing Files (Shared Store)](#sharing-files-shared-store)
- [Data Sharing Tables (Kachery)](#data-sharing-tables-kachery)

## Database Configuration

Spyglass uses DataJoint, which needs a MySQL-compatible database. DataJoint keeps its settings in a JSON file.

### Config File Location

DataJoint loads **one** config file when it is imported, the first that exists:

1. `dj_local_conf.json` in the current working directory
2. `~/.datajoint_config.json` (global)

The two are not merged. A local file hides the global one completely, so a stray `dj_local_conf.json` in a notebook folder can drop the `custom` and `stores` settings held in the global file. The environment variables `DJ_HOST`, `DJ_USER`, and `DJ_PASS` override whichever file was loaded.

### Config File Structure

`dj_local_conf_example.json` in the Spyglass repo is a full template. The main database fields:

```json
{
  "database.host": "localhost",
  "database.user": "your_username",
  "database.port": 3306,
  "database.use_tls": false,
  "enable_python_native_blobs": true,
  "filepath_checksum_size_limit": 1073741824
}
```

- **`database.host`**: `localhost` for Docker, otherwise the lab's database server.
- **`database.use_tls`**: `false` for localhost, `true` for remote hosts. The installer picks this for you; `save_dj_config()` always defaults to `True`.
- **`database.password`**: leave it out where possible. The file is plaintext, so every look at it exposes the password. Set `DJ_PASS`, or let DataJoint prompt. If it must stay in the file, run `chmod 600` on it.
- **`filepath_checksum_size_limit`**: largest external file, in bytes, whose checksum is verified. Spyglass uses 1 GB.

### Reading the config file safely

**Never `Read` or `cat` `dj_local_conf.json` or `~/.datajoint_config.json`, and never print `dj.config`.** They can hold a plaintext database password, S3 keys, and tokens, and anything a tool prints stays in the conversation. Use the bundled script:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/scrub_dj_config.py"
# Or, with an explicit path:
python "$SPYGLASS_SKILL_DIR/scripts/scrub_dj_config.py" path/to/dj_local_conf.json
```

It masks passwords, keys, tokens, and similar fields anywhere in the file and leaves host, user, port, and paths readable. The scrubbed JSON goes to stdout, so it can be piped into `jq`. If the script is unavailable, ask the user to report the specific non-secret fields you need; don't improvise a filter.

To check what Spyglass resolves rather than what the file says:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py" --check dj_config_loaded --check base_dir_resolved
```

### Generating Config Programmatically

Have the user run this in their own session, because it asks before replacing an existing file:

```python
from spyglass.settings import SpyglassConfig

SpyglassConfig().save_dj_config(
    save_method="global",              # ~/.datajoint_config.json; "local" writes ./dj_local_conf.json
    base_dir="/path/to/spyglass_data",
    database_host="db.example.test",
    database_user="testuser",
    database_use_tls=True,             # False for localhost
    set_password=False,
)
```

- Pass `database_host`. The default is the Frank Lab server.
- Pass `set_password=False`. The default (`True`) prompts for a new password and changes it on the MySQL server.
- Add `output_filename` only to write somewhere else. When it is given, `save_method` is ignored.
- The whole in-memory config is saved. If `DJ_PASS` is set, or a password was typed or loaded earlier, it lands in the file as plaintext. The same is true of `dj.config.save_local()` and `dj.config.save_global()`.

From a shell, `python scripts/install.py --config-only` does the same job; see [setup_install.md](setup_install.md#config-only-mode-no-environment-creation).

### Stores Configuration

DataJoint "stores" say where external files (raw data, analysis results) live on this machine:

```json
{
  "stores": {
    "raw": {
      "protocol": "file",
      "location": "/path/to/base/raw",
      "stage": "/path/to/base/raw"
    },
    "analysis": {
      "protocol": "file",
      "location": "/path/to/base/analysis",
      "stage": "/path/to/base/analysis"
    }
  }
}
```

Importing `spyglass.settings` sets `dj.config["stores"]` from the resolved directories, **in memory only**. Two consequences:

- **The file can go stale.** It holds absolute paths, so a config copied to a machine that mounts the shared drive elsewhere points at the wrong place. Code that uses DataJoint without importing Spyglass then fails with `FileNotFoundError: Inaccessible local directory ...`. Fix the base directory for that machine, then save a config there.
- **Import order matters.** `DataJointError: The filepath data type is disabled` usually means a table was used before any `spyglass` import, since Spyglass also sets `DJ_SUPPORT_FILEPATH_MANAGEMENT`. Import `spyglass.settings` first.

To see the resolved locations:

```python
import datajoint as dj
from spyglass.settings import SpyglassConfig

print(SpyglassConfig().base_dir)
print({name: store["location"] for name, store in dj.config["stores"].items()})
```

## Directory Configuration

Spyglass keeps its data in a tree under one base directory. `directory_schema.json` in the `spyglass` package defines the layout.

### Setting the Base Directory

In order of precedence:

1. `SpyglassConfig(base_dir="...")`
2. `dj.config['custom']['spyglass_dirs']['base']` in the DataJoint config file
3. The `SPYGLASS_BASE_DIR` environment variable

There is no default. A value in the config file beats the environment variable, which is the usual reason an `export SPYGLASS_BASE_DIR=...` seems to be ignored. `verify_spyglass_env.py --check base_dir_resolved` reports which source won.

```bash
export SPYGLASS_BASE_DIR=/data/spyglass
```

### Directory Tree

```text
$SPYGLASS_BASE_DIR/
  raw/              # Raw NWB files
  analysis/         # Analysis NWB output files
  recording/        # Extracted recordings for spike sorting
  spikesorting/     # Spike sorting output
  waveforms/        # Waveform data
  tmp/              # Temporary files
  video/            # Video files
  export/           # Exported data
  .kachery-cloud/   # Kachery cloud cache
  kachery_storage/  # Kachery persistent storage
  deeplabcut/       # DLC base directory
    projects/       # DLC project files
    video/          # DLC video files
    output/         # DLC output files
  moseq/            # MoSeq base directory
    projects/       # MoSeq project files
    video/          # MoSeq video files
```

Missing directories are created when Spyglass is imported, so an unwritable one makes the import fail; see [setup_troubleshooting.md](setup_troubleshooting.md#import-time-failures-from-spyglasssettings-).

### Per-Directory Overrides

Any directory can be set on its own, in the config file:

```json
{
  "custom": {
    "spyglass_dirs": {
      "base": "/data/spyglass",
      "raw": "/fast_disk/raw",
      "analysis": "/fast_disk/analysis"
    }
  }
}
```

or through the environment:

```bash
export SPYGLASS_RAW_DIR=/fast_disk/raw
export SPYGLASS_ANALYSIS_DIR=/fast_disk/analysis
```

The config sections are `spyglass_dirs`, `kachery_dirs`, `dlc_dirs`, and `moseq_dirs`. The variable name is `{PREFIX}_{KEY}_DIR` with prefix `SPYGLASS`, `KACHERY`, `DLC`, or `MOSEQ`. The config file wins over the variable, and these per-directory variables are ignored when `SpyglassConfig(base_dir=...)` is called with a base directory.

### Accessing Directories at Runtime

```python
from spyglass.settings import SpyglassConfig

config = SpyglassConfig()
config.base_dir           # Base directory
config.raw_dir            # Raw NWB files
config.analysis_dir       # Analysis output
config.recording_dir      # Extracted recordings
config.sorting_dir        # Spike sorting
config.waveforms_dir      # Waveforms
config.temp_dir           # Temporary files
config.video_dir          # Video
config.export_dir         # Exports
config.dlc_project_dir    # DLC projects (also dlc_video_dir, dlc_output_dir)
config.moseq_project_dir  # MoSeq projects (also moseq_video_dir)
```

### Additional Environment Variables

Spyglass sets these on import unless they are already set:

| Variable | Default | Purpose |
| --- | --- | --- |
| `FIGURL_CHANNEL` | `franklab2` | FigURL visualization channel |
| `DJ_SUPPORT_FILEPATH_MANAGEMENT` | `TRUE` | Lets DataJoint use external files |
| `KACHERY_CLOUD_EPHEMERAL` | `TRUE` | Kachery cloud mode |
| `HDF5_USE_FILE_LOCKING` | `FALSE` | HDF5 file locking |
| `KACHERY_ZONE` | `franklab.default` | Kachery zone; also settable as `custom.kachery_zone` |

The `FIGURL_CHANNEL` and `KACHERY_ZONE` defaults belong to the Frank Lab. Other labs should set their own before importing Spyglass.

## Sharing Files (Shared Store)

The shared store lets other labs read a file by name. A lab-run web service, the broker, checks who may read each file. If `spyglass-store` is not a command, or `Nwbfile` has no `share_file` method, this install has only [Kachery](#data-sharing-tables-kachery). `notebooks/03_Data_Sync.ipynb` is the walkthrough.

**Set up once.**

1. Add the broker address, supplied by whoever runs it, to the DataJoint config:

   ```json
   {
     "custom": {
       "backends": {
         "store": {"url": "https://store.example.org", "auto_upload": false}
       }
     }
   }
   ```

2. Have the user run `spyglass-store login` in a terminal. It signs in through GitHub. `spyglass-store status` shows the current login.
3. Have a database admin link the GitHub login to the lab member: `LabMember.set_github_user_name("Jane Doe", "jane-gh")`. Ordinary users get a `PermissionError` that spells out the update to send to the admin. Until linked, a person can read only public files.

**Share a file.** Sharing uploads data off the machine, so agree the file and the scope with the user first. The defaults are the widest: `scope="public"` and an immediate upload.

```python
from spyglass.common import AnalysisNwbfile, Nwbfile

Nwbfile().share_file(
    nwb_file_name,
    scope="group",              # "private", "group", or "public" (the default)
    teams=["Example Team"],     # existing LabTeam names; required for "group"
)
AnalysisNwbfile().share_file(analysis_file_name, scope="private")
```

- `populate=False` records the choice without uploading. `SharedRawFile.populate()` or `SharedAnalysisFile.populate()` (from `spyglass.sharing`) uploads later.
- Calling `share_file` again replaces the scope and teams. For an uploaded file, only its owner can do this. **It also changes the analysis files that inherited their scope from this file**, uploaded ones included, so making a raw file public can make its results public. Files whose scope was set by hand keep it. **After narrowing, check the log:** an uploaded result owned by someone else keeps its old scope, with only a warning, so it can stay public.
- With `auto_upload` set to `true`, analysis files made from a shared raw file are uploaded automatically.
- Narrowing the scope does not recall copies already downloaded.

**Read a shared file.** Call `fetch_nwb()` as usual. Spyglass tries the local file, then the store, then Kachery, then DANDI. A file you lack permission for looks the same as a missing one, so check the login, the GitHub link, and the file's scope before concluding it is gone. Set `custom.prefer_download` to `true` to download whole files instead of streaming.

## Data Sharing Tables (Kachery)

Kachery is the older sharing route and is being retired. Where the shared store exists, use that for new shares. Kachery needs the `kachery-cloud` package; if it is missing, install the extra with `pip install "spyglass-neuro[kachery-legacy]"` (`[kachery-cloud]` on installs that lack that name).

Sharing takes three tables, in order:

```python
from spyglass.sharing.sharing_kachery import (
    KacheryZone,                      # Manual: zones this install can publish to
    AnalysisNwbfileKacherySelection,  # Manual: pairs a zone with an analysis file
    AnalysisNwbfileKachery,           # Computed: uploads the selected pairs
)
```

`AnalysisNwbfileKachery.populate()` handles only the pairs in the selection table. Linked files are recorded in its part table, `AnalysisNwbfileKachery.LinkedFile`.

**When Kachery calls fail** ("Client not registered", server errors, or no access):

- **Client directory.** Spyglass points `KACHERY_CLOUD_DIR` at `$SPYGLASS_BASE_DIR/.kachery-cloud`, but `kachery-cloud-init` run in a plain shell uses `~/.kachery-cloud`. Set one location, either `custom.kachery_dirs.cloud` in the config or `KACHERY_CLOUD_DIR` in the shell (the config wins), then run `kachery-cloud-init` with `KACHERY_CLOUD_DIR` exported to that path.
- **Zone.** Set `KACHERY_ZONE` before importing Spyglass. Here the environment variable beats `custom.kachery_zone`. The zone's admin must have added the user's GitHub account.

```python
from spyglass.settings import config

print(config.get("KACHERY_CLOUD_DIR"), config.get("KACHERY_ZONE"))
```

VS Code over SSH often skips `~/.bashrc`, so the config file is the more reliable place for both.
