# Helper scripts

These ship with the skill in `skills/spyglass/scripts/`. Claude runs them; users can too. When to use the two graph scripts is in [source_verification.md](../skills/spyglass/references/source_verification.md); the others are linked from the pages that need them.

```bash
python "$SPYGLASS_SKILL_DIR/scripts/code_graph.py" describe LFPV1
```

`SPYGLASS_SKILL_DIR` is the directory containing the installed `SKILL.md`. `SPYGLASS_SRC` is the directory containing the `spyglass/` package, usually a checkout's `src/`. Run from the user's project directory so that DataJoint finds its `dj_local_conf.json`.

| Script | What it does | Needs |
| --- | --- | --- |
| `code_graph.py` | Reads Spyglass source: table definitions, foreign-key paths, who defines a method | Python 3.9+ |
| `db_graph.py` | Queries the configured database: rows, counts, live headings, live table graph | The Python that runs Spyglass (`info` and `--help`: 3.9+) |
| `verify_spyglass_env.py` | Checks config, Spyglass import, directories, database connection, dependency versions | Python 3.9+; run it with the environment being checked |
| `scrub_dj_config.py` | Prints a DataJoint config with secrets masked | Python 3.9+ |
| `safe_delete.py` | Previews a delete, then runs it only if it removes the same rows. Imported into the user's session, not a command | Python 3.9+, DataJoint 0.14 |
| `_index.py` | Source index imported by the two graph scripts and `scripts/validate_skill.py`; not a command | Python 3.9+ |

Each command lists its options and exit codes under `--help`. `code_graph.py info --json` and `db_graph.py info --json` also describe the payloads.

## What "read-only" means for `db_graph.py`

Importing a table module through DataJoint can create schemas and tables and insert rows. `db_graph.py` replaces two DataJoint methods before it imports anything: only SELECT, SHOW, DESCRIBE and EXPLAIN reach the server, and inserts made during an import are skipped and counted on stderr. If a module's schema does not exist, the script exits 6 and creates nothing.

It does not cover:

- an `--import` module that writes files or opens its own database connection
- the directories Spyglass creates when it is imported
- a `filepath@` field, whose file DataJoint may copy into the local stage when it is fetched

## Tests

`scripts/validate_all.sh` runs the two graph test files. The others use pytest, and CI runs them separately:

```bash
python3 tests/test_code_graph.py --spyglass-src "$SPYGLASS_SRC"
python3 tests/test_db_graph.py --python-env /path/to/spyglass/env/bin/python
uvx --with pytest --with packaging pytest tests/test_scrub_dj_config.py tests/test_verify_spyglass_env.py
```

`tests/test_safe_delete.py` needs an empty, throwaway MySQL server and is skipped without one, or fails if `CI` is set. Its docstring has the commands.

Without `--python-env`, `test_db_graph.py` uses a fake DataJoint (`tests/fakes.py`) and skips the fixtures that need the real one. Some of those query the configured database.

## Moving a script upstream

The scripts are prototypes for Spyglass itself:

| Script | Possible home |
| --- | --- |
| `scrub_dj_config.py` | `spyglass.settings` |
| `verify_spyglass_env.py` | `spyglass.utils.diagnostics`, replacing Spyglass's `scripts/validate.py` |
| `code_graph.py`, `_index.py` | `spyglass.utils.code_graph` |
| `safe_delete.py` | `spyglass.utils.mixins.cautious_delete` |
| `db_graph.py` | `spyglass.utils.db_graph`, keeping the read-only guard |

When one is merged there, point the references at the Spyglass command, then delete the script and its tests. `scripts/validate_skill.py` imports `_index.py`, so give it a replacement first.

## Adding a script

1. Put it in `skills/spyglass/scripts/`. State the Python version and dependencies in its docstring, and its exit codes in `--help`.
2. Add tests in `tests/`, and run them from `scripts/validate_all.sh` or CI.
3. Link it from each reference where a reader would need it.
4. Add it to the tables above.
5. Run `scripts/validate_all.sh` and `ruff check .`.
