# Memory

The harness's durable memory is an **Open Knowledge Format (OKF) v0.2 bundle** under
`memory/`. This document is the profile of that spec this build implements, why the
format was chosen, and the rent it pays in the prompt.

The memory system was redesigned (2026-10-04) to work off Google Cloud's OKF.
Decisions taken then: the bundle is `memory/`; the tool surface is ONE tool named
`memory` (the old `remember`/`notes` pair is gone); existing `notes.md` is left in place
(no migration) and is still read; attestation is reserved for a later phase.

## Why a format, not a bigger file

`notes.md` was a flat list of dated lines with a curator. It had no provenance (where a
fact came from), no trust (who confirmed it), no lifecycle (deprecate instead of delete),
and its whole text had to fit the prompt. OKF answers those five questions from
frontmatter and makes progressive disclosure the shape of the corpus:

| question | OKF field |
| :--- | :--- |
| what was this created from? | `sources` (+ per-claim footnotes) |
| how much should I trust it? | `generated` / `verified` -> trust tier |
| is it still true? | `stale_after` (absolute instant) |
| is it the current version? | `status: draft \| stable \| deprecated` |
| was this number computed the sanctioned way? | `type: Attested Computation` (reserved) |

## Layout

```
memory/
  index.md      # frontmatter: okf_version "0.2" only; the progressive-disclosure list
  log.md        # newest-first update history, ISO dates; rotates to log.md.1 at 64 KB
  log.md.1      # the one predecessor (absent until log.md reaches the bound)
  <slug>.md     # one concept per fact
  .lock         # the cross-process write lock (never a concept)
```

`sources/*.json`, `notes.md` and the session sidecars are untouched by this system.

## Concept documents

YAML frontmatter + markdown body. `type` is the only required key (spec §4.1); this
build writes:

```markdown
---
type: Fact                      # Fact | Host | Runbook | Decision (this build writes these)
title: Disk: root is 65% full
description: Root volume: 287 of 460 GiB used.      # <=160 chars, derived from the body if absent
tags: [host, disk]
status: stable                  # absent is stable; deprecated is kept, flagged
stale_after: 2026-11-01T00:00:00Z
generated: { by: tinycmdr/<model>, at: 2026-10-04T09:00:00Z }   # when the content was derived
touched: { by: tinycmdr/<model>, at: 2026-10-05T11:00:00Z }     # when it was last changed
verified: { by: human:operator, at: 2026-10-04T09:05:00Z }
sources:
  - { resource: "df -h", title: "df output" }
---

# Notes

Root is at 65%.
```

`generated` is the DERIVATION date and never moves on an edit; a mutation records itself
in `touched`, so a `generated` line means the content was produced then. A caller-supplied
`description` is bounded at 160 chars, the same bound the body-derived one uses.

Actor convention (spec §7): agents `tinycmdr/<version-or-model>`, people
`human:operator`. Trust tiers are derived from `verified` (spec §5.3): none =
unverified, non-human = machine-confirmed, a `human:` entry = human-reviewed. A bare
string entry is the shorthand for `{by: <string>}`, so `verified:\n- human:operator`
reads as human-reviewed.

**The YAML subset**: scalars, inline lists (`[a, b]`), inline maps (`{k: v}`) and block
lists of maps - exactly what the spec's own examples use. It is parsed with the stdlib
(three dependencies, and YAML is not one). Unknown keys and unknown types are preserved
and tolerated, per spec §4.1/§11; a concept with no frontmatter at all is still listed.

## The tool

`memory` (the schema declares every argument the handler reads, so a
grammar-constrained engine can emit them):

| action | effect |
| :--- | :--- |
| `add` | one new concept; a duplicate title is refused and names the id to `update` |
| `update` | rewrite the body/fields in place; records a `touched` stamp, and refuses a title another concept holds (naming it) |
| `verify` | append a verification by the acting machine (newest 16 kept); `human-reviewed` stays the operator's hand edit |
| `deprecate` | `status: deprecated` - kept for history and links, flagged in the index |
| `forget` | delete the file; the log records the removal, not the content |
| `read` | the concept verbatim, with its tier/staleness header |
| `search` | title/description/tags/body substring hits |
| `list` | the index (what the prompt carries) |

Rules that are not negotiable in the handler: a body over `memory_concept_max_chars` is
**refused, never truncated** (a half-fact rides every future prompt - the notes.md
lesson); the bundle refuses new concepts past `memory_max_concepts`; `type` must be one
of the bundle's known types - matched regardless of capitalisation and written in its
canonical spelling - and `stale_after` an ISO instant, both refused by name at
write time; a caller `description` is bounded at 160 chars and a `tags` value is one
string or a list of strings; every mutation runs under one lock
(`serialized_on(MEMORY_LOCK_FILE)`) so the concept, `index.md` and `log.md` move
together; and text passes the secret scrubber first. `log.md` rotates to the single
`log.md.1` predecessor at 64 KB, so the history is bounded rather than append-only for
ever.

## What the prompt carries

`static_context_block()` (the cached system prompt, built once per run) carries
the memory index, rendered from the concepts each time the prompt is built - so the
time-based `(stale)` flag is never frozen at the last mutation (`index.md` is the
mutation-written browse copy) - capped at `memory_index_max_chars`, with each entry's
flags - `(stale)`, `(deprecated)`, `(unverified|machine-confirmed|human-reviewed)`. Concepts are read on
demand with `memory {action: "read"}`. The index over budget is cut with a marker that
names `memory action=list`; a read path never rewrites the bundle.

`notes.md` is legacy: still read (capped at `notes_max_chars`) and labelled as such, but
no tool writes it. Retiring it is the operator's call.

## Rent

The feature was built to a budget, and the budget is pinned:

- default static state (13 core tool schemas + system prompt): **~5.1K est tokens**;
- the all-tools-revealed worst case must stay inside the ratchet in
  `tests/test_envelope.py` (**5,600 est**; re-measured 2026-12-07 at 5,566 on the
  staged fixture, the plan schema now in the core set - the ceiling moved from
  5,400 for it. The 2026-10-14 figure, 4,740, carried +75 for the fields the
  `memory` schema declares: a grammar-constrained engine cannot emit an undeclared
  key);
- no standing-instruction line anywhere names the format - the atlas carries two lines
  (`notes.md` legacy, `memory/`) and nothing else rides the static prompt.

## What pins it

- `tests/test_memory_surface.py` - the format contract: round-trip (unknown keys included),
  quoting, conformance, tiers, staleness, add/update/deprecate/forget, index, log, and
  tolerance of foreign files.
- `tests/test_events_surface.py` - three processes adding at once: every concept lands and
  the shared index lists all three.
- `tests/test_envelope.py`, `tests/test_safety_surface.py` - the rent (ceiling, per-schema cap).
- `tests/test_harness_surface.py` - the secret scrubber on a memory write.
