# Asynchronous Agent Watcher (run-scoped)

The platform keeps its existing watcher choices (`link`, `human`, `rules`). Two additive
run-scoped modes let a caller choose who judges:

| `watcher_scheme` | Who judges | Built-in judge child | Outcome authority |
| --- | --- | --- | --- |
| omitted / `link` / `rules` | existing configured watcher | yes (unchanged) | existing watcher |
| `human` | operator `/verdict` | human watcher | human route (unchanged) |
| `agent` | the caller, asynchronously | **no** | only that run's scoped credential |
| `none` | nobody | **no** | no verdict is fabricated |

`/watcher-schemes` keeps its four WebUI product schemes and additively exposes
`run_modes=[agent, none]` for API/MCP discovery.

## Queue / `/run`

```json
{
  "mode": "queue",
  "plan": ["pick up the cup", "place it on the tray"],
  "watcher_scheme": "agent",
  "confirm": true
}
```

`watcher_scheme` is accepted at the `motion(op="run", params=...)` top level
(the documented shortcut) and is equivalent to `overrides.watcher_scheme`; the
top-level value wins when both are present.  Omitting it keeps the platform
default watcher.

The MCP queue receipt returns immediately with `task_id`, `effective`, a
canonical `watcher` block, one `observe` hint set, and canonical
`platform(op=...)` calls (never the retired flat names):

```json
{
  "watcher": {
    "mode": "agent",
    "scheme": "agent",
    "credential": "<shown once>",
    "credential_type": "run_scoped_bearer",
    "scopes": ["observe", "judge"],
    "judge": "platform(op=\"control\", params={...})"
  },
  "observe": {
    "context": "platform(op=\"run_context\", params={\"task_id\": \"run-…\"})",
    "events": "platform(op=\"read\", params={\"sections\":\"events\",...})",
    "mail": "platform(op=\"read\", params={\"sections\":\"mail\",...})",
    "stop": "platform(op=\"control\", params={\"domain\":\"run\",\"operation\":\"stop\"})"
  }
}
```

Only a SHA-256 digest is stored (`<run>/agent-watcher.json`, mode 0600).  The
plaintext is not part of `run_context`, `runtime.json`, events, mail or logs,
and compact `full_receipt` archives redact it before saving.  The credential is
revoked when the run ends.  If it is lost, the run remains judgeable only by
restarting it; the platform does not silently fall back to a built-in judge.

## Observe

```python
platform(op="run_context", params={"task_id": "run-…"})
platform(op="control", params={
    "domain": "watcher", "operation": "observe",
    "payload": {"task_id": "run-…", "include_frames": "refs"}})
```

Both return a compact `watcher` block with `mode`, `scheme`, `status`/`state`,
`active`, `authority`, `authority_epoch`, `revision`, `step`, `total_steps`,
`judgeable`, and canonical `look`/`events`/`mail` hints.  Observation works for
platform/human runs too; it never grants judgement authority.

## Judge

```python
platform(op="control", params={
  "domain": "watcher",
  "operation": "judge",
  "payload": {
    "task_id": "run-…",
    "watcher_token": "<credential from the /run receipt>",
    "state": "complete",              # ongoing|complete|error|mistake
    "expected_revision": 7,           # watcher.revision from run_context
    "expected_step": 1,               # watcher.step
    "authority_epoch": 0,             # watcher.authority_epoch (required after takeover)
    "decision_id": "step-1-complete", # stable idempotency key
    "reason": "cup is in the tray"
  }
})
```

Accepted decisions go through the existing `RuntimeCoordinator` and effect
bridge: `complete` advances a non-final step or ends the run; `error` ends it;
`ongoing` records observation; `mistake` is advisory for an external Agent (it
does not invent a correction hold).  The event source is `agent` (never
`human`), and the normal AI epoch/step/revision fences apply.

Rejected before effects:

* no/mismatched/revoked credential, or a credential bound to another run;
* observe-only credential, or a non-`agent` run;
* stale `expected_revision`, `authority_epoch`, or `expected_step`;
* a forged `review_event_id`/`event_id` (an Agent judgement has no review source);
* duplicate `decision_id`;
* an existing Plan close receipt for the target step (checked before any
  runtime advance/persist, so a 409 never moves the run);
* terminal/ended run (late decision), or a persisted `phase=running` run left
  behind by a crash/restart that this process no longer owns (`run_not_live`).

The legacy generic runtime `op=watcher` route is closed for `agent`/`none`
runs; built-in Link/rules/human routes are unchanged.  On that legacy route a
caller-supplied `source="agent"` keeps its historical `ai` alias and is fenced
by the same epoch/human checks; it never becomes the internal Agent source.

## `none` (passive execution)

No judge child and no credential.  `run_context.watcher.judgeable=false`.
At the end the platform sends a `task_result` with `watcher_scheme=none` and an
`incomplete`/`error` outcome derived only from the execution chain.  It never
marks a passive run `complete`.

## Disconnect / budget

The Agent does not need to stay connected.  If it disconnects without a
terminal decision, the run burns its normal cycle budget and the platform sends
`incomplete` (or `error` for a non-zero loop exit).  There is no path that
turns a missing Agent verdict into success.
