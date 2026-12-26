# Architecture — the LangGraph graph (v3)

## Roster structure & role assignment (D-per-lens-critics, D-critic-only-specialists)

The roster is **role-structured**, not a flat swap:

- **Writer pool** — models that author reports (round-robin as generators).
- **Per-lens critic pools** — each lens (logic / evidence / completeness) has its own set of
  eligible models, headed by the one best matched to that lens. Models may be **critic-only**
  (never author), which cleanly satisfies the author-exclusion rule and is how the roster's
  strongest model (`glm-5.2`) gets to review *every* draft instead of sitting out each one it
  wrote (one draft in three under the shipped three-writer rotation, D-writer-rotation-pool).
- **Orchestrator** — the blind referee's model, configured separately (default `writers[0]`).

The one hard invariant: **a report is never critiqued — on any lens — by the model that authored
it.** With disjoint writer/critic pools this holds automatically; with overlap it is enforced per
tick. For a strong `accepted`, each lens pool must contain **≥2 eligible non-author model families**
so the dimension can be independently double-checked (see Acceptance in
[convergence.md](./convergence.md)); a lens with only one eligible family degrades that dimension
to `converged_unconfirmed`.

"Eligible" in this structural sense — non-author, distinct identity, distinct family — is what the
convergence controller counts. D-critic-audition adds an orthogonal **demonstrated-capability** term: `ra audition`
measures whether each critic can actually perform its lens (`fit` / `marginal` / `unfit`), `ra doctor`
reports the cached status, and `audition.enforce` fails startup closed on a cached `unfit` verdict
(`marginal` / stale / not-audited stay warnings). That gate runs in `build_runtime` before any tokens
are spent; it does not feed the stop decision.

The fixture corpus is part of that measurement boundary, not illustrative test prose
(D-control-soundness, D-audition-source-integrity). A control must be free of material defects
under every lens. A planted fixture must contain only its declared defect: except when the plant
is specifically `fabricated_citation`, every bibliography entry names a publication that resolves
at a stable locator and every source-dependent claim stays within what the fetched publication
supports. A `one_sided_sourcing` plant therefore uses real publications selected from one source
cluster; invented publishers would plant fabrication as a second, easier defect. Offline tests pin
citation mechanics and the fixed cluster, while source support remains a fetched-text review
obligation because a regex cannot establish what a paper says.

Being the instrument rather than test prose is also where the corpus lives:
`src/reasonable_answer/fixtures/audition/`, inside the package, shipped by every wheel and present
in the runtime image because it copies `src/`. Until D-packaged-audition-corpus it sat under
`tests/`, a path that resolves only in a source checkout — so the deployer running the published
image, the one D-critic-audition exists to serve, was the one person who could not run
`ra audition` at all.
`--fixtures` overrides the location; there is deliberately no search path behind it, because
`corpus_hash` is the identity of the measurement and a fallback chain would let two corpora answer
to one command.

The diagram below shows a minimal roster for clarity; generator selection is round-robin over the
whole writer pool, including the current artifact's author. Critic selection independently preserves
`critic(Rₙ) ≠ generator(Rₙ)`.

```mermaid
flowchart LR
    subgraph T1["tick 1"]
        G1["generate R1<br/>writer W1"] --> K1["critique R1<br/>per-lens critics<br/>(each ≠ author R1)"]
    end
    subgraph T2["tick 2"]
        G2["generate R2<br/>next writer in rotation"] --> K2["critique R2<br/>per-lens critics<br/>(each ≠ author R2)"]
    end
    subgraph T3["tick 3"]
        G3["generate R3<br/>next writer in rotation"] --> K3["critique R3<br/>per-lens critics<br/>(each ≠ author R3)"]
    end
    K1 -->|defect list| G2
    K2 -->|defect list| G3
```

Each `critique` box is three lenses (logic / evidence / completeness), and each lens is read by
`review.depth` critic models — **two** by default (D-front-loaded-depth). Every one of them is a
fresh blind context, distinct at the resolved provider/model level, and excluded if it authored the
report under review. Writers rotate round-robin over the whole pool, previous author included
(D-writer-rotation-pool); a model may be a critic-only specialist (never a writer).

Invariants (enforced in code, covered by tests):
- `critic(Rₙ) ≠ generator(Rₙ)` — production ≠ review (holds for confirmation critiques too).
- `generator(Rₙ₊₁)` is the writer-pool member after `generator(Rₙ)`, wrapping — a writer, by
  rotation, never a critic-only specialist; the author of `Rₙ` is eligible. A failed attempt moves
  to the next member and the rotation continues from the one that succeeded (D-writer-rotation-pool).
- Models distinct at the **resolved** provider/model/version level, not just the alias (RA-017);
  prefer distinct providers/families per lens and **warn** when a lens's two critic models share a family (weak independence).

## Nodes and responsibilities

| Node | Reads | Produces | Model | Trust model |
|------|-------|----------|-------|-------------|
| **intake** | question + **markdown** seed | normalized `question` / `seed`; routing | none | deterministic |
| **generate** | question + latest report + **defect list**; with retrieval on, its own `web_search` results and — with `search.read_sources` — the pages it read from them (D-writer-source-reads), and on a revision with `verify_sources` on, the pages the draft's `## Sources` lists (D-writer-rereads-cited-sources) | next report (with citations) — under `revision.mode: patch` only the paragraphs a fix task named — and the passages that restate the same claim (D-claim-scoped-patch) — are edited, the rest returned byte-identical (D-scoped-revision); plus, with `search.support_manifest`, an **audit-side** support manifest; every draft's `generate` event carries a citation census (D-writer-citation-continuity) and, on a patch or ops revision, a scope measurement (D-scoped-revision) — with reading and verification on, the system prompt also requires reading a page before citing it and the event carries `cited_unread` (D-read-before-citing), and a draft that read nothing yet cites an unread page is retried once, then rotated, then shipped with a warning (`unread_retry`, `unread_accepted`, failure class `unread_draft`; D-writer-must-read), and a revision that read nothing yet stops citing a page some writer read in full text goes through the same retry, rotation and warning (`drop_retry`, `drop_accepted`, failure class `unread_source_drop`), while the event carries `cited_read` and the run's `cited_read_peak` (D-no-unread-source-drop); when repair is enabled, a marker-less body, an over-threshold `out_of_scope`, or a body that talks about earlier drafts of itself (D-no-draft-history) spends up to `revision.repair.repair_cap` extra calls (default 1) to the same writer with no tool before the draft ships (D-census-gated-repair); under `revision.mode: ops` the writer sees the labelled draft and returns operations on its paragraphs, `ops.splice` builds the next report, and the event carries the applied/refused counts; an ops-licensed repair likewise returns operations rather than a whole report (D-ops-revision) | the next writer in rotation, which may be the current author (D-writer-rotation-pool); the repair call, when spent, is the same author again | LLM (untrusted output) |
| ↳ **evidence reader** *(D-writer-evidence-card, opt-in)* | the question + the writer's `purpose` + one chunk of one page the writer's `read_source` admitted | an evidence card — verbatim page passages located in the body + closed `page_kind`/`kind` labels — returned to the writer in place of the page's opening (`evidence`) | the drafting writer's own model, one fresh context per chunk, memoised per resolved identity, page, question and purpose | LLM inside a closed schema whose only free string is a quote; an unfound or over-long quote is dropped; any failure falls back to the raw opening, counted, never shown as a card |
| **adjudicate** *(D-writer-disputes, opt-in)* | pending disputes + finding + one paragraph | `AdjudicationRecord[]` | mechanical fetch-check, else an arbiter ≠ disputer ≠ raiser | mechanical, or LLM inside a closed 2-field schema |
| **critique** | report + question + **one lens** + taxonomy; the evidence lens also gets the cited pages as claim-anchored excerpts (D-claim-anchored-excerpts), while its mechanical checks read the immediately previous draft and closed-vocabulary read log (D-no-shrink-discharge), and the completeness lens's net-loss check reads that log and the run's peak count (D-no-unread-source-drop) — none of them enters the critic prompt or controller view | `Issue[]` per critic | `review.depth` non-author models per lens, drawn as one slate (`roles.critic_slate`) | LLM (untrusted output) |
| ↳ **claim check** *(D-claim-level-verification, opt-in)* | one citing sentence + its paragraph + one fetched page, per pair | a closed `ClaimVerdict` per pair, minted into `misrepresented_source` on the evidence critic's `LensResult` (`claimcheck`) | the evidence critic's own model, one fresh context per pair, memoised per resolved identity and complete prompt | LLM inside a closed 4-way schema; `supported` and `contradicted` must quote the shown page verbatim or the pair is unchecked; `absent` and `unreadable` settle nothing and never retire the critic's own finding; a sentence whose every citation is an anchored non-body mints one `uncited_claim`: an `unreadable` verdict is anchored only by a quoted span found verbatim in the shown page, while selected non-body fetch outcomes are anchored mechanically, and an unanchored `unreadable` mints nothing (D-unreadable-citation-finding, D-anchored-unreadable); a pass stops after `claim_check.max_consecutive_failures` unchecked calls in a row (D-claim-check-inconclusive-verdicts); a page longer than `claim_check.page_max_chars` is checked chunk by chunk to its end (`excerpt.chunk_bounds`, most relevant first, early stop), and `absent` from every chunk of an uncut body is settled, capped per pair and per pass (D-whole-page-claim-check) |
| **triage** | this tick's critic and mechanically authored `Issue[]` (including bibliography checks, D-bibliography-integrity, and absence-claim checks, D-absence-claim-check) (minus **upheld-adjudication suppressions**, D-writer-disputes) | `OrchestratorView` + `DefectList` | none — **mechanical** | deterministic |
| **orchestrate** | `OrchestratorView` **only** | recommendation (minor-polish judgment) | LLM, blind | LLM inside guardrails |
| **controller** | `ControllerInput` | decision + terminal status | none | **deterministic — owns termination** |
| **finalize** | reports + history | selected report + terminal status + audit trail | none | deterministic |

> **Trust model (RA-020, RB-004):** the orchestrator is a *blind LLM* whose authority is limited to
> the minor-polish judgment; the **deterministic controller** owns every hard transition and
> termination. See the ordered decision table in [convergence.md](./convergence.md).

## The 3 lenses (per-lens critic pools, a fresh context per critic)

Each lens is assigned its own critic pool (D-per-lens-critics) — pick the best tool per dimension. The only hard
rule is that a lens's model must **not** be the author of the artifact under review.

```mermaid
flowchart TD
    R["report Rₙ"] --> L1["logic lens · model: strong reasoner<br/>contradicted_claim · invalid_inference · overstated_claim · conceptual_conflation · loaded_language"]
    R --> L2["evidence lens · model: lowest hallucination<br/>uncited_claim · fabricated_citation · misrepresented_source · one_sided_sourcing"]
    R --> L3["completeness lens · model: most decorrelated priors<br/>incomplete_answer · omitted_counterargument · unclear_structure · unexamined_presupposition"]
    L1 --> TR["triage (mechanical)"]
    L2 --> TR
    L3 --> TR
    TR --> SR["OrchestratorView → orchestrator (counts only, own roster entry)"]
    TR --> DL["DefectList → next generator (fix-tasks)"]
```

Each lens runs on the head of its assigned pool, in a **fresh context**, blind to the others. They
emit `Issue[]` against a closed schema. On a completed evidence review, deterministic checks may
add mechanically authored findings, including bibliography findings (D-bibliography-integrity) and
absence-claim findings (D-absence-claim-check), to the evidence result; the category still describes
the defect even though no critic minted it. A bibliography the body never cites is one
`uncited_claim`, not one finding per entry (D-uncited-bibliography). With reading and verification
both on, and while the read budget remains, a cited entry no writer has read in full
text this run is covered by an `uncited_claim` too, minted from the run's read log (D-read-before-citing).
When a revision drops a cited source while retaining its claim, the evidence result likewise gains
one `uncited_claim` unless the claim cites a newly added page read in full (D-no-shrink-discharge).
With verification on, a sentence citing an entry that has no fetchable address is covered by an
`uncited_claim` as well, so deleting a URL while keeping the entry is not an escape from fetching
(D-no-address-citation-finding).
With search on, a body sentence asserting that the evidence does not cover something ("no source
reviewed here measures", "has not been studied") is covered by an `uncited_claim` unless a query the
drafting writer ran shared its topic words; backing is remembered in `State.absence_backed` while the
sentence survives verbatim, and the finding is suppressed once the query budget is spent
(D-absence-claim-check).
A completed completeness review gains one `blocking` `unclear_structure` finding per body paragraph
that talks about an earlier draft of this report, since the reader receives only the final report
(D-no-draft-history).
With reading and verification on, it also gains one `blocking` `incomplete_answer` finding when the
draft cites at least `review.source_loss_fraction` fewer read sources than the run's peak, so a report
that sheds its evidence does not ship over a fuller draft (D-no-unread-source-drop). A source the claim
check refuted counts neither in the draft nor in the peak, so removing it is never a loss.
`stylistic` (cosmetic preference, ignored for convergence) is not listed above per lens
because it attaches to all three — any lens may raise it.

At `review.depth: 2` (the default, D-front-loaded-depth) each of those boxes is **two** critics
rather than one: the next distinct eligible non-author model in the pool reads the same artifact
under the same prompt, in its own fresh context, blind to the first critic and to what it found.
Fresh has one bounded exception, *within* a single review call: a critic whose output fails lens
validation is shown its own rejected field — fenced as untrusted data, attributed to the
validator — and asked for a patch confined to that field (D-repair-turn-context; the isolation
consequences are argued in [isolation.md](./isolation.md)). Nothing from that exchange reaches any
other context.
Depth is a ceiling — a lens the roster can staff only once runs one critic — and the union of the
slate's findings is triaged before any revision, with one finding counted once however many critics
report it (`triage.distinct_issues`).

## The DefectList — enough to actually fix a blocking issue (RB-005)

`{locus, category, severity, instruction}` alone cannot convey *which* two propositions
contradict, or *what* source/claim mismatch was seen — so a blocking defect could survive even
though the critic found it. The schema therefore carries **bounded, evidence-bearing fields**,
treated as untrusted data (length/format validated):

```
Defect {
  locus: StructuralRef            # section/paragraph index — NOT free text (RB-007)
  category: <closed enum>
  severity: <clamped to floor>    # RB-006
  claim_span: quoted, length-limited        # the offending claim (untrusted)
  related_span: quoted, length-limited      # e.g. the contradicting claim / cited passage
  citation_id: opt                # for citation categories
  expected_support: opt, bounded  # what the citation would need to show
  rationale: bounded (≤ N chars)  # concise, objective, no verdict language
  instruction: bounded            # concrete fix
}
```

Critic **provenance** (which lens/model raised it) is retained in the audit store but **not** in
the generator-facing form (authorship blindness, principle 3).

## Failure & invalid-output handling — fail closed (RA-007, RB-007)

No failure or invalid output can manufacture a clean review. The earlier contradiction ("repair →
failed lens" vs. "unknown categories dropped") is resolved **in favor of fail-closed**:

| Failure | Behavior |
|---------|----------|
| Unknown enum / invalid or over-length field in any issue | **fails the entire lens** — never silently dropped |
| Malformed / schema-violating critic output | schema violations (bad JSON, missing field) are repaired on the `llm.structured` call; a *lens-validation* rejection (misquoted span, invented locus, out-of-scope category) is answered in `critique._repair_until_valid` by a field patch merged mechanically by `triage.apply_repairs` (D-repair-turn-context). One budget — `critic_repair_retries` — covers both halves; spent, the lens **fails** |
| A **lens with no completed review** in a tick | `lenses_failed > 0` ⇒ review incomplete ⇒ controller rule 2 (re-critique); budget exhausted ⇒ rule 3 `fatal` → `aborted` |
| One critic of a lens fails while another **completes** (only possible at `review.depth ≥ 2`) | the failed review contributes nothing — no issue, no clean record; the lens is *reviewed*, so rules 2/3 do not fire. The missing depth lands on `cleared_count`, so the artifact cannot be accepted: rule 8 tops it up if clean, rule 14 replaces it if not (D-front-loaded-depth) |
| A **dispute** cannot be adjudicated (no eligible arbiter, arbiter down/malformed, budget spent) | recorded `dismissed` with the concrete method; **the finding stands** — every non-`upheld` path is the status quo ante (D-writer-disputes) |
| The **dispute-elicitation** call fails or returns garbage | `dispute_pass_failed` event; the revision proceeds with no disputes — never fatal (D-writer-disputes) |
| Per-call timeout | retry within budget; exhausted ⇒ `fatal` |
| Empty `Issue[]` | mints a clean record for **that critic** only if its own call completed; the lens counts as clean only if every lens has a completed review |
| Generator failure | retry within budget; exhausted ⇒ `fatal` |
| **Confirmation** critique failure | handled identically to any critique (RB-003) — triaged, budgeted, returned through the controller |

## Round identity & resumability (RA-014)

Every report and critique is keyed by `(run_id, round, artifact_hash, generator_model,
critic_model, lens, attempt, confirm_state)`. Reducers are idempotent; results whose
`artifact_hash` doesn't match the current round are rejected (guards against LangGraph
retries/replay faking convergence). A checkpointer persists state for resuming the slow local run.

## Surviving a redeploy

The service is continuously deployed: it receives SIGTERM, a grace window, and then
SIGKILL, none of which it controls. A run is a long-running operation, so finishing one
inside the grace window is not achievable and is not attempted.

The guarantee comes from the checkpointer, not the grace period. State is persisted at
every node boundary, so a hard kill costs at most the node in flight — never the run.
**The graceful path is therefore an optimisation, not a correctness mechanism:** it buys
the chance to land the in-flight node instead of re-paying for it after the restart.
Shortening the grace period wastes work; it does not corrupt anything.

* **On SIGTERM** the run stops at the next node boundary and records a `pause` event.
  `graph.run()` streams the graph rather than calling `invoke()`, because a completed,
  checkpointed node is the only instant at which stopping costs nothing.
* **On startup** every run the registry reports as `queued` or `interrupted` is
  re-enqueued (`RunWorker.recover`). Nobody should have to notice a deploy, let alone
  click resume.
* **The queue is not the record of what is owed.** Jobs are written to `events.jsonl`
  before being enqueued, so a process that dies holding a full queue loses nothing.
* **Runs that never progress are abandoned** after `max_resume_attempts` consecutive
  fruitless auto-resumes, so a deterministically-failing run cannot be retried forever.
  Abandonment writes an event, never a `final.json` — that file means the controller
  reached a verdict, and giving up is not a verdict. A human can always resume past it.
* **An attempt stopped by startup validation is `deferred`, and costs nothing**
  (D-deferred-not-abandoned). `build_runtime` re-raises its refusals as `StartupRefused`
  — no reachable writer, a lens with no reachable critic, an unreachable proxy — which
  says the *deployment* cannot run anything right now, not that this run is bad: nothing
  in `build_runtime` reads the question or the seed, so every queued run fails there
  identically, before a token is spent. The worker writes a `deferred` event, notifies
  nobody, leaves the run `interrupted` so the next boot retries it, and cancels the
  auto-resume it belongs to, so one provider outage cannot abandon the whole backlog.
  Cancelling rather than resetting keeps the cap honest: three genuine crashes still
  abandon a run even with a deferral among them. Intake's own `ConfigError`s (question or
  seed over their caps) are deliberately *not* `StartupRefused` — those are about this
  run's inputs, and bounding them is what the cap is for. The event records
  `StartupRefused.code`, a closed token, never the exception message: `audit.json` is
  served on a run id alone (D-id-as-credential) and startup messages name the proxy URL
  and the upstream provider's wording. The diagnostic goes to the container log.
* **Deferrals are capped too, separately and generously** — `max_deferred_attempts`
  (20), counted by `registry.consecutive_deferrals`. Two budgets because they answer
  different questions: `max_resume_attempts` asks whether *this run* is broken, which
  three failures settle, while this asks whether the *deployment* is coming back, which
  takes far longer. A deferral is nearly free, which argues for a generous cap and not an
  absent one — uncapped, a permanently misconfigured roster would accumulate runs that
  defer on every boot and never reach a terminal state anyone would notice. Exhausting it
  writes the same `abandoned` event as the resume cap.
* **A provider account that refuses to pay mid-run is deferred the same way**
  (D-credit-exhaustion-defers). `_generate` (every writer attempt failed, one with a 402) and
  `_critique` (a 402 is why a lens has no completed review) raise `ProviderAccountExhausted`
  rather than returning a fatal state, so no verdict is recorded and the checkpoint stays at the
  last completed node. The worker catches it beside `StartupRefused` and writes `deferred` with
  the closed reason `provider_account` (`DEFERRAL_CODES`); `ra run` exits 75.
* **A roster change invalidates every in-flight run.** `_run_fingerprint` covers the
  roster and budgets, so a deploy that also ships a new `config/roster.yaml` will refuse
  to resume runs started under the old one. That refusal is correct — it lands them in
  `abandoned` rather than looping.

Deadlines nest, all derived from `RA_SHUTDOWN_GRACE_SECONDS`: the platform's
SIGTERM-to-SIGKILL budget contains uvicorn's connection drain, which contains the
worker's wait for a node boundary.

### Not surviving: a boot that fails closed must exit (D-failed-boot-exits)

Startup is fail-closed — an unreachable proxy, a schema-incapable refine alias or a
missing credential refuses the boot rather than serving degraded — and **failing closed
is a decision to die, which is not complete until the process is gone.** Only an exit
reaches the platform: `restart: unless-stopped` restarts a container that *exits*, and a
hung one is indistinguishable from a healthy one at the process level. Two rules make
that hold, at the two levels where it once did not:

* **A lifespan whose startup half raises unwinds what it started.** `create_app()`
  constructs the worker — and starts its non-daemon threads — before the hook runs, and
  Starlette 1.3.1 routes an exception while entering the lifespan context through its
  startup-failed branch rather than its successful shutdown path
  ([source][starlette-lifespan]). So the startup half tears down on failure (the same
  bounded `request_stop` → `worker.shutdown()` → `refiner.shutdown()` → `sweeper.join()`
  the SIGTERM path uses) and then re-raises. Without it, one idle worker thread holds the
  interpreter open through uvicorn 0.51.0's [`sys.exit(STARTUP_FAILURE)` path][uvicorn-startup],
  because CPython joins each non-daemon thread with timeout `-1`
  ([source][cpython-thread-shutdown]) — the 2026-08-23 incident, where the container logged
  `Application startup failed. Exiting.` and then stayed up for twenty-two minutes with
  nothing bound to its port.
* **Leaving is bounded, like every join.** `shutdown.exit_process` ends `ra serve` on
  every path. It is a no-op when nothing is stranded; a non-daemon thread still alive
  once uvicorn has returned has already outlived its own budget, so it is named in a
  WARNING and not waited for. Failing to exit must not depend on which component
  refused.

A fail-closed boot exits **3** (uvicorn's own `STARTUP_FAILURE`), any other fatal boot
exits 1, and the graceful SIGTERM path is unchanged at 143. Nothing here retries or
backs off: the supervisor already does that, and it can see the whole container. This is
distinct from the in-run `deferred` path above (D-deferred-not-abandoned), which keeps a
*serving* process up across the same outage; queued work is equally safe either way,
because the boot teardown is the same `shutdown()` that leaves jobs on disk for
`recover()`.

[uvicorn-startup]: https://github.com/Kludex/uvicorn/blob/e4d0b05eb8c6459b7ba27ad13a2c2f4f8d4ece50/uvicorn/main.py#L611-L629
[starlette-lifespan]: https://github.com/Kludex/starlette/blob/8ebffd0678570ddd5d5bb11c6f3c3c7fd4682ab9/starlette/routing.py#L629-L654
[cpython-thread-shutdown]: https://github.com/python/cpython/blob/323c59a5e348347be2ce2b7ea55fcb30bf68b2d3/Modules/_threadmodule.c#L2351-L2389

## Structural isolation of the orchestrator (RA-002, RB-004, RB-008)

```mermaid
flowchart LR
    subgraph STATE["shared LangGraph state"]
        RPT["report / history"]
        DEF["defect_lists"]
        CNT["counts / deltas / lens-fail"]
        IDS["run_id / hashes / model ids"]
    end
    CNT --> OV["build OrchestratorView<br/>(bounded ints/enums only)"]
    OV --> orchestrate
    CNT --> CI["build ControllerInput"]
    IDS --> CI
    CI --> controller
    RPT -. FORBIDDEN .-> orchestrate
    DEF -. FORBIDDEN .-> orchestrate
    IDS -. FORBIDDEN .-> orchestrate

    linkStyle 5,6,7 stroke:#c00,stroke-width:2px;
```

The orchestrate call's signature accepts **only** an `OrchestratorView` (no ids, hashes, or
content). The controller may see identifiers (it is deterministic and still blind to report
*content*). Noninterference is tested over `OrchestratorView`.

## Intake routing (RA-018)

```mermaid
flowchart TD
    IN["input"] --> Q{"question? seed?"}
    Q -->|question only| A["generate R1 from question"]
    Q -->|seed + question| C["seed = R1; question = evaluation anchor"]
    Q -->|seed only| B["v1: REQUIRE an explicit question (reject if absent).<br/>Question inference is deferred behind an opt-in flag"]
    Q -->|neither / empty / oversized| E["reject: validation error"]
```

`min_ticks` applies on the seed path too — a provided report is never accepted on its first
critique. Intake validates size and normalizes.

**Report shape is a fixed frame with a free middle (D-report-template).** Every writer call —
first draft, revision, polish, rule-13 rewrite, and the census-gated repair turn
(D-census-gated-repair) — carries `prompts.REPORT_SKELETON` in its system prompt:
`## Conclusion` first (a direct, cited answer that also names the strongest opposing view),
`## Key findings`, `## The strongest counterargument` (steelmanned and engaged, never merely
listed), then writer-chosen topical sections, and `## Sources` last. The `## Sources` heading
is byte-exact because `fetch._SOURCES_HEADING` matches only a heading whose text is the word
"sources", and `triage._locate_url` assumes the section is last. The frame is prompt-only —
a violation is the `unclear_structure` lens's business, not a new mechanical gate — and a
seeded round-1 artifact keeps its own shape until the first revision steers it toward the
frame.

**Report prose is written for an intelligent reader outside the field (D-plain-prose).** The same
system prompt carries `prompts.WRITER_PLAIN_PROSE`: one idea in each sentence, meaning before
statistics, technical terms explained at first use, and the full detail of a finding given once. The
conclusion is bounded at about 150 words. A split sentence repeats its `[n]` marker, and a limiting
condition stays in the sentence it limits, because the claim check reads one sentence at a time. It is
prompt-only, and it gives a revision no licence to restyle a passage no fix task implicates.

That same section is the **denominator** of a run's source-verification coverage
(D-observed-source-coverage). `fetch.source_entries` splits it into bibliography entries and
`fetch.coverage` tallies them against the outcomes the evidence lens's fetches produced. The split
is by list marker, at one indent depth per section — the shallowest marker that is not a grouping
heading — so an annotation indented under a reference folds into it rather than counting as a
second, unaddressable entry, while references nested under grouping bullets still count one apiece.
A shallower marker is dropped only when its own colon-terminated, URL-free label identifies it as a
grouping heading; recognition does not inspect the lines that follow, so a URL-less reference at
entry depth cannot disappear from the denominator (D-bibliography-entry-nesting). The tally
is written into checkpointed state under the artifact's hash in `_critique_one`, read back in
`_finalize` for the draft actually shipped — which on a non-accepted terminal need not be the last
one written — and rendered by `export.py` on all three surfaces. Each of a lens's critics tallies
independently, so `_record_coverage` arbitrates: one record per artifact, the observation that
reached furthest, and an audit event only for a tally that took the record. It is observation only:
no controller rule reads it, no `OrchestratorView` field carries it, and it mints no defect.

**Citations become links on the way out, never in the artifact (D-citation-links).** The stored
report keeps plain `[n]` markers, because critics and disputes quote it verbatim and link syntax
would make a sentence unquotable. At render time `citelinks.linked_markdown` turns each body
marker into one `[n]` link per cited number, to that entry's URL, and each URL in `## Sources`
into an autolink. A marker link carries a `#:~:text=` fragment only for a (number, sentence) pair
that a claim-check record for the rendered text's hash (`critiques/*-claims-*.json`, read by
`store.read_claim_checks` and `Registry.verified_spans`) found `supported` with a verbatim span,
and that no record found `contradicted`; `.pdf` URLs never get one. The report page, Copy markdown,
`export.md`, `export.html` and `ra export` all link from the same spans, and
`GET /runs/<id>/report.md` stays the raw artifact. `web/markdown.py` puts `rel="noreferrer noopener"`
on every rendered link, because no Referrer-Policy is set and the page URL carries the run id.
Nothing here reaches a model, the event trail or the controller.

## Writer retrieval: search, then read, then trace (D-retrieval-opt-in, D-writer-source-reads)

Retrieval reaches the writer in two steps, each its own opt-in switch and each off by default.

```mermaid
flowchart LR
    W["writer call (one fresh context)"] --> S["web_search<br/>title · URL · snippet"]
    S --> SES["ReadSession — the URLs THIS call was offered<br/>+ on a revision, the URLs the draft cites<br/>+ results a failed attempt at this draft was handed on"]
    SES --> R["read_source<br/>only a URL in the session"]
    R --> F["fetch.SourceFetcher → fetch.http_get<br/>(the one egress point; cache shared with verification)"]
    F --> P["prompts.source_read_block<br/>fenced untrusted page text"]
    F -. "evidence_reader on" .-> E["evidence.EvidenceReader<br/>one fresh call per body chunk → verbatim passages located in the body"]
    E --> EC["prompts.evidence_card_block<br/>fenced passages + closed labels"]
    EC --> W
    P --> W
    W --> D["draft"]
    D --> M["support manifest pass (structured, separate call)"]
    M --> C["support.check — mechanical, against the bodies THIS call read"]
    C --> A["support/rNN.json + verdict counts in events.jsonl"]
```

`search.enabled` gives the writer `web_search`, so a cited URL is one a result returned.
`search.read_sources` adds `read_source`, whose allowlist is `reading.ReadSession` — the URLs that
writer call's own searches returned and, on a revision where `verify_sources` is also on, the URLs the
draft under revision lists (`graph._cited_seed`, the same set `graph._verified_urls` hands verification;
D-writer-rereads-cited-sources), plus the results an earlier attempt of the same generation was given
and did not ship (`graph._carry`, at most `search.carry_max_results`, appended to the next attempt's
user prompt by `prompts.carried_results_block` without the queries that found them; `generate` records
`carried_results`; D-failed-attempt-search-carry), and nothing else. The seeded URLs never appear in trusted prompt text:
`writer_system(..., reread=True)` and `reading.read_source_tool(True)` only point the writer at the
fenced draft. Both tools are driven by one
`(name, arguments) -> text` handler assembled in `graph._retrieval_kwargs`, which is where the
composition lives so `search` and `reading` need not import each other.

**The search trail (D-search-trail).** Every `web_search` call a writer makes is appended, as it
returns, to `runs/<id>/searches/rNN.jsonl`: round, attempt number within the generation, writer
alias and identity, the query, a closed outcome (`ok`, `budget_exhausted`, `error`) and each
returned result's URL and title. An attempt that later fails (`tool_loop_no_answer`,
`unparsed_tool_markup`, a set-aside draft) is on the record too, because the record is written by
the tool handler's `on_search` callback, not after the call. Query and URLs are content: they live
in a `CONTENT_DIRS` directory, are purged with the drafts, and are served as `searches` in
`audit.json` beside the report at the same exposure. `events.jsonl` carries only the integer
`queries` on `generate` and `generate_failed`; no log line carries query text. Nothing in the
trail enters any model context, the `OrchestratorView` or the controller.

The optional whole-run
`read_budget` call cap is unbounded by default; `read_char_budget` remains a mandatory whole-run
character bound and `read_max_chars` a per-page bound. Bytes off the wire are bounded already by
`fetch_max_bytes`.

**Evidence cards (D-writer-evidence-card, opt-in).** With `evidence_reader.enabled` and both
`read_sources` and `verify_sources` on, `graph._retrieval_kwargs` binds an `evidence.EvidenceReader`
(one per runtime) to the writer call's alias and the run's question, and `read_source` gains an
optional `purpose` argument. A full-text read then goes through `SourceReader._carded`: the reader
reads the whole retained body (`fetch_body_max_chars`) in chunks of `evidence_reader.chunk_chars`
overlapping by `chunk_overlap_chars`, one structured `ReaderOutput` call each (`model_call` purpose
`evidence_reader`); each proposed quote is located in its chunk, offsets map back to the body,
overlap repeats merge first-wins, and at most `max_passages` / `card_max_chars` of passages survive,
shown in page order. `read_char_budget` is charged the card's characters, not the body's; reader
calls have their own whole-run ceiling (`max_calls`, all-or-nothing per page) and a breaker
(`max_consecutive_failures`, kept per reader model identity so one provider's failures never
switch off another writer's cards; D-per-identity-reader-breaker). The `ReadSession` records a carded read with the passages as its
`text` and its fetch outcome unchanged (`full_text`), so `support.check`, the manifest pass and the
D-read-before-citing log all see exactly what the writer saw. No card — off, a failure, a spent
budget, no verified passage, a body that is not full text — is today's path, byte for byte.

`search.support_manifest` then adds a separate structured pass asking the same writer for
`citation_id -> url -> locator -> support_span -> claim`, one entry per claim resting on a page it
read. `support.check` rules on each entry by string containment against the report and the bodies
that were read, using triage's quote normalization. A normalized claim or span must still contain
quotable text: markup-only or whitespace-only strings cannot satisfy containment. The check never
guesses where no body exists, and
distinguishes `body_not_read` (an abstract, a paywall) and `different_document` (an open-access
copy) from `span_not_found`. The result is **audit-side**: `support/rNN.json` holds the entries and
their verdicts, `events.jsonl` holds counts only, and nothing reaches a critic, the defect list,
the `OrchestratorView` or the controller.

`search.verify_sources` is independent of both and unchanged: it alone decides whether the evidence
lens receives fetched pages and whether a dispute can be settled mechanically. When reading and
verification are both on they share one `SourceFetcher`, so a page is downloaded once and both see
the same bytes; `Runtime.fetcher` is nevertheless set only for verification, so turning reading on
cannot switch the critic-facing channel on by accident. They share the cache but not the cap: it
stores the larger of `fetch_body_max_chars` and `read_max_chars`, and verification is handed a
`fetch.CappedFetcher` view clipped back to `fetch_body_max_chars`, so `read_max_chars` never widens
what a critic reads or what `dispute.adjudicate_mechanical` searches. What one critic is *shown* of
that retained body is the smaller `fetch_max_chars`, selected at render time as claim-anchored
excerpts rather than taken from the top of the page (`excerpt.select`, D-claim-anchored-excerpts). A
dispute's arbiter is shown a fetched page too, but verbatim rather than as an excerpt, and a
`dispute_upheld` verdict there suppresses a defect — so it is handed its own `Runtime.dispute_fetcher`,
a second `CappedFetcher` over the same cache clipped to `fetch_max_chars`, not `fetch_body_max_chars`;
widening the retained body for verification and mechanical adjudication must not also widen the raw
untrusted text an arbiter's ruling turns on.

**Format conversion happens at the edge, not here.** `intake` requires markdown, because
`report.parse` builds the `[S<n>.P<m>]` loci from `#` headings and `fetch.extract_source_urls`
reads only a markdown `## Sources` section. The CLI and the web layer therefore run
`ingest` (PDF, `.docx`, HTML, `.txt`, or an http(s) URL → markdown) *before* calling
`graph.run`, so that the text hashed into the resume fingerprint is byte-for-byte the text
that is stored, critiqued and revised — one artifact, one identity. A seed whose format
carried no headings is accepted with a warning; the warning rides the run's existing
`warnings` channel, and the format and origin are recorded on the `intake` event.

## Operational requirements (RA-015, RA-016, RA-017)

- **Roster (role-structured):** a **writer pool** plus **per-lens critic pools**; each lens pool
  sized to **≥2 eligible non-author model families** for a strong `accepted` (a single-family lens
  degrades that dimension to `converged_unconfirmed`). Critic-only specialists are allowed and are how the
  strongest model reviews every draft. Resolve/record provider/model/version behind each LiteLLM
  alias — including the orchestrator's — and enforce distinctness at that level; no silent fallback
  to a duplicate. **Fail closed** (abort) if any lens has zero eligible non-author model or the
  writer pool is empty. Prefer distinct providers/families per lens; warn when a lens's two models
  share a family (weak decorrelation) — the family key is derived from the *model name*, not the
  provider or serving backend, so two checkpoints of one base model cannot look independent by
  being served differently. Startup resolves identities and probes structured-output support for
  every alias in the roster (writers, critics, and the orchestrator), validates per-lens roster
  health, and checks the config invariant `0 < min_ticks < hard_cap` (fail closed) so no generating
  rule can fire at or beyond the cap.
- **Degraded roster (D-degraded-roster):** an alias whose structured-output mode could not be probed
  is dropped for the attempt rather than aborting it, and `validate_roster_health` is re-run on what
  remains — so the run proceeds when the survivors can staff the game and fails closed, naming what
  the outage emptied, when they cannot. An alias is never *called* under a guessed mode; what changes
  is only whether one unreachable provider stops five healthy ones. The degradation cannot buy an
  acceptance it did not earn, because `roster_limited` is computed per round from the critics that
  are actually eligible: a lens thinned to one reaches `weak_met` and terminates
  `converged_unconfirmed`. An unreachable orchestrator clears the field to its documented
  `writers[0]` default rather than disabling rule 9 silently for the whole run. The drop is recorded
  per attempt in the `startup` event's `unreachable_aliases`, and deliberately stays out of
  `_run_fingerprint`, which keeps hashing the *configured* roster — otherwise a provider's recovery
  would read as changed inputs and trip `ResumeMismatch` at the moment the run could finally finish.
- **Failing critic sidelined (D-failing-critic-sidelined):** the run keeps a whole-run strike count
  per critic alias — a critique pass in which every review the alias attempted failed at the call
  layer is a strike, a completed review resets it — and at `review.critic_strike_limit` (default 2)
  removes the alias from every critic pool for the rest of the run, recording `critic_sidelined`.
  `validate_roster_health` gates it, so no lens is ever left unstaffable, and `_critic_roster`
  feeds both slate drawing and `lens_statuses`, so a thinned lens is `roster_limited` and cannot
  reach `accepted`. `LensResult.failure_class` (also on the `critique` event) is what the count
  reads; schema violations, unstaffed slots and account refusals do not count. The limit lives
  under `review`, not `budgets`, to stay out of `_run_fingerprint`.
- **Writer-pool depth (D-provider-retry, D-writer-rotation-pool):** the pool the next draft may come
  from is the whole `writers` list; the author of Rₙ is not excluded. Size it for **≥2 writers** so
  a failed response has a lateral move to the next pool member. A one-writer roster is legal and
  still runs, spending the full, spaced `writer_attempts` budget on that model.
- **Model call timing (D-model-call-timing):** `LLMClient` reports every HTTP attempt to a call
  sink, and `build_runtime` points the sink at the run's event log. Each attempt becomes a
  `model_call` event: `purpose` (`writer`, `critic:<lens>`, `claim_check`, `support_manifest`,
  `dispute`, `arbiter`, `orchestrator`), `alias`, `attempt`, `outcome` (`ok` or a failure class),
  `seconds`, token counts, and the serving `provider` when OpenRouter reports one. Records are per
  attempt, so a timeout that a retry recovered from is still visible. The graph sets `purpose`
  with the `llm.call_purpose` context manager around each call site, inside the pool thread for
  critique. Records hold no content, and a sink failure never fails the call.
- **Concurrency/limits:** bounded concurrency (a pass fans out over every critic slot — `review.depth`
  per lens — as one flat work list under `budgets.max_concurrency`, so raising the depth costs
  wall-clock and never instantaneous proxy load), per-call timeout + retry budget, token/context
  budgeting for the slow local model, backpressure so parallel lenses don't overload one
  proxy/model. The per-call timeout is `budgets.timeout_seconds`, overridable per role by
  `call_timeouts.writer_seconds` (the writer's draft call, every tool round) and
  `call_timeouts.critic_seconds` (the critique call, its repair turns, and claim checks); every
  other call keeps the default (D-role-call-timeouts).
- **Review depth (D-front-loaded-depth):** `review.depth` (default 2, per-lens overridable) is how
  many eligible non-author critics read each lens on **every** draft. Depth is a ceiling clamped by
  the fresh eligible pool, so it can never turn a `roster_limited` lens into an abort; every slot is
  a separate fresh context and re-checks author exclusion at the call.
- **Transient-failure posture (D-provider-retry):** every retry waits — exponential with jitter, bounded by
  `budgets.retry_backoff_seconds` / `retry_backoff_max_seconds`, and a provider's own `Retry-After`
  wins where it sends one. Failures whose status says the *request* is wrong (400/401/403/404/413/
  422) raise `PermanentCallError` immediately instead of consuming the budget. A 402 — the provider
  account cannot pay — raises `ProviderAccountError` immediately too, and the graph defers the run
  on it rather than failing a writer or a lens (D-credit-exhaustion-defers). A completion is never
  empty: an agentic loop that ends on a tool call gets exactly one further toolless round asking for
  the answer in whatever output format the call's own instructions require (operations under
  `revision.mode: ops`, prose otherwise — D-ops-revision), and raises if that is empty too, so no
  caller can mistake a stalled loop for a model that wrote nothing. A tool whose own budget is spent is withdrawn from subsequent rounds rather than
  offered for rounds it cannot serve. Every `ModelCallError` carries a `failure_class` — a stable
  token naming *how* the call failed, read from the exception type and status code and never from
  the provider's wording — and each failed writer attempt records it on `generate_failed` beside
  the free-text `reason` (D-writer-failure-class). Grouping by that token makes repeated failure
  modes countable without treating volatile provider prose as an interface. Two classes are the
  graph's own rather than `llm`'s: `empty_report` (the call succeeded and the model answered with
  whitespace) and, under `revision.mode: ops`, `malformed_ops` (the model answered, but with no
  operation the splice could apply — D-ops-revision); both move the attempt to the next pool
  member. The two capability
  probes (`probe_structured_output`, `probe_tool_calling`) require observed model behaviour before
  recording a capability verdict: malformed structured output may demote to the next mode, and a
  successful tool probe with no tool call marks the alias incapable. Every call exception, including
  `http_400`/`http_422`, leaves capability unknown because a broad status cannot identify which
  request field was rejected; the probe raises `ProbeIncomplete` instead of silently pinning the
  alias to a weaker mode or marking it tool-incapable for the rest of the process
  (D-probe-capability-evidence). `ra audition`/`ra audition-refine` let that `ConfigError` subtype
  propagate to their existing fail-closed exit, since each is about to spend on a measurement the
  probe result governs; `ra run`/`serve` now drop the unprobeable alias and re-validate the roster
  instead (D-degraded-roster), which keeps the "never call an alias under a guessed mode" half of
  this decision while no longer letting one alias abort a run five healthy models could staff.
  `ra doctor` remains distinct in kind:
  it spends nothing and is the tool reached for when the proxy is already misbehaving, so
  it catches `ProbeIncomplete` per alias, prints an `unreachable` marker distinct from a real mode and
  from a definite `NO`, keeps rendering the rest of the roster table and its warnings, and exits `2` —
  distinct from a clean pass and from the `1` a definite capability finding still produces.
- **Submission backpressure (RC-007):** concurrency bounds token *spend* but not how many runs may
  pile up, so submission is also bounded. `RunWorker.submit()` refuses with **HTTP 429** once the
  queue's waiting depth reaches `max_queue_depth`, and a fixed-window `submit_rate_max` /
  `submit_rate_window_seconds` limiter caps how fast one caller may open new runs — keyed by the
  caller's resolved identity (Cloudflare Access email first, then the Tailscale header, then the
  optional `auth.dev_identity`), the same identity the auth middleware enforces (D-identity-header). There is no
  shared global bucket: a request carrying no identity is refused by the middleware before it
  reaches submission at all. Both checks run **before** any run directory is written, so a refused
  submission costs no disk.
  `resume()` and boot-time `recover()` bypass both bounds: they replay work already owed and on disk.
- **Audit/privacy (concrete):** `runs/<id>/` holds sensitive seed material → least-privilege file
  perms (0700 dir), configurable retention (default: raw reports/critiques purged after N days;
  `OrchestratorView`/decisions retained longer), an explicit `purge <run_id>` command, and LiteLLM
  proxy request logging **disabled or content-scrubbed** for artifact text. The web server runs an
  automatic content-only sweep every `retention_sweep_interval_seconds` (RC-007), reclaiming the
  bulk of disk past `retention_days` without waiting for a manual `purge`; live runs are skipped and
  full-directory removal stays the explicit human escape hatch, keeping the decision record longer.
  **Container stdout is outside that tree** and has none of its protections, so what a failure may
  say there is bounded separately: a validation rejection logs closed-enum labels, structural
  references, counts and call-local keyed hashes only — never the rejected span or the source
  excerpt (D-repair-diagnostics, D-repair-diagnostic-keying). A `LensValidationError` message is
  content-free by construction but does reach stdout at WARNING when the repair budget is spent;
  that boundary is why the rejected span stays out of the message. The keyed hash distinguishes
  attempts within one repair loop without supporting guessed-text verification or correlation
  across calls.

## Round sequence (one tick)

```mermaid
sequenceDiagram
    autonumber
    participant C as Controller (deterministic)
    participant O as Orchestrator (blind LLM)
    participant K as Per-lens critics (review.depth each, all ≠ author)
    participant T as Triage (mechanical)
    participant G as Generator (next in writer rotation, may be the current author — D-writer-rotation-pool)
    participant S as Report store

    C->>K: critique Rₙ (question + lens ×3, ×review.depth critics per lens) — identical interface for normal & confirm critiques
    Note over K: fresh context per critic, blind to each other, author, and confirm-state
    K-->>T: Issue[] (closed schema, unknown field ⇒ lens fails)
    T-->>C: OrchestratorView (counts) + ControllerInput (ids)
    T-->>G: DefectList (fix-tasks) — held for next generate
    C->>O: OrchestratorView only
    O-->>C: recommendation (minor-polish judgment only)
    C->>C: ordered decision table (guardrails override the LLM)
    alt generate next artifact (rules 4,9,13,14)
        C->>G: generate Rₙ₊₁ from question + Rₙ + DefectList (author always differs from every lens critic)
        G-->>S: report Rₙ₊₁ (new hash ⇒ clean-record set resets)
    else re-critique SAME artifact (rules 2, 8 — no generation)
        C->>K: re-critique unreviewed/under-cleared lens up to its depth, by fresh eligible non-authors (decrements a finite budget)
    else terminal (rules 1,3,5,6,7,10,11,12,13)
        C->>S: emit terminal status + audit trail
    end
```
