# Maintaining the skill

For people editing the skill. Its guidance for Spyglass users lives in
[skills/spyglass/SKILL.md](../skills/spyglass/SKILL.md).

For live development, symlink the skill so edits show up in new sessions:

```bash
ln -s "$(pwd)/skills/spyglass" ~/.claude/skills/spyglass
```

`plugin.json` has no `version` on purpose. Claude Code keeps serving its
cached copy until a pinned version string changes; without one, it uses the
commit, so each push to master reaches installed users.

## Layout

```text
skills/spyglass/SKILL.md              # entry point, loaded when the skill triggers
skills/spyglass/references/           # topic files, read on demand
skills/spyglass/scripts/              # helper scripts (see scripts.md)
scripts/validate_all.sh               # one command for all checks
scripts/validate_skill.py             # static checks against Spyglass source
tests/test_validator_regressions.py   # validator fixtures
tests/test_runnable_imports.py        # opt-in live-import harness
evals/                                # eval cases and authoring notes
docs/upstream-spyglass-bugs.md        # Spyglass bugs the skill works around
```

## Checking the skill

The validator runs AST-based checks over the skill's markdown — no database,
no spyglass install required. A separate import harness needs a Spyglass
environment.

**Single command (recommended):**

```bash
scripts/validate_all.sh --spyglass-src /path/to/spyglass/src
```

This runs six stages in sequence: the main validator, the validator
regressions, the `code_graph.py` and `db_graph.py` fixtures, the `expectations`
check and the runnable-import harness. All but the import harness gate the exit
status.

**Individual commands:**

```bash
# Main validator — AST checks against a spyglass checkout
python3 scripts/validate_skill.py --spyglass-src PATH

# Regression fixtures — self-contained synthetic test cases
python3 tests/test_validator_regressions.py --spyglass-src PATH

# Import harness — actually imports modules; needs spyglass env
/path/to/conda/env/bin/python tests/test_runnable_imports.py \
    --spyglass-src PATH
```

**Useful flags on the main validator:**

- `-v` — show passing checks alongside warnings/failures
- `--strict` — treat any warning as a failure
- `--baseline-warnings N` — CI-friendly: fail only if warnings > N
  (lets a tree with N known-accepted warnings catch *new* ones)

## What the validator checks

Checks are numbered in `validate_skill.py`'s `main()` output. Broadly:

| Dimension | Checks |
| --- | --- |
| Instruction correctness | import resolution, method existence, kwarg validity, DataJoint anti-patterns, dict-restriction fields, insert/populate key shape (including keys carried by `**` spreads), session filters that skip merge-table sources |
| Freshness / drift | file path existence, notebook names, markdown links, citation line numbers, citation identifier match, link-landing content overlap |
| Size / shape | SKILL.md word caps, reference file line budgets, per-H2 subsection budgets |
| Hygiene | Python syntax in code blocks, third-person description, banned PR-number citations, cross-file code duplication |
| Evals | evals.json hallucinated class/method references |

See `validate_skill.py` for the full policy. Warnings are for approximate
checks (false-positive risk); failures are for bugs the AST can prove.

The validator proves that names, fields and signatures exist. It can't prove
that an example does the right thing: a snippet can use only real names and
still sort on the wrong interval. Read examples against the source or the
official notebooks when you change them.

## Adding a regression fixture

When a real bug slips past the validator and you're tightening a check to
catch it in the future, add a synthetic fixture first:

1. Write the fixture in `tests/test_validator_regressions.py`. It should
   construct the bug as a minimal synthetic md, run the relevant check
   against it, and `_assert_contains` / `_assert_warn_contains` on the
   expected message.
2. Register it in the `FIXTURES` list.
3. Run `python3 tests/test_validator_regressions.py --spyglass-src PATH`
   and confirm your fixture shows up in the output.
4. Then tighten the check in `validate_skill.py` until the fixture passes.

## Working on the skill content itself

Edit `SKILL.md` or `references/*.md`, then run the validator.

Size budgets are enforced: reference files have a 500-line soft cap and
700-line hard cap (hard = CI fail). H2 subsections warn above 150 lines.
When a file crosses a budget, the right response is usually to split
rather than raise the cap.

## Evals

`evals/evals.json` holds behavioral eval cases for `run_loop.py`-style
optimization. See `evals/README.md` for authoring conventions. The
validator's check scans eval prose for hallucinated method references
— a clean validator run is a precondition for trusting eval results.
