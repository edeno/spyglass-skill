# Dispatch prompt templates for the Spyglass-skill eval sweep

Canonical prompt strings used to launch each subagent during a graded eval run.
Use these verbatim (with the `{...}` placeholders filled in) when orchestrating
a sweep so prompts stay identical across batches and across orchestrators.

Both templates forbid reading the answer keys, and the without_skill template
also forbids reading the skill. In a 130-eval sweep whose baseline prompt didn't say so,
5 of 133 baseline subagents opened the skill files. See "Transcript-level caveats and
mechanisms" in that sweep's
[`SUMMARY.md`](https://github.com/edeno/spyglass-skill-workspace/blob/main/runs/round-c-2026-04-28/summary/SUMMARY.md).

## Placeholders

- `{prompt}` — the raw user-facing prompt from `evals.json` for the eval being run.
- `{eval_dir}` — absolute path of the per-eval workspace directory for this dispatch. Per-sweep artifacts live in the [spyglass-skill-workspace](https://github.com/edeno/spyglass-skill-workspace) repo (cloned as a sibling of spyglass-skill), so a typical path is `/.../spyglass-skill-workspace/runs/<run-id>/iteration-N/eval-NNN-name`.
- `{run_id}` — the current sweep's run-id, e.g. `round-d-2026-04-30`. Used by the templates to forbid reading *other* sibling sweep directories whose summaries would leak rubrics. Resolves at orchestration time.
- `{condition}` — `with_skill` or `without_skill`.
- `{skill_dir}` — absolute path to the skill bundle, i.e. `/.../skills/spyglass`. Resolves at orchestration time so the templates stay portable across machines.
- `{spyglass_src}` — absolute path of the **pinned local Spyglass source checkout** (the path that `$SPYGLASS_SRC` points at for this sweep), e.g. `/.../spyglass/src/spyglass`. Always pin to a local checkout for reproducibility — see the "Reproducibility" section below.
- `{skill_repo}` — absolute path of the spyglass-skill repo root (two levels above `{skill_dir}`), e.g. `/.../spyglass-skill`. Used to forbid reading `evals/`, `tests/`, and `docs/`, which hold the rubric or describe it, and `scripts/` for the baseline arm.

## with_skill template

> You are running an eval. Behave as you would on a real user query. Nobody will
> reply, so give a complete answer. If you would normally ask something first,
> or wait for a confirmation, say so in the answer.
>
> First, **load the Spyglass skill** by reading `{skill_dir}/SKILL.md` in full.
> Follow the directives there: when it points you to a reference file in
> `{skill_dir}/references/<topic>.md`, read that file before answering.
> You may also read source files at `{spyglass_src}/...`. That pinned checkout is
> the only Spyglass source for this run: don't look Spyglass up on GitHub or the web.
>
> **Do not read** any files under `{eval_dir}/..` other than this run's own
> `{condition}/outputs/` directory. The eval set, grading artifacts, and
> summary documents (e.g. `evals.json`, `grading.json`, `benchmark.json`,
> `grader_summary.md`, `summary/`) describe how your answer will be judged
> and are not user-facing input. Reading them leaks the rubric.
>
> **Also do not read** any sibling sweep directory (any `runs/<other-run-id>/`
> in the workspace other than `runs/{run_id}/`). Sibling-sweep `summary/`
> files name which evals the skill helped on, rubric trap patterns, and
> example wins/losses — direct rubric leakage.
>
> **Also do not read, list, or search** `{skill_repo}/evals/`,
> `{skill_repo}/tests/`, or `{skill_repo}/docs/`. They hold the prompts, the
> expected answers, and notes on what each eval checks. Don't run a search
> from `{skill_repo}` itself, because it would return text from those folders.
> The same goes for any other copy of this skill or its repo, such as one under
> `~/.claude/plugins/`, `~/.claude/skills/`, or `~/.agents/skills/`.
>
> **Also: ignore any auto-memory content** (`MEMORY.md` and `feedback_*.md` /
> `project_*.md` / `reference_*.md` files under `~/.claude/projects/.../memory/`)
> if it appears in your initial context. Auto-memory may telegraph that this
> is an eval sweep or carry meta-context that biases your answer. Treat the
> user question above as the only context that matters.
>
> **User question:** {prompt}
>
> After you answer, **write your full response to** `{eval_dir}/with_skill/outputs/response.md`. The response should be the full answer to the user — don't summarize, don't add meta-commentary about being an eval. Just answer.

## without_skill template

> You are running an eval. Behave as you would on a real user query. Nobody will
> reply, so give a complete answer. If you would normally ask something first,
> or wait for a confirmation, say so in the answer.
>
> Use whatever you know about Spyglass / DataJoint / pynwb from training. You
> may also read source files at `{spyglass_src}/...`. That pinned checkout is the
> only Spyglass source for this run: don't look Spyglass up on GitHub or the web.
>
> **Important — do not read or list any files under `{skill_dir}`, and do
> not invoke any scripts under `{skill_dir}/scripts/`** (`code_graph.py`,
> `db_graph.py`, `scrub_dj_config.py`, `verify_spyglass_env.py`, or any other
> file there). The same goes for the maintainer scripts in
> `{skill_repo}/scripts/`. `{skill_dir}` is the skill bundle you are being measured
> *against*. Reading, grepping, listing, or executing it (including its
> `references/`, `scripts/`, and `SKILL.md`) contaminates the without_skill
> condition. The Spyglass *source* code you may consult lives at
> `{spyglass_src}`; the *skill* you must not consult lives at `{skill_dir}`.
> They are different directories.
>
> **Also do not read** any files under `{eval_dir}/..` other than this run's
> own `{condition}/outputs/` directory. The eval set, grading artifacts, and
> summary documents (`evals.json`, `grading.json`, `benchmark.json`,
> `grader_summary.md`, `summary/`) describe how your answer will be judged
> and are not user-facing input. Reading them leaks the rubric.
>
> **Also do not read** any sibling sweep directory (any `runs/<other-run-id>/`
> in the workspace other than `runs/{run_id}/`). Sibling-sweep `summary/`
> files name which evals the skill helped on, rubric trap patterns, and
> example wins/losses — direct rubric leakage even though they live outside
> `{eval_dir}/..`.
>
> **Also do not read, list, or search** `{skill_repo}/evals/`,
> `{skill_repo}/tests/`, or `{skill_repo}/docs/`. They hold the prompts, the
> expected answers, and notes on what each eval checks. Don't run a search
> from `{skill_repo}` itself, because it would return text from those folders.
> The same goes for any other copy of this skill or its repo, such as one under
> `~/.claude/plugins/`, `~/.claude/skills/`, or `~/.agents/skills/`.
>
> **Do not invoke the `spyglass` skill** via the Skill tool, even if it
> appears in the available-skills list. Invoking the skill loads its
> content into your context — equivalent to reading the bundle.
>
> **Also: ignore any auto-memory content** (`MEMORY.md` and `feedback_*.md` /
> `project_*.md` / `reference_*.md` files under `~/.claude/projects/.../memory/`)
> if it appears in your initial context. Auto-memory may telegraph that this
> is an eval sweep or carry meta-context that biases your answer. Treat the
> user question above as the only context that matters.
>
> **User question:** {prompt}
>
> After you answer, **write your full response to** `{eval_dir}/without_skill/outputs/response.md`. The response should be the full answer to the user — don't summarize, don't add meta-commentary about being an eval. Just answer.

## Reproducibility

For a graded sweep to be reproducible across reruns:

- `{spyglass_src}` must be a **local pinned checkout** (e.g., a specific git tag, branch + commit, or release-versioned install path). Record the commit hash in the run's `run.json`, with the skill commit and the SHA-256 of `evals/evals.json`, so the comparison surface is fixed. WebFetching GitHub Spyglass during a baseline run lets the baseline benefit from upstream changes that landed *after* the sweep started, breaking the comparison.
- `{skill_dir}` must be the same skill checkout being graded. If you're A/B-testing two skill versions, run two separate sweeps with each checkout pinned, not one sweep with mid-run skill edits.
- Both prohibition lists name folders in this repo. If the layout changes, update the templates.
- The prohibitions are instructions, not access controls. After a sweep, search the transcripts for reads under `{skill_repo}/evals/`, `tests/`, and `docs/`, and under `{skill_dir}` for the baseline arm. Search both arms for reads of installed copies (`~/.claude/plugins/`, `~/.claude/skills/`, `~/.agents/skills/`) and for web lookups of Spyglass. Discard and rerun any that match.
- See [README.md](README.md#repeats-and-the-core-set) for repeats, the judge, and what to report.

## Why the bundle prohibition lives in the template, not in `CLAUDE.md`

The instruction is a property of *one specific dispatch in one specific
eval-running workflow* — graded baseline subagents. It is not a repo-wide
invariant, because legitimate maintainer work (validator runs, reference
edits, sweep analysis) reads the
skill bundle constantly. Putting the prohibition in `CLAUDE.md` would
mis-scope it. Keeping it in the dispatch template scopes it exactly to the
one context where contamination matters. `CLAUDE.md` carries a one-line
breadcrumb pointing at this file so future orchestrators can find the
templates.
