# CUR Session Cache

## Provider boundary

The local device runtime remains the source of truth for the goal, decision steps,
tool receipts, summaries and observations. Native Qwen models on recognized
DashScope endpoints default to the Responses API with
`x-dashscope-session-cache: enable`. Other endpoints and providers use
Chat Completions without Qwen-specific headers or session IDs. The OpenAI
compatible provider adapter remains on LangChain; the LangGraph loop is unchanged.

## Continuation

- First decision: send the complete local messages and stable job-scoped tool definitions.
- Later decisions: if the same delegation and epoch have a contiguous completed step,
  matching tool call IDs/arguments, unchanged historical prefix and schemas, send
  only the corresponding tool outputs and new observation with `previous_response_id`.
- The latest observation explicitly identifies the currently available actions.
  The stable catalog does not extend the runtime's authorization.
- Local compaction and summaries are unchanged. If the prefix changes (including
  trimming tool results), a new Responses chain is created. Model-generated summaries
  use independent Chat Completions calls and never alter the cursor.
- Redacted arguments, recovery/correction, non-contiguous decisions, a changed
  epoch, or a provider rejection invalidate the cursor. If Responses itself is
  unsupported, fall back to full-context Chat Completions.
- Prior screenshots and observation messages remain in the provider's session.
  Reset before the cumulative image cap or estimated token budget is exceeded.
  The local timeline is never removed by a session reset.
- Cursors are in memory only, keyed by delegation, bounded to 32 jobs and cleared
  on model shutdown. No continuation after process restart. Cache hits depend
  on the provider and are not guaranteed.

## Configuration

`ARTORIAS_CUR_SESSION_CACHE=0` disables session use.
`ARTORIAS_CUR_SESSION_MAX_IMAGES=4` bounds cumulative images in a chain.
`ARTORIAS_CUR_DISABLE_THINKING=0` restores provider-default thinking.
`ARTORIAS_CUR_INPUT_TOKENS` continues to define the local budget; server chain
renewal uses an 80% estimated threshold.

Use the workspace-scoped DashScope base URL documented by the provider, e.g.
`https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`, if the
legacy endpoint does not expose Responses. The runtime does not guess or change
the configured endpoint or credentials.

Connection reuse is per runtime event loop. The existing device progress
stream records provider, session use/reuse and available cache counters.
Browser approval includes the server-side session behavior; previously approved
jobs need reauthorization when this behavior is enabled. Provider-side
retention is subject to the provider's own terms and lifecycle; discarding the
local cursor does not delete remote records.

Reference: https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-responses
