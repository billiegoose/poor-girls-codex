# PGC through Pi and T3: qualification

## Stage 1 — shared ACP steering

Gate: PASS (automated protocol and browser-worker regression, 2026-12-06).

Contract: codex-acp commit `c2fa0a4225df83c690daeff03b7834e93af54914`, `docs/steering.md`. PGC exposes the shared extension alongside its existing PGC and Grok extensions. It acknowledges queue admission, preserves the original prompt lifecycle, and supports host-owned idle fallback. Autonomous idle start is deliberately unsupported because ACP v1 uses the prompt response for completion. See [ACP documentation](acp.md).

Evidence: `uv run python -m unittest discover -s tests -p 'test_*.py'` — 440 tests passed in 8.581 s. New coverage includes malformed parameters, shared capability discovery, idle fallback without consumption, repeated IDs, distinct identical inputs, ordered image/text queue admission, completion and cancellation boundaries, and submission to the mocked ChatGPT interface while a local command is still blocked. Existing Grok, PGC, restart, session resume and browser delivery regressions also passed. Mocked browser tests are not evidence of live ChatGPT delivery; that is a Stage 2 requirement.

## Stage 2 — Pi RPC

Pending. Pin Pi 1.6.1 and pi-acp-provider 2.1.0, source commit `25c58d357654f70fa6070371d1c1417571c9f6c2`. Use an isolated `PI_CODING_AGENT_DIR` and PGC session store; disable Pi MCP tools and system prompt injection. The pinned bridge's `src/acp-client.ts` opts into `idleBehavior: promptRequired` and its `src/acp.ts` recognizes `outcome: injected`.

## Stage 3 — T3 native Pi

Pending Stage 2 gate. No production T3 modification or unrelated session restart is authorized.
