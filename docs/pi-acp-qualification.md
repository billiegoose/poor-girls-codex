# PGC through Pi and T3: qualification

Date: 2026-12-06. Existing production ACP/Grok compatibility retained. No T3 application, configuration or unrelated thread modified or restarted.

## Stage 1 — shared ACP steering

Gate: PASS for protocol and live browser submission during local execution. Immediate assistant acknowledgment is not qualified.

Contract: [codex-acp steering specification](https://github.com/agentclientprotocol/codex-acp/blob/c2fa0a4225df83c690daeff03b7834e93af54914/docs/steering.md). Implementation commits: `490fbe9` and `f1bd2b8`. PGC advertises shared steering alongside existing PGC/Grok extensions, preserves the owning prompt lifecycle, and supports host-owned idle fallback without consuming the input. Autonomous idle start is intentionally unsupported because ACP v1 completion requires an owning prompt. See [ACP documentation](acp.md).

Full regression: `uv run python -m unittest discover -s tests -p 'test_*.py'` — 441 passed in 8.377 s. Coverage includes malformed requests, repeated IDs, distinct identical inputs, ordered text/images, completion/cancellation boundaries, explicit Stop, mocked pre-completion browser delivery and existing compatibility regressions.

Direct live ACP verification (90-second local command):

| Event | Elapsed seconds |
| --- | ---: |
| Idle steering returns `promptRequired/noRunningTurn` | 0.268 |
| Host sends ordinary prompt | 0.268 |
| Expected idle answer | 19.305 |
| Idle prompt ends | 20.263 |
| Local tool in progress | 25.696 |
| Shared steering request | 25.698 |
| `injected` response | 25.703 |
| Local tool completed | 115.902 |
| Assistant acknowledgment emitted over ACP | 124.117 |
| Original prompt ends | 128.102 |

The server additionally logged `steering submitted to browser; running_tools=True`, which checks for an unfinished local future at submission. This establishes actual browser submission during execution, not simply queue admission. The assistant acknowledgment nevertheless appeared after tool completion, including on shorter probes; immediate model processing and immediate client-visible acknowledgment remain unqualified. The command completed once. An earlier attempt hit a 30-second Playwright wait on a disappearing hover button; `f1bd2b8` replaces indexed button reads with collection snapshots. Optional Markdown retrieval occasionally returned HTTP 429 without preventing completion.

## Stage 2 — Pi RPC

Gate: FAIL for mid-tool forwarding; other capabilities passed as described below.

### Versions and reproducible setup

Initially tested Pi 1.6.1. At the user's request, upgraded the globally installed Pi to the latest stable npm release, `@earendil-works/pi-coding-agent@1.8.0`, and repeated the critical tests. `pi-acp-provider@2.1.0` remains the latest stable bridge, source commit `25c58d357654f70fa6070371d1c1417571c9f6c2`, npm integrity `sha512-ws5BquUFbTnTBX4bb4vd06W6om3f/1dxSMHjtLu0sYHn7ILlj8sv2TLDhzAepG6GZY3nVVsPS/XOkr47rkziIA==`. Node 22.22.3. All probes used disposable workspaces and isolated Pi settings and PGC session storage.

From the PGC checkout, recreate the isolated setup:

```sh
umask 077
repo="$PWD"
root=$(mktemp -d)
mkdir -p "$root/agent" "$root/workspace" "$root/pgc-sessions"
export PI_CODING_AGENT_DIR="$root/agent" PI_TELEMETRY=0
python3 - "$root" "$repo" <<'PY'
import json, pathlib, sys
root, repo = map(pathlib.Path, sys.argv[1:])
settings = {'acp': {'autoApproveTools': False, 'nativeTools': True,
    'agents': {'pgc': {'name': 'PGC', 'command': str(repo/'poor_girls_codex'),
    'args': ['acp'], 'env': {'PGC_ACP_SESSION_DIR': str(root/'pgc-sessions')},
    'piTools': 'off', 'systemPrompt': 'off'}}}, 'compaction': {'enabled': False}}
(root/'agent/settings.json').write_text(json.dumps(settings, indent=2)+'\n')
PY
cd "$root/workspace"
pi install npm:pi-acp-provider@2.1.0
pi --list-models acp/pgc
pi --mode rpc --provider acp --model pgc --no-builtin-tools --no-mcp --no-approve --offline
```

Send RPC JSON lines on stdin, collect responses/events on stdout. Discover models, request a unique marker, then prompt PGC to run exactly one command printing a marker, sleeping 35 seconds and printing another marker. On `tool_execution_start`, send `steer` requesting a distinct immediate acknowledgment without extra tools. Compare the RPC and ACP wire event sequences using a transparent stdio proxy that records timestamps, method names, outcomes and tool status, not private prompt or attachment contents. For lifecycle tests use a solid red PNG and a disposable nonce, request the nonce in a follow-up, abort a 25-second command, send a replacement prompt, reopen the Pi session file in a fresh process, recall the nonce, then create a new empty session.

### Sanitized evidence

| Check | Result |
| --- | --- |
| Discovery | PASS: acp/pgc, 128K context, 16.4K output, images supported |
| Normal prompt | PASS on both versions |
| Tool execution/status | PASS: one native mirror row, expected stdout, exit 0 |
| Mid-tool steering | FAIL on both versions; ACP request arrives after tool completion |
| Idle fallback | PASS direct ACP; Pi bridge idle-race path not exercised end-to-end |
| Image prompt | PASS: red PNG correctly identified; one image in transcript |
| Image steering | Automated Stage 1 coverage; not live-qualified through Pi |
| Follow-up | PASS: exact nonce recall |
| Stop | PASS: RPC abort, cancelled ACP prompt and error/aborted mirror result; shell may unwind afterward |
| Replacement prompt | PASS: expected response after Stop |
| Session reopening | PASS: persisted Pi transcript restored and nonce recalled; bridge seeds a fresh ACP session instead of using PGC native resume |
| New session | PASS: empty transcript |
| Transcript duplication | None observed in these fixtures; early concurrent delivery not qualified |

Pi 1.8.0 ACP wire timeline, seconds from trace origin:

| Event | Time |
| --- | ---: |
| Tool in progress | 16.577 |
| Tool completed | 51.806 |
| `_session/steering` received | 51.818 |
| `injected` response | 51.819 |
| Assistant acknowledgment chunk | 60.931 |
| Original prompt ends | 64.833 |

Pi RPC accepted the steer at 17.38 s of its own trace and ended the mirror at 52.60 s. ACP received the steer 12 ms after the tool completion update. On Pi 1.6.1 the corresponding interval was approximately 8 ms. Both versions preserve the user instruction exactly once but fail early forwarding. Independent trace clocks are not subtracted from each other.

On Pi 1.8.0 the lifecycle probe passed: abort settled at RPC elapsed 32.54 s, replacement prompt completed at 65.88 s, reopened transcript matched the prior transcript, nonce was recalled, and new session was empty. The observed shell cancellation semantics are logical cancellation followed by unwind, not guaranteed process termination.

### Root cause and next gate

Pi 1.8.0 `core/agent-session.js` explicitly documents `steer()` as delivering after current assistant tool calls finish. The pinned bridge's `src/live-turn.ts` detaches the model stream at native mirror tool calls and `awaitMirror()` waits for final status. `src/provider.ts` sends `_session/steering` during the subsequent model continuation. Thus immediate RPC acceptance is Pi queue admission, not ACP forwarding.

The public Pi input hook runs before queue admission, but forwarding directly from it without reconciliation risks duplication: Pi assigns the message timestamp afterward, expands commands/templates and normalizes queued images at delivery. It also has independent transcript and queue state. The bridge buffers assistant updates while detached. A supported early-forwarding implementation needs stable identity, exactly-once reconciliation, normalized images, idle fallback and cancellation/session isolation; assistant progress must not falsely finalize the mirror row. No unqualified workaround was applied. Independently investigate PGC's late assistant acknowledgment despite verified early browser submission.

## Stage 3 — T3 native Pi

Gate: NOT RUN because Stage 2 failed. After fixing the forwarding boundary, qualify disposable T3 native Pi threads for discovery, mid-tool steering, rendering, follow-up, Stop, resume and accessible desktop/mobile behavior. Request human observation when required. Retain current production integration until qualification passes.

## Rollback

No production T3 configuration was changed. Discard isolated Pi configuration and disposable sessions without changing the ordinary Pi agent directory. If the requested global Pi upgrade must be undone, use `npm install -g @earendil-works/pi-coding-agent@1.6.1` (not executed). Revert the implementation commits through normal Git review if necessary. No push or merge performed. Raw temporary traces are not committed; this report contains sanitized evidence.
