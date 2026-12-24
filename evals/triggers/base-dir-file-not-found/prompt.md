---
description: "Configuration error with the environment variable"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

My script can't find any raw files on the new server: FileNotFoundError under /stelmo/nwb/raw. I exported SPYGLASS_BASE_DIR already. What else controls that path?
