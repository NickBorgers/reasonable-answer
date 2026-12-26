## D-nemotron-super-vl — the third writer is a Nemotron model that NVIDIA still serves

**The finding.** The `nemotron-3-ultra` alias resolves to
`nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`. On 2026-12-26 a one-line chat request through the
proxy failed in under a second with HTTP 404:

> Function '8c5526a6-7ce6-4d65-b5d6-62c72144cf15': Not found for account

The model is still listed in NVIDIA's public catalogue, so a listing does not prove that an account
can call a model. Other accounts
[report the same 404 for the same function](https://forums.developer.nvidia.com/t/nvidia-nemotron-3-ultra-550b-a55b-api-returning-http-404-function-not-found-for-account/393480)
from 2026-12-24 onward, and say that a new API key does not help. NVIDIA had not replied in that
thread when this was written, so whether the removal is permanent is not known.

A 404 is permanent under D-provider-retry, so each attempt on this writer is spent for nothing.

**The decision.** `nemotron-3.5-super-vl-120b-a12b` replaces `nemotron-3-ultra` as the third writer
in both rosters. It stays writer-only.

- It is the largest Nemotron chat model left in the hosted catalogue on that date.
- Its [weights are published](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4)
  and take about 75GB at 4-bit, inside the D-open-weight-roster ceiling.
- Its model card documents tool calling and a context of up to 1M tokens. A writer needs tool calls
  to search.

The alias names the model exactly. Pointing the old alias at a new model would make runs from before
and after the change look like the work of one writer.

**What was checked.** On 2026-12-26 these live calls went through the proxy to this account:

- `ra doctor` resolved the alias and reported `json_schema` structured output and working tool calls.
- All 3 one-tool requests returned a parsed tool call.
- All 10 first drafts completed with the shipped writer prompt and a search tool that returned fixed
  results. Each took between 68 and 114 seconds.
- All 4 revisions under `revision.mode: ops` returned an operation that the splice applied.

Two of the 10 drafts carried no `[1]` marker. One was kept and read: it declined to cite the fixed
results because their `example.org` addresses are placeholders. The other was not kept, so its cause
is not known.

**What is not established.** No full run and no real search was made, and no claim is made about how
well this model writes. It is a smaller model than the one it replaces. The
`nemotron-3-super-120b-a12b` audition in D-logic-third-family measured an older model as a logic
critic, so it does not carry over.

**Deployment order.** The proxy must serve the new alias before this roster is deployed. Startup
fails closed on an alias that the proxy does not serve.

**Rejected.** `nemotron-3.5-lightning-30b-a3b` is on the same API but has a quarter of the
parameters. `nemotron-3-super-120b-a12b` is served through OpenRouter, so it would share an outage
with `deepseek-v4-flash`. The third writer exists for availability, and a separate provider is part
of that.
