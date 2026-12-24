---
description: "Decoding table, Spyglass not named"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

ClusterlessDecodingV1.populate(key) dies with an XLA out of memory error on a two hour session. Which parameters should I change?
