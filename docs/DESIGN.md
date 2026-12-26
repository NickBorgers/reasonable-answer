# reasonable-answer — Design Overview

> **Status:** design v3, **implemented** — see the
> [README](https://github.com/NickBorgers/reasonable-answer#readme) for running it and
> `src/reasonable_answer/` for the code. v3 incorporates four rounds of adversarial design review
> (Codex) and the resulting design decisions — see [decisions.md](./decisions.md).
>
> Implementation deltas worth knowing: a tick is counted per *draft* (in the generate node), so a
> writer returning byte-identical output still advances the clock; `stylistic` findings are
> excluded from the counts entirely rather than counted-then-ignored; and a critic's `claim_span`
> must be a verbatim quote from the paragraph it cites, which closes the last free-text channel
> from critic to writer.

## What it is

A system that takes **a question and/or a seed artifact** (a report, a news article, an
existing draft) and produces a **higher-quality report** whose argument is *sound*.

"Sound" is operationalized, not asserted: a role-structured roster — writers plus per-lens critic
models, none reviewing its own draft — drives the report to a state where **no** eligible reviewer
can find a material defect (fabricated citations, contradictions, unsupported claims,
misrepresented sources, missing counterarguments). What remains is only cosmetic nitpicking — at
which point we stop.

*Eligible* here is both **structural** — non-author, distinct resolved identity, distinct family —
and **demonstrated**: D-critic-audition added a measured capability term, because a structurally-eligible model
that reports nothing satisfies the predicate while performing no review. `ra audition` grades each
rostered critic `fit` / `marginal` / `unfit` and caches the verdict; `ra doctor` surfaces it and
`audition.enforce` fails startup closed on a cached `unfit`. The controller's stop logic below
still reads only structural eligibility — the capability term gates *whether the roster may run*,
not what "cleared" means once it does.

Speed is an explicit **anti-goal**. The intended runtime is a Mac Studio running GLM 5.2
locally: high quality, abysmal token rate. Resumability and a full audit trail matter far
more than latency.

That anti-goal is what makes the roster affordable. The whole roster is **open-weight only**
(D-open-weight-roster), and because a model load off SSD is negligible against a full run, models
may be **swapped** between roles rather than held resident. The budget is therefore the *largest
single model*, not the sum — roughly **450GB** on a shared 768GB box. Approximate 4-bit
footprints (MoE needs the whole model resident, since the router can reach any expert on any
token, so active-parameter counts do not reduce this):

| model | params | ~4-bit | in roster |
|---|---|---|---|
| `kimi-k3` | 2.8T/A50B | ~1.4TB | no — cannot load |
| `deepseek-v4-pro` | 1.6T/A49B | ~800GB | no — cannot load |
| `glm-5.2` | 744B/A40B | ~375GB | yes — critic-only, all lenses |
| `mistral-large-3` | 675B/A41B | ~340GB | yes — writer + logic (dropped from completeness, D-completeness-pool-noise) |
| `nemotron-3-ultra` | 550B/A55B | ~275GB | no — loads, but the hosted API no longer serves it to this account (D-nemotron-super-vl) |
| `deepseek-v4-flash` | 284B/A13B | ~145GB | yes — writer |
| `minimax-m3` | 230B/A10B | ~115GB | no — loads, but retired: unfit on both its lenses across three audits (D-minimax-retirement) |
| `nemotron-3.5-super-vl-120b-a12b` | 120B/A12B | ~75GB | yes — writer (D-nemotron-super-vl) |
| `gemma4-small` | 26B-A4B q8 | ~28GB | yes — orchestrator |
| `gemma4` | 31B dense | ~16GB | yes — logic, evidence, completeness |

**Residency policy:** pin the two Gemmas (~44GB — the orchestrator plus a critic body) and swap
the rest through one large slot. `glm-5.2` at ~375GB plus the pinned pair is ~419GB, inside
budget. Note the 768GB configuration is not yet a shipping product; treat the capacity as
unconfirmed and the open-weight roster as the portable thing.

## Core loop: an alternating refine game with a blind referee

The heart of the system is an alternating game: models take turns **writing** and **critiquing** a
report, and a report is always critiqued by models that did **not** author it. The system is
**role-structured** — a writer pool plus **per-lens critic pools**. The table below is a generic
**two-writer** illustration, one tick per row at the default `review.depth: 2`; **GLM** is
critic-only, and W1/W2 also sit in critic pools and drop out of them on the tick they authored.
Writers rotate round-robin over the whole pool, previous author included (D-writer-rotation-pool),
so with two writers the schedule alternates as shown; the shipped roster has three, so there the
writer column runs W1, W2, W3, W1, … and a writer drops out of the critic pools one tick in three:

| tick | report | writer | logic critics | evidence critics | completeness critics |
|------|--------|--------|---------------|------------------|----------------------|
| 1 | R1 | W1 | **GLM**, W2 | **GLM**, W2 | W2, **GLM** |
| 2 | R2 | W2 | **GLM**, W1 | **GLM**, W1 | W1, **GLM** |
| 3 | R3 | W1 | **GLM**, W2 | **GLM**, W2 | W2, **GLM** |

Each report has one **writer** (from the writer pool) and, per lens, `review.depth` **critic
models** — two by default (D-front-loaded-depth) — none of which may be the writer of *that*
report. A model can be a **critic-only specialist** — `glm-5.2`,
the strongest model in the roster, never authors — so it reviews every tick without ever violating
author-exclusion. Had it been a writer instead, it would have been barred from reviewing its own
drafts and the roster would have lost its best reviewer on every round it wrote — one in three
under the shipped three-writer rotation (D-writer-rotation-pool). Each lens pool holds
**≥2 eligible non-author model families**, and both read every draft, so every dimension gets its
second, cross-family reviewer *before* the draft is revised rather than after a pass has already reported it
clean (see D-per-lens-critics/D-critic-only-specialists/D-front-loaded-depth in
[decisions.md](./decisions.md) and [architecture.md](./architecture.md)).

Invariants that make this work:

- **Every per-lens critic of `Rₙ` ≠ the writer of `Rₙ`** — no model ever critiques its own draft,
  on any lens (principle 7, for free).
- **`writer(Rₙ₊₁)` is the pool member after `writer(Rₙ)`** — drafts go round-robin over the whole
  writer pool, the previous author included (D-writer-rotation-pool). A failed attempt moves on to
  the next member, and the rotation then continues from the member that succeeded, so a fallback
  skips a writer and never repeats one. Rotation spreads authorship across the pool whenever more
  than one writer is up, but it is not an isolation property: the writer sees only
  the draft and an objective defect list, never a peer's opinion, so the revision step is
  structurally sycophancy-resistant whoever holds the pen. A roster degraded to one writer keeps
  running.
- **The handoff is a structured defect list, not raw critique prose.** The critique is triaged
  into objective fix-tasks (`{locus, observable-category, severity, instruction}`). This keeps
  principle 1 (artifact-first) and principle 6 (fresh context) fully intact — the generator
  receives the report plus an objective task list, never reasoning or verdicts.
- **Convergence is temporal** — agreement emerges when the alternating critique stream dries
  up, not from simultaneous voting. This dissolves the corroboration-vs-specialization
  conflict raised in review (a logic critic and an evidence critic can't corroborate each
  other; here they don't need to).

A **blind referee** (the orchestrator) watches only a content-free *OrchestratorView* — category
× severity counts — and decides continue / finalize / abort. It never sees the report.

```mermaid
flowchart TD
    IN["intake<br/>question (+ optional seed)"] --> G1["generate R1 (writer W1)"]
    G1 --> CRIT["critique current report<br/>3 blind lenses × review.depth critics<br/>each a distinct NON-AUTHOR model in its own fresh context"]
    CRIT --> SUM["triage → OrchestratorView<br/>(category × severity counts only)"]
    SUM --> CTRL{"controller<br/>deterministic guardrails +<br/>blind LLM orchestrator<br/>reads OrchestratorView ONLY"}
    CTRL -->|"material issues, or round &lt; min"| GEN["generate next report<br/>generator = the next writer in rotation<br/>inputs: question + latest report + structured defect list"]
    GEN --> CRIT
    CTRL -->|"clean → top up per-lens clearance"| CONF["acceptance path (per-lens)<br/>each lens cleared by 2 distinct non-author models on the SAME report"]
    CONF -->|"every lens strongly-cleared"| ACC["terminal: accepted"]
    CONF -->|"a lens has only one eligible model"| CU["terminal: converged_unconfirmed"]
    CONF -->|issues found| GEN
    CTRL -->|"cap reached, blocking remains"| NHR["terminal: needs_human_review"]
    CTRL -->|"cap reached, only non-blocking"| EXH["terminal: exhausted_unresolved"]
    CTRL -->|fatal| AB["terminal: aborted"]

    %% Stroke only, no fill — see the note in isolation.md: a hard-coded pale fill goes
    %% unreadable in dark mode, where the label colour flips but the fill does not.
    classDef blind stroke:#c39,stroke-width:3px;
    class CTRL blind;
```

## The problem it solves

Ask AIs to critique each other naively and they fail two ways: **sycophancy** (an agent that
sees a prior verdict drifts toward it — [Sharma et al. 2023](https://arxiv.org/abs/2310.13548))
and the **nitpick spiral** (agents surface ever-smaller objections and never agree it's finished;
an iterated refine-against-a-judge loop is also where the model starts optimising the judge
instead of the artifact — [Pan et al. 2024](https://arxiv.org/abs/2402.06627)). The through-line:
LLM judgment degrades when social dynamics, accumulated context, or prior reasoning pollute an
independent judgment.

The design's answer: the agents supply judgment; a **blind, guardrailed controller** supplies
the *stopping rule they lack*. Convergence is decided by the referee, using signals the players
can't game because none can see the whole board.

## The isolation principles → how they are enforced

| # | Principle | Enforcement in this design |
|---|-----------|-----------------------------|
| 1 | Artifact-first handoffs | Held: only the report + a structured, depersonalized defect list pass forward — objective fix-tasks, never reasoning or verdicts. See [decisions.md](./decisions.md). |
| 2 | Social isolation | The 3 lenses run as separate fresh contexts, blind to each other. Critics never see prior critiques — with one bounded exception: within a single review call, a critic's own validator-rejected field returns to it for repair, fenced as data (D-repair-turn-context; see the drift table in [isolation.md](./isolation.md)). |
| 3 | Authorship blindness | No critic is told who produced the report it evaluates. |
| 4 | Focused, role-scoped prompts | Each lens gets one job (logic / evidence / completeness), not "review everything." |
| 5 | Refinement over debate | Each tick improves the report; models never argue with each other. |
| 6 | Fresh context per agent | Generator sees only {question, latest report, defect list}; critics see only {question, report, lens}. Two bounded data handoffs are explicit: mid-call, a critic may receive the validator's rejection of a field it just emitted; between attempts at one draft, a writer may receive capped, fenced third-party search-result records, but no earlier writer's query, draft, reads or failure reason (D-failed-attempt-search-carry). No report or reasoning history accumulates across calls. |
| 7 | Production ≠ review | Guaranteed by `critic(Rₙ) ≠ generator(Rₙ)`. |

Each principle's empirical grounding — and the two places where the evidence bounds the claim
rather than supporting it — is set out in
[isolation.md](./isolation.md#where-the-seven-principles-come-from).

## Toolchain (chosen, with precedent)

- **Python + LangGraph** for the stateful loop; **LiteLLM proxy** (one OpenAI-compatible
  endpoint) for *all* models. The roster is open-weight throughout, reached over the proxy;
  one entry (`gemma4-small`, the orchestrator) is already served locally by Ollama, so moving
  the rest onto the local box is a proxy-side change and not an application-side one.
- Modeled on the sibling project `~/code/hide-my-list` (Python + LangGraph + LiteLLM proxy).

> **Critical caveat:** LangGraph state is *shared* across nodes, so isolation is not automatic.
> The orchestrator's blindness is made **structural**: it is invoked with an `OrchestratorView`
> DTO only (bounded counts, no ids/hashes/content), produced by a projection outside any node —
> artifact-bearing state never reaches it.
> See [isolation.md](./isolation.md) and RA-002 in [decisions.md](./decisions.md).

## Document map

Everything under `docs/` is also published, unchanged, at
<https://nickborgers.github.io/reasonable-answer/> by `pages.yml`. A new file here must be
listed both in this map and in `nav:` in `mkdocs.yml` — the strict build fails on the second,
and the docs reviewer blocks on the first.

- **[index.md](./index.md)** — the landing page of the published site. It carries no content
  of its own; it exists so the site root has a front door, and routes a cold reader to
  concepts.md rather than to the operator quick-start.
- **[concepts.md](./concepts.md)** — the approachable tour: what LLMs are good and bad at, and
  how the multi-lens / multi-model / multi-tick design presses the strengths against the
  weaknesses. Start here if this document feels dense.
- **[architecture.md](./architecture.md)** — the LangGraph graph, node roles, writer/critic
  role-assignment, structural isolation, failure handling, versioning, sequence diagram.
- **[isolation.md](./isolation.md)** — what each agent sees / never sees; the structural
  boundary; the "own-critique" anti-sycophancy property; the prompt-injection threat model.
- **[convergence.md](./convergence.md)** — the observable-category taxonomy, the OrchestratorView
  schema, the ordered stop-decision (guaranteed to terminate), and terminal statuses.
- **[authentication.md](./authentication.md)** — who the web interface believes you are, what
  a run's owner does and does not gate, and the Cloudflare Access setup behind it.
- **[deployment-profile.md](./deployment-profile.md)** — how the production instance is actually
  configured, as distinct from what the repository ships: the edge that makes header trust safe,
  the outbound credentials, and the source-verification tiers that run there but ship off.
- **[run-provenance.md](./run-provenance.md)** — which build produced a run (D-run-build-stamp):
  what is stamped where, and the recipe for bucketing runs before and after a given fix, which is
  how any claim that a change improved convergence has to be checked.
- **[model-evaluation.md](./model-evaluation.md)** — the operator procedure for auditioning a
  candidate model into a roster slot: screening its upstream hosts before trusting a verdict,
  reading `schema_failures` first, interpreting a verdict (including run-to-run instability near a
  threshold), and the two `scripts/` tools that make the screening and the spot-check possible.
- **[model-evaluation-record-2026-08-10.md](./model-evaluation-record-2026-08-10.md)** — the public
  operator record behind that procedure's empirical claims: corpus identity, repetitions and call
  counts, measured logic-lens metrics, host probes, schema incidents, and the manual spot-check.
- **[model-evaluation-record-2026-09-08-glm-5.3.md](./model-evaluation-record-2026-09-08-glm-5.3.md)**
  — the public operator record behind the `glm-5.3` version-bump comments in `config/roster.yaml`:
  why `glm-5.2` stays pinned, measured on every lens it holds a slot on.
- **[renderer-identity-record-2026-10-29.md](./renderer-identity-record-2026-10-29.md)** — the
  public source record behind D-renderer-identity: the headers the rendering tier's provider sends,
  and how many of 79 cited pages each candidate client read.
- **[decisions.md](./decisions.md)** — the decision-registry index: the slug identifier scheme, the
  old-number mapping, how each adversarial review finding was resolved across the Codex review
  round (`RA-`/`RB-`/`RC-`/`RG-` prefixes) and every round since, the RA-019 test matrix, and the
  open items.
- **[decisions/](./decisions/D-decision-per-file.md)** — one file per decision:
  `docs/decisions/D-<slug>.md` defines `D-<slug>`, so a citation resolves to a path. The directory
  is deliberately not enumerated here or in `mkdocs.yml`'s `nav` — a per-decision entry in either
  would be a shared insertion point every decision-bearing PR has to edit, which is exactly what
  D-decision-per-file removed.
- **[question-refinement.md](./question-refinement.md)** — the edge-side, ambient
  pre-run reframing suggestions (D-question-refinement): what they are, the reframe taxonomy, and the
  provenance/retention mechanism.
- **[bias.md](./bias.md)** — the observable-text social-bias rulebook (D-social-bias): the three
  categories, what a bias finding may not be, and the residual the rules do not catch.
- **[quality-principles.md](./quality-principles.md)** — the evidence register (D-quality-reviewer): the
  twelve principles the `quality` CI reviewer audits PRs against, the literature each one
  rests on, and the procedures for refreshing the evidence base or retiring a principle.
- **[ssrf-egress-isolation.md](./ssrf-egress-isolation.md)** — the infrastructure half of the
  fetch boundary: the internal network and filtering proxy that enforce what the application
  cannot.
- **[ci-pipeline.md](./ci-pipeline.md)** — what CI runs, the agentic review graph, the merge
  gate, and which properties of it are load-bearing.
- **[ci-setup.md](./ci-setup.md)** — the manual, admin-only setup: runners, secrets, repo
  variables, Pages, branch protection.
- **[src/reasonable_answer/web/static/icons/README.md](https://github.com/NickBorgers/reasonable-answer/blob/main/src/reasonable_answer/web/static/icons/README.md)**
  — the icon-replacement contract for the installable app (D-installable-pwa): which file each platform
  reads, what each one has to be, and why nothing needs clearing on an installed device
  afterwards. It lives beside the files it describes because that is where an operator
  replacing them will look, and it is indexed here because the main README sends them to it.
