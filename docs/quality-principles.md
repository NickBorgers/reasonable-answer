# Quality principles — the evidence register (D-quality-reviewer)

> **Status:** normative. This document is the register the `quality` CI reviewer audits
> pull requests against. The `invariant` reviewer asks whether code and spec moved
> *together*; the `quality` reviewer asks whether the position the spec now takes is still
> the position the published evidence supports. A change to a principle here without the
> procedure in [§4](#4-retiring-or-weakening-a-principle) is a graded violation. See
> [D-quality-reviewer](./decisions/D-quality-reviewer.md).

Evidence base last verified: 2026-07-28

That marker line is checked every cycle: the `quality` reviewer — an LLM following
`prompts/quality.md`, not a deterministic script — compares it to the current UTC date on every
review and, past twelve months, files the refresh issue described in
[§3](#3-refreshing-the-evidence-base). Its format is exactly
`Evidence base last verified: YYYY-MM-DD` — change the wording and the reviewer may fail to find it.

## 1. Why this register exists

This system's shape is not taste. Author exclusion, fresh-context critique, cross-family
rosters, mechanical severity floors, a deterministic controller, capped loops, and
fetched-text verification each track a specific empirical result (the [References
table](#5-references) below). The `invariant` reviewer cannot defend that grounding: a PR
that coherently updates code, spec, *and* its decision entry passes its row 12 by
construction — even if the new position stands on ground the literature has refuted. This
register gives that drift a reviewable surface, and the [refresh
procedure](#3-refreshing-the-evidence-base) gives the literature itself one.

## 2. The principles

A principle row is in play when a diff touches its surface. `QP<n>` ids are citable in
review findings the way `D-<slug>` ids are.

| # | Principle | Surface | Evidence |
|---|-----------|---------|----------|
| QP1 | **No LLM ordinal score enters a control decision.** Continue/stop/accept/merge decisions are deterministic functions of bounded categorical facts; severities are mechanical floors, clamped up only. | `controller.py` (including `select_shipped_index`, which picks the shipped draft under either `review.selection` rule from bounded categorical counts alone — no LLM ranks the rounds, and `latest_unblocked` narrows what the choice reads rather than adding a judgement to it, D-latest-unblocked-selection), `triage.py`, `taxonomy.py` (the `conceptual_conflation` major floor is a mechanical clamp-up-only floor — D-conceptual-conflation; `triage.mechanical_bibliography_issues` mints referential-integrity facts about the bibliography — marker/entry agreement, decided by string comparison over the report's own text — **at** their category floors, so the clamp stays a no-op on them — D-bibliography-integrity; a bibliography the body never cites is one `uncited_claim` minted at its `major` floor from the same string facts — D-uncited-bibliography), `schemas.py::OrchestratorView`; CI: `aggregate.mjs`, the judge stage | Grove et al. 2000 |
| QP2 | **Second witnesses are cross-family.** Agreement adds information only to the extent errors are decorrelated; a same-family model added as an extra witness adds correlated errors, not independence — and even cross-family agreement is partial evidence, never proof. | `config/roster.yaml`; `roles.py::critic_slate` selects at most one model per family and `roles.py::lens_statuses` counts clean families; `config.py::validate_roster_health` warns when a pool cannot supply two families, and re-runs on the reduced roster when `graph.py::_degrade_roster` drops an unprobeable alias or `graph.py::_record_strikes` sidelines a repeatedly failing critic, so either path can only ever *shrink* the eligible family set and never substitute a same-family witness for a missing one (D-degraded-roster, D-failing-critic-sidelined) | Kim et al. 2025; Li et al. 2025; Verga et al. 2024 |
| QP3 | **The CI panel itself stays family-diverse, and names what it runs.** Reviewer roles split across at least two agent families, and a role sits cross-family from the role it primarily deconflicts with. Every role pins its model: `agent:` fixes only the family, so an unpinned role follows a vendor default and the panel's composition stops being a reviewable property of this repository. | `agent:` and `model:` inputs in `review-pipeline.yml`, the `agent_model()` maps in `resolve-issue.yml` and `review-fixer.yml`; enforced by `tests/test_ci_model_pins.py` | Kim et al. 2025; Verga et al. 2024 |
| QP4 | **Author exclusion is evidence, not preference.** Models reliably fail to correct their own output and measurably favor it; the same claim relabeled as external input is corrected at far higher rates. A decision record cannot repeal a measurement. | `roles.py`, `config.py`; `graph.py::_record_support` and `support.py` produce a same-author provenance record that is explicitly not an independent witness and cannot enter review or control; `graph.py::_adjudicate` excludes the disputing writer from arbitration and uses the prior draft's `defect_citation_scope`, so the writer's revision cannot supply its own adjudication evidence (D-dispute-evidence-prior-draft); `roles.py::writer_pool` and `next_writer` apply the exclusion to **review only** — a writer may revise its own draft from the critics' defect list, which is external feedback produced by models the exclusion still bars from reviewing it (D-writer-rotation-pool; see the application paragraph below); spec: [isolation.md](./isolation.md) | Huang et al. 2024; Panickssery et al. 2024; Chen, Su & Chiang 2026; Tyen et al. 2024; Kamoi et al. 2024 |
| QP5 | **No critique or report prose crosses contexts as instruction.** Review happens in fresh, blind contexts; critic→writer traffic is bounded structural data; the blind orchestrator sees integers and enums. CI reviewers never read each other's findings. | `prompts.py` (including marker-scrubbed `DATA_FENCE`/`DATA_END` interpolations in every direction under D-fence-scrub-all-directions, the untrusted-data fences around writer-read pages, and the separate support pass), `evidence.py` (the writer's evidence reader hands the writer page passages located verbatim in the body plus closed-vocabulary labels, never reader-authored prose — D-writer-evidence-card), `llm.py::structured` (schema-repair feedback is validator-attributed, fenced and marker-scrubbed; rejected input and model-authored extra-key locations are excluded — D-validator-error-hygiene), `triage.py`, `schemas.py` (patch-scoped revision under `revision.mode`/D-scoped-revision and D-claim-scoped-patch narrows the *edit* to named paragraphs and restatements of a fixed claim, not the traffic — critic→writer input stays bounded structural data and the review/context boundary is unchanged), `ops.py` (under `revision.mode: ops` the writer returns operations on the `[S<n>.P<m>]` labels critics already read and a mechanical splice builds the next artifact; the handoff gains only those labels and a task ordinal, and critics read the spliced Markdown in the unchanged rendering — D-ops-revision; the committed production roster selects this mode while the code default remains `patch` — D-ops-revision-rollout); `graph.py::_triage` carries only the prior draft's bounded URL set in `defect_citation_scope` for later adjudication, never that draft's prose (D-dispute-evidence-prior-draft); CI: independent reviewer jobs | Song 2026; Sharma et al. 2023 |
| QP6 | **Refinement, not debate.** Models never argue in a shared transcript; the cycle is generate → independent critique → mechanical triage → regenerate. Visible peer judgments collapse independence. | `graph.py`, `prompts.py`; CI: panel-then-deterministic-judge topology | Smit et al. 2024; Lorenz et al. 2011 |
| QP7 | **Every loop is capped, and the cap is honored at every entry point.** More iterations do not monotonically improve output; refinement loops adapt to their evaluator. | `controller.py`, `config.py::Budgets` (the rule-13 rewrite valve is a new loop, bounded by `Budgets.rewrite_cap` and unreachable at/beyond the hard cap — D-scoped-revision), `config.py::RevisionConfig.repair` (the census-gated repair turn spends at most `repair_cap` extra writer calls per generation and re-measures rather than looping to a clean verdict — D-census-gated-repair), and `config.py::CallTimeouts` plus the writer, critique, repair, and claim-check call sites in `graph.py`, `critique.py`, and `claimcheck.py` (per-role call-attempt bounds remain inside the capped retry and writer-attempt loops — D-role-call-timeouts); recovery spends **two** capped budgets, not one — `max_resume_attempts` bounds a run failing on its own inputs, and `max_deferred_attempts` bounds both startup deployment refusals (D-deferred-not-abandoned) and mid-run provider-account refusals (D-credit-exhaustion-defers), counted by `registry.consecutive_deferrals` and terminating in the same `abandoned` event; a deferral is cheap, which is an argument for a generous cap and not for an absent one, since an uncapped deferral loop would accumulate runs that never reach a terminal state for anyone to notice; CI: `MAX_CYCLES`, the dispute budget, agent timeouts, the bounded reviewer retry (D-reviewer-retry-transient), and the inherited-verdict classifier that preserves a cycle only for a verified no-new-content case: either a whole-range, tree-identical base resync or an unchanged head equal to its verified review anchor (D-inherit-whole-range, D-inherit-reviewed-anchor; the resync recreation registers the same regional merge driver the fixer's sync uses, so a driver-resolved resync still recreates identically when independently added decision sections and clean shared-region edits are recombined — D-decisions-merge-driver, D-decisions-merge-regions, both retired by D-decision-per-file, which removed the collision they resolved rather than resolving it, so this recreation path is now the plain deterministic `git` merge with no driver in it) | Huang et al. 2024; RG-001/RH-001 lineage in [decisions.md](./decisions.md) |
| QP8 | **Verdicts come from deterministic aggregation of structured findings, never an LLM grading prose.** Expert reviewer agreement is low even among humans; the remedy is structure and mechanical aggregation, not a smarter holistic judge. | `controller.py`, the blind orchestrator; `audition.py` (`judge` computes `fit`/`unfit` from aggregated `Metrics` against `AuditionThresholds`; `CacheEntry.matches`/`rubric_hash` decide which stored `Metrics` a verdict may be read from; measuring paths include `structured_output_mode` in that identity, while the no-spend `cached_judgements`/`enforce_fitness` startup gate deliberately reads across mode drift and reports it separately — D-audition-rubric-identity, D-audition-probe-parity); CI: the judge and the deterministic whole-range/tree-identity gate controlling whether its prior verdict may be inherited, both run from `main` (D-inherit-whole-range; the gate's `docs/decisions.md` recreation stays deterministic under the trusted regional merge driver, which uses `git merge-file` for shared regions and decides only the ordering of independently added decision sections — D-decisions-merge-driver, D-decisions-merge-regions, both retired by D-decision-per-file, which removed the collision they resolved rather than resolving it, so this recreation path is now the plain deterministic `git` merge with no driver in it) | Grove et al. 2000; Beygelzimer et al. 2021; Verga et al. 2024 |
| QP9 | **Empirical claims in `docs/` carry citations that support them as stated.** A claim strengthened beyond its source, or left standing after its citation is removed, is drift. | every `docs/*.md`; the [References table](#5-references) | the register itself |
| QP10 | **Verification means fetched text, never parametric memory.** A model's recollection of a source is testimony from the component whose reliability is in question. For dispute adjudication, fetched text counts only when its URL was cited by the draft the finding was raised against, not merely added by the disputing writer's revision. A fetched body may be recorded as body-backed coverage while its text is withheld from one critic context for efficacy; that state must be explicit, must not be presented as a failed fetch or registry-only corroboration, and cannot support a `misrepresented_source` judgement in that context; nor can a blocked, unreadable, withheld, registry-only or non-article body support any finding about what a page contains. What fetched text establishes for `misrepresented_source` is direction and scope — whether the page asserts the proposition in the direction it is cited for, about the population, product, category, system boundary, dose or wavelength band and period the claim is about — not whether the page contains the words. Retrieval bounds must be anti-pathological rather than spend caps and must refuse explicitly instead of silently truncating evidence into apparent absence. | `dispute.py` mechanical adjudication and `graph.py::_triage`/`_adjudicate`, where `defect_citation_scope` pins citation membership to the prior draft (D-dispute-evidence-prior-draft); `reading.SourceReader` and `support.check`, and `evidence.EvidenceReader`, through which a writer's read shows passages located verbatim in the page's whole retained body rather than its first `read_max_chars` — falling back to that opening, counted, rather than presenting a failed reading as evidence (D-writer-evidence-card); `search.verify_sources`, `search.read_sources`, `search.support_manifest`, `search.BraveSearch`/`search.MAX_RESPONSE_BYTES`, and the opt-in `sources.*` reader tiers that widen what counts as fetched text (`config.SourcesConfig`, `fetch.SourceFetcher`, `graph._pdf_reading_enabled`, and the paid `resolve.extraction` renderer tier — `ResolutionTier.EXTRACTION` — whose markdown is the cited URL's own body and so carries no `body_source_url`, and which reads that page under its provider's default browser identity — a desktop Chrome arriving from Google — rather than `fetch.USER_AGENT`, with `proxy` still pinned to `basic` and the request carrying no `headers` field; the identity and what it buys are measured in the [2026-10-29 rendering-tier identity record](./renderer-identity-record-2026-10-29.md) (D-renderer-identity)); `prompts._CATEGORY_MEANING[MISREPRESENTED_SOURCE]`, `taxonomy.LENS_BRIEF[Lens.EVIDENCE]` and the closing rules of `prompts.fetched_sources_block`, which state the direction and scope questions, their exclusions, and that an unread body licenses no content finding (D-source-fidelity-direction-and-scope); `prompts.fetched_sources_block` distinguishes shown bodies from `FETCHED, TEXT WITHHELD`, and shows a body as claim-anchored excerpts chosen by `excerpt.select` from the body retained under `search.fetch_body_max_chars` — the part of the page the claim would be in, never merely its first N characters, which silently truncated evidence into apparent absence (D-claim-anchored-excerpts); `claimcheck`, which checks each citing sentence against its page in its own context and mints `misrepresented_source` only from a verdict anchored to a verbatim page span, with absence a finding only on a page shown whole — which, for a page longer than one context, means every retained character read chunk by chunk with each chunk answered `absent`, never a cut body and never an excerpt, and a cap, a failed chunk or an unreadable one leaves it partial and silent (D-claim-level-verification, D-whole-page-claim-check) — and mints no content finding from a page it could not read: a sentence whose every cited page is an anchored non-body — an `unreadable` verdict carrying a verbatim page span the pipeline found in the text shown, or a fetch outcome observed to be paywalled, blocked, metadata-only or an unreadable content type — blocked including a page served with a 200 that `fetch.access_wall` recognises as a bot challenge, access-denied or login wall on either the direct or the rendering rung (D-access-wall-detection) — gets only an `uncited_claim` that asks for a readable copy, a statement about the fetched response's observable form and not about what the work says, built from entry numbers and carrying no page text, span or checker rationale, so an unread page is neither evidence about the claim nor an instruction to the writer, and an unanchored `unreadable` mints nothing (D-unreadable-citation-finding, D-anchored-unreadable); the `quality` prompt's own fetch rule; and `fetch.coverage`, which records retrieval coverage independently of how much body text fits in one evidence context and treats deeper markers as annotations relative to the entry depth, anchored at the shallowest non-heading marker (D-observed-source-coverage, D-unbounded-evidence, D-bibliography-entry-nesting, D-brave-egress-hardening) | D-writer-disputes, D-dispute-evidence-prior-draft, D-retrieval-opt-in/D-source-verification, D-writer-source-reads, D-paid-tier-page, D-observed-source-coverage, D-unbounded-evidence, D-bibliography-entry-nesting, D-brave-egress-hardening, D-whole-page-claim-check, D-access-wall-detection, D-renderer-identity in [decisions.md](./decisions.md) |
| QP11 | **Evidence-base freshness is checked mechanically and is never blocking.** See the marker line above and [§3](#3-refreshing-the-evidence-base). | this file | — |
| QP12 | **Principles-as-spec drift is blocking, in both directions.** Behavior governed by QP1–QP10 changing without this file and the decision registry (a new `docs/decisions/D-<slug>.md`) moving too — or a principle here weakening with no new fetchable evidence in the diff — is the `quality` reviewer's row-12 analogue. See [§4](#4-retiring-or-weakening-a-principle). | this file + every surface above | — |

**Application — per-identity evidence-reader breaker
(D-per-identity-reader-breaker).** On QP10's `evidence.EvidenceReader` surface, the
consecutive-failure breaker is scoped per resolved reader identity, while `max_calls` remains a
run-wide ceiling shared by all identities.

**Application — a writer may revise its own draft; it still never reviews it
(D-writer-rotation-pool).** A narrowing of QP4's *surface*, recorded under
[§4](#4-retiring-or-weakening-a-principle): writer-side author exclusion is withdrawn, critic-side
exclusion is not. QP4's measurements stand — a model evaluating its own output favours it
(Panickssery et al. 2024), and a model correcting its own output with no outside signal degrades
it (Huang et al. 2024). The withdrawn rule — the writer of draft *n* may not write draft *n+1* —
was listed on `roles.py`'s surface but rests on neither measurement, because the writer here never
evaluates and never corrects unaided: it revises from a `{locus, category, severity}` task list
that critics the author never includes produced in fresh contexts (QP5).

* **Tyen et al. 2024** is the evidence added for this change, and it measures that split directly.
  Poor self-correction "stems from LLMs' inability to find logical mistakes, rather than their
  ability to correct a known mistake"; in the backtracking experiment the same model that made
  the errors (PaLM 2 Unicorn correcting its own traces), fed the mistake location from outside,
  corrects them, which "boosts downstream task performance across our 5 reasoning tasks,
  indicating that LLMs' correction abilities are robust". Finding and locating is
  the step QP4 keeps with excluded critics; correcting a located mistake is the step the writer
  does, and the paper's result is that a model does that step well on its own output. Limit: the
  tasks are reasoning benchmarks with ground-truth mistake locations, not prose reports located by
  an LLM critic, so the result transfers its structure and not a number.
* **Kamoi et al. 2024** bounds the feedback side: self-correction "works well in tasks that can use
  reliable external feedback" and is undemonstrated "with feedback from prompted LLMs" outside
  tasks suited to it. That bound applies to this loop's critic feedback whoever the reviser is; it
  does not argue for the withdrawn rule and this decision does not change it. The loop's efficacy
  stays a measured property (critic audition gates, production convergence), not a literature claim.
* **Chen, Su & Chiang 2026** moves a claim between chat-template roles and bears on where a claim
  sits in a context, not on who generated the draft; it is not claimed here (see the
  D-repair-turn-context note below).

Neither source compares a model revising its own draft against a different model revising it from
the same list, so the previous author is *eligible*, not preferred: rotation stays wherever a second
writer is up. Two things are easy to conflate here. A writer *authoring again* is normal: with the
shipped three-writer roster every model writes every third draft, revising a draft one of the other
two wrote. A writer *revising its own immediately preceding draft* — the case the withdrawn rule
forbade — happens only on a one-writer roster, or when the retry walk wraps back to the last
author after every other writer failed its attempt; with two or more writers up, the next draft
otherwise always goes to a different model than the one that wrote the last. What the pipeline
keeps is everything
the evidence bears on — external, locus-anchored, bounded structural feedback
from models that never wrote the draft; no self-adjudication (D-dispute-evidence-prior-draft); no
self-attested clean record. What it gives up is a rule that, on a one-writer roster, had become the
reason runs died.

**Application — same-family checkpoint update (D-claude-opus-5-5-pin).** The invariant reviewer and
the Claude branches of the issue-author and fixer maps now pin `claude-opus-5-5`. This changes the
named checkpoint while preserving QP3's panel composition: those surfaces remain Claude-family,
and the three Codex reviewer roles are unchanged. At the time of that decision, the test reviewer
remained on `claude-sonnet-5`; D-claude-sonnet-5-5-pin records its later repin. The existing
executable checks continue to require explicit pins and the intended family split.

**Application — same-family checkpoint update (D-claude-sonnet-5-5-pin).** The test reviewer now
pins `claude-sonnet-5-5`. This changes the named checkpoint while preserving QP3's panel
composition: the reviewer's `agent: claude` assignment and every other assignment are unchanged.
The existing executable checks continue to require explicit pins and the intended family split.

**Application — bounded claim-check failures
(D-claim-check-inconclusive-verdicts).** `claimcheck.check` and
`config.ClaimCheckConfig.max_consecutive_failures` apply QP7 at the per-critic checker entry point:
after a bounded number of consecutive calls end unchecked, the remaining pairs are recorded
`aborted` without calls. A checked verdict resets the streak; a cache hit is not a call and changes
the streak neither way. This is a call bound inside the existing critique slot, not a controller
budget or a new refinement loop.

**Application — explicit partial evidence and settled suppression
(D-claim-check-inconclusive-verdicts).** `fetch.FetchedSource.truncated`, `resolve.SourceResolver`,
`textconv.pdf_to_markdown_bounded`, `excerpt.select`, and `claimcheck` apply QP10 by preserving
whether a fetched body was cut through every retrieval tier. A checker verdict suppresses the
critic's own `misrepresented_source` finding only when it is supported, contradicted, or absent
from a page shown whole. Unreadable and partial-page absence verdicts suppress nothing, so a
retrieval bound cannot turn an unobserved suffix into evidence of absence.

**Application — absence is a reading of every retained character (D-whole-page-claim-check).**
`claimcheck` checks a page longer than `claim_check.page_max_chars` chunk by chunk
(`excerpt.chunk_bounds`), and `absent` settles only when every chunk of an uncut body was examined
and answered `absent`. A failed, skipped or capped chunk, an unreadable chunk among absent ones, and
a body cut before its end each leave the absence partial, so absence is never a reading of an
excerpt. The caps (`max_chunks_per_pair`, `max_chunk_calls`) are anti-pathological and refuse
explicitly. Implementation, `docs/convergence.md`, `docs/architecture.md` and this register move together
(QP12).

**Application — addressed blockers in finalize comments (D-addressed-blockers-visible).** Addressed
and unaddressed blocker ids are derived mechanically from the same structured reviewer and fixer
artifacts under QP8. The added verdict field changes how the finalize comment classifies findings for
display, not the GO/NO-GO boundary; no LLM prose or ordinal judgment enters either classification.

**Application — a `pipeline_error` names its cause (D-pipeline-error-names-its-cause).** The reviewer
guards' refusal reasons are carried to the judge and rendered into the verdict's `reasons[]`. They are
*output only*: no branch reads them, the GO/NO-GO boundary, the category and the fail-closed direction
are unchanged, and the aggregation QP8 governs is untouched. The strings are composed from the guard's
own API reads — a check conclusion, a head SHA, a repo name, an author association — never from PR
prose, so nothing a pull request writes reaches a verdict through this path.

**Application — resumed-agent stall bounds (D-resume-stall-guard).** The resumed fixer remains under
the unchanged outer agent timeout, while a 3-minute first-output deadline and a 10-minute
between-output deadline add earlier bounds for silent attempts. Both idle deadlines route to the
cold fixer rather than opening another resume loop, and the session quarantine prevents repeated
attempts for the same recorded session. Together these preserve QP7's capped-loop requirement at
the author-resume entry point without shortening the total budget of an active attempt.

**Application — reviewer validation wait (D-validation-wait-budget).** The reviewer guard's inner
wait is capped at 40 polls with 15-second intervals, sleeps only between polls so every interval is
observed by a later check, and remains inside the guard job's 15-minute outer timeout. The inner cap,
outer timeout, and terminal poll ordering are one QP7-governed bounded loop: changing any of them
requires re-checking the others rather than treating the constants independently.

**Application — transient reviewer retry (D-reviewer-retry-transient).** The read-only reviewer is
the only caller that opts into two attempts; every other caller retains the one-attempt default. A
retry is allowed only when the first attempt fails within the 600-second fast-failure window, and
any session mount disables it, covering every resume and every invocation that carries session state
out of the container. The retry delay and a full 30-minute second attempt remain bounded by the
reviewer job's 45-minute outer timeout. These attempt, eligibility, elapsed-time, and job bounds are
one QP7-governed loop and must be re-checked together when any of them changes.

**Application — base-moved resync (D-base-moved-resync; inert since D-decision-per-file).**
`sync-open-prs.yml` added a call site for the `docs/decisions.md` merge driver outside any review
cycle. The driver is retired — one file per decision means there is no shared insertion point left
to resolve — so the workflow now finds nothing to push on any PR. The bounds below still describe
its loop, which still runs: two QP7-governed bounds hold it:
its wait for an in-flight review run is capped by a single deadline shared across the whole loop, not
one per PR, and the merge it pushes is authored as `AGENT_COMMIT_EMAIL` so `MAX_CYCLES` is not
silently reset by a machine merge that answered no blockers. The gate it feeds is unchanged — the
merge is deterministic git content on both sides of D-inherit-whole-range's tree-identity test, so
QP8's "never an LLM grading prose" holds at the new entry point too.

**Application — deferring that resync (D-resync-defers-to-finalize).** The same workflow now waits
on a second question — a recorded cycle whose verdict anchor is not published yet — and QP7 governs
the new wait exactly as it governs the first: both share the one 10-minute loop deadline, and the
anchor wait carries a second bound the other does not need, the 30-minute age of the cycle record,
because a run cancelled between the two writes would otherwise be waited on forever. The three
constants (loop deadline, poll interval, record grace) are one bounded loop: changing any of them
means re-checking the others rather than treating them independently. QP8 is untouched — the
decision reads two commit statuses and a timestamp, and pushes strictly fewer merges than before.

**Application — non-judgement outcomes (D-nonjudgement-outcomes).** QP7's cap only means something
if what it counts is what it bounds. The counter was billing runs that consume nothing it bounds — an
inherited verdict, and a run whose every reviewer guard refused — so PRs reached `cycle_capped`
without the review → fix → push → review loop having turned twice. Holding the count on an inherited
run does not widen the bound: the reviewers, `record-cycle` and `fix` are all gated off that path, so
it cannot advance the loop it would be billed for, and it cannot repeat without a push from outside
the pipeline. The gate that decides all this stays deterministic under QP8: git plumbing, bounded
commit-status fields, and now a third status state (`error`) that marks an outcome no panel judged.

**Application — the inherit anchor (D-inherit-reviewed-anchor).** That same gate was measuring from
the wrong commit: `review/cycle` lands on the fixer's push, so the range walk and the tree
recreation compared a head with itself and inherited unconditionally. Anchoring both on
`review/verdict-anchor` — one status whose state is the verdict and whose description is the commit
that verdict is about — keeps QP8's determinism (still git plumbing and commit statuses, still no
model) while restoring what QP7 depends on for the cap to mean anything: a cycle is preserved only
when the verified anchor equals the unchanged head or the whole range is a tree-identical base resync,
and a fixer push that added something is read rather than re-stamped. Keeping both facts in one status
also prevents concurrent finalizers from manufacturing a verdict/anchor pair no run published
(D-atomic-verdict-anchor).

**Application — answer obligations (D-answer-obligations).** `incomplete_answer` is structured
completeness output with a mechanical `major` floor under QP1. Its writer and critic prompt
obligations change what each isolated role must assess, not what crosses contexts, so QP5's traffic
boundary is unchanged. The audition measures the added category through its existing structured
metrics, deterministic verdict, and rubric-identity invalidation under QP8; no LLM grades prose into
a control decision.

**Application — decisive quantities (D-decisive-quantities).** The widened logic and completeness
briefs change what isolated writers and critics assess, not what crosses contexts: report and
question text remain fenced as untrusted data and critique traffic remains bounded structural data
under QP5. The roles still refine through independent critique and regeneration under QP6. Existing
categories retain their mechanical floors under QP1, and audition verdicts remain deterministic
aggregations of structured metrics under QP8. The prompt-path tests establish the presence and
narrowing of each instruction, not behavioral detection or false-positive rates; changing the
prompt hash invalidates cached audition evidence so those questions must be measured again.

**Application — the in-call repair turn (D-repair-turn-context).** Handing a critic back the field
value it just submitted puts its own earlier output into its own context, which the drift table in
[isolation.md](./isolation.md) names as a **primary** vector and which QP4 is otherwise the strongest
argument against. Three things bound it, and the register's own evidence is what shapes the design:

* QP4 rests on Huang et al. 2024, whose result is that self-correction degrades **without external
  feedback**. A deterministic validator naming a field, a locus and a violated constraint is
  external feedback, so that citation does not settle this case either way.
* **Gou et al. 2023 (CRITIC)** is the new evidence this exception rests on, added to the References
  table under §4. It is the positive half of the same boundary: a verify → correct → verify loop in
  which a model revises its own output *against external tool feedback* consistently improves it,
  and the paper's own conclusion is "the crucial importance of external feedback". That is the shape
  implemented here — a mechanical validator's verdict, the rejected field, and a bounded correction.
  Its limit is stated rather than hidden: it evaluates factuality, program synthesis and toxicity,
  not schema or field-level repair, so it establishes the enabling condition and not this
  application.
* Panickssery et al. 2024 self-preference is bounded by the channel rather than by the prompt: the
  validator's verdict is mechanical, the critic has no way to overrule it, and the output remains a
  closed schema that still fails the lens closed once the budget is gone.

**What Chen, Su & Chiang 2026 does *not* support here.** An earlier draft of this note claimed that
study backed attributing the rejected value to the validator rather than to the critic. It does not.
It moves a byte-identical erroneous claim between actual chat-template **roles** — assistant thought,
user, tool, system memory — with the best role varying by domain. The repair turn keeps the value in
a user turn and changes only prose attribution, so the 23–93 point result is not inherited and is not
claimed. The attribution wording stands as a design choice with a plain rationale — at that point the
text *is* a candidate a check rejected — and carries no evidentiary weight.

QP5's traffic boundary is untouched — nothing new crosses to a *generator*, and the returned value
is the critic's own bounded field travelling back to the same call. QP6 is untouched: there is no
peer, no transcript and no debate. The claim being made is narrow and should stay narrow — that a
bounded same-task repair exception is warranted, not that relabeling restores independence.

**Application — measured completeness eligibility (D-completeness-pool-noise).** Removing an
auditioned-unfit critic from one lens leaves completeness with Google and Zhipu witnesses. That is
still cross-family under QP2 and can supply the two clean families required for strong acceptance,
but it is the minimum compliant pool and has no spare critic after a failed depth-2 review. The
fit-first order applies QP8's deterministic audition verdict to roster position; it does not treat
an LLM's prose assessment as a control decision.

**Application — critic retirement and ordering (D-minimax-retirement).** Removing a critic graded
unfit on both of its lenses left logic with Mistral and Zhipu witnesses and evidence with Zhipu and
Google witnesses, preserving QP2 family diversity. Author exclusion thinned logic to one eligible
critic when `mistral-large-3` authored the report, so that lens could not supply the two clean families
required for strong acceptance on those rounds (closed by D-logic-third-family, below). Fit-first
ordering applies QP8's deterministic
audition verdicts and measured sensitivity to roster position; no LLM prose grades the roster.

**Application — a roster-reused family closes a roster_limited gap
(D-logic-third-family).** `gemma4` joins the logic pool as a measured `fit` (0.00 invented per
control, 1.00 obvious sensitivity), fixing the gap D-minimax-retirement's ordering note left open:
author exclusion previously thinned logic to one eligible family whenever `mistral-large-3`
authored. QP8 governs the addition itself — `gemma4` was auditioned against the shipped fixture
corpus alongside two candidates that graded `unfit`, and no LLM prose entered the verdict. The
addition grows logic from two families to three and restores QP2's two eligible cross-family
witnesses after Mistral authors. Because `gemma4` already reviews evidence and completeness, it
does not add a new roster-wide family; that separate portfolio-concentration trade-off is stated in
the decision record.

**Application — writer failure classes (D-writer-failure-class).** Recording a `failure_class` on
each failed attempt makes repeated failure modes countable without interpreting provider prose.
The token is derived from an exception type and status code, so no LLM assessment enters it, and it
reaches the audit trail rather than any control decision under QP1.

**Application — probe capability evidence (D-probe-capability-evidence).** `structured_output_mode`
is a term in the audition cache identity under QP8's `CacheEntry.matches`/`rubric_hash` rule
(D-audition-probe-parity), so what `probe_structured_output` reports as an alias's mode is itself
part of a verdict's deterministic identity. Reading any call failure — whether a transient 429 or a
permanent 400 whose broad status does not identify the rejected field — as capability evidence would
let an unobserved cause choose which regime a cached verdict is keyed to. That is exactly the kind of
non-mechanical noise QP8 exists to keep out of aggregation. Capability verdicts now require observed
model behaviour; an unresolved call raises instead of asserting a mode it never actually measured.

**Application — writer source reads (D-writer-source-reads,
D-support-normalized-text).** Writer-read page bodies are production evidence, not critique: QP5
requires them to enter the writer context as fenced untrusted data, and no page instruction or
support-manifest prose crosses into a critic or later writer. The separate manifest call is made by
the report's author, so under QP4 it is a provenance assertion rather than an independent witness;
its entries and deterministic verdicts remain audit-only and cannot affect acceptance. Under QP10,
`supported` requires a non-empty normalized claim in the report and a non-empty normalized span in
the fetched body of the cited URL; parametric recollection and empty-string containment establish
nothing. D-writer-rereads-cited-sources lets a reviser open the pages the draft it revises cites; under
QP5 those bodies take the same fence, and the seed is the draft's own untrusted text rather than another
context's retrieval, so no critic output and no other writer's reads cross over.
D-failed-attempt-search-carry adds one generation-scoped exception for search-result metadata: an
unfinished writer attempt may hand the next attempt capped title, URL, snippet and date records,
fenced as untrusted data. It hands over no query, draft, read body, reasoning, failure reason or
critic output, and nothing crosses a round. This narrows the former per-call fresh-context boundary
to preserve external observations the run already paid for. ReAct shows that interleaving a model's
reasoning with external search observations can improve evidence-grounded question answering; it
does not study failed attempts, cross-model handoff or this isolation boundary, so it supports only
the usefulness of retaining tool observations, not the safety or efficacy of this exact carry.
D-read-before-citing keeps all three: its mechanical `uncited_claim` (QP1) is minted at its `major`
floor from a URL-to-outcome read log, not from a model's score; the finding text carries only an entry
label, address, outcome name and fixed instruction, so no page text or model prose crosses contexts (QP5);
and a citation counts as read only when a fetch returned full text, never on a writer's say-so (QP10).
D-no-shrink-discharge applies the same three principles across consecutive drafts: its mechanical
`uncited_claim` is minted at the category's `major` floor (QP1); the writer receives only bounded
entry labels and addresses, the new sentence's own span, and fixed instruction rather than prior-draft
or page prose (QP5); and only a newly cited page with an observed full-text read can discharge a
surviving claim by re-sourcing it (QP10).
D-no-address-citation-finding applies them to citations that provide no fetchable address: its
mechanical `uncited_claim` is minted at the category's `major` floor and enters the deterministic
`fewest_defects` tally (QP1); the writer receives bounded entry labels, the current report sentence's
bounded span, and fixed rationale and instruction, never fetched page text or critic prose (QP5); and
an entry with no `http://` or `https://` URL establishes no fetched evidence for its claim (QP10).
D-no-draft-history applies them to the report's own text: its detector is a fixed phrase list and its
blocking finding enters the deterministic tally and `latest_unblocked` selection (QP1); the writer
receives the report's own bounded sentence and fixed wording, and the repair turn only a count (QP5).
D-absence-claim-check applies them to claims that evidence is missing: its detector is a fixed phrase
list and its backing test a deterministic word overlap with the queries the drafting call ran, and its
`uncited_claim` is minted at the category's `major` floor (QP1); the writer receives the report's own
bounded sentence and fixed wording, never query text or critic prose (QP5). It does not touch QP10:
backing is procedural — evidence that a search ran, not the writer's say-so and not a refused query —
and is never treated as verification that the absence is true. No fetched text is read, and an
absence claim that passes, or is left unchecked once the query budget is spent, has exactly the
unverified status every absence claim had before.
D-writer-must-read applies the same boundary before accepting a draft. Its unread predicate and
retry/accept routing use only the deterministic read outcome and run read log (QP1); the retry adds
only a fixed nudge to a fresh writer call and carries neither the rejected draft nor another model's
prose into that context (QP5). Retry and rotation spend the existing `writer_attempts` walk rather
than creating an uncapped loop (QP7), and only an observed `full_text` outcome satisfies the
per-call read test (QP10).
D-no-unread-source-drop extends both. Its drop test and its net-loss finding are set operations over
the report's own citations and the run read log, and the blocking finding enters the deterministic
tally and `latest_unblocked` selection (QP1); the retry adds only a fixed nudge, and the finding carries
two counts, a floor and fixed wording, never page text, critic prose or earlier-draft text (QP5); and a
source counts toward either rule only when a fetch returned full text and the claim check has not
refuted it, so a fabricated, unreadable or refuted citation is never protected (QP10).

## 3. Refreshing the evidence base

The literature moves; this register must not silently rot. There is deliberately **no
scheduled job**: the `quality` reviewer is the scheduler. When the marker line above is
older than twelve months, every quality-selected PR receives one `non_blocking_notes[]`
entry and one `followup_issues[]` entry titled exactly:

> **Refresh the quality-principles evidence base**

with a body directing the assignee here. Staleness is the repository's debt, not any PR's
defect — the nag never blocks, and if nobody refreshes, enforcement simply continues
against the last-verified base with the nag persisting. Degradation is honest, not silent.

The refresh itself is a normal PR (a human, or the issue-resolution agent picking up the
filed issue) that:

1. fetches every URL in the [References table](#5-references) and confirms the paper still
   says what its row claims — a fetch that fails is a fetch that failed, not a retraction;
2. searches for *superseding* work on each row's specific claim — this is the one place
   broader literature search belongs, inside a reviewed PR rather than inside a per-PR
   review;
3. updates rows, citations, and any principle whose strength the new evidence changes
   (via [§4](#4-retiring-or-weakening-a-principle) if weakening);
4. bumps the marker date.

That PR goes through the full review panel — including the `quality` reviewer, which
fetch-verifies the changed claims like any others (QP9/QP10). A refresh agent's parametric
memory never becomes authority: only what survives fetch-verification lands.

## 4. Retiring or weakening a principle

No row here is immortal — the register loses its meaning the moment it cannot lose an
argument to better evidence. A PR may weaken or retire a principle by:

1. updating the row in this file and recording the change in a `docs/decisions/D-<slug>.md`
   entry, **and**
2. citing new evidence **fetchable from a URL in the diff**, whose fetched text actually
   supports the change.

"The field has moved on," uncited, is the `qual-uncited-retreat` blocker. The `quality`
reviewer fetches the offered evidence and reads it before letting the retreat pass —
exactly the standard the pipeline holds report citations to.

## 5. References

Every URL below was fetched and checked against its row's claim on the date in the marker
line. Rows cite this table; the table is the boundary of what a `quality` finding may rest
on without fetching something new.

| Reference | Finding relied on | Backs |
|---|---|---|
| [Huang et al. 2024, "Large Language Models Cannot Self-Correct Reasoning Yet" (ICLR)](https://arxiv.org/abs/2310.01798) | Intrinsic self-correction without external feedback degrades reasoning performance. | QP4, QP7 |
| [Chen, Su & Chiang 2026, "The Self-Correction Illusion"](https://arxiv.org/abs/2606.05976) | Relabeling a model's own reasoning as external input raises explicit correction rates by 23–93 percentage points across seven model families. | QP4 |
| [Panickssery, Bowman & Feng 2024, "LLM Evaluators Recognize and Favor Their Own Generations" (NeurIPS)](https://arxiv.org/abs/2404.13076) | Self-recognition capability linearly predicts self-preference in LLM judges; the bias is causal. | QP4 |
| [Tyen et al. 2024, "LLMs cannot find reasoning errors, but can correct them given the error location" (ACL Findings)](https://arxiv.org/abs/2311.08516) | Poor self-correction stems from the inability to *find* mistakes, not to correct a known one: in the backtracking experiment the same model that made the errors, given the mistake location from outside, corrects them, boosting performance across five reasoning tasks. Relied on for the find/correct split; the tasks are reasoning benchmarks with ground-truth locations, not prose under an LLM critic. | QP4 |
| [Kamoi et al. 2024, "When Can LLMs Actually Correct Their Own Mistakes? A Critical Survey of Self-Correction of LLMs" (TACL 12)](https://arxiv.org/abs/2406.01297) | Critical survey: self-correction works well where reliable external feedback is available, and is undemonstrated with feedback from prompted LLMs outside tasks exceptionally suited to it. Relied on as a bound on this pipeline's LLM-critic feedback, whoever the reviser is. | QP4 |
| [Sharma et al. 2023, "Towards Understanding Sycophancy in Language Models" (ICLR 2024)](https://arxiv.org/abs/2310.13548) | Sycophancy is consistent across RLHF assistants and is triggered by stances visible in context. | QP5 |
| [Song 2026, "Cross-Context Review"](https://arxiv.org/abs/2603.12123) | Reviewing in a separate session with no access to the production conversation beats same-session self-review; repetition within a session does not. | QP5 |
| [Yao et al. 2022, "ReAct: Synergizing Reasoning and Acting in Language Models" (ICLR 2023)](https://arxiv.org/abs/2210.03629) | Interleaving reasoning with external actions and their observations improves performance on knowledge-intensive QA. Relied on only for the usefulness of search observations; it does not test failed-attempt carry, cross-model handoff or epistemic isolation. | QP5 |
| [Smit et al. 2024, "Should we be going MAD?" (ICML)](https://arxiv.org/abs/2311.17371) | Multi-agent debate does not reliably outperform simpler ensembling and is highly hyperparameter-sensitive. | QP6 |
| [Lorenz et al. 2011, "How social influence can undermine the wisdom of crowd effect" (PNAS)](https://doi.org/10.1073/pnas.1008636108) | Even mild social influence collapses judgment diversity while increasing confidence. | QP6 |
| [Kim et al. 2025, "Correlated Errors in Large Language Models" (ICML)](https://arxiv.org/abs/2506.07962) | When two capable models both err they frequently agree on the same wrong answer, even across providers; correlation grows with capability. | QP2, QP3 |
| [Li et al. 2025, "Preference Leakage: A Contamination Problem in LLM-as-a-judge"](https://arxiv.org/abs/2502.01534) | Judges favor related models — same family, same base, or models distilled from the judge. | QP2 |
| [Verga et al. 2024, "Replacing Judges with Juries" (PoLL)](https://arxiv.org/abs/2404.18796) | A panel of judges drawn from disjoint families outperforms a single large judge and reduces intra-model bias. | QP2, QP3, QP8 |
| [Grove et al. 2000, "Clinical versus mechanical prediction: a meta-analysis"](https://pubmed.ncbi.nlm.nih.gov/10752360/) | Across 136 studies, mechanical combination of information matches or beats holistic expert judgment. | QP1, QP8 |
| [Beygelzimer et al. 2021, "The NeurIPS 2021 Consistency Experiment"](https://arxiv.org/abs/2306.03262) | Parallel expert committees disagreed on 23% of accept/reject decisions; single-reviewer verdicts are noisy even among experts. | QP8 |
| [Gou et al. 2023, "CRITIC: Large Language Models Can Self-Correct with Tool-Interactive Critiquing" (ICLR 2024)](https://arxiv.org/abs/2305.11738) | A verify → correct → verify loop in which the model revises its own output against **external tool feedback** consistently improves it across free-form QA, mathematical program synthesis and toxicity reduction; the paper's stated conclusion is "the crucial importance of external feedback in promoting the ongoing self-improvement of LLMs". It evaluates factuality, program synthesis and toxicity — **not** schema or field-level repair, so it establishes the enabling condition, not this application. | QP4 |
