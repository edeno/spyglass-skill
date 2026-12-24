# Spyglass Installation

Installing Spyglass with the installer, or by hand from an environment file, source, or pip. To configure an existing install, see [setup_config.md](setup_config.md). For errors, see [setup_troubleshooting.md](setup_troubleshooting.md).

## Contents

- [Prerequisites](#prerequisites)
- [Installation Methods](#installation-methods)
- [Env drift and upstream breakages](#env-drift-and-upstream-breakages)
- [Environment Setup Scenarios](#environment-setup-scenarios)
- [Installer and Validator Scripts](#installer-and-validator-scripts)

## Prerequisites

- Python 3.10 to 3.12 (`requires-python` in `pyproject.toml`). An older Python fails with `ImportError: cannot import name 'TypeAlias' from 'typing'`.
- conda or mamba (miniforge works well).
- About 10 GB of disk for a minimal install, 25 GB for a full one.
- macOS or Linux. Windows support is experimental.
- A MySQL server: the lab's, or a local one in Docker.

## Installation Methods

### Automated Installer (Recommended)

```bash
git clone https://github.com/LorenFrankLab/spyglass.git
cd spyglass
python scripts/install.py
conda activate spyglass
```

It builds the conda environment, installs Spyglass from the checkout, sets up the database connection and data directories, and validates the result.

**The user should run it in their own terminal.** It asks questions, including for passwords, and will hang or fail in a non-interactive shell. Preview it with `--dry-run`. Flags that remove questions are listed under [`scripts/install.py`](#scriptsinstallpy).

Use the methods below only if the installer can't be used.

### conda (from environment file)

```bash
conda env create -f environments/environment_min.yml
conda activate spyglass
pip install -e .
```

Run `pip install -e .` even though the environment file already installs Spyglass: that copy is not linked to the checkout, so later `git pull`s would have no effect.

`environment_min.yml` is the default choice. The others in `environments/`:

| File | Environment name | Use for |
|---|---|---|
| `environment_min.yml` | `spyglass` | Default |
| `environment.yml` | `spyglass` | All optional dependencies, including `mountainsort4` |
| `environment_dlc.yml` | `spyglass-dlc` | DeepLabCut |
| `environment_moseq_cpu.yml`, `environment_moseq_gpu.yml` | `spyglass-moseq-cpu`, `spyglass-moseq-gpu` | Keypoint MoSeq |

To use another name, edit `name:` in the file first. `mamba` works in place of `conda`.

### From Source, inside an existing Spyglass environment (development)

```bash
conda activate spyglass
git clone https://github.com/LorenFrankLab/spyglass.git
cd spyglass
pip install -e .   # source edits take effect on the next Python start
```

### pip (into an existing environment)

```bash
pip install spyglass-neuro
```

This sets up neither an environment nor a database connection; do those as described in [setup_config.md](setup_config.md). Sorters and DeepLabCut are not included. `mountainsort4` also needs `pybind11`; if its build fails, run `conda install -c conda-forge pybind11` first.

## Env drift and upstream breakages

Installing one package into a working environment can move shared dependencies (`numpy`, `setuptools`, `pydot`, `networkx`) and break Spyglass. Typical symptoms:

- `AttributeError` for `np.issctype`: numpy 2 was installed. Spyglass needs `numpy<2`.
- `module 'cv2' has no attribute 'gapi'`: `opencv-python` and `opencv-python-headless` share one `cv2` folder and overwrite each other. Uninstall both, then reinstall `opencv-python`.
- `"ndx-franklab-novela is not a namespace"`
- `pkg_resources` errors after a `setuptools` upgrade
- `ImportError: cannot import name 'OpticalFiberLocationsTable' from 'ndx_optogenetics'`: that package doesn't match the version Spyglass pins

Before adding a package, run `pip install --dry-run <pkg>` and check that no shared dependency moves.

**First fix.** From the checkout, `pip install -e .` restores the versions Spyglass pins.

**Rebuild, if that isn't enough.** This deletes the environment, including every package the user added, so save a list and confirm first. Data and the DataJoint config are not touched.

```bash
conda activate spyglass && pip freeze > ~/spyglass_env_before.txt
conda deactivate
conda env remove -n spyglass
conda env create -f environments/environment_min.yml   # or the file it was built from
conda activate spyglass
pip install -e .
```

If the create step fails on a corrupt or stale download, run `conda clean --all` and retry.

## Environment Setup Scenarios

### Local Development with Docker Database

```bash
python scripts/install.py --docker
```

Starts MySQL at localhost:3306 from the `datajoint/mysql:8.0` image, with user `root` and a tutorial password. If you run the container yourself, use that same tag. An older server can fail with `SSLV3_ALERT_HANDSHAKE_FAILURE`. For a localhost server, set `database.use_tls` to `false`.

### Joining an Existing Lab (Remote Database)

```bash
python scripts/install.py --remote --db-host db.example.test --db-user testuser
```

The user runs this themselves: it asks for the password and then offers to change it on the server. TLS is turned on for remote hosts.

### Non-Interactive / CI Setup

```bash
export SPYGLASS_BASE_DIR=/data/spyglass
python scripts/install.py --minimal --docker
```

Choosing the install type, database, and base directory up front removes those questions. It still asks if a `spyglass` environment (unless `--force`, which overwrites it) or a `~/.datajoint_config.json` already exists. A remote database can't be set up unattended because of the password-change question; use config-only mode for that.

### Config-Only Mode (No Environment Creation)

```bash
python scripts/install.py --config-only --remote --db-host db.example.test --db-user testuser --base-dir ~/data
```

Writes `~/.datajoint_config.json` and nothing else. It asks for the password unless `SPYGLASS_DB_PASSWORD` is set, and asks before replacing an existing file (back up, overwrite, or keep).

The installer always stores the password in that file as plaintext. Never `Read` or `cat` it; see [Reading the config file safely](setup_config.md#reading-the-config-file-safely).

### Lab Administrator Setup

To leave new members only their credentials to enter, export `SPYGLASS_BASE_DIR` from a shared profile such as `/etc/profile.d/spyglass.sh`, or write a wrapper around the installer. `scripts/setup_franklab.sh` is an example.

### Obtaining tutorial NWB files

Links to the example files are in the tutorial notebooks (`00_Setup.ipynb`, `02_Insert_Data.ipynb`). If a link is dead, check the same notebook on the `master` branch.

## Installer and Validator Scripts

### `scripts/install.py`

| Flag | Description |
| ------ | ------------- |
| `--minimal` / `--full` | Core dependencies only, or all optional ones |
| `--docker` | Set up a local MySQL in Docker |
| `--remote` | Connect to a remote database |
| `--db-host HOST`, `--db-port PORT`, `--db-user USER` | Connection details (port 3306, user `root` by default) |
| `--db-password PASS` | Password. Prefer the `SPYGLASS_DB_PASSWORD` variable, which stays out of shell history when set from a prompt |
| `--env-name NAME` | Conda environment name (default: `spyglass`) |
| `--base-dir PATH` | Data directory (overrides `SPYGLASS_BASE_DIR`) |
| `--config-only` | Write the config file, skip the environment |
| `--kachery` | Also install the optional Kachery packages |
| `--skip-validation` | Skip the final check |
| `--dry-run` | Show the plan without changing anything |
| `--force` | Overwrite an existing environment without asking |

### `scripts/validate.py`

Run `python scripts/validate.py` from the checkout to answer "did the install finish?". It checks the Python version, conda or mamba, and `import spyglass`, which must pass, and the Spyglass config and database connection, which only warn. Exit code 1 means a required check failed.

When one part looks broken, use the skill's own script. It has a time limit on the database check and can run one check at a time:

```bash
python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py"
python "$SPYGLASS_SKILL_DIR/scripts/verify_spyglass_env.py" --check dj_connection --timeout 10
```

`--check` accepts `dj_config_loaded`, `spyglass_importable`, `base_dir_resolved`, `base_dir_exists_writable`, `subdirs_exist_writable`, `dj_connection`, and `version_pins`.
