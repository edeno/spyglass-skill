---
description: "Ripple analysis on an array"
tags: [trigger, should-not-trigger]
expected_outcome: "Claude answers without loading the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

I have a NumPy array of CA1 LFP at 1500 Hz and a speed trace. Write me a function that detects sharp-wave ripples using the 150-250 Hz envelope z-score.
