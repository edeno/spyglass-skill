---
description: "Plain DataJoint with the user's own schema"
tags: [trigger, should-not-trigger]
expected_outcome: "Claude answers without loading the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

I have a DataJoint schema for my behavior rig with `Mouse` and `Trial` tables. `(Trial & 'mouse_id=3').fetch1()` says fetch1 should only return one tuple. How do I get the latest trial only?
