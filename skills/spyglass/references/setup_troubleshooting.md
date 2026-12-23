# Spyglass Setup Troubleshooting

Errors during installation and first run: install, import, config, connection, and base directory. For installation steps, see [setup_install.md](setup_install.md); for configuration, [setup_config.md](setup_config.md). For `populate`, `make`, or `fetch1` failures, see [runtime_debugging.md](runtime_debugging.md).

## Contents

- [First-response diagnostic](#first-response-diagnostic)
- ["Could not find SPYGLASS_BASE_DIR"](#could-not-find-spyglass_base_dir)
- [Database Connection Fails](#database-connection-fails)
- ["Cannot import spyglass"](#cannot-import-spyglass)
- [Import-time failures (`from spyglass.settings ...`)](#import-time-failures-from-spyglasssettings-)
- [Stores Mismatch Warning](#stores-mismatch-warning)
- [`AccessError` / `PermissionError` on a shared installation](#accesserror--permissionerror-on-a-shared-installation)
- [Environment Creation Fails](#environment-creation-fails)
- [`ImportError` / symbol-moved errors after `git pull`: editable-install drift](#importerror--symbol-moved-errors-after-git-pull-editable-install-drift)
- [`KeyError: '<column>' is not in the table heading` after `git pull`](#keyerror-column-is-not-in-the-table-heading-after-git-pull)
- [Setting a DataJoint password on first connect](#setting-a-datajoint-password-on-first-connect)
- [`Access denied for CREATE command` on shared-prefix schemas](#access-denied-for-create-command-on-shared-prefix-schemas)
- [`HDF5_USE_FILE_LOCKING` on shared / NFS filesystems](#hdf5_use_file_locking-on-shared--nfs-filesystems)

## First-response diagnostic

Run this before reading tracebacks:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py"
```

It checks the DataJoint config, the Spyglass import, the base directory and its subdirectories, the database connection (with a time limit), and pinned versions, and reports which of them is broken. `--check <name>` runs one check and `--json` gives machine-readable output.

## "Could not find SPYGLASS_BASE_DIR"

No base directory is set. Set one in the environment:

```bash
export SPYGLASS_BASE_DIR=~/spyglass_data
```

or in the DataJoint config file:

```json
{
  "custom": {
    "spyglass_dirs": {
      "base": "/path/to/data"
    }
  }
}
```

If it is set but not picked up, the likely causes are a `dj_local_conf.json` in the working directory hiding the global config, or a kernel started before the variable was exported. `verify_spyglass_env.py --check base_dir_resolved` shows the source in use; [setup_config.md](setup_config.md#config-file-location) has the order.

## Database Connection Fails

1. For Docker, check that Docker is running and the container is up.
2. Check the non-secret settings. The config file can hold passwords, so never `Read` or `cat` it:

    ```bash
    python "$SPYGLASS_SKILL_DIR/scripts/scrub_dj_config.py"
    ```

    Look at `database.host`, `database.user`, `database.port`, and `database.use_tls` (`true` for remote hosts, `false` for localhost). `DJ_HOST`, `DJ_USER`, and `DJ_PASS` override the file. If the password itself is in doubt, have the user check it.
3. Test the connection with a time limit. A bare `dj.conn()` can hang on an unreachable server.

    ```bash
    python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py" --check dj_connection --timeout 10
    ```

A timeout or MySQL error 2003 means the host, port, VPN, or firewall. Error 1045 means the server was reached and the user name or password is wrong. `not attempted: dj.config has no database.password` is not a fault if the user normally types the password: the check never prompts. Have them run `import datajoint as dj; dj.conn()` in their own terminal.

## "Cannot import spyglass"

- `ModuleNotFoundError: No module named 'spyglass'`: the wrong environment is active, or Spyglass isn't installed in it. Run `conda activate spyglass`, then `pip install -e .` from the checkout.
- `OperationalError (2003)`: many Spyglass modules connect to the database on import. Fix [the connection](#database-connection-fails).
- `PermissionError`: see the next section.
- Any other `ImportError` or `AttributeError`: see [editable-install drift](#importerror--symbol-moved-errors-after-git-pull-editable-install-drift), then [Env drift](setup_install.md#env-drift-and-upstream-breakages).

## Import-time failures (`from spyglass.settings ...`)

`PermissionError: [Errno 13] Permission denied: '/path/to/shared/storage/deeplabcut'` during the import means Spyglass tried to create a directory where this user can't write. It creates every directory in its tree on import, plus the DLC and MoSeq base directories, so this can happen to users who never use DLC.

Find where the path comes from, in this order:

| Directory | Sources, first match wins |
|---|---|
| Base, `raw`, `analysis`, ... | `custom.spyglass_dirs.*` in the config, `SPYGLASS_*_DIR`, then the default under the base directory |
| DLC base | `custom.dlc_dirs.base`, `DLC_BASE_DIR`, `DLC_PROJECT_PATH`, then `<base>/deeplabcut` |
| MoSeq base | `custom.moseq_dirs.base`, `MOSEQ_BASE_DIR`, then `<base>/moseq` |

Then either have the directory's owner grant write access, or point it somewhere writable. Spyglass can't be imported yet, so have the user edit the JSON config by hand:

```json
{
  "custom": {
    "dlc_dirs": {"base": "/your/writable/path"}
  }
}
```

If the path comes from an environment variable, `unset` it. Then restart Python.

## Stores Mismatch Warning

`Setting config DJ stores to resolve mismatch` means the `stores` paths in the config file differ from the directories Spyglass resolved. Spyglass uses the resolved ones for this session and leaves the file alone. If the resolved paths are right, update `stores.raw.location` and `stores.analysis.location` in the file; if not, fix the base directory. See [Stores Configuration](setup_config.md#stores-configuration).

## `AccessError` / `PermissionError` on a shared installation

Three separate systems can refuse. Permission failures during a delete are covered in [destructive_operations.md](destructive_operations.md).

**1. MySQL grants.**

```python
import datajoint as dj

dj.conn().query("SHOW GRANTS FOR CURRENT_USER();").fetchall()
```

Grants are given per schema prefix. If nothing covers the schema named in the error, ask the database admin for a grant, or use a prefix you already have.

**2. Filesystem permissions.**

```bash
ls -ld /path/to/failing/dir    # owner, group, and mode
id                              # this user's groups
```

If others can write and this user can't, the directory's group is probably missing from `id`; an admin has to add it.

Subdirectories under `analysis/` and `recording/` belong to whoever first populated them, so others get `EACCES` unless the directory is group-writable. The owner can run `chmod -R g+w <dir>`. If it keeps happening, ask the admin for a lasting fix, such as a scheduled job that resets group permissions. No Spyglass helper repairs permission bits; `Nwbfile.cleanup()` in particular removes file-tracking rows, and files if asked.

**3. `LabMember.LabMemberInfo` onboarding.** Deletes need the DataJoint user to be linked to a lab member:

```text
ValueError: Could not find exactly 1 datajoint user <name> in
common.LabMember.LabMemberInfo. Please add one: []
```

Add the rows once per person. On some installs only an admin may write these tables.

```python
import datajoint as dj
from spyglass.common import LabMember

LabMember.insert_from_name("Jane Doe")
LabMember.LabMemberInfo.insert1({
    "lab_member_name": "Jane Doe",
    "google_user_name": "jane@example.test",
    "datajoint_user_name": dj.config["database.user"],
    "admin": 0,
})
```

`admin=1` skips permission checks on deletes, so leave it at 0 unless the person is a lab admin.

## Environment Creation Fails

Run `conda clean --all` and retry. If a broken environment is left behind, or an existing one needs replacing, follow the rebuild steps in [setup_install.md](setup_install.md#env-drift-and-upstream-breakages). Data directories are not affected.

## `ImportError` / symbol-moved errors after `git pull`: editable-install drift

Symptom: `ImportError: cannot import name ...` or `AttributeError: module 'spyglass...' has no attribute ...` for something that exists in the checkout.

```bash
python -c "import importlib.util as u; print(u.find_spec('spyglass').origin)"
```

If the path is in `site-packages`, Python is loading an installed copy instead of the checkout:

```bash
conda activate spyglass
cd <your spyglass source>
pip install -e .
```

If the path is the checkout, a dependency may have moved. The same `pip install -e .` picks up new requirements. Either way, restart the kernel afterwards; a running one keeps the old modules.

If the missing symbol belongs to DataJoint, install the range Spyglass declares in `pyproject.toml`:

```bash
pip install -U "datajoint>=0.14.5,<2.0"
```

## `KeyError: '<column>' is not in the table heading` after `git pull`

The code now declares a column the database doesn't have. `DataError (1406): Data too long for column ...` can have the same cause.

**Confirm.** Compare what the code declares with what the database holds:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe <Class> --json
python "$SPYGLASS_SKILL_DIR/scripts/db_graph.py" describe <Class> --json
```

**Fix.** An admin applies the migration listed in `CHANGELOG.md` for each version between the old checkout and the new one. Follow the entry exactly: most call `Table().alter()`, but some need SQL that `alter()` can't do. The usual form:

```python
from spyglass.common import *  # alter() needs every referenced class in scope

SomeTable().alter()
```

Altering a table changes the shared database for everyone, so don't run it for an ordinary user. If the admin can't do it yet, go back to the previous Spyglass version.

## Setting a DataJoint password on first connect

The user runs this themselves:

```python
import datajoint as dj

dj.set_password(update_config=False)   # prompts for the new password twice
```

`update_config=False` matters. Otherwise DataJoint offers to write the new password in plaintext to `./dj_local_conf.json`, and that file then hides the global config whenever Python starts in that folder. Afterwards, update `DJ_PASS` or wherever the old password was stored.

`QuerySyntaxError ... near 'PASSWORD('` means DataJoint is too old for a MySQL 8 server. Upgrade it as shown above.

## `Access denied for CREATE command` on shared-prefix schemas

Many labs don't let ordinary users create tables under shared prefixes such as `common_*` or `spikesorting_v1_*`. Declare custom tables in a schema whose prefix your grants cover, usually your database user name. See [custom_pipeline_authoring.md](custom_pipeline_authoring.md#schema-naming-and-your-write-surface).

## `HDF5_USE_FILE_LOCKING` on shared / NFS filesystems

HDF5 file-locking errors on a shared drive mean the variable was not `FALSE` when the HDF5 library loaded. Spyglass sets it on import, but that is too late if `h5py` or `pynwb` was imported first, and an existing value is kept. Set it in the shell that starts Python:

```bash
export HDF5_USE_FILE_LOCKING=FALSE
```

More in the Spyglass repo: `docs/src/GettingStarted/TROUBLESHOOTING.md` and `DATABASE.md`.
