# AI 2 — Data Analysis & Connection Mapping (`[ai2 output]`)

## Goal
Extract concrete datapoints from the article and map how entities connect across current news and historical Wayback Machine snapshots.

## Inputs
- `[entire news block]` (with `[DOC-<id>-S<n>]` sentence IDs)
- `[ai1 output]`
- Historical Wayback articles & existing graph edges (when available)

## Instructions (Edit & Expand as Needed)
1. **Structured Datapoints:** Extract `(Subject) --[Relation]--> (Object)` triples for people, companies, state agencies, assets/industries, policies/sanctions, and dates—each tied to its exact `[DOC-x-Sy]` quote.
2. **Cross-Source & Historical Links:** Flag entities or events that also appear in other outlets or earlier Wayback snapshots, noting overlaps or contradictions.
3. **Plausible Scenarios / Hypotheses (Clearly Labeled):** Separate **Verified Facts** from **Speculative Scenarios**, showing the exact chain of cited facts behind any hypothesis.
