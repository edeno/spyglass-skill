---
description: "Authoring a table on the framework"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

I'm writing a `class ThetaPhase(SpyglassMixin, dj.Computed)` table for my analysis. Where should the big output array be stored, and what should the foreign keys be?
