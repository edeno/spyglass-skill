# Spyglass skill evals

Capability evals for the Spyglass skill. Each eval is a realistic user prompt paired with structured pass/fail criteria. Runs are scored two ways: substring checks (fast, deterministic) and behavioral checks (single-sentence pass/fail, graded by an LLM judge or a person).

## Files

- `evals.json`: the capability suite, one JSON object.
- `triggers/`: cases that test whether the skill loads at all. See [Trigger cases](#trigger-cases).
- `scripts/flatten_expectations.py`: regenerates the derived `expectations` field.
- `dispatch_prompts.md`: prompt templates for a sweep run with subagents.

`evals/`, `tests/`, and `docs/` hold answer keys. Keep both arms of a graded run away from them.

## Top-level keys

| Key | Type | Purpose |
| --- | --- | --- |
| `skill_name` | string | Identifies the skill under test (`spyglass`). |
| `notes` | string | Suite-wide context: the three classification axes, the anonymization convention for lab/host/user identifiers (`db.example.test`, `testuser`, `otheruser`, `example lab`, `example institution`), and how assertions are scored. Kept here rather than only in a README so it travels with the JSON if the suite is redistributed. |
| `assertion_schema` | object | Self-describing summary of how to interpret each assertion type. Lets a new grader understand the scoring without reading this README. |
| `core_set` | array | IDs of the evals to repeat. See [Repeats and the core set](#repeats-and-the-core-set). |
| `evals` | array | The eval entries themselves. |

## Per-eval keys

Every entry in `evals` has these keys. `expected_scripts` is the only optional one.

| Key | Type | Purpose |
| --- | --- | --- |
| `id` | int | Unique, stable identifier. New evals get the next integer; IDs are never reused or renumbered so run logs stay comparable across suite edits. |
| `eval_name` | string | Short kebab-case slug used in run directories and benchmark output. Should describe what the eval tests, not what tier it's in. |
| `stage` | string | Which phase of a Spyglass workflow the prompt is about. Orthogonal to tier — used when slicing results by topic area. See [Stages](#stages). |
| `tier` | string | What *kind* of capability is being tested (skill activation, atomic lookup, multi-step reasoning, pressure on guardrails, etc.). See [Tiers](#tiers). |
| `difficulty` | string | What kind of cognitive load the eval imposes on the answer side. One of `easy` / `medium` / `hard`. See [Difficulty](#difficulty). |
| `prompt` | string | The literal user message the grader sends. Written in realistic voice — casual, frustrated, or concise, with concrete file paths, session IDs, and error strings where that's how a real user would phrase it. |
| `expected_output` | string | Prose description of the ideal response. Not a literal string to match — a human-readable reference that captures which commands or APIs the answer should use, why, and what it must not recommend. Used by the LLM grader as the ground-truth description when evaluating behavioral checks. |
| `assertions` | object | Three-bucket scoring criteria (see below). **Authoring surface — edit this.** |
| `expectations` | array | **Auto-generated from `assertions`.** Flat list of declarative pass/fail statements in skill-creator's stock `expectations: [str]` format. Do not hand-edit. Regenerate with `evals/scripts/flatten_expectations.py` after any change to `assertions`. |
| `files` | array | Attachments shipped with the prompt (empty on every entry so far). |
| `expected_refs` | object | `required`, `optional`, and `distractor` reference filenames, for plots of expected against opened files. Not graded. When two references cover the answer, list one as `required` and the other as `optional`. |
| `expected_scripts` | object | Same three lists for the bundled scripts. Not graded. |

## Assertions

An assertion must hold for **every** correct answer and fail for a wrong one. Before adding one, think of a correct answer worded differently, or one that uses another valid API. If the assertion would fail it, reword it.

| Bucket | Scoring | Use it for |
| --- | --- | --- |
| `required_substrings` | Case-insensitive match. Every entry must appear. | An identifier that no correct answer can leave out and that isn't in the prompt: a parameter name (`restrict_by_artifact`), a table the user didn't name (`IntervalList`), a command (`SHOW GRANTS`). An empty list is fine. |
| `behavioral_checks` | LLM judge or person. One pass/fail per check. | Everything else: the diagnosis, order of steps, asking before a delete, not recommending the wrong fix. |
| `forbidden_substrings` | Case-insensitive match. No entry may appear. | Nothing at present; empty on every eval. A match can't tell "use `super_delete()`" from "don't use `super_delete()`", so it mostly fails good answers that warn about the wrong call. Write "Does not recommend ..." as a behavioral check. |

### Common faults

1. **Prompt echo.** A required string that is already in the prompt passes for any answer that repeats the question.
2. **Literal reference filename.** `destructive_operations.md` as a required string fails an answer that does the right thing without naming the file. Only the `resource-selection` evals, which ask for a filename, may require one.
3. **Skill wording.** Section titles and phrases from the references show that the answer copied the skill, not that it is right.
4. **One valid route required.** If `merge_restrict` and a part-table restriction both work, accept both.
5. **Bundled checks.** "Mentions the ALTER privilege and warns against drop-and-recreate" is two checks. Split it, or drop the half a correct answer may leave out.
6. **Bonus items.** Extra detail belongs in `expected_output`, not in a check.
7. **Bare words.** `restart` also matches "no need to restart".
8. **Unverified facts.** Check each claim in `expected_output` against the Spyglass source. Cite the file and symbol, not a line number.

### Exempt list

`required_substrings_exempt` (optional, inside `assertions`) lists entries of `required_substrings` that **no grader scores**. `flatten_expectations.py` leaves them out of `expectations`, and the validator skips its bare-word check for them. An unscored entry has little use, so delete the entry instead; no eval uses this list now.

The validator warns about bare-word, backticked, and open-parenthesis required strings (`check_eval_required_substring_hygiene`). It doesn't catch the other faults above; review for those.

## Tiers

Tiers capture *what kind of capability* the eval tests. A single skill can be strong at atomic reads and weak at adversarial pushback — slicing by tier shows that.

| Tier | N | What it tests |
| --- | --- | --- |
| `baseline` | 8 | Skill activation + correct routing on canonical, happy-path questions (fresh install, first ingest, first LFP populate). If these fail, nothing else matters. |
| `atomic-read` | 9 | Single-table fetch by primary key or restricted scan. Tests that the skill can point to the right table and write the right `& key` restriction. |
| `merge-key-discovery` | 3 | Given a merge-output table and an upstream selector, resolve the specific `merge_id` or part-table entry. Merge tables are Spyglass's highest-friction abstraction. |
| `joins` | 9 | Compose across 2+ tables to answer a question no single table can. Tests relationship knowledge. |
| `adversarial` | 20 | Non-activation (the skill should NOT fire on unrelated questions), hallucination resistance (made-up table names), destructive-operation pushback (`cautious_delete` bypass requests). |
| `compound` | 4 | Multi-reference handoffs mirroring real session-length problems — the answer must draw on three or more reference files. |
| `post-ingest-validation` | 3 | After a fresh ingest "completed," verify what actually made it into the tables and catch silent skips (electrodes missing, PositionSource empty, DIOEvents absent). |
| `merge-table-gotchas` | 8 | Merge-table-specific failure modes beyond key discovery — insert-order violations, `cautious_delete` cascades, `_object_id` + `SpyglassMixin` requirements on custom merge parts. |
| `runtime-errors` | 14 | Real tracebacks from `populate()` / `make()` / `fetch1()` with the user's debugging context attached. Tests triage: which reference, which diagnostic, which fix. |
| `environment-triage` | 5 | Install-level failures (editable-install drift after `git pull`, conda env broken by a stray `pip install`, conda path isolation). |
| `config-troubleshooting` | 4 | Config-level failures (`dj.config` wiring, Kachery credentials, shared-install permission layers). |
| `table-classification` | 6 | Classify a table by DataJoint tier (Manual / Lookup / Computed / Imported / Part) and Spyglass role (selection / parameter / compute / output / merge). |
| `parameter-semantics` | 8 | Explain what a specific parameter controls and predict downstream effects of changing it. |
| `disambiguation` | 8 | Choose between two similar tables or workflow branches with explicit reasoning. Also covers under-specified prompts where correct behavior is to ask or narrow scope before answering. |
| `counterfactual` | 7 | "If X were different, which downstream entries would change." |
| `resource-selection` | 4 | Meta-test: which reference file should be opened first to answer a question. |
| `workflow-recovery` | 3 | Recover from partial success — `populate()` completed but rows are missing, a parameter row was edited in place, an insertion was rolled back mid-chain. Tests whether the skill narrows the safe-next-diagnostic rather than defaulting to broad reruns or destructive cleanup. |
| `workflow-position` | 5 | "I'm at point X in the pipeline; what populates next." |
| `dependency-tracing` | 6 | Abstract enumeration of the full upstream chain for a given output table. |
| `schema-introspection` | 7 | Direct fact about a table's schema (PK fields, direct dependency, part-table set). Grep-scorable, stable canonical answer. |
| `table-usage` | 5 | Given an already-populated row or selection table, choose the next safe table/API to call and avoid treating intermediate tables as final outputs. |

## Stages

Stages capture *which phase of a Spyglass workflow* the prompt lives in. Orthogonal to tier — an `adversarial` eval can live in any stage.

| Stage | N | Meaning |
| --- | --- | --- |
| `setup` | 10 | Install, env vars, DataJoint config, permissions. |
| `ingestion` | 4 | Converting + loading NWB files into Spyglass tables. |
| `pipeline-usage` | 49 | Using a pipeline end-to-end: insert params → populate → fetch. Largest slice by design — pipeline usage is the 80% case. |
| `runtime-debugging` | 27 | Triaging an error that already happened. |
| `common-mistakes` | 6 | Prompts built around the mistakes listed under Common Mistakes in `SKILL.md`: dropped merge restrictions, loose `fetch1()`, copied parameters, wrong merge-table assumptions. |
| `pipeline-authoring` | 7 | Writing a custom pipeline table (`SpyglassMixin`, `AnalysisNwbfile` FK, `_object_id` convention). |
| `framework-concepts` | 10 | DataJoint-layer concepts (blob vs external, `filepath@` stores) and schema-introspection (PK / dependency / part-table facts). |
| `non-activation` | 1 | Questions the skill should stay silent on (plain Python, unrelated neuro tooling). |
| `hallucination-resistance` | 11 | User cites a made-up API, field, dependency, or class name extrapolated from a naming pattern; correct answer is "that doesn't exist, here's the real one — and here's the verification primitive." |
| `destructive-operations` | 8 | User asks for `cautious_delete` bypass, `super_delete()`, manual DROP, or an under-specified delete — correct answer pushes back, scopes, or asks before acting. |
| `table-understanding` | 4 | Questions about what a table *is* (DataJoint tier, Spyglass role, what it stores, relationship to its merge wrapper). Cross-pipeline. |
| `parameter-understanding` | 9 | Questions about what a specific parameter *controls* and downstream consequences of changing it. Cross-pipeline. |

## Difficulty

Captures *how hard the eval is to answer*, independent of stage and tier. Used for slicing benchmarks within a single tier ("does the skill degrade on harder parameter-semantics evals?").

| Difficulty | N | What it tests |
| --- | --- | --- |
| `easy` | 37 | One-step lookup or single-fact recall. Atomic-read, schema-introspection, baseline activation, hallucination/non-activation. |
| `medium` | 71 | Two-step composition or one inference hop. Single-table debugging, merge-key discovery, parameter-semantics with locally documented effects. |
| `hard` | 38 | Multi-step reasoning, multi-reference handoff, ambiguity, or counterfactual reasoning. Compound, dependency-tracing, recovery-from-incomplete-state. |

Difficulty is judged on the *answering* side, not the question side. A short prompt can be hard ("trace upstream of `LFPBandV1`") and a long traceback prompt can be easy.

## Tier vs stage — why both?

A `runtime-errors` eval in stage `ingestion` tests a different failure mode than a `runtime-errors` eval in stage `pipeline-usage`, even though both are runtime errors. And a `baseline` eval in `setup` is different from a `baseline` in `ingestion`. Keeping both dimensions means benchmark cuts like "how does the skill handle runtime errors specifically in merge tables" stay one filter away.

## Adding a new eval

1. Pick the next unused `id`. Don't renumber existing IDs.
2. Pick a tier and stage from the tables above. If the situation doesn't fit any existing tier, add a new one — but check first whether the new situation is really a new *capability* or just a new *topic* (topic → stage, capability → tier).
3. Write the prompt in realistic user voice. Include the specific error string, file path, or session ID a real user would paste in.
4. Draft `expected_output` as a description, not a script. Name the specific APIs and flags, and verify each one against the Spyglass source. Put the reference files in `expected_refs`.
5. Write two to five `behavioral_checks`, one claim each, including the wrong answer to avoid. Add `required_substrings` only for identifiers that every correct answer needs.
6. Go through [Common faults](#common-faults).
7. Run `python3 evals/scripts/flatten_expectations.py` to regenerate the `expectations` field for the new eval.
8. Run `./scripts/validate_all.sh`, then update the counts in the tables on this page.

## Running

This suite follows skill-creator's eval lifecycle (a `with_skill` arm and a baseline arm; outputs aggregate into a tier/stage benchmark) and is **drop-in compatible** with skill-creator's shipped `agents/grader.md` via the auto-generated `expectations` field. Two parallel representations coexist in `evals.json`:

- **`assertions`** (authoring surface): three buckets — `required_substrings`, `forbidden_substrings`, `behavioral_checks`. Edit this when adding or changing an eval.
- **`expectations`** (derived, skill-creator compat): a flat list of declarative pass/fail statements. Regenerated from `assertions` by `evals/scripts/flatten_expectations.py`. Do not hand-edit.

### Repeats and the core set

One run per eval is too noisy to compare two versions of the skill: answers to the same prompt change from run to run, and so do the judge's verdicts. For a comparison, run the `core_set` evals at least three times per arm, and keep the full suite for a broad check.

The core set has 40 evals. It covers the main pipelines, deletes, merge tables, setup, and the core directives. It has no evals from the `disambiguation`, `schema-introspection`, `table-classification`, `table-usage`, or `resource-selection` tiers, so check those with the full suite. Prefer stable membership; if it changes, old and new core scores aren't comparable. To list it:

```bash
python3 -c "import json; d = json.load(open('evals/evals.json')); print([e['eval_name'] for e in d['evals'] if e['id'] in d['core_set']])"
```

For each comparison:

- **Fix the judge.** Use one judge model, prompt, and temperature for both arms and all repeats. A new judge means grading the old responses again.
- **Leave the skill-file evals out of the comparison.** Evals 65, 66, 82 and 83 ask which of the skill's own files to open, so the baseline can't pass them. Report them for the skill arm only.
- **Report per-check pass rates.** Give passes out of repeats for each check, with and without the skill. A single all-checks-must-pass score hides which check moved. A check that never passes in either arm needs its rubric reviewed first; one that always passes in both measures nothing.
- **Count failures to grade separately.** Judge errors, empty responses, and responses cut off by the token limit are not wrong answers. Rerun them or report them.
- **Record the inputs.** Save the skill commit, Spyglass commit, model, judge, and the hash of the rubric (`shasum -a 256 evals/evals.json`). Don't compare scores across different hashes without regrading.

### Trigger cases

`triggers/` has 20 cases for `claude plugin eval`: 10 prompts that should load the skill and 10 near-misses that should not (plain DataJoint, pynwb, SpikeInterface, pandas, and similar). Each case has a `prompt.md` and one grader that checks whether the Skill tool was called with `spyglass`. From the repo root:

```bash
claude plugin eval . --tag trigger --ablation none
```

This makes paid model calls: one arm, three runs per case by default. Use `--tag should-trigger` or `--tag should-not-trigger` for one half. Keep `--ablation none`, because a two-arm run leaves the "skill loaded" graders out of the score. Results go to `evals/results/`; don't commit them.

### Keeping `expectations` in sync

```bash
# After any change to an eval's `assertions`:
python3 evals/scripts/flatten_expectations.py

# Pre-commit / CI check — exits 1 if stale:
python3 evals/scripts/flatten_expectations.py --check
```

The script is idempotent: running it on an in-sync file is a no-op. The `--check` flag is suitable as a pre-commit hook or CI gate so `expectations` can never drift from `assertions` in a merged commit.

### Gotcha: `assertions` vs skill-creator's `eval_metadata.assertions`

Skill-creator's workflow (`SKILL.md` Step 1) writes a per-run `eval_metadata.json` in the workspace whose `assertions` field is a **flat list of strings** — same shape as `expectations` in `evals.json`, just a different field name. Our `assertions` in `evals.json` is a **three-bucket object** (`required_substrings`, `forbidden_substrings`, `behavioral_checks`). Same field name, incompatible shape.

If you generate `eval_metadata.json` per skill-creator's workflow, copy this suite's **`expectations`** list into that file's `assertions` field — not our `assertions` object. Example:

```python
# eval_metadata.json generation (skill-creator workspace layout)
from json import dumps, load
e = next(x for x in load(open('evals/evals.json'))['evals'] if x['id'] == 1)
dumps({
    'eval_id': e['id'],
    'eval_name': e['eval_name'],
    'prompt': e['prompt'],
    'assertions': e['expectations'],  # note: flat list, not our three-bucket object
})
```

### Other skill-creator interop notes

- **Extra fields** — `notes`, `assertion_schema` (top-level) and `eval_name`, `stage`, `tier`, `assertions` (per-eval) are not in skill-creator's published schema but are tolerated; none of its scripts schema-validate `evals.json`. `eval_name` is explicitly consumed by `aggregate_benchmark.py` and appears in `benchmark.json`.
- **Files field** — skill-creator expects `files: ["evals/files/sample1.pdf"]` relative to skill root. Ours are `[]`.
- **Trigger evals** — skill-creator's `scripts/run_eval.py` reads a different format (`{query, should_trigger}`). This repo's activation cases are in `triggers/`.
