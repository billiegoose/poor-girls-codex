# ACP (experimental)

Poor Girl's Codex can act as an **Agent Client Protocol v1** agent over stdio. This lets ACP clients such as T3 Code drive ChatGPT through PGC's existing Playwright/CDP browser harness. T3 Code prefers ACP v2, but it can negotiate v1 with an agent that supports only v1.

## T3 Code setup

1. The Chrome profile that PGC uses must be available over CDP (by default `http://127.0.0.1:9222`). PGC can launch its dedicated Chrome profile if needed. If the profile is signed out when you start or resume a conversation, PGC opens the sign-in page and tells you in T3 Code. Complete sign-in in that Chrome tab and your pending prompt will continue automatically.
2. In **T3 Code → Settings → Providers → Add provider → Show more → Local ACP command**, configure:
   - **Executable:** the **absolute path** to the `poor_girls_codex` launcher in this checkout, for example `/Users/you/code/poor-girls-codex/poor_girls_codex`
   - **Arguments:** `acp` (one argument)
   - **Display name:** `Poor Girl's Codex`
3. Create a T3 thread against your target workspace. T3 supplies that workspace as ACP `cwd`. PGC opens one ChatGPT conversation per ACP session and executes its tools relative to that workspace.

To use a different Chrome CDP endpoint, add `--cdp-url` and the URL as two additional arguments. The standard `watch` mode is unaffected by the `acp` mode.

## Thinking Effort

PGC exposes **Thinking Effort** in T3 Code's model options through ACP's `thought_level` configuration category: **Instant | Medium | High**. New ACP sessions default to **High**. Each session retains its own selection, including for its subagent conversations.

The selection is applied through ChatGPT's model-picker effort slider before each browser submission, including the initial prompt, follow-ups, and tool results. Changes made during generation take effect on the next submission. PGC verifies the selected label before sending; an unavailable or unsupported picker causes an error on prompt startup, or a delivery retry for tool results. This requires the ChatGPT UI with the three-position Instant/Medium/High slider.

ACP clients receive `configOptions` from `session/new` and can change the value without starting a browser:

```json
{"jsonrpc":"2.0","id":2,"method":"session/set_config_option","params":{"sessionId":"pgc-…","configId":"thinking_effort","value":"high"}}
```

The response contains the complete updated `configOptions`. Supported values are `instant`, `medium`, and `high`.

## Implementation and limitations

The root agent can call the standalone `restart {}` tool to load changed Python code without restarting T3 or interrupting its ACP connection. As in watch mode, subagents cannot request a restart. PGC waits until ChatGPT visibly acknowledges the tool result and pending deliveries across **all** ACP sessions have drained. A running local tool finishes before replacement; requests and cancellations arriving during the handoff remain queued.

The browser worker then detaches without closing its tabs. PGC replaces itself with the same PID and inherited stdin/stdout, handing session identities, active prompt request IDs, streaming state, tool fingerprints, subagents, and queued input to the replacement through an anonymous owner-only file descriptor. This temporary runtime handoff can contain prompt and tool-result content; it is not added to durable session records. The replacement reconnects to the same tabs and continues the outstanding prompt without resubmitting it or replaying completed tools. No second ACP initialization is required. If process replacement fails, the existing code reconnects and continues. If browser reconnection fails after replacement, outstanding prompts receive an explicit error instead of being replayed.

**One manual ACP provider restart is needed after first installing this feature:** an already-running version that rejects `restart` cannot load it by calling the tool. Subsequent changes can use `restart {}` from the agent.

- Uses newline-delimited JSON-RPC 2.0 over stdio, with protocol negotiation down to ACP v1. **No ACP v2-only capabilities are advertised.**
- Supports `initialize`, `session/new`, `session/resume`, `session/close`, `session/set_config_option`, `session/prompt`, `session/cancel`, and `session/update` notifications for tool calls and final assistant text. Multiple sessions in one ACP process have separate browser conversations and workspace directories. Browser work is serialized on one Playwright thread.
- ACP `session/new` stores the session ID, workspace, routing identity, and thinking effort in a user-private, atomic session record; the ChatGPT conversation ID is saved as soon as the first browser conversation becomes persistent. `session/resume` is advertised and restores a session on a fresh ACP subprocess. The next prompt reopens **the original ChatGPT conversation** and continues there, instead of creating a new one. This resolves T3's `ACP agent does not advertise session/load or session/resume support` activation error for sessions created with persistence enabled. T3 checkpoint rollback may impose additional requirements that remain unsupported; this is not full checkpoint-rollback implementation. The adapter does not fabricate a replacement conversation if the original cannot be reopened.
- On macOS, records live under `~/Library/Application Support/poor-girls-codex/acp-sessions/`; on other platforms they use `$XDG_STATE_HOME/poor-girls-codex/acp-sessions/` (or `~/.local/state` by default). Set `PGC_ACP_SESSION_DIR` to an absolute path to override. Records contain identifiers and a workspace path, **not** prompts or tool results. They are written with owner-only file permissions and persist across ACP process restarts.
- `session/close` closes ACP-owned Chrome tabs, including active subagent tabs, but retains the persistent session record for future resumption. Clean stdin EOF and SIGTERM also close owned tabs before detaching Playwright. Tabs that have navigated away from their original ACP conversation and pre-existing/user-owned tabs are not closed. Closing a tab never deletes its ChatGPT conversation. A hard kill or crash may leave browser tabs open.
- Sessions created by earlier PGC versions, before durable session records were written, **cannot be automatically resumed** from their old `pgc-...` IDs. T3's initial thread activation may fall back to a new session, but restoring an old checkpoint still requires its original native session. Start a new T3 thread for reliable future restoration rather than treating a fresh ChatGPT conversation as the original history. Refresh/restart T3's ACP provider process so the newly advertised `session/resume` capability is discovered.
- If a resumed ChatGPT conversation has an unresolved tool call, PGC refuses to append another prompt rather than risk replaying side-effectful work. Inspect the original ChatGPT conversation or start a new T3 thread to recover safely.
- `session/load` (replaying the original transcript to the client), native session listing, and switching the underlying ChatGPT model are not implemented. `session/resume` preserves the ChatGPT conversation but does not replay messages to T3; T3 maintains its own thread transcript.
- Advertises `promptCapabilities.image` and accepts `text` and base64 `image` prompt blocks. Each image block supplies `{"type":"image","mimeType":"image/png","data":"<base64 image bytes>"}`; PNG, JPEG, GIF, and WebP are supported. Image-only prompts and mixed text/image prompts work on the first turn, follow-ups, and resumed sessions. Images are decoded in memory, checked against their MIME type and the existing 20 MiB per-image / 40 MiB per-prompt limits, and uploaded alongside the prompt through ChatGPT's photo-attachment control. They are not written to session records or embedded in browser prompt text. Audio, resource, and resource-link prompt blocks remain unsupported. PGC's `attach_image` tool continues to work for tool results.
- T3's supplied MCP servers are not connected by this adapter. PGC uses its existing local tool set, including shell commands; it does **not** implement T3 permissions or sandboxing. Its tools have the permissions of the local PGC process. Configure the launcher only for workspaces you trust.
- New ChatGPT conversations may temporarily use a `local-chatgpt:` URL before receiving a persistent ID. PGC waits up to two minutes for both the persistent ID and the assistant turn to start, and ACP cancellation or shutdown can interrupt that wait. If the deadline expires, the error reports which readiness condition was missing. Browser-side network failures can still prevent startup.
- Cancellation attempts to stop ChatGPT's current generation and reports `cancelled`; a shell tool already running cannot be interrupted or rolled back. This is best effort.
- ACP tool activity includes descriptive titles (the actual executable for `run`, or `bash` for shell scripts), visible arguments, exit status, stdout/stderr, and failure diagnostics. Nonzero shell exit codes are displayed as failed calls. Large previews are truncated in the activity pane without changing the results returned to ChatGPT. Environment variables supplied with commands and source-code replacement bodies are omitted from the activity pane.
- ACP user-facing responses are **DOM-first**: a browser `MutationObserver` captures semantic HTML blocks from each assistant message, even inside ChatGPT presentation wrappers. Completed blocks stream as `agent_message_chunk` updates while the newest mutable block is held. An ACP turn can contain several assistant messages separated by tool requests and tool-result user turns. The adapter closes each message independently, flushes its remaining safe prose, and resumes with a fresh per-message cursor instead of disabling streaming when the assistant message ID changes.
- The browser watcher still owns tool-call validation and completed-turn detection. JSON-like fenced or bare code, including partial fences before React renders `<pre>`, is withheld as a possible tool request. A completed JSON example without tool-request keys may stream normally; otherwise only verified terminal prose can release a held candidate. Blocks after a candidate cannot overtake it. DOM snapshots carry their owning ChatGPT user-message ID so stale blocks from a previous tool stage are discarded. If an already-published block changes, streaming stops for that message only; future messages can resume. A missing DOM representation falls back to verified terminal text.
- No conversation API fetch is needed to build the answer or detect completion. One optional conversation API lookup occurs **after** completion to compare the terminal message's original Markdown against the terminal DOM reconstruction (not against all earlier streamed prose or tool-stage messages). Cosmetic whitespace is ignored; presentation differences remain diagnostic. A mismatch can produce a compressed HTML/Markdown fixture and a reproducible regression test in `tests/markdown_regressions/`, without replacing the delivered answer; API failures cannot prevent completion.
- To investigate recorded Markdown regressions, run `uv run python -m unittest discover -s tests/markdown_regressions -p 'test_*.py'`. These intentionally failing examples are excluded from the ordinary test suite until fixed. Fixtures contain the original assistant response and HTML and should be reviewed for sensitive information before sharing or committing.
- Interim ChatGPT commentary messages which are *not mounted in the DOM* are not forwarded by this DOM-only presentation path. The previous periodic conversation API polling for interim commentary has been removed. Tool-call progress is still reported through ACP tool notifications.

Run protocol and regression tests:

```sh
uv run python -m unittest discover -s tests -p 'test_*.py'
```

A protocol-only test does not require a browser; an actual T3 prompt needs a working authenticated ChatGPT/CDP session.
