# Browser Agent Plugin

Official BaselithCore plugin for browser automation.

## Capabilities

- autonomous browser agent based on Playwright
- MCP tools for navigation, click, typing and task execution
- visual reasoning via `VisionService`
- reads what the user adds to the run while it works (`POST /agent/runs/{run_id}/messages`), once per step

## Compatibility

During the migration away from `baselith/core/agents`, legacy imports from `baselith.core.agents.browser_*` remain available as temporary shims.

## SSRF Guard

`navigate()` and `BrowserActionType.NAVIGATE` actions reject URLs whose
hostname resolves to loopback (`127.0.0.0/8`, `::1`), private (`10/8`,
`172.16/12`, `192.168/16`), link-local (`169.254/16`), multicast, or reserved
ranges. Schemes other than `http`/`https` are also blocked.

For local development against trusted internal endpoints, opt out via:

```bash
export BASELITH_BROWSER_ALLOW_INTERNAL=true
```

Do not enable this flag in production — combined with prompt-injected URLs it
turns the headless browser into an internal-network scanner.

## Resource bounds

A `wait` action's duration comes from the vision model, which reads
attacker-controllable page content, so it is clamped to `0..10` seconds
(`MAX_WAIT_SECONDS`); a non-numeric or non-finite value waits one second.
`execute_task` keeps only the last three screenshots in memory — the ones the
result returns.
