---
description: "Traceback from a merge table, Spyglass not named"
tags: [trigger, should-trigger]
expected_outcome: "Claude loads the spyglass skill."
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

`(LFPOutput & {'nwb_file_name': 'j1620210710_.nwb'}).fetch1_dataframe()` raises `DataJointError: fetch1 should only return one tuple`. I only have one LFP for this session.
