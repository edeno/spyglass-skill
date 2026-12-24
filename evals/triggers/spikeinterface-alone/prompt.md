---
description: "SpikeInterface without the framework"
tags: [trigger, should-not-trigger]
expected_outcome: "Claude answers without loading the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

I have a SpikeGLX recording. Using only SpikeInterface, how do I bandpass filter it, run Kilosort4, and compute quality metrics?
