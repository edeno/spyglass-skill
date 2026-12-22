---
description: "Plain DataJoint job reservation"
tags: [trigger, should-not-trigger]
expected_outcome: "Claude answers without loading the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

Two workers are calling `ImageStats.populate(reserve_jobs=True)` on my own DataJoint pipeline for microscopy images, and some keys never run. How do I find and clear the stuck jobs?
