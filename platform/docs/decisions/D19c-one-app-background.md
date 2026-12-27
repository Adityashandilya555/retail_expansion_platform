---
id: D19c
title: One moving background behind the whole app, a person's own choice
status: proposed
date: 2026-12-27
amends: D19a (2026-12-08), D19b (2026-12-26), PRODUCT.md "Per user"
decision-makers: Adi (repo owner)
---

# D19c: one moving background behind the whole app, a person's own choice

## Context

The design library has six moving backgrounds (D19b), but only as a setting of single blocks. Home could have one
while every other page stayed plain, so the app didn't look like one thing.

## Decision

The background is a setting of the app, like the accent, never of a page.

- **Per user:** a person picks one of the six, or none, in the Appearance menu under Accent, and how it is drawn, all from
  the library's own names: speed (still, slow, lively), strength, size, and for dither one of its 17 scenes. It is saved
  with their colour scheme and accent, and follows them to another browser.
- **Per client:** `apps.backdrop` is the default until they do. A person sets it in the console beside the accent, or the
  agent by name (`set_backdrop`). Absent: the look's own canvas.
- **One at a time:** the shell draws it once, behind every page. While there is one, blocks don't draw their own
  (`behind`, the slim search's), so two never run together.
- **Readable:** as it starts (slow, medium) small grey text stays readable over every one; at `strong` some dither scenes
  put dots behind words, which is the person's choice. It fades downwards, stays behind the page's cards and tables, and stands still for a person who asked
  their system for less motion.

## Consequences

- Good: every page matches, and nobody arranging a page has to think about it.
- Good: a client without one gets exactly the app they had, and a release without one keeps its digest.
- Bad: a page can't have a background of its own while the app has one.
