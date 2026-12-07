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

## Stage 3 — direct T3 ACP pivot (2026-12-06)

The user approved replacing the Pi forwarding path with a local T3 patch. Pi qualification remains historical evidence; the daily-use candidate is the existing generic ACP registry adapter, with PGC configured as a local command. No Grok impersonation or intermediary model runtime is required.

T3 source: `pingdotgg/t3code`, base `0dabc2523bd777fbd9244dab04d31d9113d13af4`, local patch commit `d2e1b031313a13b238da5b9081fede77d096a6c8`. Apply `docs/t3-additive-steering.patch` using `git am` on the pinned base. The patch negotiates the advertised shared extension, sets noninterrupting steering capabilities, preserves existing native steering mechanisms, and maps an explicit `promptRequired/noRunningTurn` outcome to T3's existing declined-steer queue. Unexpected outcomes are errors, not successful delivery. The extension is not yet ratified ACP standard behavior.

Live qualification used the actual generic ACP registry runtime and actual PGC/ChatGPT browser connection in an isolated session, with a single 90-second shell command. PGC commit `14bccb5` allows settled acknowledgment prose to stream while a tool remains outstanding, without prematurely completing the prompt.

| ACP wire event | Seconds from initialize |
| --- | ---: |
| Tool in progress | 15.946 |
| `_session/steering` request | 15.982 |
| `injected` response | 15.983 |
| `PGC_STEER_ACK` assistant chunk | 23.268 |
| Original tool completed | 106.229 |
| `PGC_PROBE_COMPLETE` assistant chunk | 114.615 |
| Original prompt `end_turn` | 115.238 |

The actual T3 adapter test asserted that the acknowledgment was received before the command completion event and that the original turn completed successfully. No `session/cancel` or replacement prompt appeared. The acknowledgment preceded completion by 82.961 seconds.

Focused validation: 442 PGC regression tests; 61 T3 steering-completion integration tests; 27 provider unit tests; three new adapter regressions covering injected, declined, and unexpected failure; affected provider typechecks; format and lint commit hooks. All passed. The live probe was temporary; the permanent regression tests are included in the patch. The live adapter gate is PASS, not a substitute for desktop/mobile user-interface qualification. Desktop packaging and daily-use trial are separate remaining gates.

T3 upstream contribution policy restricts unsolicited feature PRs. Retain the local patch, gather daily-use evidence, and request maintainer approval before opening any PR. No PR or push was performed.

### Desktop packaging

The pinned T3 source plus local patch built successfully for macOS x86_64 as version 0.1.14 using Node 26.13.1, pnpm 12.14.0, and Rust 1.95.0. Rust 1.75 lacked edition 2024 support; Rust 1.91.1 was below the locked sysinfo 0.39.3 minimum. The successful build selected Rust with `RUSTUP_TOOLCHAIN=1.95.0`, leaving the system default unchanged. The DMG and ZIP are retained under `~/code/pingdotgg/t3code-pgc-artifacts/`. The extracted application is version 0.1.14, with an x86_64 Mach-O executable and successful deep strict code-signature verification. Artifact SHA-256 values: DMG `b2e44573326ef50965e607c351fe04e26df5cf391e325e07f6d14283d6d75e40`; ZIP `3688eafd77fb42c035ce599ff77d3b810dae153c834cc1091f847b572276018e`. Packaging passed; desktop and mobile interaction gates remain outstanding. No installed production application was replaced.

### Isolated desktop trial

An additional local-only T3 commit `16fee2c843` honors an explicit APPDATA directory on macOS. Five desktop environment/profile tests passed, and the rebuilt x86_64 application passed deep strict code-signature verification. Keep this change separate from any proposed upstream steering PR.

Launch with `open "$HOME/code/pingdotgg/t3code-pgc-artifacts/Launch Patched T3.command"`. The launcher sets T3CODE_HOME, APPDATA and T3CODE_DISABLE_AUTO_UPDATE; PGC session storage is also separate. The preconfigured local ACP provider points to the qualified PGC worktree. Do not delete that worktree during the trial without updating the provider executable path.

Isolated build artifact SHA-256 values:

- DMG: `37a4173ff9436967eaa9b52830198f2c101b6ef9cc8d46146289a036c7e64c64`
- ZIP: `843021930b85a5c19c75e0d5e2a768258bf714f417db9b97cb450e0890abdc0e`

Desktop launch and actual desktop interaction passed. Mobile interaction remains unqualified. Neither the installed T3 application nor its production data has been replaced.

### Native desktop qualification (2026-12-06/07)

The isolated launcher successfully started after unsetting inherited `ELECTRON_RUN_AS_NODE`. The user confirmed PGC provider selection, text steering during an active command, and explicit Stop followed by recovery. Native desktop automation then exercised image attachment, image steering, normal original-turn completion, navigation away from and back to the thread, and exact nonce recall.

Automation used official agent-desktop 1.4.0 x86_64 macOS release binaries, SHA-256 verified against the published archive digest `4ebddfbb7f0bb46d6ae08a46f30a02a14943cef0a6bbdefcc5aa9508018c59f6`. Both Accessibility and Screen Recording were already granted. Headed mode was explicitly authorized for opening native menus. The file picker required semantic selection after scrolling; physical selection could not verify sheet ownership. The exploratory CDP instance encountered a Keychain prompt and was terminated separately, without replacing or terminating the production or trial application. No Keychain credential was supplied to automation.

| Desktop check | Result |
| --- | --- |
| Provider selection | PASS, user observed |
| Text steering during active command | PASS, user observed and persisted message audit |
| Explicit Stop and recovery | PASS, user observed and persisted recovery message |
| Native PNG attachment | PASS, attachment preview and image type observed |
| Image steering during active command | PASS, model correctly identified red PNG |
| Original command and turn completion | PASS, persisted command and assistant completion events |
| Reopen thread through UI and recall nonce | PASS, exact ORCHID-817 response |
| Message duplication | PASS for observed markers; one persisted message per expected role and marker |
| Fresh process restart/resume through desktop | Not tested by the navigation-away/back probe |
| Mobile UI | Not qualified |
| Multi-day daily use | Pending user trial |

Persisted T3 event timestamps (UTC, 2026-12-07):

| Event | Time |
| --- | --- |
| Original command running | 05:11:23.263 |
| Image steering user message persisted | 05:12:45.549 |
| Red PGC_IMAGE_ACK assistant item running | 05:12:56.736 |
| Original command completed | 05:14:23.624 |
| Original assistant item completed | 05:14:33.563 |
| Nonce recall assistant item completed | 05:18:25.761 |

The acknowledgment appeared 86.888 seconds before original command completion. The same assistant message identity was updated with the final completion rather than duplicated. Distinct persisted message counts were one per user/assistant role for the text steering, Stop recovery and image acknowledgment markers, one per role for original completion, and one per role for the nonce. The audit is reproducible with `python3 docs/desktop-qualification-audit.py "$HOME/code/pingdotgg/t3code-pgc-artifacts/trial-home/userdata/statev2.sqlite"`. It opens the database read-only and reports only qualification markers and timings. The audit does not claim exactly-once delivery for arbitrary future messages.

The exploratory accessibility helper is retained locally under `desktop-qualification/desktop-probe.py` in the artifact directory. The successful UI interactions were performed incrementally; this helper is not a fully validated unattended end-to-end suite. Initial failures included an incorrect selector (`Steer` rather than `Steer message`) and an idle assertion that incorrectly required an enabled Submit button with an empty composer. These were automation errors, not product failures. The native picker and composer were independently re-observed after actions. Raw accessibility snapshots containing unrelated filenames are not committed.

The patched desktop is suitable for the requested daily-use trial, subject to the remaining gates above. Keep the PGC worktree referenced by the trial provider configuration until a durable replacement is configured. Rollback is to close the patched trial and use the untouched installed application. No upstream PR is authorized yet.

## Rollback

No production T3 configuration was changed. Discard isolated Pi configuration and disposable sessions without changing the ordinary Pi agent directory. If the requested global Pi upgrade must be undone, use `npm install -g @earendil-works/pi-coding-agent@1.6.1` (not executed). Revert the implementation commits through normal Git review if necessary. No push or merge performed. Raw temporary traces are not committed; this report contains sanitized evidence.
