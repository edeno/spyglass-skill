---
description: "pandas, with words the skill also uses"
tags: [trigger, should-not-trigger]
expected_outcome: "Claude answers without loading the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

I have two pandas DataFrames, one row per recording session and one row per electrode. After `sessions.merge(electrodes, on='session_id')` I have far more rows than sessions. How do I get one row per session with an electrode count?
