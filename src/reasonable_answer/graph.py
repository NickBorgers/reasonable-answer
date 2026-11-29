"""The LangGraph loop: intake → generate ⇄ critique → triage → orchestrate → control.

LangGraph state is *shared* across nodes, so isolation here is deliberate rather
than automatic (docs/isolation.md). Two things make it structural:

* every model call is built from an explicit, minimal argument list — nodes never
  hand a model the state object;
* the orchestrator node is invoked through :func:`_orchestrate` which accepts an
  ``OrchestratorView`` and nothing else, so artifact-bearing state has no path in.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from . import audition as audition_mod
from . import (
    claimcheck,
    evidence,
    excerpt,
    fetch,
    ops,
    prompts,
    reading,
    resolve,
    roles,
    search,
    support,
    triage,
)
from . import critique as critique_mod
from . import dispute as dispute_mod
from . import report as report_mod
from .build import build_identity
from .config import Config, ConfigError, Roster, validate_roster_health
from .controller import acceptance_state, decide, detect_cycle
from .llm import (
    ACCOUNT_FAILURE_CLASS,
    LLMClient,
    MalformedOutputError,
    ModelCallError,
    ProbeIncomplete,
    ProviderAccountError,
    call_purpose,
)
from .schemas import (
    AdjudicationRecord,
    CleanRecord,
    ControllerInput,
    Decision,
    Defect,
    Dispute,
    LensResult,
    OrchestratorRecommendation,
    OrchestratorView,
    SeverityCounts,
    SupportManifest,
    WriterDisputes,
)
from .store import RunStore
from .taxonomy import LENSES, Lens

log = logging.getLogger(__name__)


class State(TypedDict, total=False):
    run_id: str
    question: str
    seed: str | None
    #: What ingest made of the seed at the edge — the format it came from, where it
    #: came from, and anything it wants the user told. Provenance only: no node routes
    #: on these, and they are outside the resume fingerprint (see `_run_fingerprint`).
    seed_format: str | None
    seed_source: str | None
    seed_warnings: list[str]
    fingerprint: str
    #: Captured once at intake so every prompt in the run carries the same date
    #: (RB-010: confirmation critiques stay byte-identical across midnight).
    run_date: str

    report: str
    artifact_hash: str
    author_alias: str
    author_identity: str
    writer_rotation: int
    #: url -> `SourceOutcome` value of every page a writer's `read_source` resolved this
    #: run (D-read-before-citing). Whole-run, never reset on generation, and URLs plus a
    #: closed vocabulary only — no page text. Read by the evidence lens's mechanical
    #: block and by the `generate` event; no prompt, view or controller input.
    read_log: dict[str, str]
    #: The draft the critique node last saw, and the draft it replaced (D-no-shrink-discharge).
    #: Set only by `_critique`; read only by the evidence lens's shrink finding, never by a
    #: prompt, view or the controller.
    draft_seen: dict[str, str]
    draft_previous: str | None
    #: Per draft, in order: the cleaned addresses of the cited sources a writer had read in
    #: full text when it shipped (D-no-unread-source-drop). Appended only by `_generate`. The
    #: run's peak is computed from these at use time, minus `claim_refuted`, so a source the
    #: claim check later refutes leaves the peak too (`_cited_read_peak`). URLs only, never
    #: text; read by the net-loss finding, the drop gate and events, never by a prompt, view
    #: or the controller. A checkpoint from before the field resumes without it: the peak
    #: restarts at its next draft and nothing is minted until then.
    cited_read_sets: list[list[str]]
    #: Cleaned addresses the claim check most recently found refuted for every claim it
    #: checked them against (`claimcheck.source_standing`). Set only by `_critique`; a later
    #: check that finds the page supporting a claim takes it out again. URLs only.
    claim_refuted: list[str]

    round: int
    hash_history: list[str]

    pending_lenses: list[str]
    #: Set by the controller alongside `pending_lenses` whenever it routes to
    #: `_critique`: True only for a rule-8 confirmation top-up, False for a rule-2
    #: discovery re-critique or a fresh draft's first pass. Consumed by `_critique` to
    #: stamp `LensResult.confirm_state` *after* the model call returns — the prompt
    #: built from `pending_lenses` never reads this flag, so a confirming critic sees
    #: the identical interface a discovering one does (RB-010).
    confirming: bool
    #: lens -> every review of the CURRENT artifact for that lens, in the order they
    #: completed. A list rather than a single entry because review depth runs several
    #: independent critics per lens per pass (D-front-loaded-depth); a failed review stays on
    #: the list and is skipped by every consumer, so it can neither add an issue nor
    #: mint a clean record. Reset on every generation, like the other per-artifact
    #: accumulators below.
    lens_results: dict[str, list[dict]]
    used_critics: dict[str, list[str]]
    #: Per-lens count of critique attempts made on THIS artifact. `used_critics` is a
    #: set of distinct identities and so stops growing once the eligible pool is
    #: exhausted; this counter keeps climbing, so `pick_critic`'s rotation advances on
    #: every rule-2 retry instead of freezing on one fallback model (mirrors the
    #: `writer_rotation` idiom).
    critique_rounds: dict[str, int]
    #: alias -> consecutive critique passes in which every call it made failed at the call
    #: layer (D-failing-critic-sidelined). Whole-run, NOT reset on generation: the point is
    #: to notice an alias that fails on every draft, which a per-artifact counter never can.
    critic_strikes: dict[str, int]
    #: Aliases removed from every critic pool for the rest of the run, in the order they
    #: were sidelined. Read through `_critic_roster`, which is the only place a pool is
    #: narrowed and which falls back to the configured pools if narrowing would leave the
    #: roster unable to staff a lens.
    sidelined_critics: list[str]
    clean_records: list[dict]
    defects: list[dict]
    #: Observed source-verification coverage, keyed by artifact hash — what the evidence
    #: lens could actually reach in *that* draft's bibliography (D-observed-source-coverage).
    #: Keyed rather than latest-wins because `_finalize` may ship an earlier round.
    source_coverage: dict[str, dict]

    # Dispute channel (D-writer-disputes). The registry lives here — checkpointed state — so it
    # survives resume, and a content purge cannot break a live run.
    pending_disputes: list[dict]
    adjudications: list[dict]
    dispute_budget_remaining: int
    defect_provenance: dict[str, list[str]]
    #: The `## Sources' URLs the draft `defects` were minted against, captured in
    #: `_triage` (not the draft's full text — the membership check is all any consumer
    #: needs). `_generate` reads `report`/`defects` to build `pending_disputes` but never
    #: touches this field, so by the time `_adjudicate` runs it still names the draft the
    #: disputed findings were RAISED against, not the disputing writer's own revision —
    #: which is what the mechanical citation-membership gate and the arbiter
    #: evidence-fetch gate must check (D-dispute-evidence-prior-draft). A writer that
    #: added a URL to its own revision could otherwise certify its own dispute at a page
    #: no critic ever had access to.
    defect_citation_scope: list[str]
    #: `triage.absence_key` of every absence claim in the current report that a writer backed
    #: with a `web_search` on its topic, in the call that wrote or kept it
    #: (D-absence-claim-check). Carried forward while the sentence survives verbatim, so a
    #: later writer need not re-search a claim an earlier one checked. Report-derived like
    #: `report` itself; enters no prompt, no `OrchestratorView` and no controller input.
    absence_backed: list[str]

    view: dict
    decision: dict
    polish_next: bool
    polish_used: int
    #: Rule 13's escape valve (D-scoped-revision), shaped exactly like the polish pair
    #: above: a one-shot flag the generate node consumes, and a whole-run counter the
    #: controller reads back.
    full_rewrite_next: bool
    rewrites_used: int
    critique_attempts_remaining: int
    confirmation_attempts_remaining: int

    prev_material: int
    prev_signature: list
    stagnation_count: int

    fatal: bool
    fatal_reason: str | None
    terminal_status: str | None
    scoreboard: list[dict]
    warnings: list[str]


@dataclass
class Runtime:
    """Everything the nodes need that is not run state."""

    config: Config
    client: LLMClient
    identities: dict[str, str]
    store: RunStore
    warnings: list[str] = field(default_factory=list)
    #: None when search is disabled; writers then run exactly as they did before.
    searcher: Any | None = None
    #: None when source verification is off; the evidence lens then judges citations
    #: on their face, exactly as it did before. Set **only** for verification — a
    #: deployment that turned on writer source reads alone must not silently acquire
    #: fetched pages in a critic's context or mechanical dispute adjudication, so the
    #: reader below holds its own reference to the shared fetcher rather than reusing
    #: this field as a "something fetches" flag.
    fetcher: Any | None = None
    #: The evidence page an arbiter is shown when adjudicating a dispute (D-writer-disputes),
    #: capped to `fetch_max_chars` like the evidence critic's excerpt — never
    #: `fetch_body_max_chars` like `fetcher` above. The arbiter's prompt renders this page
    #: verbatim, with no excerpting, and a `dispute_upheld` verdict suppresses a defect; a
    #: fetcher shared with `fetcher` would let widening the retained body for verification
    #: and mechanical adjudication also 20x the untrusted page text an arbiter's ruling
    #: turns on, unannounced (D-claim-anchored-excerpts). None exactly when `fetcher` is —
    #: same on/off switch, independent cap.
    dispute_fetcher: Any | None = None
    #: None when writers may not read sources (D-writer-source-reads); they then work
    #: from search snippets exactly as they did before.
    reader: Any | None = None
    #: Per-runtime memo of claim-level verdicts (D-claim-level-verification), keyed on
    #: the critic identity, the page text shown and the sentence — the three things a
    #: checker call is a function of. Never a clean record: clearance is still minted
    #: from the completed review of the current artifact (RC-002).
    claim_cache: claimcheck.VerdictCache = field(default_factory=claimcheck.VerdictCache)
    #: The per-source evidence reader behind `read_source` (D-writer-evidence-card), or
    #: None — then a read hands the writer the page's opening exactly as before. Effective
    #: only where writers read *and* the run verifies (`cards_enabled`).
    evidence_reader: Any | None = None

    @property
    def search_enabled(self) -> bool:
        return self.searcher is not None

    @property
    def cards_enabled(self) -> bool:
        return self.evidence_reader is not None and self.read_sources and self.verify_sources

    @property
    def claim_check_enabled(self) -> bool:
        return self.config.claim_check.enabled and self.verify_sources

    @property
    def verify_sources(self) -> bool:
        return self.fetcher is not None

    @property
    def read_sources(self) -> bool:
        return self.reader is not None

    @property
    def support_manifest(self) -> bool:
        return self.read_sources and self.config.search.support_manifest

    @property
    def disputes_enabled(self) -> bool:
        return self.config.disputes.enabled


class StartupRefused(ConfigError):
    """Startup validation refused, before anything about the run itself was read.

    The distinction that earns this its own type is structural, not a taxonomy of
    causes: nothing `build_runtime` does looks at the question or the seed, so whatever
    it refuses, it refuses identically for *every* queued run — an unreachable proxy, a
    roster no longer viable once unreachable aliases are dropped, a missing credential,
    a critic graded unfit. That makes it a fact about the deployment, which is what lets
    a worker defer the run rather than spend one of its resume attempts on it
    (D-deferred-not-abandoned).

    Intake's own `ConfigError`s — a question over `max_question_chars`, a seed over
    `max_report_chars`, a missing question — deliberately stay outside this type. They
    depend on the run's inputs, they will fail the same way on every retry, and the
    resume cap is exactly the right thing to spend on them.

    `code` is a closed, content-free token from `REFUSAL_CODES`, carried separately from
    the message because the two have different audiences and different exposure. The
    message is for the container log, which is reachable only by someone who can already
    read the deployment; it names the proxy URL, the provider's own wording, and which
    aliases failed. The code is what may be persisted to `events.jsonl`, which
    `/runs/<run_id>/audit.json` serves to anyone holding a run id (D-id-as-credential) —
    so it must say what happened without saying anything about the deployment it
    happened to.
    """

    def __init__(self, message: str, code: str = "startup_refused") -> None:
        super().__init__(message)
        self.code = code


#: Every value `StartupRefused.code` may take. Closed on purpose: a reader of the audit
#: trail can enumerate the possibilities, and no provider- or deployment-authored string
#: can reach it by accident.
REFUSAL_CODES = ("startup_refused", "roster_unreachable")


class ProviderAccountExhausted(RuntimeError):
    """A node could not finish because the provider account refused to pay for it.

    The mid-run sibling of `StartupRefused`, and deferred by the worker for the same
    reason (D-credit-exhaustion-defers): a 402 is a fact about the deployment, so rendering
    `aborted` on the run it happened to interrupt would record a verdict about the report
    that nobody reached. Raised out of the node rather than returned as `fatal`, so the
    controller never sees it and the checkpoint stays at the last completed node — the
    resume re-runs exactly the work the refusal stopped.

    Not a `StartupRefused`: that type's whole claim is that nothing about the run was read
    yet, and here a run is half-way through. `code` joins the same closed vocabulary for
    the same audience reason — the message names aliases and quotes the provider, and
    belongs in the container log, never in `events.jsonl`.
    """

    code = "provider_account"

    def __init__(self, message: str, run_id: str) -> None:
        super().__init__(message)
        self.run_id = run_id


#: Every `reason` a `deferred` event may carry: the startup refusals plus a mid-run
#: account refusal. Closed for the reason `REFUSAL_CODES` is.
DEFERRAL_CODES = (*REFUSAL_CODES, ProviderAccountExhausted.code)


def build_runtime(
    config: Config, run_id: str | None = None, client: LLMClient | None = None
) -> Runtime:
    """Startup validation, fail closed before a single token is spent (RA-015).

    Every fail-closed refusal in here is re-raised as `StartupRefused`, which is a
    `ConfigError`, so callers that only ever caught the base type are unaffected —
    including `search.SearchConfigError`, which is not one but is raised from here for
    the same reason, and which `ra run` consequently now reports fail-closed instead of
    letting escape as a traceback.
    """
    try:
        return _build_runtime(config, run_id, client)
    except StartupRefused:
        # Already classified — re-wrapping would flatten its code back to the default.
        raise
    except (ConfigError, search.SearchConfigError) as exc:
        # `SearchConfigError` is not a `ConfigError` but is raised from the same place
        # for the same reason — a missing Brave credential is deployment state, refused
        # identically for every queued run — so it belongs on this side of the line too.
        raise StartupRefused(str(exc)) from exc


def _build_runtime(
    config: Config, run_id: str | None, client: LLMClient | None
) -> Runtime:
    client = client or LLMClient(config)
    identities = client.resolve_identities(config.roster.all_aliases)
    warnings = validate_roster_health(config, identities)
    # Structural eligibility says a lens *has* a reviewer; this says the reviewer can
    # actually find a defect (D-critic-audition). Cache-read only, so it costs nothing and stays put
    # ahead of the probes below — a roster with an unfit critic should not get as far
    # as spending tokens on structured-output detection.
    audition_mod.enforce_fitness(
        config.audition, config.roster, identities, config.require_verbatim_spans
    )

    unreachable: dict[str, str] = {}
    for alias in config.roster.all_aliases:
        try:
            mode = client.probe_structured_output(alias)
        except ProbeIncomplete as exc:
            # An availability failure, not a capability finding (D-probe-capability-evidence).
            # Collected rather than raised so the whole roster is probed before anything is
            # decided: which aliases are reachable is what says whether the run can go on,
            # and giving up on the first one cannot know that.
            unreachable[alias] = str(exc)
            continue
        log.info("structured-output mode for %s (%s): %s", alias, identities[alias], mode)
    if unreachable:
        config, warnings = _degrade_roster(config, identities, unreachable, warnings)

    searcher = _build_searcher(config, client)
    read_pdfs = _pdf_reading_enabled(config)
    resolver = _build_resolver(config, warnings)
    # One fetcher for both consumers, so the run-lifetime cache is shared: a page a
    # writer read through `read_source` is not downloaded again when the evidence lens
    # verifies the citation, and the two see the same bytes (D-writer-source-reads).
    # Which consumers actually get it is decided below, separately, because the two
    # switches are independent and each is opt-in on its own.
    source_fetcher = (
        fetch.SourceFetcher(
            timeout=config.search.fetch_timeout_seconds,
            max_bytes=config.search.fetch_max_bytes,
            max_chars=_cache_max_chars(config),
            read_pdfs=read_pdfs,
            pdf_max_bytes=config.sources.pdf.max_bytes,
            pdf_max_pages=config.sources.pdf.max_pages,
            resolver=resolver,
        )
        if (config.search.verify_sources or config.search.read_sources)
        else None
    )
    # Verification sees `fetch_body_max_chars` and nothing more, whatever the cache
    # holds. Without the cap travelling with the handle, raising `read_max_chars` would
    # widen both the pool the evidence lens's excerpts are drawn from and
    # `dispute.adjudicate_mechanical`'s containment window — and a dispute upheld there
    # suppresses a defect, so `search.read_sources` would have a path into the stop
    # decision it must not have. What one critic is *shown* of that body is the smaller
    # `fetch_max_chars`, applied at render time as claim-anchored excerpts
    # (D-claim-anchored-excerpts).
    fetcher = (
        fetch.CappedFetcher(source_fetcher, max_chars=config.search.fetch_body_max_chars)
        if config.search.verify_sources and source_fetcher is not None
        else None
    )
    # The arbiter's evidence page is rendered verbatim into its prompt (`prompts.arbiter_user`),
    # unlike the evidence critic's claim-anchored excerpt of the same retained body, so it keeps
    # the smaller `fetch_max_chars` cap `fetcher` carried before this widened for verification
    # and mechanical adjudication (D-claim-anchored-excerpts). Wrapping the same `source_fetcher`
    # costs no extra fetch — the shared cache already holds the larger retained body.
    dispute_fetcher = (
        fetch.CappedFetcher(source_fetcher, max_chars=config.search.fetch_max_chars)
        if config.search.verify_sources and source_fetcher is not None
        else None
    )
    reader = _build_reader(config, source_fetcher)
    evidence_reader = _build_evidence_reader(config, client, reader, fetcher)

    run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
    store = RunStore(config.runs_dir, run_id)
    # Every HTTP attempt from here on lands in the audit trail as a `model_call` event —
    # alias, purpose, outcome, seconds, tokens, serving provider — so how long a run
    # waited on which model and host is read from `audit.json`, not reconstructed from
    # container logs that outlive it by two days (D-model-call-timing).
    client.set_call_sink(lambda record: store.event("model_call", **record.as_event()))
    store.event(
        "startup",
        identities=identities,
        modes={a: client.mode_for(a) for a in config.roster.all_aliases},
        warnings=warnings,
        budgets=config.budgets.model_dump(),
        search_enabled=searcher is not None,
        search_query_budget=config.search.query_budget if searcher else 0,
        verify_sources=config.search.verify_sources,
        read_sources=reader is not None,
        read_budget=config.search.read_budget if reader else 0,
        support_manifest=reader is not None and config.search.support_manifest,
        # Whether `read_source` answers with evidence cards (D-writer-evidence-card).
        evidence_cards=evidence_reader is not None,
        read_pdfs=read_pdfs,
        resolve_tiers=sorted(_enabled_tiers(config)),
        audition_enforced=config.audition.enforce,
        # The revision block this attempt ran under, so an audit says which mode and
        # which repair settings applied instead of inferring them from whether
        # `repair_attempted` ever appeared (D-ops-revision). Production mounts its own
        # roster over the baked one, so the commit alone cannot answer this
        # (docs/run-provenance.md).
        revision={
            "mode": config.revision.mode,
            "scope_check": config.revision.scope_check,
            "repair_enabled": config.revision.repair.enabled,
            "repair_cap": config.revision.repair.repair_cap,
            "max_out_of_scope": config.revision.repair.max_out_of_scope,
        },
        # Which aliases this attempt could not probe, and so ran without
        # (D-degraded-roster). Empty on a healthy start. Recorded per attempt because it
        # is a fact about the moment, not about the run: the same run resumed an hour
        # later may well have the full roster back, and the audit trail has to be able
        # to say which rounds were reviewed by whom.
        unreachable_aliases=sorted(unreachable),
        # Per attempt, not per run: a resumed run can cross a deploy, and the set of
        # startup events is the only place that shows it (docs/run-provenance.md).
        build=build_identity().as_dict(),
    )
    for warning in warnings:
        log.warning("roster: %s", warning)
    return Runtime(config=config, client=client, identities=identities, store=store,
                   warnings=warnings, searcher=searcher, fetcher=fetcher,
                   dispute_fetcher=dispute_fetcher, reader=reader,
                   evidence_reader=evidence_reader)


def _degrade_roster(
    config: Config,
    identities: dict[str, str],
    unreachable: dict[str, str],
    warnings: list[str],
) -> tuple[Config, list[str]]:
    """Run without the aliases that could not be probed — if what remains is a roster
    that still satisfies every structural rule (D-degraded-roster).

    An unprobeable alias is a fact about the moment, not about the model
    (D-probe-capability-evidence). Treating the *whole* roster as a precondition made
    every alias a single point of failure for the run: on 2026-08-15 one writer behind
    an overloaded provider aborted three runs before a token was spent, twice, while
    the other five aliases answered normally. That is the correct outcome when the
    survivors cannot staff the game and the wrong one when they can — and
    `validate_roster_health` is already the function that knows the difference, so this
    asks it rather than inventing a second, weaker notion of "enough roster".

    Silence is not what makes this safe; the verdict is. `LensStatus.roster_limited` is
    computed per round from the critics that actually turn out to be eligible, so a lens
    thinned to one reaches `weak_met` and the run terminates `converged_unconfirmed`
    rather than `accepted`. A degraded run therefore cannot claim a strength it did not
    earn even if nobody reads the warnings below.
    """
    dropped = set(unreachable)
    named = ", ".join(sorted(dropped))
    for alias, reason in sorted(unreachable.items()):
        log.warning("alias %s could not be probed on this attempt: %s", alias, reason)

    try:
        degraded = config.model_copy(update={"roster": _roster_without(config.roster, dropped)})
        # The reduced roster's warnings, not the configured roster's: the pools this run
        # will actually draw from are the ones a reader needs named.
        reduced_warnings = validate_roster_health(degraded, identities)
    except ConfigError as exc:
        raise StartupRefused(
            f"fail closed: could not probe {named}, and the roster left without "
            f"{'them' if len(dropped) > 1 else 'it'} cannot staff a run — {exc}",
            code="roster_unreachable",
        ) from exc

    note = (
        f"degraded roster: {named} could not be probed on this attempt and the run "
        f"proceeds without {'them' if len(dropped) > 1 else 'it'}; any lens this leaves "
        f"with fewer than two eligible critics can reach only converged_unconfirmed"
    )
    return degraded, [note, *reduced_warnings]


def _roster_without(roster: Roster, dropped: set[str]) -> Roster:
    """The roster minus `dropped`, or a `ConfigError` naming what removing them emptied.

    The two structural emptinesses are checked here rather than left to `Roster`'s own
    validators only so the failure reads as "this outage cost you the logic lens"
    instead of a field-constraint error about a list length.
    """
    writers = [a for a in roster.writers if a not in dropped]
    if not writers:
        raise ConfigError("no writer is reachable")
    critics = {
        lens: [a for a in pool if a not in dropped] for lens, pool in roster.critics.items()
    }
    if empty := sorted(lens for lens, pool in critics.items() if not pool):
        raise ConfigError(f"no critic is reachable for {', '.join(empty)}")
    # An unreachable orchestrator costs a polish pass, never the run: its whole job is
    # bounded ints in and one boolean out, so any probed alias can do it, and clearing
    # the field selects the documented default of `writers[0]`
    # (D-orchestrator-roster-entry). Keeping the unreachable alias instead would leave
    # `_orchestrate_call` swallowing a failure every round and disable rule 9 silently
    # for the whole run — precisely the permanent, invisible loss that decision exists
    # to prevent.
    orchestrator = None if roster.orchestrator in dropped else roster.orchestrator
    return Roster(writers=writers, critics=critics, orchestrator=orchestrator)


def _build_reader(config: Config, fetcher) -> reading.SourceReader | None:
    """Construct the writer-facing source reader, or return None when it is off.

    `SearchConfig` has already refused the incoherent combinations at load time
    (reading without search, a manifest without reading), so there is nothing to fail
    closed on here — this is composition, in the manner of `_build_searcher` and
    `_build_resolver`, keeping network I/O out of the nodes and the suite offline.
    """
    if not config.search.read_sources or fetcher is None:
        return None
    log.info(
        "writer source reads enabled: %s reads and %d characters for this run",
        "unbounded" if config.search.read_budget is None else config.search.read_budget,
        config.search.read_char_budget,
    )
    return reading.SourceReader(
        fetcher,
        budget=reading.ReadBudget(
            max_calls=config.search.read_budget,
            max_chars=config.search.read_char_budget,
        ),
        max_chars=config.search.read_max_chars,
    )


def _build_evidence_reader(config: Config, client, reader, fetcher) -> evidence.EvidenceReader | None:
    """The per-source evidence reader (D-writer-evidence-card), or None.

    On only where it is switched on *and* writers read *and* the run verifies — the
    gating every reading feature uses (D-read-before-citing). With any of the three off
    `read_source` is byte-identical to a build without this.
    """
    if not config.evidence_reader.enabled or reader is None or fetcher is None:
        return None
    log.info(
        "evidence cards enabled: %d-character chunks, %d reader calls for this run",
        config.evidence_reader.chunk_chars,
        config.evidence_reader.max_calls,
    )
    return evidence.EvidenceReader(client, config.evidence_reader)


def _pdf_reading_enabled(config: Config) -> bool:
    """Both switches on, and `pypdf` actually importable. Fatal if not.

    Checked here rather than at the first cited PDF, for the same reason
    `_build_searcher` checks a credential at startup: a dependency failure that
    surfaces mid-run costs a run's worth of tokens to discover, and arrives disguised
    as a per-source `unreadable` that looks like the site's fault rather than ours.
    """
    if not (config.sources.enabled and config.sources.pdf.enabled):
        return False
    try:
        import pypdf  # noqa: F401
    except ImportError as exc:
        raise ConfigError(
            "sources.pdf.enabled is on but pypdf is not installed. Install the extra "
            "(uv sync --extra ingest) or set sources.pdf.enabled: false."
        ) from exc
    return True


def _enabled_tiers(config: Config) -> set[str]:
    """The resolver tiers actually switched on, master switch included."""
    if not config.sources.enabled:
        return set()
    tiers = set()
    if config.sources.identifiers.enabled:
        tiers.add(fetch.ResolutionTier.IDENTIFIER.value)
    if config.sources.open_access.enabled:
        tiers.add(fetch.ResolutionTier.OPEN_ACCESS.value)
    if config.sources.extraction.enabled:
        tiers.add(fetch.ResolutionTier.EXTRACTION.value)
    return tiers


def _extraction_call_ceiling(config: Config) -> int:
    """The configured cap, or the structural one when none is set (D-paid-tier-page).

    `max_source_urls * hard_cap` is the most distinct URLs a run could ever cite — every
    citation replaced in every round. Writer reads may additionally resolve candidate
    URLs (D-writer-resolver-budget); with `read_budget` unbounded (D-unbounded-evidence)
    there is no number to add, so the derivation falls back to the configured cap alone
    and an operator who wants this tier bounded sets `max_calls_per_run` explicitly.
    Derived rather than written down so raising either structural budget cannot silently
    starve the tier at the old number.

    This bounds a *bug*, not a bill. `SourceFetcher` caches per URL for the whole run, so
    three critics re-verifying one '## Sources' list across eight rounds cost one call per
    URL, not twenty-four; what this catches is a fetch loop that ignores that cache.
    """
    configured = config.sources.extraction.max_calls_per_run
    if configured is not None:
        return configured
    reads = config.search.read_budget if config.search.read_sources else 0
    writer_reads = reads or 0
    return max(1, config.search.max_source_urls * config.budgets.hard_cap + writer_reads)


def _cache_max_chars(config: Config) -> int:
    """The cap the shared fetch cache stores a body at.

    The larger of the two consumers' caps, so neither is clipped to the other's — each
    is then handed a view that applies its own (`fetch.CappedFetcher`). The resolver
    ladder uses the same number, or a body reached through an open-access mirror would
    be bounded differently from one fetched directly (D-writer-source-reads).

    Verification's cap is `fetch_body_max_chars`, the retained body, not the
    `fetch_max_chars` one critic is shown of it (D-claim-anchored-excerpts).
    """
    if config.search.read_sources:
        return max(config.search.fetch_body_max_chars, config.search.read_max_chars)
    return config.search.fetch_body_max_chars


def _build_resolver(config: Config, warnings: list[str]):
    """Construct the resolver ladder (D-existence-vs-body), or return None when no tier is on.

    A sibling of `_build_searcher` and `_pdf_reading_enabled` for the same reason both of
    those live here: network clients are assembled at startup and injected, so the graph
    itself performs no I/O and the test suite stays offline (D-seed-conversion).

    Two failure modes, deliberately graded differently. An unrecognised provider name is
    **fatal**: it silently disables a tier the operator believes they enabled, which is
    the same class of failure `_build_searcher` refuses to start with. A missing contact
    email is a **warning**: the polite pool is a courtesy, and demotion to the anonymous
    pool is degraded service rather than a broken configuration.
    """
    tiers = _enabled_tiers(config)
    if not tiers:
        return None
    # `read_sources` also builds a fetcher (D-writer-source-reads), so the ladder runs
    # for a writer's reads even with verification off. The warning is about a
    # configuration in which nothing fetches at all, which is now both switches off.
    if not (config.search.verify_sources or config.search.read_sources):
        warnings.append(
            "sources: resolver tiers are enabled but search.verify_sources and "
            "search.read_sources are both off, so nothing fetches and no tier will "
            "ever run"
        )

    sources = config.sources
    contact_email = sources.contact_email
    if not contact_email:
        warnings.append(
            f"sources: ${sources.contact_email_env} is unset, so registry requests go to "
            f"the anonymous rate-limit pool instead of Crossref/Unpaywall's polite pool "
            f"— expect slower answers and more throttling under load"
        )

    identifiers_on = fetch.ResolutionTier.IDENTIFIER.value in tiers
    open_access_on = fetch.ResolutionTier.OPEN_ACCESS.value in tiers
    extraction_on = fetch.ResolutionTier.EXTRACTION.value in tiers

    # Credentials resolved here, before a single call: the same fail-closed posture
    # `_build_searcher` applies to Brave. A tier that starts without its key spends its
    # whole budget on 401s and reports them as coverage.
    extraction_key = ""
    if extraction_on:
        if not sources.extraction.provider:
            raise ConfigError(
                "fail closed: sources.extraction.enabled is on but no provider is named. "
                "Defaulting to whichever provider happens to be first would send a paid "
                "call to a vendor nobody chose."
            )
        extraction_key = search.resolve_token(
            sources.extraction.api_key_env, sources.extraction.token_file
        )
    core_key = ""
    if open_access_on and fetch.Provider.CORE.value in sources.open_access.providers:
        core_key = search.resolve_token(
            sources.open_access.core_api_key_env, sources.open_access.core_token_file
        )
    if open_access_on and not config.sources.pdf.enabled:
        # Most free copies are PDFs (arXiv's only form is one), and without PDF reading
        # each of those mirrors fetches, comes back as an unreadable content type, and
        # falls through to metadata. The tier still helps — it just helps far less than
        # its call budget suggests.
        warnings.append(
            "sources: the open-access tier is on but sources.pdf.enabled is off, so most "
            "free copies (arXiv has no other form) will fetch and then be unreadable"
        )
    try:
        resolver, resolver_warnings = resolve.build(
            # A disabled tier is handed no provider names, so nothing is constructed for
            # it at all — enabling one tier can never turn the other on.
            identifier_providers=sources.identifiers.providers if identifiers_on else [],
            identifier_timeout=sources.identifiers.timeout_seconds,
            identifier_budget=sources.identifiers.max_calls_per_run,
            open_access_providers=sources.open_access.providers if open_access_on else [],
            open_access_timeout=sources.open_access.timeout_seconds,
            open_access_budget=sources.open_access.max_calls_per_run,
            contact_email=contact_email,
            core_api_key=core_key,
            extraction_provider=sources.extraction.provider if extraction_on else "",
            extraction_api_key=extraction_key,
            extraction_timeout=sources.extraction.timeout_seconds,
            extraction_budget=_extraction_call_ceiling(config),
            max_chars=_cache_max_chars(config),
        )
    except resolve.UnknownProvider as exc:
        raise ConfigError(f"fail closed: {exc}") from exc

    warnings.extend(resolver_warnings)
    log.info("source resolver enabled: tiers %s", sorted(tiers))
    return resolver


def _build_searcher(config: Config, client: LLMClient) -> search.BraveSearch | None:
    """Construct the search client, or fail closed. Returns None when search is off.

    Both checks here are fatal by design. A missing credential is obvious. The
    tool-calling probe is the subtle one: several small models accept a `tools`
    parameter and never emit a call. That writer would still be told to produce a
    '## Sources' section, and would fill it from memory — citations that look
    identical to retrieved ones but were never looked up. Refusing to start is the
    only honest response, since nothing downstream can tell the two apart.
    """
    if not config.search.enabled:
        return None

    token = search.resolve_token(config.search.api_key_env, config.search.token_file)

    incapable = [a for a in config.roster.writers if not client.probe_tool_calling(a)]
    if incapable:
        raise ConfigError(
            f"fail closed: web search is enabled but these writers cannot emit tool "
            f"calls: {incapable}. They would produce unsourced reports that still "
            f"claim citations. Remove them from the writer pool or disable search."
        )

    log.info(
        "web search enabled: %s queries for this run, %d results per query",
        "unbounded" if config.search.query_budget is None else config.search.query_budget,
        config.search.max_results,
    )
    return search.BraveSearch(
        token,
        budget=search.QueryBudget(config.search.query_budget),
        max_results=config.search.max_results,
        timeout=config.budgets.timeout_seconds,
        min_interval=config.search.min_interval_seconds,
    )


# --------------------------------------------------------------------- intake


def _today() -> str:
    """Monkeypatch point for tests; UTC so a run's date is host-timezone-independent."""
    from datetime import datetime

    return datetime.now(UTC).date().isoformat()


def _intake(state: State, rt: Runtime) -> dict:
    question = (state.get("question") or "").strip()
    seed = (state.get("seed") or "").strip() or None
    cfg = rt.config

    # RA-018: v1 requires an explicit question on every path, including seed-only.
    if not question:
        raise ConfigError(
            "intake rejected: a question is required (question inference from a bare "
            "seed is deferred behind an opt-in flag)"
        )
    if len(question) > cfg.max_question_chars:
        raise ConfigError(f"intake rejected: question exceeds {cfg.max_question_chars} chars")
    if seed and len(seed) > cfg.max_report_chars:
        raise ConfigError(f"intake rejected: seed exceeds {cfg.max_report_chars} chars")

    base: dict = {
        "question": question,
        "seed": seed,
        "run_date": _today(),
        "round": 0,
        "hash_history": [],
        "writer_rotation": 0,
        "lens_results": {},
        "used_critics": {},
        "critique_rounds": {},
        "critic_strikes": {},
        "sidelined_critics": [],
        "clean_records": [],
        "defects": [],
        "polish_used": 0,
        "polish_next": False,
        "rewrites_used": 0,
        "full_rewrite_next": False,
        "critique_attempts_remaining": cfg.budgets.critique_attempts,
        "confirmation_attempts_remaining": cfg.budgets.confirmation_attempts,
        "prev_material": -1,
        "prev_signature": [],
        "stagnation_count": 0,
        "fatal": False,
        "fatal_reason": None,
        "terminal_status": None,
        "scoreboard": [],
        "pending_lenses": [lens.value for lens in LENSES],
        "confirming": False,
        # Ingest runs at the edge, so anything it noticed about the seed — a format
        # that carried no headings, a truncated page — arrives here as text and joins
        # the run's own warnings rather than getting its own channel.
        "warnings": [*rt.warnings, *(state.get("seed_warnings") or [])],
        "pending_disputes": [],
        "adjudications": [],
        "dispute_budget_remaining": cfg.disputes.budget if cfg.disputes.enabled else 0,
        "defect_provenance": {},
    }

    if seed:
        # The seed *is* R1. It has no model author, so every critic is eligible.
        h = report_mod.artifact_hash(seed)
        base |= {
            "report": seed,
            "artifact_hash": h,
            "author_alias": "seed",
            "author_identity": "external/seed",
            "hash_history": [h],
            # the seed is R1, so it occupies the first tick — and min_ticks > 1
            # guarantees it is never accepted on its first critique
            "round": 1,
        }
        # Written here, not only by the web worker, so every entry path leaves the
        # exact hashed bytes on disk and any seeded run is resumable.
        rt.store.seed(seed)
        rt.store.report(1, h, seed, "seed")
        rt.store.event(
            "intake",
            path="seed",
            artifact_hash=h,
            run_date=base["run_date"],
            # Provenance belongs in the audit trail, not in the run state: it answers
            # "where did R1 come from?" without changing what any node reads.
            seed_format=state.get("seed_format"),
            seed_source=state.get("seed_source"),
        )
    else:
        rt.store.event("intake", path="question", run_date=base["run_date"])
    return base


def _route_intake(state: State) -> str:
    return "critique" if state.get("report") else "generate"


# ------------------------------------------------------------------- generate


def _scope_fields(
    cfg: Config,
    previous: str | None,
    text: str,
    defects: list[Defect],
    *,
    polish: bool,
    full_rewrite: bool,
) -> dict[str, int]:
    """Scope measurement for the `generate` event (D-scoped-revision).

    Silent for the three generations that legitimately touch everything — the first
    draft, a rule-9 polish pass, and a rule-13 rewrite — so an absent field means "not
    applicable" rather than "in scope", and the A/B never averages those rounds in.
    `additive_only` stays warn-only; `out_of_scope` also feeds the out-of-scope repair
    gate a caller may check against it (D-census-gated-repair).
    """
    if cfg.revision.scope_check == "off" or not previous or polish or full_rewrite:
        return {}
    scope = report_mod.revision_scope(
        previous,
        text,
        [d.locus for d in defects],
        # A copy of a flagged claim is in scope (D-claim-scoped-patch); the spans are
        # what lets the measurement tell a carried fix from a re-roll.
        [d.claim_span for d in defects],
    )
    if scope.out_of_scope:
        log.info(
            "revision touched %d paragraph(s) no fix task named (of %d changed)",
            len(scope.out_of_scope),
            len(scope.changed),
        )
    if scope.additive_only:
        # A task discharged by appending to the claim rather than changing it
        # (D-no-hedge-discharge). Warn-only, like every other number here.
        log.info(
            "revision only added words to %d of the %d paragraph(s) it was asked to change",
            len(scope.additive_only),
            scope.in_scope_count + len(scope.restated),
        )
    return scope.as_event_fields()


def _retrieval_kwargs(
    rt: Runtime,
    session: reading.ReadSession,
    *,
    alias: str | None = None,
    question: str = "",
    run_date: str | None = None,
    on_search: Any = None,
) -> dict[str, Any]:
    """The tool half of a writer call: `web_search`, and `read_source` when it is on.

    `alias` and `question` bind the evidence reader to this call (D-writer-evidence-card):
    the reader runs under the drafting writer's own alias and reads for the run's question.
    Without cards enabled they are unused.

    Returns `{}` when retrieval is off, so a search-less build hands `complete` exactly
    the argument list it always did.

    `on_search` receives every `web_search` call as a `search.SearchRecord`, which is
    how the run's search trail is kept (D-search-trail).

    Both tools go through one handler because `LLMClient.complete` drives a single
    `(name, arguments) -> text` callback. Dispatch lives here rather than in either
    module so neither has to import the other: `search` stays a Brave client and
    `reading` stays a page reader, and the composition root — this module, which already
    builds both — is what knows they are offered together.
    """
    if not rt.search_enabled:
        return {}

    searcher = rt.searcher
    handlers: dict[str, Any] = {
        "web_search": search.make_tool_handler(
            searcher, on_results=session.record_results, on_search=on_search
        )
    }
    tools = [search.SEARCH_TOOL]
    reader = rt.reader
    if reader is not None:
        cards = None
        if alias is not None and rt.cards_enabled:
            identity = rt.identities[alias]

            def cards(source, purpose: str):
                return rt.evidence_reader.card(
                    alias, identity, source, question=question, purpose=purpose,
                    current_date=run_date,
                )

        handlers["read_source"] = reading.make_tool_handler(reader, session, cards)
        tools.append(reading.read_source_tool(session.cited_count > 0, cards is not None))

    def route(name: str, raw_arguments: str) -> str:
        handler = handlers.get(name)
        if handler is None:
            return prompts.search_error_block(f"unknown tool {name!r}")
        result = handler(name, raw_arguments)
        if name == "web_search" and not result.startswith(prompts.SEARCH_FAILED):
            # A query that ran, for the absence-claim check (D-absence-claim-check). A
            # refused or failed one is not a search for anything.
            session.record_query(_query_of(raw_arguments))
        return result

    def offering() -> bool:
        # Withdraw the tools the moment their budgets are gone. Otherwise the handlers
        # keep answering "budget exhausted" and a determined writer spends every
        # remaining round asking again instead of writing (D-provider-retry). Both must
        # be spent: a writer with reads left can still use a round well after search is
        # finished, and vice versa.
        if not searcher.budget.exhausted:
            return True
        return reader is not None and not reader.budget.exhausted

    return {
        "tools": tools,
        "tool_handler": route,
        "max_tool_rounds": rt.config.search.max_tool_rounds,
        "should_offer_tools": offering,
    }


def _query_of(raw_arguments: str) -> str:
    try:
        return str((json.loads(raw_arguments or "{}") or {}).get("query", "")).strip()
    except (json.JSONDecodeError, AttributeError, TypeError):
        return ""


def _absence_check(rt: Runtime) -> bool:
    """Whether absence claims are checked (D-absence-claim-check): search on, knob on."""
    return rt.search_enabled and rt.config.review.absence_check


def _search_budget_spent(rt: Runtime) -> bool:
    budget = getattr(rt.searcher, "budget", None)
    return bool(budget is not None and budget.exhausted)


def _absence_backing(
    cfg: Config, text: str, prior: list[str] | None, queries: list[str]
) -> tuple[list[str], dict[str, int]]:
    """The absence claims of `text` a writer backed, and the `generate` event's counts
    (D-absence-claim-check). A sentence is backed when it was backed before and survives
    verbatim, or when a query the drafting call ran searched its topic."""
    before = set(prior or [])
    backed: set[str] = set()
    sentences = triage.absence_claim_sentences(report_mod.parse(text))
    for _section, _paragraph, sentence in sentences:
        key = triage.absence_key(sentence)
        if key in before or triage.absence_backed(
            sentence, queries, cfg.review.absence_min_overlap
        ):
            backed.add(key)
    unbacked = sum(1 for *_, s in sentences if triage.absence_key(s) not in backed)
    return sorted(backed), {"absence_claims": len(sentences), "absence_unbacked": unbacked}


class _SearchTrail:
    """One writer attempt's half of the search trail (D-search-trail).

    Each `web_search` call is written to `searches/rNN.jsonl` the moment it returns, with
    the round, the attempt number and the writer that asked, so an attempt that later
    fails — a tool loop with no answer, unparsed markup, a set-aside draft — leaves its
    queries and results on the record. `queries` is the integer that enters events.jsonl.
    The record itself is content and goes only to the purgeable directory (RA-016).
    """

    def __init__(self, rt: Runtime, round_no: int, attempt: int, alias: str) -> None:
        self._rt = rt
        self._round = round_no
        self._attempt = attempt
        self._alias = alias
        self.queries = 0

    def __call__(self, record: search.SearchRecord) -> None:
        self.queries += 1
        try:
            self._rt.store.search(
                self._round,
                {
                    "round": self._round,
                    "attempt": self._attempt,
                    "alias": self._alias,
                    "writer": self._rt.identities.get(self._alias, self._alias),
                    "query": record.query,
                    "outcome": record.outcome,
                    "results": [{"url": r.url, "title": r.title} for r in record.results],
                },
            )
        except Exception as exc:  # noqa: BLE001 - the trail must never fail a writer call
            # The trail is an audit aid; a full disk, or anything else that stops one line
            # being written, must not fail the writer's call. Exception type only (RA-016).
            log.warning("search trail write failed: %s", type(exc).__name__)


def _generate(state: State, rt: Runtime) -> dict:
    cfg = rt.config
    rotation = state.get("writer_rotation", 0)
    try:
        pool = roles.writer_pool(cfg.roster)
    except roles.RosterExhausted as exc:
        return {"fatal": True, "fatal_reason": str(exc)}

    polish = state.get("polish_next", False)
    defects = [Defect.model_validate(d) for d in state.get("defects", [])]

    # Rule 13 spent a rewrite to break a stalled patch chain: this one generation asks
    # for the whole document however `revision.mode` is set (D-scoped-revision).
    full_rewrite = state.get("full_rewrite_next", False)
    mode = "rewrite" if full_rewrite else cfg.revision.mode
    # Under `revision.mode: ops` a revision comes back as operations on the labelled
    # draft and the splice builds the next report (D-ops-revision). A first draft, a
    # polish pass and a rule-13 rewrite are whole documents whatever the mode.
    ops_mode = mode == "ops" and bool(state.get("report")) and not polish

    # .get(): a checkpoint from before run_date existed resumes dateless, which is
    # exactly the prior behavior.
    run_date = state.get("run_date")
    previous = state.get("report")
    if previous:
        user = prompts.writer_revision(
            state["question"],
            previous,
            defects,
            polish,
            rt.disputes_enabled,
            current_date=run_date,
            mode=mode,
        )
    else:
        user = prompts.writer_first_draft(state["question"], current_date=run_date)

    # One flaky response must not cost the run. Attempts walk the pool from the
    # rotation's current position and wrap, so a model that is down, rate-limited, or
    # answering with nothing is routed around when there is somewhere to route to — and
    # simply given another, spaced, chance when there is not. The budget is
    # `writer_attempts`, never the pool size: bounding it by the pool once made a
    # one-writer pool a one-attempt pool (D-provider-retry). The pool is the whole
    # writer list, author included (D-writer-rotation-pool): the previous author is a
    # legitimate next writer, and on a roster degraded to one writer it is the only one.
    # The draft's cited URLs, readable on this revision (D-writer-rereads-cited-sources).
    # Computed once, from state, outside the retry loop: it is a function of the draft every
    # attempt already holds, so it carries nothing from one attempt to another.
    cited_seed = _cited_seed(rt, previous)
    # Search results an unfinished attempt was given, handed to the next attempt of this
    # generation so a failure does not waste what the run's budget paid for
    # (D-failed-attempt-search-carry). Result records only — no query, no read, no draft.
    carried: list = []

    attempts = cfg.budgets.writer_attempts
    alias = ""
    completion = None
    spliced: ops.Splice | None = None
    last_failure = ""
    account_refused = False
    # Write-before-read gate (D-writer-must-read). `pos` is the pool offset in force: it
    # advances after a failed attempt (as `offset` always did) but holds still for the one
    # nudged retry of the same writer. `held` is the latest draft that came back unread; it
    # is accepted, with a recorded warning, when the walk ends without a better one.
    gate = _must_read(rt)
    # The drop-without-reading gate (D-no-unread-source-drop) shares that walk: a revision
    # that stops citing a page some writer read in full text, while this call read none, is
    # set aside the same way, with its own nudge, counter and failure class. One nudged retry
    # per writer across both gates. Never on a first draft or a polish pass.
    drop_gate = _drop_requires_read(rt) and bool(previous) and not polish
    pos = 0
    nudged: set[str] = set()
    tried: set[str] = set()
    held: tuple[str, Any, ops.Splice | None, reading.ReadSession, int, str, _SearchTrail] | None = None
    # The round this generation will produce, for the search trail (D-search-trail).
    trail_round = state.get("round", 0) + 1
    retries = {"unread_draft": 0, "unread_source_drop": 0}
    nudge: str | None = None
    for offset in range(attempts):
        if offset > 0:
            rt.client.backoff_between_writer_attempts(offset)
        alias = pool[(rotation + pos) % len(pool)]
        tried.add(alias)
        stay = False
        # A fresh session per `complete()` call, inside the loop rather than outside it,
        # because each attempt is a *different model* from the pool. Hoisting this would
        # let the support manifest be checked against bodies the drafting model never saw
        # (D-writer-source-reads, principle #6). What does cross attempts is `carried`: the
        # result records earlier attempts were given, never their reads, queries or drafts
        # (D-failed-attempt-search-carry).
        session = reading.ReadSession(cited=cited_seed, carried=carried)
        prompt = user + prompts.carried_results_block(carried) if carried else user
        trail = _SearchTrail(rt, trail_round, offset + 1, alias)
        search_kwargs = _retrieval_kwargs(
            rt, session, alias=alias, question=state["question"], run_date=run_date,
            on_search=trail,
        )
        try:
            with call_purpose("writer"):
                reply = rt.client.complete(
                    alias,
                    system=prompts.writer_system(
                        rt.search_enabled,
                        rt.read_sources,
                        reread=bool(cited_seed),
                        read_first=_read_first(rt),
                        cards=rt.cards_enabled,
                    ),
                    user=prompt + _NUDGES[nudge] if nudge else prompt,
                    max_tokens=32000,
                    # A draft on a slow host can generate for many minutes; cutting it at the
                    # shared default discards the work and bills it anyway (D-role-call-timeouts).
                    timeout=cfg.call_timeouts.writer_seconds,
                    **search_kwargs,
                )
        except ModelCallError as exc:
            last_failure = f"generator {alias} failed: {exc}"
            failure_class = getattr(exc, "failure_class", "call_failed")
            account_refused = account_refused or isinstance(exc, ProviderAccountError)
        else:
            if not reply.text.strip():
                last_failure = f"generator {alias} returned an empty report"
                # Not a `ModelCallError`: the call succeeded and the model answered with
                # whitespace, which is a different defect from any `llm` raises.
                failure_class = "empty_report"
            elif ops_mode and (spliced := ops.revise(previous, reply.text)) is None:
                # The call succeeded and the model answered, but with nothing the splice
                # could apply: no operation block, or every one refused. There is no
                # draft to ship or repair, so this is a failed attempt like an empty
                # reply, and the next attempt goes to the next pool member — a different
                # model family, which is the right remedy for a formatting failure
                # (D-ops-revision).
                last_failure = f"generator {alias} returned no applicable operations"
                failure_class = "malformed_ops"
            elif set_aside := _set_aside_class(
                cfg,
                state,
                spliced.text if spliced is not None else reply.text.strip(),
                session,
                unread_gate=gate,
                drop_gate=drop_gate,
            ):
                # The call answered, but without reading: it read no page in full text and
                # either cites a page nobody has read (D-writer-must-read) or stopped citing a
                # page some writer had read (D-no-unread-source-drop). Not acceptable yet. One
                # retry of this same writer with that gate's fixed nudge; if that also comes
                # back unread, the next unseen writer in the pool; if there is none, or the
                # attempt budget is spent, the held draft ships with a warning.
                held = (alias, reply, spliced, session, pos, set_aside, trail)
                last_failure = f"generator {alias} {_SET_ASIDE_REASONS[set_aside]}"
                failure_class = set_aside
                if alias not in nudged and offset + 1 < attempts:
                    nudged.add(alias)
                    nudge = set_aside
                    stay = True
                    retries[set_aside] += 1
                else:
                    nudge = None
                    if tried.issuperset(pool):
                        rt.store.event(
                            "generate_failed",
                            author=rt.identities[alias],
                            reason=last_failure,
                            failure_class=failure_class,
                            queries=trail.queries,
                        )
                        log.warning("writer attempt %d/%d: %s", offset + 1, attempts, last_failure)
                        break
            else:
                completion = reply
                rotation += pos
                break
        # Recorded per attempt: a run that silently changed authors mid-draft is
        # unauditable, and the roster's weak models are only visible from here.
        # `failure_class` is what makes them *countable*: `reason` carries the alias
        # and the provider's own words, so it is unique per attempt and cannot be
        # grouped. Without a stable token, "this writer keeps failing" stays an
        # impression — which is how a routing defect was once read as a broken model.
        rt.store.event(
            "generate_failed",
            author=rt.identities[alias],
            reason=last_failure,
            failure_class=failure_class,
            # The `web_search` calls this failed attempt spent, which the run's query
            # budget has paid for (D-search-trail). The queries are in `searches/`.
            queries=trail.queries,
        )
        log.warning("writer attempt %d/%d: %s", offset + 1, attempts, last_failure)
        carried = _carry(carried, session, cfg.search.carry_max_results)
        if not stay:
            pos += 1
            nudge = None

    accepted = {"unread_draft": 0, "unread_source_drop": 0}
    if completion is None and held is not None:
        # Never leave a run without a draft over these gates (D-writer-rotation-pool): ship the
        # held one, say so in the event, and let the mechanical findings discharge it.
        alias, completion, spliced, session, held_pos, held_class, trail = held
        rotation += held_pos
        accepted[held_class] = 1
        log.warning("accepting a held draft from %s (%s): no writer read first", alias, held_class)

    if completion is None:
        if account_refused:
            # Any refusal, not every one: once the account has said it cannot pay, the
            # other failures in this walk are as likely to be its side effects as their
            # own defects, and a deferral that turns out unnecessary costs a restart while
            # an abort that should have been a deferral costs the run
            # (D-credit-exhaustion-defers).
            raise ProviderAccountExhausted(
                f"run '{rt.store.run_id}': every writer attempt failed and the provider "
                f"account refused at least one; last: {last_failure}",
                rt.store.run_id,
            )
        return {"fatal": True, "fatal_reason": f"every eligible writer failed; last: {last_failure}"}

    identity = rt.identities[alias]
    # Under ops the artifact is what the splice built, never the reply itself: the reply
    # is operations, and no critic, hash or store ever sees it (D-ops-revision).
    text = spliced.text if spliced is not None else completion.text.strip()
    ops_fields = spliced.fields if spliced is not None else {}
    if len(text) > cfg.max_report_chars:
        text = text[: cfg.max_report_chars]

    # Census-gated repair (D-census-gated-repair): the same two measurements that used
    # to be warn-only now get one chance to fix what they find before anything else
    # reads this draft. `text` may come back unchanged — repair_fields says whether it
    # tried and whether it worked; the census/scope fields below always describe
    # whichever text actually shipped.
    citation_fields = _citation_fields(previous, text, polish=polish)
    scope_fields = _scope_fields(cfg, previous, text, defects, polish=polish, full_rewrite=full_rewrite)
    text, citation_fields, scope_fields, repair_fields = _repair_draft(
        rt,
        cfg,
        alias,
        state["question"],
        previous,
        defects,
        text=text,
        citation_fields=citation_fields,
        scope_fields=scope_fields,
        polish=polish,
        full_rewrite=full_rewrite,
        run_date=run_date,
    )

    read_log = _merge_read_log(state.get("read_log"), session)
    absence_fields: dict[str, int] = {}
    if _absence_check(rt):
        absence_backed, absence_fields = _absence_backing(
            cfg, text, state.get("absence_backed"), session.queries
        )
    unread_fields: dict[str, int] = {}
    if gate:
        # Present only when the gate is in force (D-writer-must-read): nudged retries of the
        # same writer, and whether an unread draft shipped because nothing better came back.
        unread_fields["unread_retry"] = retries["unread_draft"]
        unread_fields["unread_accepted"] = accepted["unread_draft"]
    if _drop_requires_read(rt):
        # The same pair for the drop gate (D-no-unread-source-drop), present whenever that
        # gate is in force, first drafts and polish passes included (both read 0 there).
        unread_fields["drop_retry"] = retries["unread_source_drop"]
        unread_fields["drop_accepted"] = accepted["unread_source_drop"]
    peak_fields: dict[str, int] = {}
    if _read_first(rt):
        unread_fields["cited_unread"] = len(
            triage.unread_cited_entries(
                text, report_mod.parse(text), read_log, limit=cfg.search.max_source_urls
            )
        )
        # This draft's cited sources read in full text, appended to the run's per-draft
        # record (D-no-unread-source-drop). Stored unfiltered; the claim check's refutations
        # are subtracted wherever the peak is used, so a later refutation still applies.
        # `.get` because a checkpoint from before the field carries none; the peak then
        # restarts at this draft.
        cited_set = sorted(
            triage.read_cited_sources(text, None, read_log, limit=cfg.search.max_source_urls)
        )
        sets = [*(state.get("cited_read_sets") or []), cited_set]
        refuted = _claim_refuted(state)
        peak_fields = {
            "cited_read": len(set(cited_set) - refuted),
            "cited_read_peak": _peak_of(sets, refuted),
        }

    h = report_mod.artifact_hash(text)
    history = [*state.get("hash_history", []), h]
    # A tick is one *draft*, counted here rather than at triage: a writer that
    # returns byte-identical output must still advance the clock, or the loop
    # would stall below min_ticks forever. Re-critiques (rules 2 and 8) never
    # pass through this node, so they correctly leave `round` alone (RG-001).
    round_no = state.get("round", 0) + 1
    rt.store.report(round_no, h, text, identity)
    rt.store.event(
        "generate",
        author=identity,
        artifact_hash=h,
        polish=polish,
        full_rewrite=full_rewrite,
        # Which close the drafting call was held to — `patch`, `rewrite` or `ops` — so an
        # A/B over modes can bucket by it (D-ops-revision). A rule-13 rewrite reads
        # `rewrite` whatever the configured mode; a first draft and a polish pass carry
        # the configured mode but are whole documents regardless (see `full_rewrite`
        # and `polish` beside it).
        revision_mode=mode,
        defects_applied=len(defects),
        tokens=completion.completion_tokens,
        # Auditable after the fact: did this draft's citations come from a lookup?
        searches=completion.tool_calls,
        # Of those, the `web_search` calls (D-search-trail): `searches` counts every tool
        # call, reads included. The queries themselves are in `searches/rNN.jsonl`.
        queries=trail.queries,
        # Search results this draft's call was handed from unfinished attempts of the same
        # generation (D-failed-attempt-search-carry). An integer; the URLs are content.
        carried_results=session.carried_count,
        # And the deeper version of the same question: did it read any of them?
        # Counts only — a URL is content and events.jsonl outlives a content purge.
        **_read_fields(session),
        # Present only when reading-before-citing is in force (D-read-before-citing): how
        # many addressable entries the body cites that no writer has read in full text.
        **unread_fields,
        # Same gating (D-no-unread-source-drop): cited sources read in full text in this
        # draft, and the run's peak of that count including this draft.
        **peak_fields,
        # Present only when evidence cards are on (D-writer-evidence-card): cards built,
        # passages kept and dropped, fallbacks by closed reason, cache hits, reader calls
        # and seconds. Counts only (RA-016).
        **(session.card_tally.as_event() if rt.cards_enabled else {}),
        # Every generation, polish and rewrite included: a whole-document regeneration is
        # where markers get lost (D-writer-citation-continuity).
        **scope_fields,
        **citation_fields,
        # Present only when a gate fired (D-census-gated-repair): repair_attempted (0/1),
        # repair_reason (markerless/out_of_scope/both/draft_history), repair_resolved (0/1),
        # and repair_draft_history (1) when gate 3 took part (D-no-draft-history).
        **repair_fields,
        # Sentences of the shipped draft that talk about earlier drafts (D-no-draft-history).
        **(
            {"draft_history_refs": _draft_history_refs(cfg, state["question"], text)}
            if cfg.review.draft_history_check
            else {}
        ),
        # Present only under ops mode (D-ops-revision): what the splice applied and what
        # it refused, integers only — no text, no locus, no task id (RA-016).
        **ops_fields,
        # Present only when absence claims are checked (D-absence-claim-check): sentences
        # saying the evidence does not cover something, and how many no search backed.
        **absence_fields,
    )

    _record_support(rt, alias, state["question"], text, round_no, session)
    pending_disputes = _elicit_disputes(state, rt, alias, text, defects, polish)

    return {
        "report": text,
        "artifact_hash": h,
        "author_alias": alias,
        "author_identity": identity,
        "writer_rotation": rotation + 1,
        "read_log": read_log,
        **({"cited_read_sets": sets} if peak_fields else {}),
        **({"absence_backed": absence_backed} if absence_fields else {}),
        "hash_history": history,
        "round": round_no,
        # Every generation resets every per-artifact accumulator — unconditionally,
        # even when the writer happened to reproduce byte-identical text. Keying the
        # reset on "the hash changed" would let a clean record earned under a
        # *different* author satisfy acceptance for this one (RC-002).
        "clean_records": [],
        "lens_results": {},
        "used_critics": {},
        "critique_rounds": {},
        "defects": [],
        "polish_next": False,
        "full_rewrite_next": False,
        "pending_lenses": [lens.value for lens in LENSES],
        "confirming": False,
        "pending_disputes": pending_disputes,
    }


def _carry(carried: list, session: reading.ReadSession, limit: int) -> list:
    """`carried` plus the results `session`'s own searches returned, one per URL, earliest
    first, at most `limit` (D-failed-attempt-search-carry).

    Earliest first because the cap has to drop something and the first attempt's results
    answered the first, broadest searches. Called after every attempt that did not ship,
    so a chain of failures accumulates rather than each forgetting the last.
    """
    if limit <= 0:
        return []
    out = list(carried)
    seen = {r.url for r in out}
    for result in session.results:
        if len(out) >= limit:
            break
        if result.url not in seen:
            seen.add(result.url)
            out.append(result)
    return out[:limit]


def _citation_fields(
    previous: str | None, text: str, *, polish: bool, warn: bool = True
) -> dict[str, int]:
    """Citation census for the `generate` event (D-writer-citation-continuity).

    Integers only, so `events.jsonl` still carries no URL and no text (RA-016). The census
    is on every draft; the comparison with the draft it replaced only on a revision. A
    draft is never *rejected* here — the census only feeds the marker-less gate a caller
    may check against it (D-census-gated-repair); the critics and the bibliography checks
    still own the defect either way.
    """
    fields = excerpt.citation_census(text)
    if previous:
        fields.update(excerpt.citation_changes(previous, text))
    # `warn=False` on a re-measurement inside the repair loop (D-census-gated-repair), so
    # each warning below stays countable as one per generation.
    if warn and fields["body_markers"] == 0 and fields["source_entries"] > 0:
        log.warning(
            "draft lists %d source(s) and its body carries no [n] marker",
            fields["source_entries"],
        )
    if warn and polish and fields.get("cited_sources_dropped", 0) > 0:
        log.warning(
            "polish pass dropped %d cited source(s) it was told to keep",
            fields["cited_sources_dropped"],
        )
    return fields


# ------------------------------------------------------------- census-gated repair


def _repair_gates(
    cfg: Config, citation_fields: dict[str, int], scope_fields: dict[str, int]
) -> tuple[bool, bool]:
    """Whether gate 1 (marker-less body) or gate 2 (out-of-scope rewrite) fires
    (D-census-gated-repair).

    Gate 1 applies to every draft `_citation_fields` measures, first draft included.
    Gate 2 only to a patch- or ops-mode revision `_scope_fields` did not stay silent for
    — the same first-draft/polish/rule-13-rewrite exemption already built into that
    dict, plus `revision.mode in ("patch", "ops")`: under `mode: rewrite` a writer is
    *asked* to touch everything, so a high `out_of_scope` there is the mode working, not
    a defect. Under `ops` the splice cannot stop a writer from operating on many
    paragraphs no task named, so gate 2 keeps its job there (D-ops-revision).
    """
    markerless = citation_fields["body_markers"] == 0 and citation_fields["source_entries"] > 0
    out_of_scope = scope_fields.get("out_of_scope")
    scope_gate = (
        cfg.revision.mode in ("patch", "ops")
        and out_of_scope is not None
        and out_of_scope > cfg.revision.repair.max_out_of_scope
    )
    return markerless, scope_gate


def _draft_history_refs(cfg: Config, question: str, text: str) -> int:
    """How many body sentences of `text` talk about earlier drafts of this report — gate 3
    of the repair turn (D-no-draft-history). Zero when the check is off."""
    if not cfg.review.draft_history_check:
        return 0
    return len(triage.draft_history_sentences(text, report_mod.parse(text), question))


def _writer_repair(
    rt: Runtime,
    alias: str,
    *,
    question: str,
    draft: str,
    previous: str | None,
    defects: list[Defect],
    markerless: bool,
    scope_gate: bool,
    draft_history: int,
    licence: str | None,
    citation_fields: dict[str, int],
    scope_fields: dict[str, int],
    run_date: str | None,
) -> tuple[str, dict[str, int]] | None:
    """One extra call to the writer that just produced `draft` (D-census-gated-repair).

    Same alias, same system prompt shape, same timeout as the generation it repairs —
    nothing about the call machinery differs, only the prompt. No tool is offered: the
    job is to restore text the writer already produced, not to research further. The
    prompt carries the question, the run date, the gate counts, the writer's own draft,
    the previous artifact (on a revision) and the fix tasks — every one of them text or
    numbers this writer already held or produced (no critic identity, no new source
    text — RA-010).

    `licence` is the close the drafting call itself was held to — `"patch"`, `"ops"`, or
    `None` for a whole-document generation (a polish pass, a rule-13 rewrite, a `mode:
    rewrite` deployment, a first draft — D-scoped-revision). Under `"patch"` the writer is
    told to restore untouched paragraphs byte-for-byte; under `"ops"` it is asked for
    operations on the labelled previous draft, and its reply is spliced into `previous`
    exactly as the drafting reply was (D-ops-revision); under `None` it is asked for the
    whole corrected report. The repair never carries a licence the generation it repairs
    did not.

    Never raises. A repair must not abort a run that would otherwise have continued, so
    any call failure, empty completion, or — under ops — a reply with no applicable
    operation is reported as `None` and the caller keeps the unrepaired draft. Otherwise
    the repaired text, with the splice's counts under ops (empty for the other licences).
    """
    user = prompts.writer_repair_turn(
        question,
        draft,
        previous,
        defects,
        markerless=markerless,
        scope_gate=scope_gate,
        draft_history=draft_history,
        patch_licence=licence == "patch",
        ops=licence == "ops",
        source_entries=citation_fields.get("source_entries", 0),
        body_markers=citation_fields.get("body_markers", 0),
        cited_sources_dropped=citation_fields.get("cited_sources_dropped", 0),
        out_of_scope=scope_fields.get("out_of_scope", 0),
        current_date=run_date,
    )
    try:
        with call_purpose("writer"):
            reply = rt.client.complete(
                alias,
                system=prompts.writer_system(False),
                user=user,
                max_tokens=32000,
                timeout=rt.config.call_timeouts.writer_seconds,
            )
    except ModelCallError as exc:
        log.warning("writer repair call to %s failed: %s", alias, exc)
        return None
    text = reply.text.strip()
    if not text:
        log.warning("writer repair call to %s returned an empty report", alias)
        return None
    if licence == "ops":
        assert previous is not None  # the ops licence exists only on a revision
        spliced = ops.revise(previous, text)
        if spliced is None:
            log.warning("writer repair call to %s returned no applicable operations", alias)
            return None
        return spliced.text, spliced.fields
    return text, {}


def _repair_draft(
    rt: Runtime,
    cfg: Config,
    alias: str,
    question: str,
    previous: str | None,
    defects: list[Defect],
    *,
    text: str,
    citation_fields: dict[str, int],
    scope_fields: dict[str, int],
    polish: bool,
    full_rewrite: bool,
    run_date: str | None,
) -> tuple[str, dict[str, int], dict[str, int], dict[str, int | str]]:
    """Census-gated repair turn (D-census-gated-repair): spend at most
    `revision.repair.repair_cap` extra writer calls fixing a draft that fails gate 1 or
    gate 2, before any critic sees it.

    Returns the text that ships (repaired or not), its citation/scope fields re-measured
    against that text, and the `repair_*` fields for the `generate` event — empty when
    repair is off or neither gate fired. Whether or not the repair resolves the gate, the
    repaired draft ships either way: this never loops chasing a clean measurement, it
    spends its budget and moves on.
    """
    repair_cfg = cfg.revision.repair
    if not repair_cfg.enabled:
        return text, citation_fields, scope_fields, {}

    markerless, scope_gate = _repair_gates(cfg, citation_fields, scope_fields)
    # Gate 3 (D-no-draft-history): the draft talks about earlier drafts of itself. Kept out
    # of `repair_reason` when gate 1 or 2 also fired, so that enum keeps its old meaning;
    # `repair_draft_history` says whether gate 3 took part.
    history = _draft_history_refs(cfg, question, text)
    if not (markerless or scope_gate or history):
        return text, citation_fields, scope_fields, {}

    if markerless or scope_gate:
        reason = "both" if markerless and scope_gate else ("markerless" if markerless else "out_of_scope")
    else:
        reason = "draft_history"
    history_fields = {"repair_draft_history": 1} if history else {}
    # The same condition `_generate` used to choose the close for the drafting call
    # (D-scoped-revision, D-ops-revision): the repair turn asks for byte-for-byte
    # restoration only where the generation was held to the patch close, and for
    # operations only where it was held to the ops close. A first draft has no previous
    # artifact, so neither licence applies to it.
    licence: str | None = None
    if previous and not polish and not full_rewrite and cfg.revision.mode in ("patch", "ops"):
        licence = cfg.revision.mode
    # Gate 1 is `source_entries > 0`; a repair that deletes the whole `## Sources`
    # section makes it false without restoring a single marker. That is the
    # delete-to-discharge shape this gate exists to catch, so it never counts as resolved.
    entries_before = citation_fields["source_entries"]
    resolved = 0
    # Under the ops licence each repair reply is a splice of its own, and the shipped
    # text may be its product rather than the drafting splice's. Its counts are summed
    # over the repair calls and ride the event under `repair_ops_*`, so `ops_*` keeps
    # describing the drafting call and neither set stands in for the other.
    repair_ops: dict[str, int] = {}
    for _ in range(repair_cfg.repair_cap):
        repaired = _writer_repair(
            rt,
            alias,
            question=question,
            draft=text,
            previous=previous,
            defects=defects,
            markerless=markerless,
            scope_gate=scope_gate,
            draft_history=history,
            licence=licence,
            citation_fields=citation_fields,
            scope_fields=scope_fields,
            run_date=run_date,
        )
        if repaired is None:
            break
        text, splice_fields = repaired
        for key, value in splice_fields.items():
            key = ops.REPAIR_PREFIX + key
            repair_ops[key] = repair_ops.get(key, 0) + value
        if len(text) > cfg.max_report_chars:
            text = text[: cfg.max_report_chars]
        citation_fields = _citation_fields(previous, text, polish=polish, warn=False)
        scope_fields = _scope_fields(cfg, previous, text, defects, polish=polish, full_rewrite=full_rewrite)
        markerless, scope_gate = _repair_gates(cfg, citation_fields, scope_fields)
        history = _draft_history_refs(cfg, question, text)
        if not (markerless or scope_gate or history):
            if not (entries_before > 0 and citation_fields["source_entries"] == 0):
                resolved = 1
            break

    return (
        text,
        citation_fields,
        scope_fields,
        {
            "repair_attempted": 1,
            "repair_reason": reason,
            "repair_resolved": resolved,
            **history_fields,
            **repair_ops,
        },
    )


def _verified_urls(config: Config, report_text: str) -> list[str]:
    """The cited URLs source verification fetches for one artifact — every one, up to the
    anti-pathological ceiling (D-unbounded-evidence). One definition, shared with the
    writer's re-read seed, so the seed can never name a URL verification would not."""
    return fetch.extract_source_urls(report_text, limit=config.search.max_source_urls)


def _cited_seed(rt: Runtime, previous: str | None) -> list[str]:
    """The URLs a revising writer may re-read because the draft cites them
    (D-writer-rereads-cited-sources), or `[]`.

    Empty on a first draft, and empty unless the writer reads *and* the run verifies: the
    seed is exactly the set verification fetches for this draft through the same boundary,
    which is what keeps it from being a new egress. `search.read_cited_sources` is the
    rollback switch.
    """
    if not previous or not rt.read_sources or not rt.verify_sources:
        return []
    if not rt.config.search.read_cited_sources:
        return []
    return _verified_urls(rt.config, previous)


def _read_first(rt: Runtime) -> bool:
    """Whether "a writer may cite only what it has read" is in force (D-read-before-citing):
    exactly when writers can read *and* the run verifies, the gating every reading feature
    already uses. With either off nothing here changes a byte."""
    return rt.read_sources and rt.verify_sources


def _no_address_finding(rt: Runtime) -> bool:
    """Whether a citation of an address-less entry is a finding (D-no-address-citation-finding):
    source verification on, plus its rollback knob."""
    return rt.verify_sources and rt.config.review.no_address_finding


def _must_read(rt: Runtime) -> bool:
    """Whether a writer is held to reading before it drafts (D-writer-must-read): the
    read-before-citing posture plus its rollback knob."""
    return _read_first(rt) and rt.config.search.require_writer_reads


def _drop_requires_read(rt: Runtime) -> bool:
    """Whether a revision may stop citing a read source only after reading this call
    (D-no-unread-source-drop): the read-before-citing posture plus its rollback knob."""
    return _read_first(rt) and rt.config.review.drop_requires_read


def _source_loss_finding(rt: Runtime) -> bool:
    """Whether a large net loss of read, cited sources is a finding (D-no-unread-source-drop):
    the read-before-citing posture plus its rollback knob."""
    return _read_first(rt) and rt.config.review.source_loss_finding


def _claim_refuted(state: State) -> set[str]:
    """The addresses the claim check found refuted (D-no-unread-source-drop); empty when the
    claim check is off or the checkpoint predates the field."""
    return set(state.get("claim_refuted") or [])


def _peak_of(sets: list[list[str]], refuted: set[str]) -> int:
    return max((len(set(s) - refuted) for s in sets), default=0)


def _cited_read_peak(state: State) -> int | None:
    """The run's peak count of cited, read, unrefuted sources over every draft so far
    (D-no-unread-source-drop), or None for a checkpoint from before it was tracked."""
    sets = state.get("cited_read_sets")
    if sets is None:
        return None
    return _peak_of(sets, _claim_refuted(state))


def _merge_refuted(prior: list[str] | None, standing: dict[str, bool]) -> list[str]:
    """Fold one critique pass's claim-check standing into the run's refuted set: the most
    recent settled verdict on each address wins, and an address this pass did not settle
    keeps what it had."""
    out = set(prior or [])
    for url, refuted in standing.items():
        if refuted:
            out.add(url)
        else:
            out.discard(url)
    return sorted(out)


#: The fixed nudge appended on the one retry each set-aside class earns.
_NUDGES = {
    "unread_draft": prompts.WRITER_UNREAD_NUDGE,
    "unread_source_drop": prompts.WRITER_DROP_NUDGE,
}
#: The `generate_failed` reason for each set-aside class, after "generator <alias> ".
_SET_ASIDE_REASONS = {
    "unread_draft": "drafted without reading the pages it cites",
    "unread_source_drop": "dropped sources a writer had read, without reading any page",
}


def _set_aside_class(
    cfg: Any,
    state: State,
    text: str,
    session: reading.ReadSession,
    *,
    unread_gate: bool,
    drop_gate: bool,
) -> str | None:
    """Which reading gate a returned draft fails, or None. The write-before-read check
    (D-writer-must-read) is tried first, so its behaviour is unchanged; then the
    drop-without-reading check (D-no-unread-source-drop). Both pass when this call read any
    page in full text."""
    if unread_gate and _unread_draft(cfg, state, text, session):
        return "unread_draft"
    if drop_gate and _unread_drop(cfg, state, text, session):
        return "unread_source_drop"
    return None


def _read_this_call(session: reading.ReadSession) -> bool:
    """Whether this writer call opened any page in full text."""
    return any(s.outcome is fetch.SourceOutcome.FULL_TEXT for s in session.reads.values())


def _unread_drop(cfg: Any, state: State, text: str, session: reading.ReadSession) -> bool:
    """A revision that stopped citing at least one source some writer had read in full text,
    while this call opened no page in full text (D-no-unread-source-drop). A dropped source
    nobody read, or whose read failed, does not count: removing a fabricated or unreadable
    citation is what its own finding asks for. The caller rules out first drafts and polish."""
    if _read_this_call(session):
        return False
    return (
        triage.dropped_read_sources(
            state.get("report"),
            text,
            state.get("read_log"),
            limit=cfg.search.max_source_urls,
            exclude=_claim_refuted(state),
        )
        > 0
    )


def _unread_draft(cfg: Any, state: State, text: str, session: reading.ReadSession) -> bool:
    """A draft written without reading: this call opened no page in full text, and the
    draft cites an addressable entry that is not in the run's read log at all
    (D-writer-must-read). A revision that only keeps entries an earlier writer read, or
    that already failed a read, is not caught: the mechanical finding owns those."""
    if _read_this_call(session):
        return False
    log = _merge_read_log(state.get("read_log"), session)
    return any(
        outcome is None
        for _, outcome in triage.unread_cited_entries(
            text, report_mod.parse(text), log, limit=cfg.search.max_source_urls
        )
    )


def _merge_read_log(prior: dict[str, str] | None, session: reading.ReadSession) -> dict[str, str]:
    """Fold this draft's reads into the run's read log (D-read-before-citing).

    A full-text read is never downgraded by a later failure; a refusal the allowlist or
    the budget produced says nothing about the page and is not recorded.
    """
    log = dict(prior or {})
    for url, source in session.reads.items():
        outcome = source.outcome.value
        if outcome in triage.READ_LOG_SKIP or not url:
            continue
        if log.get(url) == fetch.SourceOutcome.FULL_TEXT.value:
            continue
        log[url] = outcome
    return log


def _read_fields(session: reading.ReadSession) -> dict[str, Any]:
    """What this draft's writer read, as counts and a closed-vocabulary tally.

    Never a URL and never a character of page text: `events.jsonl` survives
    `purge --content-only` and carries signal only (RA-016). `SourceOutcome` is the same
    closed vocabulary `_failure_reasons` relies on for the verification path, so an
    operator can read the two tallies side by side.
    """
    reads = session.reads
    # How many of the draft's cited URLs this call could re-read, and how many attempts it
    # spent on them (D-writer-rereads-cited-sources) — so a budget spent on re-reads shows.
    cited = {"cited_readable": session.cited_count}
    if not reads:
        return {"read_attempts": 0, "bodies_read": 0, **cited}
    outcomes: dict[str, int] = {}
    for source in reads.values():
        key = source.outcome.value
        outcomes[key] = outcomes.get(key, 0) + 1
    return {
        # `read_attempts`, not `sources_read`: a blocked page, a 404 and a spent budget
        # are all recorded here, and an operator scanning one number must not read
        # "the writer opened nine pages" off a column of refusals. `bodies_read` is the
        # number that means what the longer name would have implied.
        "read_attempts": len(reads),
        "bodies_read": outcomes.get(fetch.SourceOutcome.FULL_TEXT.value, 0),
        "sources_offered": session.offered_count,
        "read_outcomes": outcomes,
        **cited,
        "cited_reads": sum(1 for url in reads if session.is_cited(url)),
    }


def _record_support(
    rt: Runtime,
    alias: str,
    question: str,
    report_text: str,
    round_no: int,
    session: reading.ReadSession,
) -> None:
    """The traceability pass (D-writer-source-reads): ask the writer where each cited
    claim's support sits, then check it mechanically against the bodies it read.

    Audit-side and nothing else. The manifest is written to `support/`, the verdict
    counts to `events.jsonl`, and neither reaches another model's context, the defect
    list, `OrchestratorView` or the controller — so a writer authoring its own manifest
    has no lever on its own review.

    Never fatal, in the manner of `_elicit_disputes`: any failure degrades to no
    manifest and the run proceeds exactly as it would with the channel off.
    """
    if not rt.support_manifest:
        return
    bodies = session.reads
    readable = [s for s in bodies.values() if s.ok]
    if not readable:
        # Nothing was read, so nothing can be checked, and asking anyway would collect
        # spans no body can falsify — the failure the `support_manifest` config guard
        # refuses at load time, arriving by another road.
        return

    # The length is weighed *before* the body is added, so no page after the first can
    # carry the pass past `support_max_chars`. The one documented exception is the first
    # readable body, which is shown whole however long it is — up to `read_max_chars`, so
    # the ceiling on this pass is `support_max_chars + read_max_chars` rather than
    # `support_max_chars`. Deliberate: a manifest pass with no source text in front of it
    # would collect spans quoted from memory, which is the failure this check exists to
    # catch, and showing nothing is worse than showing one page over budget.
    budget = rt.config.search.support_max_chars
    shown, used = [], 0
    for source in readable:
        if shown and used + len(source.text) > budget:
            break
        shown.append(source)
        used += len(source.text)

    try:
        with call_purpose("support_manifest"):
            manifest = rt.client.structured(
                alias,
                system=prompts.writer_system(False),
                user=prompts.writer_support(question, report_text, shown),
                schema=SupportManifest,
                max_tokens=8000,
            )
    except (ModelCallError, MalformedOutputError) as exc:
        # Only the exception TYPE, never `str(exc)` — `MalformedOutputError`'s message is
        # a sanitized validator summary as of D-validator-error-hygiene, but a
        # `ModelCallError` alongside it can still carry raw provider/model text, which
        # here is verbatim report and page material (RA-016), the same rule
        # `_elicit_disputes` follows.
        log.warning("support manifest failed (%s); continuing", type(exc).__name__)
        rt.store.event("support_manifest_failed", round=round_no, reason=type(exc).__name__)
        return

    checked = support.check(manifest, report_text, bodies)
    rt.store.support(
        round_no,
        {
            "round": round_no,
            "artifact_author": rt.identities[alias],
            "entries": support.record(checked),
        },
    )
    rt.store.event(
        "support_manifest",
        round=round_no,
        entries=len(checked),
        verdicts=support.tally(checked),
        with_locator=support.locator_coverage(checked),
        bodies_shown=len(shown),
    )


def _elicit_disputes(
    state: State, rt: Runtime, alias: str, revised: str, defects: list[Defect], polish: bool
) -> list[dict]:
    """The dispute-elicitation pass (D-writer-disputes): one separate structured call to the
    writer that just revised. Self-contained entries (full Defect + Dispute) so a
    resume between generate and adjudicate loses nothing when `defects` resets.

    Never fatal: any failure degrades to 'no disputes' and the run proceeds
    exactly as it would with the channel off."""
    if (
        not rt.disputes_enabled
        or polish
        or not defects
        or state.get("dispute_budget_remaining", 0) <= 0
    ):
        return []
    try:
        with call_purpose("dispute"):
            raw = rt.client.structured(
                alias,
                system=prompts.writer_system(False),
                user=prompts.writer_dispute(state["question"], revised, defects),
                schema=WriterDisputes,
                max_tokens=8000,
            )
    except (ModelCallError, MalformedOutputError) as exc:
        # Record only the exception TYPE — never `str(exc)`. `MalformedOutputError`'s
        # message is a sanitized validator summary as of D-validator-error-hygiene, but a
        # ModelCallError message can still carry raw model I/O (the writer's dispute
        # grounds and evidence quotes), which is report-derived (private) content.
        # events.jsonl is RETAINED by `ra purge --content-only` (D-writer-disputes), so any
        # exception-derived string here would leak artifact text past a content purge.
        rt.store.event("dispute_pass_failed", error_type=type(exc).__name__)
        return []
    accepted = dispute_mod.validate_disputes(raw, defects, rt.config.disputes.max_per_pass)
    return [
        {"defect": d.model_dump(mode="json"), "dispute": dis.model_dump(mode="json")}
        for dis, d in accepted
    ]


# ----------------------------------------------------------------- adjudicate


def _paragraph_containing(structure, span: str) -> str:
    """The defect's locus indexes the *previous* draft, but the revised draft is
    what the run now holds — so the arbiter's context paragraph is found by span
    (the writer was told to leave disputed text intact). Falls back to the span
    itself when the text moved."""
    needle = triage._normalize(span)
    if needle:
        for p in structure.paragraphs:
            if needle in triage._normalize(p.text):
                return p.text
    return span


def _adjudicate(state: State, rt: Runtime) -> dict:
    """Rule on the writer's disputes (D-writer-disputes). A passthrough when there are none.

    Every path that is not an explicit `upheld` leaves the finding standing; only
    upheld records ever suppress anything downstream. This node re-runs cleanly on
    resume: `pending_disputes` is self-contained and the once-per-key registry
    makes replayed entries free duplicates."""
    pending = state.get("pending_disputes") or []
    if not pending:
        return {}

    records = [AdjudicationRecord.model_validate(r) for r in state.get("adjudications", [])]
    ruled_keys = {dispute_mod.registry_key(r.category, r.claim_span) for r in records}
    budget = state.get("dispute_budget_remaining", 0)
    provenance = state.get("defect_provenance", {})
    # `report` is already the disputing writer's revision by the time this node runs
    # (D-writer-disputes' adjudicate sits on the one-way generate→critique edge) — fine for
    # `structure` below, whose only job is finding the arbiter's context paragraph in
    # whatever draft the run now holds. Citation membership is a different question:
    # `defect_citation_scope`, captured at the LAST triage — i.e. against the draft
    # `pending`'s findings were raised against — is what the mechanical gate and the
    # arbiter evidence-fetch gate check, so a writer cannot add a URL in this same
    # revision and dispute from it (D-dispute-evidence-prior-draft).
    report_text = state["report"]
    structure = report_mod.parse(report_text)
    cited_sources = state.get("defect_citation_scope") or []
    round_no = state.get("round", 0)
    disputer = state.get("author_identity", "(none)")

    for seq, entry in enumerate(pending, 1):
        defect = Defect.model_validate(entry["defect"])
        challenge = Dispute.model_validate(entry["dispute"])
        key = dispute_mod.registry_key(defect.category, defect.claim_span)
        reason: str | None = None

        if key in ruled_keys:
            verdict, method = "dismissed", "duplicate"
        elif budget <= 0:
            verdict, method = "dismissed", "budget_exhausted"
        else:
            budget -= 1
            mechanical = dispute_mod.adjudicate_mechanical(
                challenge, defect, cited_sources, rt.fetcher
            )
            if mechanical is True:
                verdict, method = "upheld", "mechanical"
            else:
                raisers = set(provenance.get(f"{key[0]}|{key[1]}", []))
                arbiters = dispute_mod.eligible_arbiters(
                    rt.config.roster, rt.identities, disputer, raisers
                )
                if not arbiters:
                    verdict, method = "dismissed", "no_eligible_arbiter"
                else:
                    page = None
                    if (
                        rt.dispute_fetcher is not None
                        and challenge.evidence_url
                        and challenge.evidence_url in cited_sources
                    ):
                        page = rt.dispute_fetcher.fetch(challenge.evidence_url)
                    try:
                        with call_purpose("arbiter"):
                            ruling = dispute_mod.adjudicate_one(
                                rt.client,
                                arbiters[0],
                                defect,
                                challenge,
                                _paragraph_containing(structure, defect.claim_span),
                                state["question"],
                                evidence_page=page,
                                max_tokens=rt.config.disputes.arbiter_max_tokens,
                            )
                    except (ModelCallError, MalformedOutputError):
                        verdict, method = "dismissed", "arbiter_failed"
                    else:
                        verdict = "upheld" if ruling.dispute_upheld else "overruled"
                        method = "arbiter"
                        reason = ruling.reason

        ruled_keys.add(key)
        records.append(
            AdjudicationRecord(
                category=defect.category,
                claim_span=defect.claim_span,
                verdict=verdict,  # type: ignore[arg-type]
                method=method,  # type: ignore[arg-type]
                round=round_no,
            )
        )
        # Content record (purgeable dir): the full grounds, and the arbiter's own
        # reasoning where one ruled, are auditable while the run is retained and
        # droppable with the other content — never in events.jsonl (D-writer-disputes).
        payload = {"defect": entry["defect"], "dispute": entry["dispute"]}
        if reason is not None:
            payload["ruling"] = {"verdict": verdict, "reason": reason}
        rt.store.dispute(round_no, seq, payload)
        # Signal-only: no spans, no grounds — events.jsonl outlives a content purge.
        rt.store.event(
            "adjudication",
            category=defect.category.value,
            verdict=verdict,
            method=method,
            round=round_no,
        )

    return {
        "adjudications": [r.model_dump(mode="json") for r in records],
        "dispute_budget_remaining": budget,
        "pending_disputes": [],
    }


# ------------------------------------------------------------------- critique

#: Outcomes whose HTTP status tells an operator something the outcome alone does not.
_STATUS_BEARING_OUTCOMES = frozenset(
    {fetch.SourceOutcome.BLOCKED, fetch.SourceOutcome.NOT_FOUND}
)


def _failure_reasons(failed: list) -> dict[str, int]:
    """Tally why fetches failed, from the closed outcome vocabulary.

    This used to slice `FetchedSource.error` — free text that can be
    `"ConnectionResetError: <detail>"` or `"unreadable content type (application/pdf)"`,
    whose tail may carry a URL or page detail that does not belong in the audit trail
    (RA-016). `SourceOutcome` removes the hazard rather than filtering it: every key
    here is now a member of a fixed enum, optionally suffixed with the HTTP status,
    which is a number and not private run material.

    The status suffix is kept only where it changes what an operator would do —
    `blocked:403` (add a provider) reads differently from `blocked:429` (slow down).
    """
    counts: dict[str, int] = {}
    for source in failed:
        reason = source.outcome.value
        if source.status and source.outcome in _STATUS_BEARING_OUTCOMES:
            reason = f"{reason}:{source.status}"
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def _resolution_tiers(sources: list) -> dict[str, int]:
    """Tally which rung of the ladder produced each source — **all** of them, not just
    the failures (D-existence-vs-body).

    A tier that never fires costs calls and buys nothing, and the failure tally cannot
    show that: a source the open-access tier rescued is a *success* and leaves no trace
    there. `{"direct": 5, "open_access": 2, "identifier": 4}` is what tells an operator
    whether a tier is earning its keep, and is closed-vocabulary throughout (RA-016).
    """
    counts: dict[str, int] = {}
    for source in sources:
        tier = source.tier.value
        counts[tier] = counts.get(tier, 0) + 1
    return counts


#: Serialises the read-modify-write in `_record_coverage`. A module-level lock rather
#: than one per sink because the sink is a plain dict owned by `_critique`, and the
#: contention is one comparison per evidence critic per pass.
_COVERAGE_LOCK = threading.Lock()


def _coverage_rank(observed: dict) -> tuple[int | str, ...]:
    """How far verification actually got, as a total key two tallies can be ranked on.

    Entries *independently checked* comes first — `cited` minus the ones nothing
    reached, which counts a definitive not-found as checked, because it is
    (D-notfound-fabrication). Distinct bodies read, body-backed entries, registry
    confirmations and definitive not-founds then order equal-reach observations by how
    much direct evidence they contain (D-existence-vs-body). The canonical record is a
    final tie-breaker so future fields cannot quietly reintroduce arrival-order behavior.
    """

    def count(key: str) -> int:
        value = observed.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    checked = max(0, count("cited") - count("not_independently_checked"))
    numeric = (
        checked,
        count("bodies_read"),
        count("body_backed_entries"),
        count("metadata_only"),
        count("not_found"),
        count("attempted"),
        -count("blocked_or_unreadable"),
        -count("budget_exhausted"),
        -count("not_attempted"),
        -count("not_addressable"),
    )
    canonical = json.dumps(observed, sort_keys=True, separators=(",", ":"))
    return (*numeric, canonical)


def _record_coverage(
    sink: dict[str, dict],
    artifact_hash: str,
    observed: dict,
    *,
    on_recorded: Callable[[dict], None] | None = None,
) -> bool:
    """Put `observed` on the record for this artifact if it reached furthest; say whether
    it did.

    At review depth above 1 an artifact's bibliography is tallied once per evidence
    critic, concurrently, against a fetch cache that is monotone but last-write-wins
    (`fetch.SourceFetcher.fetch`). Two critics that both miss the cache on the same URL
    can therefore observe different outcomes, and there is no aggregate to read back
    afterwards — so the run keeps the observation that reached furthest rather than
    whichever thread happened to finish first. The total rank makes the record independent
    of scheduling even when two observations reached equally far but ended differently.

    `on_recorded` runs while the same lock is held. That is what keeps the audit trail
    honest: updates and their events cannot interleave, so the last `source_coverage` event
    for an artifact is always the one `final.json` will carry.
    """
    with _COVERAGE_LOCK:
        current = sink.get(artifact_hash)
        if current is not None and _coverage_rank(current) >= _coverage_rank(observed):
            return False
        sink[artifact_hash] = observed
        if on_recorded is not None:
            on_recorded(observed)
        return True


def _critique_one(
    rt: Runtime,
    lens: Lens,
    alias: str,
    question: str,
    report_text: str,
    artifact_hash: str,
    author_identity: str,
    attempt: int,
    run_date: str | None = None,
    coverage_sink: dict[str, dict] | None = None,
    read_log: dict[str, str] | None = None,
    previous_report: str | None = None,
    cited_read_peak: int | None = None,
    claim_refuted: set[str] | None = None,
    verdict_sink: list | None = None,
    absence_backed: frozenset[str] = frozenset(),
) -> LensResult:
    """One lens, one critic, one fresh context. Failure is recorded as a *failed lens*,
    never as 'no issues found' — a failed review can never manufacture a clean record.

    The critic is chosen by the caller (`_critic_slots`), because at review depth above
    1 the slate for a lens has to be drawn as a whole: picking one model at a time from
    the same `used` set would return the same alias every time.

    `coverage_sink` is the one thing this reports back other than its `LensResult`: the
    evidence lens is where a bibliography is read against real fetch outcomes, and that
    tally has to reach `_finalize` for the artifact it was taken on, not for whichever
    draft the loop stopped at (D-observed-source-coverage). It is an out-parameter rather
    than a second return value so the direct callers in the test suite keep their shape.
    At review depth above 1 the lens has several critics, so the sink has several writers
    per key and `_record_coverage` — not this function — decides which tally is kept.
    """
    identity = rt.identities[alias]
    try:
        roles.assert_author_exclusion(identity, author_identity, lens)
    except roles.RosterExhausted as exc:
        # A lens with no eligible non-author is fatal, but it must reach that verdict
        # through the controller (rule 1/3), not by crashing out of a worker thread.
        return LensResult(
            lens=lens,
            artifact_hash=artifact_hash,
            critic_alias="(none)",
            critic_identity="(none)",
            artifact_author_identity=author_identity,
            failed=True,
            failure_reason=str(exc)[:400],
            failure_class="unstaffed",
            attempt=attempt,
        )

    # Only the evidence lens. Handing fetched pages to logic or completeness would
    # widen what those lenses can see without widening what they may raise, and the
    # extra context is a channel for smuggling material into a scope that has no use
    # for it (docs/isolation.md).
    # Kept per critic rather than hoisted to the pass, so each critic's prompt is built
    # from exactly what that critic was shown. `SourceFetcher` caches per URL under a
    # lock for the run's lifetime, so a depth-2 evidence slate costs one fetch per URL —
    # except in the narrow window where both critics miss the cache simultaneously on
    # the first pass, which costs a duplicate GET and is why the cache is monotone.
    sources = None
    if lens is Lens.EVIDENCE:
        by_url: dict[str, fetch.FetchedSource] = {}
        if rt.verify_sources:
            # Every cited URL, not a prefix of them (D-unbounded-evidence). The limit here
            # is the anti-pathological ceiling and must never bind on a real bibliography:
            # a citation the fetcher never sees carries no `SourceOutcome`, so it cannot
            # appear in `fetched_sources_block` at all, and the evidence critic judges it
            # on its face — which is how a 12-source cap turned a growing bibliography
            # into a self-sustaining supply of `fabricated_citation`.
            urls = _verified_urls(rt.config, report_text)
            sources = rt.fetcher.fetch_all(urls) if urls else None
            if sources:
                # `FetchedSource.url` is the URL that was *asked for*, preserved by the
                # resolver ladder even when the body came from a mirror (which lands in
                # `body_source_url`), so this keys coverage to what the report cited.
                by_url = {source.url: source for source in sources}
                failed = [s for s in sources if not s.ok]
                # Counts alone said "10 of 12 failed" for a whole production run without
                # saying why, and a failure is cached for the run's lifetime, so the evidence
                # lens works from whatever survived. `_failure_reasons` keeps only the reason
                # *class* — a status code or an exception type — never a URL or page text
                # (RA-016).
                reasons = _failure_reasons(failed)
                rt.store.event(
                    "fetch_sources",
                    artifact_hash=artifact_hash,
                    fetched=len(sources),
                    failed=len(failed),
                    failure_reasons=reasons,
                    tiers=_resolution_tiers(sources),
                )
                if failed:
                    log.warning(
                        "source fetch: %d of %d failed (%s)",
                        len(failed),
                        len(sources),
                        ", ".join(f"{reason}x{count}" for reason, count in sorted(reasons.items())),
                    )
        # Taken on every artifact whose evidence lens runs, verification on or off: the
        # bibliography is what the report stands on either way, and "none of it was
        # independently checked" is a fact about a retrieval-only run that its
        # configuration label cannot state (D-observed-source-coverage).
        if coverage_sink is not None:
            observed = fetch.coverage(
                report_text, by_url, verification_enabled=rt.verify_sources
            )
            coverage_record = observed.as_dict()
            _record_coverage(
                coverage_sink,
                artifact_hash,
                coverage_record,
                on_recorded=lambda record: rt.store.event(
                    "source_coverage", artifact_hash=artifact_hash, **record
                ),
            )

    # Claim-level verification, one sentence and one page per fresh context, under this
    # critic's slot (D-claim-level-verification). Run before the whole-document review so
    # an account refusal is learned before the larger call is spent. Its verdicts are
    # merged below: a checked pair's verdict is authoritative for
    # `misrepresented_source`, the critic's own judgement covers the rest.
    checked: claimcheck.ClaimCheck | None = None
    if lens is Lens.EVIDENCE and sources and rt.claim_check_enabled:
        cc = rt.config.claim_check
        try:
            with call_purpose("claim_check"):
                checked = claimcheck.check(
                    rt.client,
                    alias,
                    identity,
                    report_text,
                    sources,
                    page_max_chars=cc.page_max_chars,
                    max_pairs=cc.max_pairs,
                    max_tokens=cc.max_tokens,
                    repair_retries=rt.client.budgets.critic_repair_retries,
                    cache=rt.claim_cache,
                    current_date=run_date,
                    max_consecutive_failures=cc.max_consecutive_failures,
                    timeout=rt.config.call_timeouts.critic_seconds,
                    chunking=claimcheck.Chunking.from_config(cc),
                )
        except ProviderAccountError as exc:
            # The same shape `critique_once` returns for the critic's own 402, so
            # `_defer_if_account_refused` reads it identically.
            return LensResult(
                lens=lens,
                artifact_hash=artifact_hash,
                critic_alias=alias,
                critic_identity=identity,
                artifact_author_identity=author_identity,
                failed=True,
                failure_reason=str(exc)[:400],
                failure_class=exc.failure_class,
                attempt=attempt,
            )
        if verdict_sink is not None:
            # For the run's refuted-source set (D-no-unread-source-drop); `list.extend` is
            # atomic, and `_critique` reduces these to URLs and booleans before anything
            # is stored.
            verdict_sink.extend(checked.verdicts)
        counts = checked.counts()
        rt.store.claim_check(artifact_hash, identity, attempt, checked.as_record())
        rt.store.event("claim_check", artifact_hash=artifact_hash, critic=identity, **counts)
        log.info(
            "claim check by %s: %d pairs, %d checked, %d contradicted, %d absent (%d partial), "
            "%d unreadable, %d unchecked (%d aborted), %d cached",
            alias,
            counts["pairs"],
            counts["checked"],
            counts["contradicted"],
            counts["absent"],
            counts["absent_partial"],
            counts["unreadable"],
            counts["unchecked"],
            counts["aborted"],
            counts["cached"],
        )

    result = critique_mod.critique_once(
        rt.client,
        alias,
        identity,
        lens,
        question,
        report_text,
        artifact_hash,
        author_identity,
        sources=sources,
        require_verbatim_spans=rt.config.require_verbatim_spans,
        attempt=attempt,
        current_date=run_date,
        source_char_budget=rt.config.search.source_char_budget,
        excerpt_chars=rt.config.search.fetch_max_chars,
        retrieval=rt.search_enabled,
        timeout=rt.config.call_timeouts.critic_seconds,
    )

    # A cited URL that a definitive not-found (404/410) does not resolve is a
    # `fabricated_citation` as a matter of fact, not a critic's judgement — so raise it
    # mechanically here, in the fetch path, rather than trusting a critic model to elect
    # to make the finding. This closes the launder that let a wholly-404 bibliography
    # clear the evidence lens (issue #92, D-notfound-fabrication). Attached only to a *completed* review: a
    # failed lens is discarded and re-critiqued (rule 2), and because the fetch is cached
    # the finding is simply re-derived on the next attempt, so nothing is lost.
    if checked is not None and not result.failed:
        result = result.model_copy(
            update={
                "issues": claimcheck.reconcile(result.issues, checked)
                + claimcheck.issues_from(checked, unreadable_finding=cc.unreadable_finding)
            }
        )

    #
    # The bibliography's own referential integrity is settled the same way and under the
    # same gate (D-bibliography-integrity): a dangling marker, an orphan entry and a
    # duplicated entry are facts about the artifact's own text — no fetched body and no
    # URL shape is read — and none of them can be *expressed* as a critic finding
    # — every issue anchors to a `claim_span` in a body paragraph, so a defect whose
    # whole subject is the reference list has no lens that owns it. It runs with
    # verification off too, because it needs no fetch.
    if lens is Lens.EVIDENCE and not result.failed:
        structure = report_mod.parse(report_text)
        mechanical = list(triage.mechanical_citation_issues(sources, structure)) if sources else []
        mechanical += triage.mechanical_bibliography_issues(
            report_text, structure, sources, limit=rt.config.search.max_source_urls
        )
        # A citation no writer has read (D-read-before-citing). Skipped once the read budget
        # is spent: reading could no longer discharge it, and a finding only deletion can
        # clear is the shrink-to-pass this rule must not teach.
        if _read_first(rt) and not _read_budget_spent(rt):
            mechanical += triage.mechanical_unread_issues(
                report_text,
                structure,
                read_log,
                limit=rt.config.search.max_source_urls,
            )
        # A citation of an entry with no fetchable address (D-no-address-citation-finding).
        # Needs no read budget: giving the entry an address or withdrawing the claim clears it.
        if _no_address_finding(rt):
            mechanical += triage.mechanical_no_address_issues(
                report_text, structure, limit=rt.config.search.max_source_urls
            )
        # A revision that dropped a cited source and kept the claim (D-no-shrink-discharge).
        # Not gated on the read budget: withdrawing the claim always discharges it.
        if _read_first(rt) and previous_report and rt.config.review.shrink_finding:
            mechanical += triage.mechanical_shrink_issues(
                previous_report,
                report_text,
                structure,
                read_log,
                min_overlap=rt.config.review.shrink_min_overlap,
                limit=rt.config.search.max_source_urls,
            )
        # An absence claim no writer backed with a search on its topic
        # (D-absence-claim-check). Skipped once the query budget is spent: searching could no
        # longer discharge it, and a finding only deletion can clear is the shrink-to-pass
        # the read-budget gates above refuse to teach.
        if _absence_check(rt) and not _search_budget_spent(rt):
            mechanical += triage.mechanical_absence_issues(structure, absence_backed)
        if mechanical:
            result = result.model_copy(update={"issues": [*mechanical, *result.issues]})
    # A paragraph that talks about earlier drafts of this report (D-no-draft-history). A fact
    # about the text alone, so it runs with every evidence setting; completeness owns it
    # because the defect is what the reader is handed, not what a source says.
    if lens is Lens.COMPLETENESS and not result.failed and rt.config.review.draft_history_check:
        history = triage.mechanical_draft_history_issues(
            report_text, report_mod.parse(report_text), question
        )
        if history:
            result = result.model_copy(update={"issues": [*history, *result.issues]})
    # A draft that has lost a large share of the run's peak count of read, cited sources
    # (D-no-unread-source-drop). Completeness owns it: the defect is how much of the found
    # evidence the answer still stands on, not one claim's support. Skipped once the read
    # budget is spent, when reading could no longer restore it.
    if lens is Lens.COMPLETENESS and not result.failed and _source_loss_issues_apply(rt):
        loss = triage.mechanical_source_loss_issues(
            report_text,
            report_mod.parse(report_text),
            read_log,
            cited_read_peak,
            fraction=rt.config.review.source_loss_fraction,
            limit=rt.config.search.max_source_urls,
            exclude=claim_refuted or frozenset(),
        )
        if loss:
            result = result.model_copy(update={"issues": [*loss, *result.issues]})
    return result


def _source_loss_issues_apply(rt: Runtime) -> bool:
    return _source_loss_finding(rt) and not _read_budget_spent(rt)


def _read_budget_spent(rt: Runtime) -> bool:
    budget = getattr(rt.reader, "budget", None)
    return bool(budget is not None and budget.exhausted)


def _lens_results(state: State) -> dict[str, list[dict]]:
    """`lens_results` as a list per lens, tolerating the one-result-per-lens shape a
    run checkpointed before review depth existed (D-front-loaded-depth) still carries."""
    out: dict[str, list[dict]] = {}
    for lens, value in (state.get("lens_results") or {}).items():
        out[lens] = list(value) if isinstance(value, list) else [value]
    return out


def _flat_results(state: State) -> list[LensResult]:
    return [
        LensResult.model_validate(r) for group in _lens_results(state).values() for r in group
    ]


@dataclass(frozen=True)
class _CritiqueSlot:
    """One critic's turn at one lens: everything `_critique_one` needs, resolved before
    any call is made so the whole pass fans out over a flat work list."""

    lens: Lens
    alias: str
    attempt: int
    #: Set when selection itself failed, so the slot becomes a failed `LensResult`
    #: instead of a call. A lens with no eligible non-author is fatal, but it must
    #: reach that verdict through the controller (rule 1/3), not by raising here.
    unstaffed_reason: str | None = None


#: `LensResult.failure_class` values that say nothing about whether an alias can answer
#: a call: the model answered outside the schema, nobody was eligible, or the *account*
#: refused (which fails every alias on it alike, and defers the run instead).
_NOT_ALIAS_HEALTH = frozenset({"schema_violation", "unstaffed", ACCOUNT_FAILURE_CLASS})


def _sidelined_roster(rt: Runtime, sidelined: list[str]) -> Roster:
    """The attempt's roster with `sidelined` removed from every critic pool — or a
    `ConfigError` if what is left could not staff the game (D-failing-critic-sidelined).

    Writers and the orchestrator are left alone: a critic slot that keeps timing out
    says nothing about the same alias's drafting, and the writer walk already rotates
    past a failing author on its own budget (D-provider-retry). `validate_roster_health`
    is the gate for the reason D-degraded-roster gave — it already is the definition of a
    viable roster — so sidelining can never leave a lens without an eligible non-author.
    """
    if not sidelined:
        return rt.config.roster
    dropped = set(sidelined)
    roster = rt.config.roster
    critics = {lens: [a for a in pool if a not in dropped] for lens, pool in roster.critics.items()}
    reduced = roster.model_copy(update={"critics": critics})
    validate_roster_health(rt.config.model_copy(update={"roster": reduced}), rt.identities)
    return reduced


def _critic_roster(state: State, rt: Runtime) -> Roster:
    """The roster every critic-eligibility question in a pass is asked of.

    One function, used for drawing slates *and* for `lens_statuses`, because the two must
    agree: a slate drawn without an alias while clearance still counted it as eligible
    would leave a lens waiting on a witness that will never be asked. Narrowing through
    the same pools `roster_limited` is computed from is also what keeps sidelining honest
    — a lens thinned to one family reaches `weak_met` and `converged_unconfirmed`, never
    `accepted`, exactly as a degraded startup does.

    Re-validated on every call rather than once when the alias was sidelined, because a
    resumed attempt may start under a roster that startup has itself degraded
    (D-degraded-roster); if that combination can no longer staff a lens, the configured
    pools win and the failing alias gets asked again. More reviewers is the safe side.
    """
    try:
        return _sidelined_roster(rt, list(state.get("sidelined_critics") or []))
    except ConfigError as exc:
        log.warning("sidelined critics restored: the roster cannot staff a lens without them (%s)", exc)
        return rt.config.roster


def _record_strikes(state: State, rt: Runtime, fresh: list[LensResult]) -> tuple[dict[str, int], list[str]]:
    """Count this pass against each critic, and sideline the ones that keep failing.

    A pass is a strike for an alias when every review it attempted in the pass failed at
    the call layer; any completed review clears its count. Per *pass*, not per call, so
    one alias serving three lenses in one bad minute is one strike rather than three, and
    the outcome does not depend on the order the pool returned results in.

    The production shape this exists for (2026-09-04..09): `glm-5.3` failed 46 of its 66
    critique calls, 39 of them as three 300-second timeouts in a row, and was drawn again
    on every draft because `used_critics` — the only record of who had reviewed — resets
    with each generation. Its failures never tripped rule 2, since the lens's other critic
    completed, so the run paid fifteen minutes per lens per round for a second witness it
    never got.
    """
    limit = rt.config.review.critic_strike_limit
    strikes = dict(state.get("critic_strikes") or {})
    sidelined = list(state.get("sidelined_critics") or [])

    completed: set[str] = set()
    excused: set[str] = set()
    struck: dict[str, str] = {}
    for result in fresh:
        if result.critic_alias == "(none)":
            continue
        if not result.failed:
            completed.add(result.critic_alias)
        elif result.failure_class and result.failure_class not in _NOT_ALIAS_HEALTH:
            struck[result.critic_alias] = result.failure_class
        else:
            # The alias answered at least once this pass, if outside the schema: that is
            # not a pass in which its calls failed, so it neither strikes nor clears.
            excused.add(result.critic_alias)
    for alias in completed:
        strikes[alias] = 0
    counted = struck.keys() - completed - excused
    for alias in counted:
        strikes[alias] = strikes.get(alias, 0) + 1

    if limit <= 0:
        return strikes, sidelined
    for alias in sorted(counted):
        if strikes[alias] < limit or alias in sidelined:
            continue
        try:
            _sidelined_roster(rt, [*sidelined, alias])
        except ConfigError as exc:
            log.warning(
                "critic %s failed %d passes running but stays: the roster cannot staff a lens "
                "without it (%s)",
                alias,
                strikes[alias],
                exc,
            )
            continue
        sidelined.append(alias)
        log.warning(
            "critic %s sidelined for the rest of the run after %d failing passes (last: %s)",
            alias,
            strikes[alias],
            struck[alias],
        )
        rt.store.event(
            "critic_sidelined",
            critic=rt.identities.get(alias, alias),
            strikes=strikes[alias],
            failure_class=struck[alias],
        )
    return strikes, sidelined


def _defer_if_account_refused(rt: Runtime, results: dict[str, list[dict]], fresh: list[LensResult]) -> None:
    """Raise `ProviderAccountExhausted` when the account refusing is why a lens has no review.

    Only a lens left with no completed review counts: at depth 2 the other critic may have
    answered from a different account, and that lens is as reviewed as any other depth
    shortfall. Without this, a refusing account fails the lens in seconds (402 is not
    retried), rule 2 spends a critique attempt re-asking a model on the same account, and
    twelve attempts later rule 3 aborts a run nothing was wrong with
    (D-credit-exhaustion-defers).
    """
    refused = {r.lens.value for r in fresh if r.failed and r.failure_class == ACCOUNT_FAILURE_CLASS}
    if not refused:
        return
    reviewed = {lens for lens, group in results.items() if any(not r["failed"] for r in group)}
    reviewed |= {r.lens.value for r in fresh if not r.failed}
    if stranded := sorted(refused - reviewed):
        raise ProviderAccountExhausted(
            f"run '{rt.store.run_id}': the provider account refused the only critics of "
            f"{', '.join(stranded)}",
            rt.store.run_id,
        )


def _critic_slots(state: State, rt: Runtime, pending: list[Lens]) -> list[_CritiqueSlot]:
    """The full slate this pass will run, across every pending lens.

    Two things are decided here, sequentially and without I/O, because both need the
    whole picture: *which* models (a slate has to be drawn at once, or every draw
    returns the same first-eligible alias) and *how many* — enough to bring the lens up
    to its configured review depth on this artifact, and never fewer than one, since a
    pass the controller routed here must make a call or the loop would spin.

    Depth counts **completed distinct reviewers**, so a rule-2 retry after a total lens
    failure restores the full depth while a rule-8 top-up asks only for the reviewers
    the lens is actually short of.
    """
    used = {k: set(v) for k, v in (state.get("used_critics") or {}).items()}
    rounds: dict[str, int] = dict(state.get("critique_rounds") or {})
    completed: dict[str, set[str]] = {}
    for lens_value, group in _lens_results(state).items():
        completed[lens_value] = {
            roles.model_family(r["critic_identity"]) for r in group if not r["failed"]
        }

    author_identity = state["author_identity"]
    slots: list[_CritiqueSlot] = []
    for lens in pending:
        attempt = rounds.get(lens.value, 0)
        depth = rt.config.review.depth_for(lens)
        wanted = max(1, depth - len(completed.get(lens.value, set())))
        try:
            slate = roles.critic_slate(
                _critic_roster(state, rt),
                rt.identities,
                lens,
                author_identity,
                used.get(lens.value, set()),
                depth=wanted,
                # `attempt` counts this lens's tries on this artifact, so once the pool
                # is exhausted each further attempt lands on a different model.
                rotation=attempt,
            )
        except roles.RosterExhausted as exc:
            log.warning("lens %s has no eligible critic: %s", lens.value, exc)
            slots.append(
                _CritiqueSlot(
                    lens=lens,
                    alias="(none)",
                    attempt=attempt + 1,
                    unstaffed_reason=str(exc)[:400],
                )
            )
            continue
        for offset, alias in enumerate(slate):
            slots.append(_CritiqueSlot(lens=lens, alias=alias, attempt=attempt + offset + 1))
    return slots


def _critique(state: State, rt: Runtime) -> dict:
    pending = [Lens(v) for v in state.get("pending_lenses") or [lens.value for lens in LENSES]]
    question = state["question"]
    report_text = state["report"]
    artifact_hash = state["artifact_hash"]
    author_identity = state["author_identity"]

    used = {k: set(v) for k, v in (state.get("used_critics") or {}).items()}
    # Count of tries per lens on this artifact. Unlike `used`, this keeps climbing after
    # the eligible pool is exhausted, so rule-2 retries keep rotating (docs/convergence.md)
    # rather than freezing `attempt` — and so the rotation index passed to `critic_slate`.
    rounds: dict[str, int] = dict(state.get("critique_rounds") or {})
    results = _lens_results(state)

    run_date = state.get("run_date")
    # RB-010: this pass's `LensResult`s are stamped `confirm_state` below, once each
    # result already exists — a label the controller attaches to what came back, never
    # an input the critic's prompt (built above from `pending_lenses` alone) can see.
    confirming = bool(state.get("confirming", False))
    slots = _critic_slots(state, rt, pending)
    # Keyed by artifact hash and merged rather than replaced, exactly as `used_critics`
    # is: the shipped draft on a non-accepted terminal need not be the last one written,
    # so an earlier round's coverage has to survive the rounds after it
    # (D-observed-source-coverage).
    coverage_by_artifact: dict[str, dict] = dict(state.get("source_coverage", {}))
    # The draft this one replaced, for the shrink finding (D-no-shrink-discharge). Tracked
    # here, per artifact hash, so a re-critique of the same draft keeps its baseline.
    seen = state.get("draft_seen") or {}
    if seen.get("hash") == artifact_hash:
        previous_report = state.get("draft_previous")
    else:
        previous_report = seen.get("text")
        # Once per draft, on its first critique pass: how many shrink findings the evidence
        # lens will mint against it. Integers only (RA-016). It is its own event rather
        # than a field of `generate`, which is written before any critique exists.
        if _read_first(rt) and previous_report and rt.config.review.shrink_finding:
            rt.store.event(
                "shrink_check",
                artifact_hash=artifact_hash,
                **excerpt.citation_changes(previous_report, report_text),
                shrink_findings=len(
                    triage.mechanical_shrink_issues(
                        previous_report,
                        report_text,
                        report_mod.parse(report_text),
                        state.get("read_log"),
                        min_overlap=rt.config.review.shrink_min_overlap,
                        limit=rt.config.search.max_source_urls,
                    )
                ),
            )

    # Once per draft: how many address-less citation findings the evidence lens mints against
    # it. Integers only (RA-016). Recorded on a draft's first critique pass, like shrink_check.
    if seen.get("hash") != artifact_hash and _no_address_finding(rt):
        _structure = report_mod.parse(report_text)
        rt.store.event(
            "no_address_check",
            artifact_hash=artifact_hash,
            no_address_entries=len(
                triage.unaddressed_cited_entries(
                    report_text, _structure, limit=rt.config.search.max_source_urls
                )
            ),
            no_address_findings=len(
                triage.mechanical_no_address_issues(
                    report_text, _structure, limit=rt.config.search.max_source_urls
                )
            ),
        )

    # Once per draft: the counts behind the net-loss finding the completeness lens mints
    # (D-no-unread-source-drop). Integers only (RA-016).
    refuted = _claim_refuted(state)
    peak = _cited_read_peak(state)
    if seen.get("hash") != artifact_hash and _source_loss_finding(rt):
        rt.store.event(
            "source_loss_check",
            artifact_hash=artifact_hash,
            cited_read=len(
                triage.read_cited_sources(
                    report_text,
                    None,
                    state.get("read_log"),
                    limit=rt.config.search.max_source_urls,
                    exclude=refuted,
                )
            ),
            cited_read_peak=peak or 0,
            source_loss_findings=len(
                triage.mechanical_source_loss_issues(
                    report_text,
                    report_mod.parse(report_text),
                    state.get("read_log"),
                    peak,
                    fraction=rt.config.review.source_loss_fraction,
                    limit=rt.config.search.max_source_urls,
                    exclude=refuted,
                )
            )
            if _source_loss_issues_apply(rt)
            else 0,
        )

    # Once per draft: the counts behind the absence-claim finding (D-absence-claim-check).
    # Integers only (RA-016).
    if seen.get("hash") != artifact_hash and _absence_check(rt):
        structure = report_mod.parse(report_text)
        backed = frozenset(state.get("absence_backed") or ())
        claims = triage.absence_claim_sentences(structure)
        rt.store.event(
            "absence_check",
            artifact_hash=artifact_hash,
            absence_claims=len(claims),
            absence_backed=sum(1 for *_, s in claims if triage.absence_key(s) in backed),
            absence_findings=len(triage.mechanical_absence_issues(structure, backed))
            if not _search_budget_spent(rt)
            else 0,
        )

    # Every claim-check verdict this pass produced, reduced after the pool to the run's
    # refuted-source set (D-no-unread-source-drop).
    verdicts: list = []

    def work(slot: _CritiqueSlot) -> LensResult:
        if slot.unstaffed_reason is not None:
            result = LensResult(
                lens=slot.lens,
                artifact_hash=artifact_hash,
                critic_alias="(none)",
                critic_identity="(none)",
                artifact_author_identity=author_identity,
                failed=True,
                failure_reason=slot.unstaffed_reason,
                failure_class="unstaffed",
                attempt=slot.attempt,
            )
            return result.model_copy(update={"confirm_state": True}) if confirming else result
        # Set here, inside the pool's thread: a context variable set around `pool.map`
        # would not reach it.
        with call_purpose(f"critic:{slot.lens.value}"):
            result = _critique_one(
                rt,
                slot.lens,
                slot.alias,
                question,
                report_text,
                artifact_hash,
                author_identity,
                slot.attempt,
                run_date=run_date,
                coverage_sink=coverage_by_artifact,
                read_log=state.get("read_log"),
                previous_report=previous_report,
                cited_read_peak=peak,
                claim_refuted=refuted,
                verdict_sink=verdicts,
                absence_backed=frozenset(state.get("absence_backed") or ()),
            )
        return result.model_copy(update={"confirm_state": True}) if confirming else result

    # Bounded by `max_concurrency` exactly as before — review depth multiplies the
    # number of calls a pass makes, not the load it puts on the proxy at any instant.
    with ThreadPoolExecutor(max_workers=rt.config.budgets.max_concurrency) as pool:
        fresh = list(pool.map(work, slots))

    # Before anything from this pass is recorded: a deferral re-runs the whole pass on
    # resume, and an audit trail holding this attempt's critiques as well as the resumed
    # one's would show one pass as two.
    _defer_if_account_refused(rt, results, fresh)

    for result in fresh:
        # Appended, never replaced: at depth > 1 a lens holds several independent
        # reviews of the same artifact, and a failed one stays on the record so the
        # audit trail shows what was attempted. Only completed reviews are counted
        # (triage skips failures), so a lingering failure can neither add an issue
        # nor mint a clean record.
        results.setdefault(result.lens.value, []).append(result.model_dump(mode="json"))
        used.setdefault(result.lens.value, set()).add(result.critic_identity)
        rounds[result.lens.value] = rounds.get(result.lens.value, 0) + 1
        rt.store.critique(artifact_hash, result.lens.value, result.attempt, result)
        rt.store.event(
            "critique",
            lens=result.lens.value,
            critic=result.critic_identity,
            artifact_hash=artifact_hash,
            failed=result.failed,
            failure_reason=result.failure_reason,
            failure_class=result.failure_class,
            issues=len(result.issues),
        )

    strikes, sidelined = _record_strikes(state, rt, fresh)
    return {
        "lens_results": results,
        "used_critics": {k: sorted(v) for k, v in used.items()},
        "critique_rounds": rounds,
        "source_coverage": coverage_by_artifact,
        "draft_seen": {"hash": artifact_hash, "text": report_text},
        "draft_previous": previous_report,
        "claim_refuted": _merge_refuted(state.get("claim_refuted"), claimcheck.source_standing(verdicts)),
        "critic_strikes": strikes,
        "sidelined_critics": sidelined,
    }


# --------------------------------------------------------------------- triage


def _triage(state: State, rt: Runtime) -> dict:
    cfg = rt.config
    results = _flat_results(state)
    artifact_hash = state["artifact_hash"]

    # Suppression (D-writer-disputes) is applied ONCE, here, before anything is counted — so
    # tally, clean records, defects and the stagnation signature all see the same
    # filtered stream. Only `upheld` adjudications suppress.
    adjudications = [
        AdjudicationRecord.model_validate(r) for r in state.get("adjudications", [])
    ]
    upheld = dispute_mod.suppression_keys(adjudications)
    results, suppressed = triage.suppress(results, upheld)
    for entry in suppressed:
        rt.store.event("suppression", artifact_hash=artifact_hash, **entry)

    # A lens is incomplete when it has no *completed* review of this artifact — not
    # when one of several reviews failed (D-front-loaded-depth). At review depth 1 the two
    # readings coincide, which is the behaviour rules 2/3 were written against.
    lenses_failed = len(triage.unreviewed_lenses(results))
    per_category, totals = triage.tally(results)
    material = triage.material_count(totals)
    round_no = state.get("round", 0)

    prev_material = state.get("prev_material", -1)
    delta = 0 if prev_material < 0 else material - prev_material

    signature = list(triage.signal_signature(per_category))
    prev_signature = [tuple(x) for x in state.get("prev_signature", [])]
    stagnation = (
        state.get("stagnation_count", 0) + 1
        if signature and [tuple(s) for s in signature] == prev_signature
        else 0
    )

    # Clean records accumulate across re-critiques of the SAME hash; a new hash
    # resets them in `_generate`.
    existing = [CleanRecord.model_validate(r) for r in state.get("clean_records", [])]
    fresh = [r for r in triage.clean_records(results) if r not in existing]
    records = existing + fresh

    status = roles.lens_statuses(
        _critic_roster(state, rt),
        rt.identities,
        state["author_identity"],
        artifact_hash,
        records,
        {k: set(v) for k, v in state.get("used_critics", {}).items()},
    )
    acceptance = acceptance_state(status, material)

    view = triage.build_view(
        per_category=per_category,
        totals=totals,
        delta_material_vs_prev=delta,
        lenses_failed=lenses_failed,
        round_no=round_no,
        min_ticks=cfg.budgets.min_ticks,
        hard_cap=cfg.budgets.hard_cap,
        roster_size=len(set(rt.identities.values())),
        lens_cleared={s.lens: s.cleared_count for s in status},
        acceptance=acceptance,
        polish_used=state.get("polish_used", 0),
        polish_cap=cfg.budgets.polish_cap,
        stagnation_count=stagnation,
        cycle_detected=detect_cycle(state.get("hash_history", []), cfg.budgets.cycle_period),
    )

    overruled = dispute_mod.overruled_keys(adjudications)
    defects = [d.model_dump(mode="json") for d in triage.to_defects(results, overruled)]
    rt.store.view(round_no, view)
    rt.store.event(
        "triage",
        artifact_hash=artifact_hash,
        material=material,
        # The severity tuple the shipped-round selection actually reads, alongside the
        # scalar `material` it used to be alone here. Without it the choice of round is
        # unauditable from the trail: two independent reviews of production runs could
        # not tell a considered selection from a bug, because `material` does not say how
        # many of the issues were blocking (D-latest-unblocked-selection).
        blocking=totals.blocking,
        major=totals.major,
        minor=totals.minor,
        lenses_failed=lenses_failed,
        cleared={s.lens.value: s.cleared_count for s in status},
        acceptance=acceptance,
    )

    scoreboard = [
        *state.get("scoreboard", []),
        {
            "round": round_no,
            "artifact_hash": artifact_hash,
            "blocking": totals.blocking,
            "major": totals.major,
            "minor": totals.minor,
            "report": state["report"],
            # The defect list belongs to *this* artifact. Carried on the row so that
            # when finalize ships an earlier draft than the terminal one, it can hand
            # the export that draft's own defects rather than the terminal round's —
            # the same per-artifact keying the clean records already have (issue #93).
            "defects": defects,
        },
    ]

    return {
        "round": round_no,
        "view": view.model_dump(mode="json"),
        "defects": defects,
        "clean_records": [r.model_dump(mode="json") for r in records],
        "prev_material": material,
        "prev_signature": signature,
        "stagnation_count": stagnation,
        "scoreboard": scoreboard,
        # Audit-side raiser identities per surviving material issue: consumed only
        # by arbiter *eligibility* (deterministic code), never by any prompt (D-writer-disputes).
        "defect_provenance": triage.defect_provenance(results),
        # The citation set `defects` were raised against, captured now — before the next
        # `generate` can revise `report` and add a URL of its own (D-dispute-evidence-prior-draft).
        "defect_citation_scope": fetch.extract_source_urls(state["report"]),
    }


# --------------------------------------------------------------- orchestrate


def _orchestrate_call(client: LLMClient, alias: str, view: OrchestratorView) -> bool:
    """The blind LLM's entire interface. It takes an OrchestratorView and returns a
    boolean. There is deliberately no parameter through which content could arrive."""
    try:
        with call_purpose("orchestrator"):
            rec = client.structured(
                alias,
                system=prompts.ORCHESTRATOR_SYSTEM,
                user=prompts.orchestrator_user(view.model_dump_json(indent=2)),
                schema=OrchestratorRecommendation,
                max_tokens=4000,
            )
    except (ModelCallError, MalformedOutputError):
        return False  # no recommendation ⇒ no polish; the LLM can only *enable* rule 9
    return rec.polish_recommended


def _orchestrate(state: State, rt: Runtime) -> dict:
    view = OrchestratorView.model_validate(state["view"])
    alias = rt.config.roster.orchestrator_alias
    recommended = _orchestrate_call(rt.client, alias, view)
    rt.store.event("orchestrate", polish_recommended=recommended)
    return {"polish_next": recommended}


# ----------------------------------------------------------------- controller


def _empty_view(cfg: Config, round_no: int) -> OrchestratorView:
    """A zeroed view for the one case where the controller must decide before any
    critique has run: a generator that died on the first draft."""
    return OrchestratorView(
        counts={},
        totals=SeverityCounts(),
        delta_material_vs_prev=0,
        lenses_failed=0,
        round=round_no,
        min_ticks=cfg.budgets.min_ticks,
        hard_cap=cfg.budgets.hard_cap,
        roster_size=0,
        lens_cleared={lens.value: 0 for lens in LENSES},
        acceptance="none",
        polish_used=0,
        polish_cap=cfg.budgets.polish_cap,
        stagnation_count=0,
        cycle_detected=False,
    )


def _control(state: State, rt: Runtime) -> dict:
    cfg = rt.config
    # The controller owns *every* termination, including a dead generator — so the
    # fatal path routes through here rather than jumping to finalize (RA-020).
    view = (
        OrchestratorView.model_validate(state["view"])
        if state.get("view")
        else _empty_view(cfg, state.get("round", 0))
    )
    results = _flat_results(state)
    records = [CleanRecord.model_validate(r) for r in state.get("clean_records", [])]

    # These defaults only matter on the fatal-before-any-draft path; every other
    # path has a real artifact by the time control runs.
    author_identity = state.get("author_identity", "(none)")
    artifact_hash = state.get("artifact_hash", "")

    status = roles.lens_statuses(
        _critic_roster(state, rt),
        rt.identities,
        author_identity,
        artifact_hash,
        records,
        {k: set(v) for k, v in state.get("used_critics", {}).items()},
    )

    ci = ControllerInput(
        view=view,
        fatal=state.get("fatal", False),
        fatal_reason=state.get("fatal_reason"),
        run_id=state["run_id"],
        artifact_hash=artifact_hash,
        artifact_hash_history=state.get("hash_history", []),
        author_identity=author_identity,
        lens_status=status,
        critique_attempts_remaining=state.get("critique_attempts_remaining", 0),
        confirmation_attempts_remaining=state.get("confirmation_attempts_remaining", 0),
        polish_recommended=state.get("polish_next", False),
        stagnation_limit=cfg.budgets.stagnation_limit,
        cycle_period=cfg.budgets.cycle_period,
        rewrites_used=state.get("rewrites_used", 0),
        rewrite_cap=cfg.budgets.rewrite_cap,
    )

    decision = decide(ci)
    if decision.rule == 2:
        # the concrete failed lenses are operational detail the table abstracts over
        decision = decision.model_copy(
            update={"recritique_lenses": triage.unreviewed_lenses(results) or list(LENSES)}
        )

    rt.store.decision(view.round, decision)
    rt.store.event(
        "control",
        rule=decision.rule,
        action=decision.action,
        terminal=decision.terminal_status,
        note=decision.note,
    )
    # The audit trail is per-run and stays on disk; these lines are the only account of
    # a run's shape that reaches container stdout, and therefore log aggregation. A run
    # that aborts after exhausting its critique budget used to be indistinguishable, from
    # outside, from one that shipped an answer.
    if decision.action == "terminal" and decision.terminal_status != "accepted":
        log.warning(
            "run %s terminal=%s at round %d (rule %d): %s",
            rt.store.run_id,
            decision.terminal_status,
            view.round,
            decision.rule,
            decision.note,
        )
    else:
        log.info(
            "run %s round %d: rule %d -> %s (%s)",
            rt.store.run_id,
            view.round,
            decision.rule,
            decision.action,
            decision.note,
        )

    out: dict = {"decision": decision.model_dump(mode="json")}
    if decision.action == "recritique":
        out["pending_lenses"] = [lens.value for lens in decision.recritique_lenses]
        if decision.rule == 2:
            out["critique_attempts_remaining"] = state["critique_attempts_remaining"] - 1
            out["confirming"] = False
        else:
            out["confirmation_attempts_remaining"] = (
                state["confirmation_attempts_remaining"] - 1
            )
            # Rule 8 only: the controller-side label RB-010 describes, set here — after
            # the decision is made, never before or during the model call that follows —
            # so `_critique` can stamp `LensResult.confirm_state` post-hoc without the
            # prompt it builds from `pending_lenses` ever reflecting it.
            out["confirming"] = True
    elif decision.action == "generate":
        out["polish_next"] = decision.polish
        if decision.polish:
            out["polish_used"] = state.get("polish_used", 0) + 1
        out["full_rewrite_next"] = decision.full_rewrite
        if decision.full_rewrite:
            out["rewrites_used"] = state.get("rewrites_used", 0) + 1
            # Load-bearing. `stagnation_count` is what selected this rule; leaving it at
            # the limit means the very next tick re-fires rule 13 and spends the whole
            # rewrite budget in consecutive ticks without ever letting a rewritten draft
            # be judged on its own signal.
            out["stagnation_count"] = 0
    else:
        out["terminal_status"] = decision.terminal_status
    return out


def _route_control(state: State) -> str:
    decision = Decision.model_validate(state["decision"])
    return {"generate": "generate", "recritique": "critique", "terminal": "finalize"}[
        decision.action
    ]


# -------------------------------------------------------------------- finalize


def _sourcing_label(rt: Runtime, observed: dict | None) -> str:
    """What this run may claim about its citations — measured, not configured.

    `search.verify_sources: true` used to produce *consensus-reviewed with verified
    sourcing* on every run that had it switched on, whatever the fetches actually
    returned. The label now states the observed coverage of the *shipped* draft, so an
    enabled feature can no longer imply a completeness the run did not reach
    (D-observed-source-coverage).

    The two non-verification arms are unchanged: neither claims verification, so neither
    was overstating anything. Their coverage is still recorded and still rendered — the
    export says how many entries went unchecked — it just does not need a new label to
    stop being false.
    """
    if not rt.verify_sources:
        return (
            "consensus-reviewed with retrieved sourcing"
            if rt.search_enabled
            else "consensus-reviewed with in-artifact sourcing (no external retrieval)"
        )
    if not observed:
        # Verification was on and no evidence lens ever completed on this draft. Saying
        # so is the honest answer; falling back to the old label would make the absence
        # of a measurement read as a passing one.
        return (
            "consensus-reviewed; source verification was enabled but no coverage was "
            "recorded for the shipped draft"
        )
    return f"consensus-reviewed — {fetch.coverage_sentence(observed)}"


def _finalize(state: State, rt: Runtime) -> dict:
    status = state.get("terminal_status") or "aborted"
    board = state.get("scoreboard", [])

    if status in ("accepted", "converged_unconfirmed"):
        text = state.get("report", "")
        chosen_round = state.get("round", 0)
        defects = state.get("defects", [])
    elif board:
        # Never ship the last draft *because* it is last. Which draft ships is
        # `review.selection` (D-latest-unblocked-selection): `fewest_defects`, the code
        # default, ranks on the weighted severity score; `latest_unblocked` keeps the
        # rounds with the fewest blocking issues and ships the latest of those, for a
        # deployment whose operator judges major and minor counts on near-identical
        # patched artifacts to be critic variance. Either way each artifact is scored
        # on its most-critiqued triage rather than its first (RC-002,
        # `latest_scores_per_artifact`).
        from .controller import latest_scores_per_artifact, select_shipped_index

        rows = latest_scores_per_artifact(board)
        idx = select_shipped_index(
            [(b["blocking"], b["major"], b["minor"]) for b in rows],
            rt.config.review.selection,
        )
        text = rows[idx]["report"]
        chosen_round = rows[idx]["round"]
        # The defects that annotate the shipped report must be the ones raised against
        # *it*, not against whatever draft the loop stopped on — on a non-accepted
        # terminal those differ (issue #93). The chosen row carries its own defect set;
        # a row written before this field existed has none, and the export keys on hash
        # and says so rather than substituting the terminal round's.
        defects = rows[idx].get("defects", [])
    else:
        text = state.get("report", "")
        chosen_round = state.get("round", 0)
        defects = state.get("defects", [])

    artifact_hash = report_mod.artifact_hash(text) if text else None
    # Stamp each outstanding defect with the artifact it belongs to, so an export can
    # filter to the shipped draft exactly as `_reviewers` filters the clean records —
    # one keying discipline for both annotation surfaces (issue #93).
    outstanding = [{**d, "artifact_hash": artifact_hash} for d in defects]

    # Keyed on the *shipped* artifact, for the same reason the defect list is: a
    # non-accepted terminal can ship an earlier round, and that round's bibliography is
    # the one the reader is holding (D-observed-source-coverage). No entry means no
    # evidence lens ever ran on this draft, which is reported as "not recorded" rather
    # than as zero coverage or as none needed.
    observed = (state.get("source_coverage") or {}).get(artifact_hash or "")

    view = state.get("view", {})
    summary = {
        "run_id": state["run_id"],
        "terminal_status": status,
        "rounds": state.get("round", 0),
        "chosen_round": chosen_round,
        "artifact_hash": artifact_hash,
        "final_view": view,
        "clean_records": state.get("clean_records", []),
        "outstanding_defects": outstanding,
        "source_coverage": observed,
        "warnings": state.get("warnings", []),
        "note": Decision.model_validate(state["decision"]).note if state.get("decision") else "",
        # The build that *finalized* this run. A resume may legitimately cross a deploy —
        # `_run_fingerprint` deliberately does not pin the build — so this names one build,
        # not all of them. The `startup` events in events.jsonl are the full list
        # (docs/run-provenance.md).
        "build": build_identity().as_dict(),
        "label": _sourcing_label(rt, observed),
    }
    rt.store.final(text, summary)
    rt.store.event("finalize", **{k: v for k, v in summary.items() if k != "final_view"})
    return {"terminal_status": status, "report": text}


# ----------------------------------------------------------------------- graph


def build_graph(rt: Runtime):
    graph = StateGraph(State)
    graph.add_node("intake", lambda s: _intake(s, rt))
    graph.add_node("generate", lambda s: _generate(s, rt))
    graph.add_node("adjudicate", lambda s: _adjudicate(s, rt))
    graph.add_node("critique", lambda s: _critique(s, rt))
    graph.add_node("triage", lambda s: _triage(s, rt))
    graph.add_node("orchestrate", lambda s: _orchestrate(s, rt))
    graph.add_node("control", lambda s: _control(s, rt))
    graph.add_node("finalize", lambda s: _finalize(s, rt))

    graph.add_edge(START, "intake")
    graph.add_conditional_edges(
        "intake", _route_intake, {"generate": "generate", "critique": "critique"}
    )
    # A dead generator still terminates *through* the controller, so the run gets a
    # recorded rule-1 decision and a normal audit trail rather than a silent exit.
    # The adjudicate node sits on the one-way generate→critique edge (D-writer-disputes): it
    # introduces no new cycle, and a shutdown between the two nodes resumes here
    # with `pending_disputes` intact.
    graph.add_conditional_edges(
        "generate",
        lambda s: "control" if s.get("fatal") else "adjudicate",
        {"adjudicate": "adjudicate", "control": "control"},
    )
    graph.add_edge("adjudicate", "critique")
    graph.add_edge("critique", "triage")
    graph.add_edge("triage", "orchestrate")
    graph.add_edge("orchestrate", "control")
    graph.add_conditional_edges(
        "control",
        _route_control,
        {"generate": "generate", "critique": "critique", "finalize": "finalize"},
    )
    graph.add_edge("finalize", END)
    return graph


def _recursion_limit(config: Config) -> int:
    """Size the graph's step budget from the *loop's* own bounded transitions.

    A flat limit can bite before the controller's budgets do: rule 2 and rule 8 each
    re-enter critique → triage → orchestrate → control without generating, so a
    small `hard_cap` with large retry budgets could hit LangGraph's ceiling and raise
    instead of terminating at rule 3 or 11.
    """
    b = config.budgets
    laps = b.hard_cap + b.polish_cap + b.critique_attempts + b.confirmation_attempts + 2
    return max(100, laps * 6 + 10)


def _run_fingerprint(config: Config, question: str, seed: str | None) -> str:
    """What a resumed run must still be: the same question, the same seed, the same
    roster and the same budgets. Resuming a checkpoint under different inputs would
    answer a question nobody asked."""
    import hashlib

    payload = json.dumps(
        {
            "question": question,
            "seed_hash": report_mod.artifact_hash(seed) if seed else None,
            "roster": config.roster.model_dump(),
            "budgets": config.budgets.model_dump(),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class ResumeMismatch(RuntimeError):
    """The stored run was started with different inputs than this invocation."""


class GracefulStop(RuntimeError):
    """The process was asked to shut down and the run stopped at a node boundary.

    Not a failure: the checkpoint is durable and the run is resumable from exactly
    where it paused. Carries the run id so callers can say how to pick it back up.
    """

    def __init__(self, message: str, run_id: str) -> None:
        super().__init__(message)
        self.run_id = run_id


def _checkpointer(rt: Runtime):
    """A per-run SQLite checkpoint next to the audit trail. Best-effort: an
    unavailable checkpointer costs resumability, never correctness."""
    try:
        import sqlite3

        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError:  # pragma: no cover - optional dependency
        log.warning("langgraph-checkpoint-sqlite is unavailable; this run is not resumable")
        return None
    conn = sqlite3.connect(rt.store.dir / "state.sqlite", check_same_thread=False)
    return SqliteSaver(conn)


def run(
    config: Config,
    question: str,
    seed: str | None = None,
    run_id: str | None = None,
    checkpointer: Any | None = None,
    client: LLMClient | None = None,
    stop: threading.Event | None = None,
    seed_format: str | None = None,
    seed_source: str | None = None,
    seed_warnings: list[str] | None = None,
    owner: str | None = None,
) -> dict:
    """`seed` is markdown. Callers holding a PDF, a .docx or a URL convert it first
    with `ingest`, at the edge, and pass the provenance it returns through the
    `seed_*` parameters.

    `owner` is the identity this run belongs to, and is what makes a CLI run visible
    in the web interface. It stays out of `_run_fingerprint` on purpose: the
    fingerprint guards against a run resuming under changed *inputs*, and who owns a
    run is not one — attributing an existing run must never cost it its checkpoint.
    """
    rt = build_runtime(config, run_id, client)
    if owner:
        rt.store.owner(owner)
    checkpointer = checkpointer if checkpointer is not None else _checkpointer(rt)
    compiled = build_graph(rt).compile(checkpointer=checkpointer)
    invoke_config = {
        "recursion_limit": _recursion_limit(config),
        "configurable": {"thread_id": rt.store.run_id},
    }

    # Resumability is the point of the checkpointer: this is a slow local-model
    # system, and losing an hour of critique to a dropped connection is the failure
    # mode that matters. An unfinished thread continues from its last completed node;
    # a fresh one starts at intake.
    #
    # `config`, deliberately, and never `rt.config`: a roster degraded by an unreachable
    # provider (D-degraded-roster) is a property of this attempt, not of the run's
    # identity. Fingerprinting what the attempt settled for would make the *recovery*
    # look like changed inputs — the run would resume fine while the outage lasted and
    # then hit `ResumeMismatch` the moment the provider came back, which is the one
    # moment it should have been able to finish properly.
    fingerprint = _run_fingerprint(config, question, seed)
    initial: State | None = {
        "run_id": rt.store.run_id,
        "question": question,
        "seed": seed,
        "seed_format": seed_format,
        "seed_source": seed_source,
        "seed_warnings": list(seed_warnings or []),
        "fingerprint": fingerprint,
    }
    if checkpointer is not None:
        snapshot = compiled.get_state(invoke_config)
        stored = snapshot.values.get("fingerprint")
        if stored and stored != fingerprint:
            raise ResumeMismatch(
                f"run '{rt.store.run_id}' was started with a different question, seed, "
                f"roster or budget set; refusing to resume it under new inputs"
            )
        if snapshot.next:
            log.info("resuming run %s at %s", rt.store.run_id, snapshot.next)
            rt.store.event("resume", resumed_at=list(snapshot.next))
            initial = None
        elif snapshot.values.get("terminal_status"):
            log.info("run %s already terminated", rt.store.run_id)
            return {**snapshot.values, "run_dir": str(rt.store.dir), "run_id": rt.store.run_id}

    final = _drive(compiled, initial, invoke_config, rt, stop)
    final["run_dir"] = str(rt.store.dir)
    final["run_id"] = rt.store.run_id
    return final


def _drive(compiled: Any, initial: State | None, invoke_config: dict, rt: Runtime,
           stop: threading.Event | None) -> dict:
    """Run the graph, stopping at a node boundary if asked to shut down.

    This is `invoke()` unrolled. Streaming is the only way to observe "a node just
    completed and its result is checkpointed", which is the one instant where stopping
    is free — the node's model calls are paid for and persisted, and the resume picks up
    at the next node. Stopping anywhere else either discards work already paid for or
    persists a half-finished node as though it were complete.

    `durability="sync"` is deliberate but not a bug fix. The default is `"async"`, which
    hands the checkpoint write to a background executor awaited as the *next* step runs;
    closing the stream cleanly still flushes it, because the executor is shut down as the
    loop's ExitStack unwinds. Both modes were measured here and both keep the work.
    What `"sync"` removes is the dependency on that teardown ordering — the checkpoint is
    already durable when we observe the node completing, rather than durable because
    something else cleans up correctly afterwards. At minutes per node, an inline sqlite
    write is free, so the weaker guarantee buys nothing.

    Deliberately not finer-grained: `_critique` fans out across lenses, and
    short-circuiting the ones that have not started yet would checkpoint a partially
    critiqued round as if it were whole.
    """
    final: dict | None = None
    stream = compiled.stream(initial, config=invoke_config, stream_mode="values",
                             durability="sync")
    with closing(stream):
        for values in stream:
            final = values
            if stop is not None and stop.is_set():
                pending = list(compiled.get_state(invoke_config).next)
                log.info("pausing run %s at %s for shutdown", rt.store.run_id, pending)
                rt.store.event("pause", reason="shutdown", next=pending)
                raise GracefulStop(
                    f"run '{rt.store.run_id}' paused for shutdown before {pending or 'the end'}; "
                    f"it resumes from this point",
                    rt.store.run_id,
                )

    if final is None:  # pragma: no cover - stream always yields at least the input
        raise RuntimeError(f"run '{rt.store.run_id}' produced no state")
    return final
