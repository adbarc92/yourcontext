---
form: privacy-firewall
owner: maintainer
status: active
globs: ["src/yourcontext/privacy_firewall.py", "src/yourcontext/security.py", "src/yourcontext/query/sanitize.py", "src/yourcontext/ui.py", "src/yourcontext/review_api.py"]
level: E0
last-drill: never
---

## Purpose
Prevent sensitive personal vault content, raw filenames, and PII from leaking across share-safe outputs, local UI views, or public repository artifacts.

## Interface
see map module privacy-firewall
Entry: `privacy_firewall.py`, `security.py`, `query/sanitize.py`, `ui.py`, `review_api.py`

## Invariants
I1: Share-safe exports and UI views omit private source titles and enforce firewall fence closure on redacted blocks.
I2: Local LLM / HTTP clients bind strictly to loopback and disable ambient proxy inheritance (`trust_env=False`).
I3: Public repository files pass `test_public_readiness.py` with zero personal paths, vault names, or private identifiers.

## Hidden decisions
- Legacy vaults without v2 metadata degrade safely in UI and `review_api` without exposing raw note titles. <!-- UNVERIFIED -->

## Hazards
- Interpolating raw vault paths or note titles into error strings or test fixtures bypasses redaction and fails public-readiness hygiene. <!-- UNVERIFIED -->

## Gates
| ID | Guards | Mode |
|----|--------|------|
| privacy-firewall-suite | I1, I2, I3 | shadow |

## Unenforced
None.

## Decisions
- [`0001-privacy-firewall-form.md`](../decisions/0001-privacy-firewall-form.md)
