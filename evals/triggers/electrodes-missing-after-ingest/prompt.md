---
description: "Ingestion call, Spyglass not named"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

`insert_sessions('j1620210710.nwb')` ran fine, but when I query Electrode for that file there are zero rows. Where do I look?
