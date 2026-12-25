# 0001 Adopt Atlas v2 Form: privacy-firewall

## Status
Accepted (2026-12-25)

## Context
YourContext processes sensitive personal chat exports locally and exposes share-safe projections and a local UI; redaction and public-readiness hygiene are critical invariants.

## Decision
Adopt Atlas v2 with shadow-mode `privacy-firewall` Form backed by `test_p0_query_and_firewall.py`, `test_config_security.py`, `test_ui_hardening.py`, and `test_public_readiness.py`.

## Alternatives considered
- Relying on `SECURITY.md` prose alone: rejected because executable shadow gates catch redaction and title-leak regressions mechanically.

## Consequences
Privacy boundary invariants run in Atlas shadow mode with zero personal/machine path markers.
