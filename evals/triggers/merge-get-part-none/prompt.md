---
description: "Merge-table method, Spyglass not named"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

`PositionOutput.merge_get_part({'nwb_file_name': 'j1620210710_.nwb'})` gives me None but I can see the tracking rows. What's wrong with my key?
