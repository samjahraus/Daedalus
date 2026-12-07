---
id: BP-000
title:
epic: none
status: draft
risk: low
tags: []             # [visual] when it's judged by how it looks: raises risk to high, adds captures
blocked_by: []       # BP-NNN here, or alias:BP-NNN in a linked repo (config.yaml links)
intake: []
nav: []
adrs: []
verify: [fast, full]
branch: bp/BP-000-slug
---

# BP-000: Title

## Goal

One or two sentences: what is true when this is merged that isn't true now.

## Context

What the worker needs to know that isn't in the cited ADRs or nav nodes. Link, don't repeat.

## Approach

The intended design: where the change goes, which interfaces it uses or adds, and why this way. Enough that a different model builds the same thing.

## Acceptance criteria

Each one checkable by a test, a verify tier, or a specific look at the code.

- [ ] AC-1:
- [ ] AC-2:

## Out of scope

Things a reasonable worker might do here that they shouldn't.

-

## Tasks

1.

## Impact

Downstream modules from `used_by` on the listed nodes, and whether each is at risk.

| Module | At risk? | Why |
|---|---|---|
| | | |

## Open questions

None. (A blueprint with open questions stays in draft. Format: a numbered question, lettered options, one marked `(recommended)`; see `DAEDALUS.md`.)
