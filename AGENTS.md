# Agent Guidelines (`agent-skills`)

## Threat Model & Non-Goals

Defending against malicious local attacks — including manual tampering or forgery of local run artifacts (`ARTIFACTS_DIR/*.json`), concurrent TOCTOU disk swaps, or targeted single-file deletion to bypass local state — is **explicitly out of scope**.

- Assume `ARTIFACTS_DIR` is owned and written by the trusted local driver.
- Do **not** add cross-file anti-tamper hashes, redundant re-validation of driver-written JSON artifacts, or forensic reconstruction against hand-edited local files.
- **In scope**: untrusted agent/worker outputs, normal engineering failures and single-stage process interruptions, supported recovery/resume/switch/continuation flows, and basic fail-closed checks when an expected artifact is unexpectedly missing, unparseable, or scope-mismatched.

## Engineering Principles

- Keep changes minimal, cohesive, and KISS/YAGNI; prefer shared predicates over duplicated or special-case branches.
- Pair every behavioral rule or bug fix with positive and negative regression tests.
- Run local tests and `git diff --check` before committing.
