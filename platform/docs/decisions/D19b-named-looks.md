---
id: D19b
title: The agent picks looks by name, never by value
status: accepted
date: 2026-12-26
amends: D19a (2026-12-08), PRODUCT.md "Blocks"
plan: design library, phase 1
decision-makers: Adi (repo owner)
---

# D19b: the agent picks looks by name, never by value

> **Accepted by Adi on 2026-12-26.** Filed in the decisions vault as **ADR-005**.

## Context and problem statement

Until now a block's manifest carried no styling props at all: the agent chose what is shown, never how
it looks. The design library (`@zm/ui/kit`, `@zm/blocks/kpis`, `@zm/blocks/library`) is meant to be
arranged by the agent, over MCP later. A page of KPI cards and charts needs some contrast between its
pieces, so the agent needs a say in it, without being able to make a page that is unreadable or off
the client's look.

## Considered options

1. **No look settings**, as before. Every card and chart on a page is the same.
2. **Names from fixed lists.** The agent picks a word; the app works out the colours from the client's
   look.
3. **Free colours.** The agent writes colour values. Contrast and the client's look can't be promised.

## Decision outcome

Chosen option 2. For a design library piece the agent may choose, by name only:

| Setting | From |
|---|---|
| Tone (KPI card, chart) | `plain`, `soft`, `solid`, `deep`, `bright` |
| Accent (KPI card, chart) | our 18 accents |
| Blend (chart) | the 16 named blends |
| Chart set (a page of charts) | the 8 named sets of six: each chart gets its own accent or blend from it |
| Fill (chart) | `solid`, `fade`, `blend`, `focus` |
| Design | a KPI template, a chart design, a search layout |
| Style (search) | `bold`, `light` |
| Background | the 6 named ones, with a named strength, size and speed; dither also one of 17 named patterns |

It may never give a colour value, a gradient of its own, a measurement, a font, CSS, or a photo's file name or address.
A client's own look stays its preset and default accent, chosen by a person in the owner console (D19a).

- **How it is held:** the lists are enums in the settings schema
  (`packages/zm-blocks/library/library.schema.json`), so any other word is refused. KPI cards get the
  same kind of schema when they are registered as blocks. The contrast of the colours behind the names
  is tested in every look, in light and dark.
- **Growing a list** is additive: names are added, never renamed or removed once released (D14).
- **Existing manifests don't change.** The pieces get these settings when they are registered as blocks.

## Consequences

- Good: every combination the agent can write is readable and in the client's look.
- Good: the same few words work for every piece, so the agent learns them once.
- Bad: a client who wants an exact brand colour on one chart can't have it. A person can add an accent
  or a blend to our lists.
