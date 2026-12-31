## D-orchestrator-gateway-alias — the orchestrator is a model the gateway serves, and the proxy URL names the RA gateway

**The finding.** The shipped rosters named `gemma4-small` as the orchestrator, a local model that
the lab's gateways served only from one Ollama host. On 2026-12-30 that alias was retired, and the
gateway that serves this application (`llm-ra`) carries only the six models in this roster's
lineup. Startup resolves every alias through the proxy and fails closed on one it does not serve,
so a roster that still named `gemma4-small` could not boot against that gateway.

**The decision.**

- `roster.orchestrator` is `mistral-large-3` in both rosters. It is already a writer, so it adds no
  model to the roster. The deployed roster has used this value since 2026-12-26. The blind referee
  still receives bounded counts and returns one boolean (D-blind-orchestrator is unchanged), and
  its failure mode is still a skipped polish pass.
- The built-in and shipped `proxy.base_url` is `https://llm-ra.featherback-mermaid.ts.net/v1`, the
  gateway for this application. `RA_PROXY_BASE_URL` still overrides it (D-proxy-base-url).
- CI agents (Claude and GPT) use the cloud gateway, `llm-cloud`, through the repository variables
  `LLM_PROXY_BASE_URL` and `LLM_PROXY_OPENAI_BASE_URL`. The old host name `llm` no longer resolves.

**What this does not change.** No alias other than the orchestrator changes. `refine.alias` stays
empty, so refinement uses the orchestrator alias, now `mistral-large-3`. Its 5s timeout bounds the
call but does not establish that this 675B model will answer within that window.

**What is not established.** Nobody measured `mistral-large-3` as an orchestrator on the real
controller loop in this repository. The deployed roster is the only evidence, and no regression has
been reported there.

**Deployment order.** The gateway must serve every alias in the roster before the roster is
deployed. Startup fails closed on an alias that the gateway does not serve.
