---
form: safe-pull-retrieval
owner: maintainer
status: active
globs: ["src/yourcontext/safe_pull/**/*.py", "src/yourcontext/mcp_server.py"]
level: E1
last-drill: never
---

## Purpose
Enforce 4-facet deterministic classification, QID coarsening/budgeting, Layer 2 subspace rejection, Layer 3 loopback distillation with deterministic post-verification, and split-permission MCP access.

## Interface
see map module safe-pull
Entry: `safe_pull/engine.py` (`SafePullEngine`) and `mcp_server.py`

## Invariants
I1: `SafePullEngine` classifies every clause deterministically across the 4 policy facets and enforces QID coarsening and disclosure budgets before emission.
I2: Layer 2 subspace projection runs in pure Python with zero external solver dependencies, and Layer 3 loopback distillation always passes through the deterministic post-verifier before returning text.
I3: MCP SafePull tools enforce split permissions (work-only profile never discloses private psychological/personal facets) and reload `AliasMap` cleanly.

## Hidden decisions
- Warm `safe_pull_search` latency is ratcheted by `scripts/bench_pipeline_perf.py` (`<= 25.0 ms` ceiling). <!-- UNVERIFIED -->

## Hazards
- Returning Layer 3 LLM output without running the deterministic post-verifier allows prompt-injected or unredacted personal claims to escape. <!-- UNVERIFIED -->

## Gates
| ID | Guards | Mode |
|----|--------|------|
| safe-pull-suite | I1, I2, I3 | shadow |

## Unenforced
None.

## Decisions
- [`0002-safe-pull-retrieval-form.md`](../decisions/0002-safe-pull-retrieval-form.md)
