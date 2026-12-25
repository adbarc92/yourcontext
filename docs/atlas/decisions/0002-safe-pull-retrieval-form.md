# 0002 Adopt Atlas v2 Form: safe-pull-retrieval

## Status
Accepted (2026-12-25)

## Context
PR #12 shipped the 4-facet SafePull classifier, Layer 2 subspace rejection, Layer 3 loopback distillation with deterministic post-verifier, and split-permission MCP server.

## Decision
Add shadow-mode `safe-pull-retrieval` Form backed by the SafePull and MCP unit/integration test suites.

## Alternatives considered
- Bundling SafePull into `privacy-firewall`: rejected because SafePull owns retrieval math, budgeting, and MCP permissions distinct from UI/sanitizer hardening.

## Consequences
All three SafePull defense layers remain documented and mechanically checked in shadow mode.
