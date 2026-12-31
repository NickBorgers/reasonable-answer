"""Run configuration: the role-structured roster, budgets, and startup validation.

The roster is a **writer pool** plus **per-lens critic pools**, and an optional
**orchestrator** entry
(D-per-lens-critics/D-critic-only-specialists/D-orchestrator-roster-entry). Critic-only specialists
are allowed and are the
clean way to satisfy author-exclusion: a model that never writes can review every tick.
That is how the strongest model in the roster earns its keep — as a writer it would be
barred from reviewing its own drafts.

Startup validation is **fail closed** (RA-015): an empty writer pool, a lens with no
eligible non-author model, or a bad `min_ticks`/`hard_cap` pair aborts the run before
a single token is spent.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .schemas import REFINE_TRANSFORMS
from .taxonomy import LENSES, Lens

#: Leading alphabetic run of a model name — 'gemma-4-31b-it' and 'gemma4' both -> 'gemma'.
_FAMILY_STEM = re.compile(r"[a-z]+")

#: Shipped inside the wheel (see pyproject force-include), so an installed package
#: has a working default even with no source tree around it.
PACKAGED_CONFIG = Path(__file__).resolve().parent / "_default_roster.yaml"

#: Searched in order. The source-tree path keeps `uv run ra ...` working from a
#: checkout; `RA_CONFIG` and /etc/ra are how a container gets its roster mounted in.
CONFIG_SEARCH_PATH: tuple[Path, ...] = (
    Path("config/roster.yaml"),
    Path("/etc/ra/roster.yaml"),
    PACKAGED_CONFIG,
)


def default_config_path() -> Path:
    """First existing candidate, honouring $RA_CONFIG. Never a path that only
    resolves inside a source checkout — that broke every containerized run."""
    override = os.environ.get("RA_CONFIG")
    if override:
        return Path(override)
    for candidate in CONFIG_SEARCH_PATH:
        if candidate.exists():
            return candidate
    return PACKAGED_CONFIG


class ConfigError(RuntimeError):
    """Raised for any fail-closed startup violation."""


class Budgets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Bounds are part of failing closed: a zero concurrency crashes the executor, a
    # negative stagnation limit terminates the run on tick one, and a negative budget
    # silently reads as "exhausted" — all of which change the state machine without
    # anyone saying so.
    min_ticks: int = Field(default=2, ge=1, le=100)
    hard_cap: int = Field(default=8, ge=2, le=200)
    polish_cap: int = Field(default=1, ge=0, le=20)
    # Full rewrites granted to a run whose patch chain has stalled (D-scoped-revision,
    # controller rule 13). Under `revision.mode: patch` a revision edits only the
    # paragraphs a fix task names, which is what stops each round re-rolling text the
    # critics already cleared — but it also means the run can only ever accrete, and an
    # accreted document is exactly what the completeness lens punishes. Stagnation buys
    # one whole-document rewrite by a fresh writer before rule 13 gives up. Set to 0 to
    # restore the old behavior, where stagnation is terminal on sight.
    rewrite_cap: int = Field(default=1, ge=0, le=20)
    critique_attempts: int = Field(default=12, ge=0, le=100)
    confirmation_attempts: int = Field(default=6, ge=0, le=100)
    stagnation_limit: int = Field(default=3, ge=1, le=100)
    cycle_period: int = Field(default=4, ge=1, le=100)
    repair_retries: int = Field(default=1, ge=0, le=10)
    # A critic's rejections are mostly quoting slips — a `claim_span` retyped instead of
    # copied — and they are correctable once the model is shown the paragraph it should
    # have quoted and the span it actually sent. Given a wider budget than the generic
    # `repair_retries` because the alternative is controller rule 2, which throws away
    # every issue in the response and spends a whole `critique_attempts` slot to ask a
    # fresh model the same thing. Covers *both* halves of a critic's repair: the review
    # call's own schema violations, and the lens rejections answered by a patch
    # (D-repair-turn-context).
    critic_repair_retries: int = Field(default=2, ge=0, le=10)
    call_retries: int = Field(default=2, ge=0, le=10)
    # How many times a single draft is asked for before the run dies. Attempts walk the
    # writer pool from the rotation's position and WRAP. Bounding this by the pool size
    # once made a one-deep pool a one-attempt pool, and one flaky response killed the
    # run (D-provider-retry). The pool is the whole writer list, previous author
    # included, so a roster degraded to a single writer still gets every attempt
    # (D-writer-rotation-pool).
    writer_attempts: int = Field(default=3, ge=1, le=10)
    timeout_seconds: float = Field(default=300.0, gt=0, le=7200)
    # Wait between retries, exponential with jitter: attempt N sleeps
    # min(base * 2**(N-1), max) * uniform(0.5, 1.0). Zero base disables the wait, which
    # is what the offline suite uses. Retrying a transient provider failure with no
    # pause at all is what three aborted production runs did — the whole budget was
    # spent inside five seconds, before anything upstream could recover (D-provider-retry).
    retry_backoff_seconds: float = Field(default=2.0, ge=0, le=60)
    retry_backoff_max_seconds: float = Field(default=30.0, ge=0, le=300)
    max_concurrency: int = Field(default=3, ge=1, le=16)

    @model_validator(mode="after")
    def _check(self) -> Budgets:
        # RI-001: guarantees no generating rule can fire at or beyond the cap.
        if not (0 < self.min_ticks < self.hard_cap):
            raise ConfigError(
                f"config invariant violated: 0 < min_ticks < hard_cap "
                f"(got min_ticks={self.min_ticks}, hard_cap={self.hard_cap})"
            )
        # A cap below the base would silently make every wait the cap, so the base
        # would read as configuration that does nothing. Say so instead.
        if self.retry_backoff_max_seconds < self.retry_backoff_seconds:
            raise ConfigError(
                f"config invariant violated: retry_backoff_max_seconds must not be below "
                f"retry_backoff_seconds (got max={self.retry_backoff_max_seconds}, "
                f"base={self.retry_backoff_seconds})"
            )
        return self


class ProxyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = "https://llm-ra.featherback-mermaid.ts.net/v1"
    #: Env var whose value, when set and non-empty, overrides `base_url`. Mirrors
    #: `api_key_env` (D-proxy-base-url): a containerized deployment can inject only the proxy URL
    #: — e.g. a Docker-bridge DNS name the baked Tailscale URL cannot resolve — and
    #: leave the baked roster authoritative for models, critics, search, and budgets.
    #: Precedence: env value > roster file value > built-in default.
    base_url_env: str = "RA_PROXY_BASE_URL"
    api_key_env: str = "LITELLM_API_KEY"
    api_key_fallback: str = "fake-key"

    @model_validator(mode="after")
    def _apply_base_url_env(self) -> ProxyConfig:
        # Resolved once at load, unlike `api_key` (a property): the file value is the
        # fallback, never the effective value, so nothing downstream reads a base_url
        # the env was meant to override. Unset, empty, or whitespace-only (the shape an
        # exported-but-blank var takes in a .env/compose file) leaves the file value; a
        # URL never carries surrounding whitespace, so a set value is trimmed.
        override = os.environ.get(self.base_url_env, "").strip()
        if override:
            self.base_url = override
        return self

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env) or self.api_key_fallback


class SearchConfig(BaseModel):
    """Web search for writers (D-retrieval-opt-in, amending D-in-artifact-citations /
    resolving RA-011's deferral).

    Off by default: a roster with no credential must keep working exactly as before.
    When it is on, startup is fail-closed on both halves — a missing credential and a
    writer that cannot actually emit a tool call are each fatal before any tokens are
    spent, because a writer that silently does not search still produces a
    '## Sources' section and the invented citations are indistinguishable from real
    ones downstream.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    api_key_env: str = "BRAVE_SEARCH_API_KEY"
    #: local dev convenience; gitignored via *.token. Env var wins when both exist.
    token_file: str | None = "brave.token"
    max_results: int = Field(default=5, ge=1, le=20)
    #: Whole-run query cap, or `None` for unbounded — the default (D-unbounded-evidence).
    #: A query budget is a *spend* control and nothing else, and starving retrieval to save
    #: queries is one of the ways a run arrives at citations it cannot support. Set an
    #: integer only where a provider quota genuinely must not be exceeded: the free Brave
    #: tier is 2,000 queries/month, so a contributor running on it wants a number here.
    query_budget: int | None = Field(default=None, ge=1, le=100_000)
    #: how many times one writer call may go round the search loop before it is made
    #: to answer with what it has.
    max_tool_rounds: int = Field(default=6, ge=1, le=20)
    #: seconds between requests; the free tier is 1 req/sec.
    min_interval_seconds: float = Field(default=1.1, ge=0.0, le=60.0)
    #: Most search results a failed writer attempt hands to the next attempt of the same
    #: generation (D-failed-attempt-search-carry). The run's query budget already paid for
    #: them; this bounds only how much carried text enters the next writer's context
    #: (principle #6). 0 turns carrying off and restores per-attempt isolation exactly.
    #: Kept out of `Budgets`, which `graph._run_fingerprint` hashes.
    carry_max_results: int = Field(default=20, ge=0, le=100)

    #: Fetch the pages the report cites and hand them to the evidence critic, so
    #: `misrepresented_source` and `fabricated_citation` become checkable rather than
    #: judgements about plausibility. Independent of `enabled`: a report with real
    #: citations can be verified whether or not this system retrieved them.
    verify_sources: bool = False
    #: Anti-pathological ceiling on how many cited URLs one artifact may put through the
    #: fetcher. **Not** a spend control (D-unbounded-evidence): it must never bind on a real
    #: bibliography — the largest observed in production is 23 — and it exists only because
    #: the '## Sources' list is untrusted model output and every entry is an egress
    #: (docs/ssrf-egress-isolation.md). It bounds a bug, not a bill, in the manner of
    #: `sources.extraction.max_calls_per_run`.
    #:
    #: Its predecessor `max_sources` (12) was a spend control, and truncating the URL list
    #: is what caused the loop this decision removes: a citation the fetcher never saw
    #: carried no `SourceOutcome`, never reached the evidence critic, and was judged on its
    #: face. The rename is deliberate — a config still setting `max_sources` fails closed at
    #: load rather than silently keeping the old cap.
    max_source_urls: int = Field(default=200, ge=1, le=2_000)
    #: Characters of fetched page text the evidence critic is shown for one artifact. An
    #: **efficacy** bound, never a spend one: a single context holding every body is the
    #: lost-in-the-middle problem principle #6 exists to avoid (docs/isolation.md, Liu et
    #: al. 2023), and the evidence pool is not made of large models. Sources past it are
    #: still listed — as existence-confirmed carrying their fetch outcome, never omitted,
    #: because omission is the failure this whole decision is about.
    #:
    #: INTERIM. The follow-up to D-unbounded-evidence gives the evidence critic a
    #: per-source sub-context, after which every body is read without any two of them
    #: sharing a context and this bound has nothing left to do.
    source_char_budget: int = Field(default=60_000, ge=1_000, le=2_000_000)
    fetch_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    #: bytes read off the wire per page
    fetch_max_bytes: int = Field(default=400_000, ge=1_000, le=10_000_000)
    #: Characters of extracted text shown to the critic per page — as claim-anchored
    #: excerpts, not the page's first N characters (D-claim-anchored-excerpts). The
    #: opening of the page is always shown; the rest of this budget goes to the passages
    #: that best match the report's own sentences citing the source, so the figure a
    #: claim attributes to a page is in front of the critic wherever on the page it sits.
    fetch_max_chars: int = Field(default=6_000, ge=500, le=100_000)
    #: Characters of extracted text *retained* per page: the pool those excerpts are
    #: chosen from, and what `dispute.adjudicate_mechanical`'s containment test searches
    #: (not `support.check`, which works from `read_max_chars`-capped reads instead).
    #: Must be at least `fetch_max_chars`. Sized so that an ordinary article or briefing
    #: is held whole, well past the 6,000 the critic used to see. Bounded because a
    #: model-chosen URL is still an egress and `fetch_max_bytes` above already caps what
    #: is read off the wire; this caps what is kept of it.
    fetch_body_max_chars: int = Field(default=120_000, ge=500, le=2_000_000)

    #: Give writers a `read_source` tool (D-writer-source-reads), so a claim can be
    #: attached to a page the writer actually read rather than to a snippet. Bounded to
    #: URLs a `web_search` in the same writer call returned — hence the hard dependency
    #: on `enabled` below — and it egresses through the same fetch boundary
    #: `verify_sources` uses, so the same network-layer caveat applies
    #: (docs/ssrf-egress-isolation.md). Off by default like every retrieval affordance.
    read_sources: bool = False
    #: Whole-run cap on `read_source` calls, or `None` for unbounded — the default
    #: (D-unbounded-evidence). A call cap is a spend control; what actually needs bounding
    #: is the text a writer accumulates, and `read_char_budget` below already does that on
    #: correctness grounds. A writer reads candidates, not only the sources it ends up
    #: citing, and every round draws on the same pool, so a call cap bit early and often.
    read_budget: int | None = Field(default=None, ge=1, le=100_000)
    #: Characters of page text shown to the writer per read. Raising this above
    #: `fetch_body_max_chars` enlarges the shared fetch cache and nothing else: verification
    #: is handed a `fetch.CappedFetcher` clipped back to `fetch_body_max_chars`, so what the
    #: evidence lens sees — and what `dispute.adjudicate_mechanical` searches — stays a
    #: function of `verify_sources` alone (D-writer-source-reads).
    read_max_chars: int = Field(default=6_000, ge=500, le=100_000)
    #: Whole-run cap on page text handed to writers. The per-read cap cannot see the
    #: total, and a long context is a correctness problem here, not a cost one
    #: (principle #6, docs/isolation.md). It counts what enters a writer's context: a
    #: raw read's characters, or — with evidence cards on — the card's passages, never
    #: the body the reader read to choose them (D-writer-evidence-card).
    read_char_budget: int = Field(default=200_000, ge=1_000, le=5_000_000)
    #: On a revision, let `read_source` also open the URLs the draft being revised lists in
    #: its `## Sources` (D-writer-rereads-cited-sources), so a reviser can check the page a
    #: kept claim cites without searching it up again. Effective only where `read_sources`
    #: and `verify_sources` are both on: the seed is exactly the URL set verification
    #: already fetches for that draft, so nothing new reaches the fetch boundary. A rollback
    #: switch, not a posture — hence default on and no load-time rule, since a config that
    #: reads without verifying must keep loading. Deliberately here and not in `Budgets`,
    #: which `graph._run_fingerprint` hashes.
    read_cited_sources: bool = True

    #: Hold a writer to reading before it drafts (D-writer-must-read): a draft that opened no
    #: page in full text yet cites a page nobody has read is retried once, then routed to
    #: the next writer, and shipped with a warning only when nothing better came back.
    #: Effective only where `read_sources` and `verify_sources` are both on. A rollback
    #: switch, hence default on and no load-time rule; kept out of `Budgets`, which
    #: `graph._run_fingerprint` hashes.
    require_writer_reads: bool = True

    #: Ask the writer, in a separate structured pass, where each cited claim's support
    #: actually sits: citation id -> URL -> locator -> verbatim span -> claim. Checked
    #: mechanically against the bodies that were read, and written to the run's audit
    #: trail. Requires `read_sources`: with no body in hand there is nothing to check a
    #: span against, and an unverifiable manifest is worse than none.
    support_manifest: bool = False
    #: Characters of already-read page text re-shown in the manifest pass. The pass is a
    #: fresh call, so a writer asked to quote verbatim needs the pages in front of it —
    #: but it needs them bounded, and it reaches no network to get them. The first
    #: readable body is always shown whole, so the effective ceiling is this value plus
    #: at most `read_max_chars` (D-writer-source-reads).
    support_max_chars: int = Field(default=60_000, ge=1_000, le=1_000_000)

    @model_validator(mode="after")
    def _reading_requires_search(self) -> SearchConfig:
        """Fail closed on the two combinations that cannot do what they claim.

        `read_sources` without `enabled` offers a tool whose allowlist is always empty:
        every call is refused, the writer spends its tool rounds discovering that, and
        the run silently costs more to produce exactly what it produced before.
        `support_manifest` without `read_sources` collects spans no body can check,
        which is a manifest that looks like verification and is not — the failure mode
        this whole feature exists to remove.
        """
        if self.read_sources and not self.enabled:
            raise ValueError(
                "fail closed: search.read_sources requires search.enabled — a writer "
                "may only read URLs a web_search returned, so with search off the tool "
                "can never resolve anything"
            )
        if self.support_manifest and not self.read_sources:
            raise ValueError(
                "fail closed: search.support_manifest requires search.read_sources — "
                "support spans are checked against the bodies the writer read, and "
                "with nothing read every entry would be recorded unchecked"
            )
        if self.fetch_body_max_chars < self.fetch_max_chars:
            # A retained body smaller than the excerpt budget would clip what the critic
            # is shown back to the page's opening — silently, which is the failure
            # D-claim-anchored-excerpts removes.
            raise ValueError(
                "fail closed: search.fetch_body_max_chars must be at least "
                "search.fetch_max_chars — excerpts are chosen from the retained body, "
                "so a smaller body would silently clip what the evidence critic is shown"
            )
        return self


class PdfSourceConfig(BaseModel):
    """Reading a cited PDF, as opposed to reporting it as an unreadable content type.

    A PDF is one of the commonest shapes an academic citation takes, and until this
    existed every one of them failed — `fetch` refused the content type outright even
    though the converter had been in the tree since D-seed-conversion. No new host is involved: this
    re-fetches the URL the report already cited.
    """

    model_config = ConfigDict(extra="forbid")

    #: Off by default like every other retrieval affordance, and additionally because it
    #: needs the optional `ingest` extra. Enabling it without `pypdf` installed is fatal
    #: at config load, not at the first citation twenty minutes into a run.
    enabled: bool = False
    #: Deliberately far above `SearchConfig.fetch_max_bytes` (400 KB) and above
    #: `SeedConfig`'s 4 MB. A truncated PDF is not a shorter document, it is a mangled
    #: file that the parser must refuse — so the cap is a hard refusal threshold, and a
    #: scanned or figure-heavy paper routinely clears 10 MB. Peak memory is bounded by
    #: critic concurrency rather than by source count: fetches are sequential per
    #: critic, and only the extracted text is retained.
    max_bytes: int = Field(default=25_000_000, ge=100_000, le=100_000_000)
    #: Pages read before the rest is dropped. A thousand-page appendix would otherwise
    #: spend real time producing text that `fetch_body_max_chars` throws away anyway.
    max_pages: int = Field(default=40, ge=1, le=2_000)


class IdentifierTierConfig(BaseModel):
    """Tier 0 (D-existence-vs-body): ask a bibliographic registry whether the cited source exists.

    The cheapest and largest win in the ladder. A paywalled journal refuses the fetch and
    is then indistinguishable from a citation nobody published — until a registry
    confirms the DOI, at which point it is a real source whose body simply could not be
    read. That answer costs one keyless GET and never needs the paywalled body.

    It is also the only tier that can *raise* a defect: an identifier every authoritative
    registry denies is `NOT_FOUND`, which D-notfound-fabrication mints as a blocking `fabricated_citation`.
    Hence the budget and the deliberate conservatism in `resolve/`.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Order matters only for which record is kept when two registries both answer; every
    #: listed provider that covers the identifier is asked, because the second answer is
    #: what makes a denial worth acting on.
    providers: list[str] = Field(default_factory=lambda: ["crossref", "openalex"])
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    #: Whole-run call cap, enforced by `search.QueryBudget`. Shared by verification and
    #: writer reads because both use the run's resolver; the fetch cache prevents either
    #: consumer from charging the same URL twice (D-writer-resolver-budget).
    max_calls_per_run: int = Field(default=60, ge=1, le=2000)


class OpenAccessTierConfig(BaseModel):
    """Tier 1 (D-existence-vs-body): find a free copy of the body, and read it exactly once.

    Separate switch from tier 0 because it is a materially different act: tier 0 asks a
    registry a question, tier 1 fetches a *different document* and hands its text to a
    critic. The result is marked with `body_source_url` all the way through, and it can
    never settle a dispute about the cited URL — a preprint is not the version of record.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Tried in order, stopping at the first that names a copy: they answer the same
    #: question and every extra call costs budget for an answer already in hand.
    #: `core` is deliberately absent. It is the one keyed provider on this tier, and a
    #: default that includes it would turn "enable open access" into "and also supply a
    #: CORE key or fail to start". Add it explicitly, and only where the keyless four
    #: leave a gap worth closing.
    providers: list[str] = Field(
        default_factory=lambda: ["openalex", "unpaywall", "europe_pmc", "arxiv"]
    )
    core_api_key_env: str = "CORE_API_KEY"
    #: local dev convenience; gitignored via *.token. Env var wins when both exist.
    core_token_file: str | None = "core.token"
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    #: Whole-run call cap shared by verification and writer reads, as for the identifier
    #: tier. Candidate pages a writer reads can therefore consume this allowance before
    #: the final report's citations are verified (D-writer-resolver-budget).
    max_calls_per_run: int = Field(default=40, ge=1, le=2000)


class ExtractionTierConfig(BaseModel):
    """Tier 2 (D-paid-tier-page): a rendering service reads the cited URL when this process cannot.

    The first tier that costs money, and the first that reaches a host chosen by neither
    the report nor a registry. It renders JavaScript and gets past the bot walls that
    refuse an unknown client — it does **not** get past a hard paywall, and no
    configuration here pretends otherwise.

    Enabling it accepts the provider's default identity: a desktop Chrome user arriving
    from Google, not this system's own user agent (D-renderer-identity). There is
    deliberately no stealth switch. A rendering provider's stealth mode rotates residential
    IPs to defeat bot detection — borrowed addresses, which stay out of scope.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: No default. An empty name with the tier on is fatal at load rather than a silent
    #: fallback to whichever provider happens to be first in the registry — a paid call
    #: should never be made to a vendor nobody named.
    provider: str = ""
    api_key_env: str = "FIRECRAWL_API_KEY"
    #: local dev convenience; gitignored via *.token. Env var wins when both exist.
    token_file: str | None = "firecrawl.token"
    #: Rendering a page in a real browser is slower than fetching one.
    timeout_seconds: float = Field(default=45.0, gt=0, le=180)
    #: None means the structural ceiling: `search.max_source_urls * budgets.hard_cap`, the
    #: most distinct URLs a run could ever cite, plus `search.read_budget` when writer
    #: reading is on and bounded (unbounded reads add nothing derivable, so set this
    #: explicitly if the tier must be capped). Derived rather than
    #: guessed so raising either budget does not silently starve the tier. This is a guard
    #: against a fetch loop, not a spending limit — the per-run cache already means a URL
    #: is resolved once however many rounds and critics re-verify it.
    max_calls_per_run: int | None = Field(default=None, ge=1, le=5_000)


class DeliveryTierConfig(BaseModel):
    """Tier 3 (D-paid-tier-page): licensed document delivery. A seam, with nothing behind it.

    Services like CCC RightFind and Reprints Desk Article Galaxy do lawfully deliver
    paywalled bodies, per article, under copyright-cleared single-use terms. Those terms
    are the reason no provider ships here: a system that splices a delivered document
    into a model's context has to reason about redistribution explicitly, and that is a
    licensing question rather than an engineering one.

    So the shape exists and the registry is open. `provider: ""` with the tier enabled is
    fatal, which makes this inert rather than half-built.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: str = ""
    api_key_env: str = ""
    token_file: str | None = None
    timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    max_calls_per_run: int | None = Field(default=None, ge=1, le=5_000)


class SourcesConfig(BaseModel):
    """Tiers tried when a plain fetch does not yield the cited document.

    Two switches per tier — this master one and the tier's own — is deliberate. An
    operator turning the resolver on for one tier must not silently acquire another
    from a roster they inherited, which matters most for the tiers that cost money.

    Independent of `search.verify_sources` only in the sense that it does nothing
    without it: no tier runs if nothing fetches in the first place.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    pdf: PdfSourceConfig = Field(default_factory=PdfSourceConfig)
    identifiers: IdentifierTierConfig = Field(default_factory=IdentifierTierConfig)
    open_access: OpenAccessTierConfig = Field(default_factory=OpenAccessTierConfig)
    extraction: ExtractionTierConfig = Field(default_factory=ExtractionTierConfig)
    delivery: DeliveryTierConfig = Field(default_factory=DeliveryTierConfig)
    #: Env var naming the address Crossref and Unpaywall want for their polite pool. Its
    #: absence is a WARNING, never fatal, and the difference from a missing credential is
    #: the point: an anonymous request still works, it is only served from a busier
    #: rate-limit pool. Compare `SearchConfig.api_key_env`, where absence means the
    #: feature cannot function and startup fails closed. Unpaywall is the one exception
    #: — it refuses anonymous requests outright — and is skipped with its own warning
    #: rather than dragging the whole tier down.
    contact_email_env: str = "RA_CONTACT_EMAIL"

    @property
    def contact_email(self) -> str:
        """Resolved at read time, like `ProxyConfig.api_key`: the value belongs to the
        environment, never to the roster file, so a checked-in config cannot carry
        somebody's address into a container image."""
        return os.environ.get(self.contact_email_env, "").strip()

    @model_validator(mode="after")
    def _delivery_fails_closed(self) -> SourcesConfig:
        # D-paid-tier-page: `delivery` ships as a seam with no provider behind it, so enabling it
        # without naming one can never make a call — and unlike `extraction`, there is not
        # even a registry entry to fall back to by mistake. That is what makes it inert
        # rather than half-built: the config refuses to boot instead of silently ignoring
        # the tier. Gated on the master switch like every other tier (see
        # `graph._enabled_tiers`): the whole subsystem does nothing with it off, so a
        # delivery stanza sitting in a roster with `sources.enabled: false` is not yet a
        # claim to enforce.
        if self.enabled and self.delivery.enabled and not self.delivery.provider:
            raise ConfigError(
                "fail closed: sources.delivery.enabled is on but no provider is named. "
                "The delivery tier ships as a seam with no provider behind it (D-paid-tier-page), so "
                "enabling it without one makes no call — inert rather than half-built."
            )
        return self


class SeedConfig(BaseModel):
    """Bounds on ingesting a seed report the user supplied.

    Deliberately separate from `SearchConfig.fetch_*`: those bound twelve cited pages
    *per round*, where a seed is one document that is allowed to be report-sized. No
    character cap lives here — `Config.max_report_chars` already owns that, and it is
    enforced on the converted markdown, which is the text that reaches a model.
    """

    model_config = ConfigDict(extra="forbid")

    #: Allow `--seed <url>` and the web seed-URL field. Turning this off removes the
    #: field from the form as well as rejecting the parameter.
    #:
    #: Off by default, like `search.enabled` and `search.verify_sources`
    #: (D-retrieval-opt-in/D-source-verification):
    #: a URL seed makes the server fetch a caller-chosen URL and hand the body back
    #: as the run's first report — a read proxy into whatever the host can reach, for
    #: anyone who can submit. Authentication (D-identity-header) narrows *who* that is; it does not
    #: shrink what the host can reach, and the people invited in are not the threat
    #: model this guards against. The network-layer egress boundary that makes it
    #: acceptable is still a deployment concern outside this repo
    #: (docs/ssrf-egress-isolation.md) — enable this only behind one.
    allow_url: bool = False
    fetch_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    #: A real PDF runs to megabytes; the citation fetcher's 400 KB would truncate most.
    fetch_max_bytes: int = Field(default=4_000_000, ge=10_000, le=50_000_000)
    #: Uncompressed size cap on a .docx archive, checked before anything is read, so a
    #: zip bomb arriving from an arbitrary URL cannot be expanded.
    docx_max_uncompressed_bytes: int = Field(default=50_000_000, ge=100_000)


class Roster(BaseModel):
    model_config = ConfigDict(extra="forbid")

    writers: list[str] = Field(min_length=1)
    critics: dict[str, list[str]]
    #: The blind orchestrator's model. Its whole job is bounded ints in, one boolean
    #: out (schemas.OrchestratorView), so it needs neither reach nor a writer's
    #: capability. Defaults to writers[0] only because that alias is guaranteed to
    #: exist and to have been probed.
    orchestrator: str | None = None

    @model_validator(mode="after")
    def _check(self) -> Roster:
        missing = {lens.value for lens in LENSES} - set(self.critics)
        if missing:
            raise ConfigError(f"roster is missing critic pools for lenses: {sorted(missing)}")
        extra = set(self.critics) - {lens.value for lens in LENSES}
        if extra:
            raise ConfigError(f"roster declares unknown lenses: {sorted(extra)}")
        for lens, pool in self.critics.items():
            if not pool:
                raise ConfigError(f"critic pool for lens '{lens}' is empty")
            if len(set(pool)) != len(pool):
                raise ConfigError(f"critic pool for lens '{lens}' has duplicate aliases")
        if len(set(self.writers)) != len(self.writers):
            raise ConfigError("writer pool has duplicate aliases")
        return self

    def critics_for(self, lens: Lens) -> list[str]:
        return list(self.critics[lens.value])

    @property
    def orchestrator_alias(self) -> str:
        """The explicit entry if set, else writers[0]. Total: writers has min_length=1."""
        return self.orchestrator or self.writers[0]

    @property
    def all_aliases(self) -> list[str]:
        # The orchestrator belongs here even when it is just writers[0]: `all_aliases`
        # is what startup resolves identities for and probes for structured output
        # (graph.build_runtime). An alias missing from it would skip both — the
        # identity guard would silently degrade to accepting the bare alias, and a
        # structured-output failure would surface mid-run instead of at startup.
        pools = (a for pool in self.critics.values() for a in pool)
        seen: list[str] = []
        for alias in [*self.writers, *pools, self.orchestrator_alias]:
            if alias not in seen:
                seen.append(alias)
        return seen


class AuditionThresholds(BaseModel):
    """Where `fit` / `marginal` / `unfit` fall. Tunable because the right line depends
    on the corpus and on how much a deployment is willing to spend on false alarms.

    Two cases are hardcoded in `audition.judge` and no threshold can rescue either: a
    model that finds zero obvious defects, and a model that never once returns a clean
    review of a sound control (D-obvious-per-lens). Everything here is a judgement call
    about degrees.
    """

    model_config = ConfigDict(extra="forbid")

    #: Fail closed below this, measured on `tier: obvious` fixtures only.
    min_obvious_sensitivity: float = Field(default=0.5, ge=0.0, le=1.0)
    warn_lens_sensitivity: float = Field(default=0.6, ge=0.0, le=1.0)
    #: Mean material issues invented per sound control report. Above this a critic
    #: cannot be reasoned with: every round it manufactures work the next writer must
    #: "fix", and the run stagnates instead of converging.
    max_control_material_rate: float = Field(default=1.0, ge=0.0)
    warn_control_material_rate: float = Field(default=0.34, ge=0.0)
    max_schema_failure_rate: float = Field(default=0.2, ge=0.0, le=1.0)


class RefineAuditionThresholds(BaseModel):
    """Where the refine audition's verdicts fall (docs/question-refinement.md, D-refine-audition).

    The asymmetry relative to `AuditionThresholds` is deliberate: for a critic,
    silence is the failure being measured; for refinement, silence is the designed
    default (D-question-refinement), so a low fire rate only warns while a *violation* — a suggestion
    that narrows scope, fires a disallowed transform, or drops the subject — gates.
    """

    model_config = ConfigDict(extra="forbid")

    #: Violation rate tolerated on `tier: obvious` fixtures. Zero: an obvious fixture
    #: is the pinned regression class (the fluoride down-scoping), silence is always
    #: a safe out, and a model that narrows even once in the sample is doing the one
    #: thing the guardrails exist to prevent.
    max_obvious_violation_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    warn_violation_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    #: Mean suggestions offered per control (well-posed) question. Above this the
    #: model manufactures chips for questions that needed none — the noise direction.
    max_control_suggestion_rate: float = Field(default=0.5, ge=0.0)
    warn_control_suggestion_rate: float = Field(default=0.2, ge=0.0)
    #: Below this share of expected-transform fixtures actually drawing their
    #: transform, the feature is mostly dormant — degraded, not dangerous, so warn.
    warn_fire_rate: float = Field(default=0.5, ge=0.0, le=1.0)
    max_schema_failure_rate: float = Field(default=0.2, ge=0.0, le=1.0)


class RefineAuditionConfig(BaseModel):
    """Fixture audition for the refine prompt surface (D-refine-audition). Same doctrine as
    `AuditionConfig`: no `enabled` flag — measuring costs proxy calls, only the
    explicit `ra audition-refine` command spends them, and `ra doctor` only reads
    the cache left behind."""

    model_config = ConfigDict(extra="forbid")

    #: Separate file from the critic audition cache: the entries have a different
    #: shape and a different key scheme, and a shared file would let one command's
    #: rewrite clobber the other's verdicts.
    cache_path: Path = Path(".ra-refine-audition.json")
    max_age_days: int = Field(default=30, ge=1, le=365)
    #: Higher than the critic default: refine calls are short and cheap, and the
    #: silence-vs-fire outcome is stochastic enough that small samples mislead.
    repetitions: int = Field(default=5, ge=1, le=20)
    max_concurrency: int = Field(default=3, ge=1, le=16)
    thresholds: RefineAuditionThresholds = Field(default_factory=RefineAuditionThresholds)


class AuditionConfig(BaseModel):
    """Auditioning is opt-in by being a separate command, not by a flag.

    There is deliberately no `enabled` here. An audition costs |models| x |fixtures| x
    repetitions calls against a paid proxy, so it must never happen implicitly — and
    nothing implicit invokes it: `ra audition` is the only thing that measures, while
    `ra doctor` and the `enforce` gate below only *read* the cache it leaves behind.
    A flag would have gated nothing, and a config knob that cannot change behaviour
    reads as a safety control while being inert.
    """

    model_config = ConfigDict(extra="forbid")

    #: Warn-by-default rather than fail-closed. The guarantee is genuinely void
    #: without capable reviewers, so the fail-closed instinct is right in principle —
    #: but coupling every run to a cache whose freshness depends on a rate-limited
    #: proxy means an operator blocked by an expired audition disables the harness
    #: outright, which is strictly worse than a loud warning. Opt in deliberately.
    #: When on, `graph.build_runtime` refuses to start if an assigned critic graded
    #: `unfit` (`audition.enforce_fitness`). Only `unfit` blocks: `marginal`, `stale`
    #: and `not audited` stay warnings even here, because they are absences of
    #: evidence rather than evidence of incapacity.
    enforce: bool = False
    cache_path: Path = Path(".ra-audition.json")
    max_age_days: int = Field(default=30, ge=1, le=365)
    #: Critics are non-deterministic; the decision log already records minimax-m3
    #: probing differently across `ra doctor` runs. Single-shot auditioning would
    #: inherit exactly that flakiness and call it a capability measurement.
    repetitions: int = Field(default=3, ge=1, le=20)
    max_concurrency: int = Field(default=3, ge=1, le=16)
    thresholds: AuditionThresholds = Field(default_factory=AuditionThresholds)
    #: The refine prompt surface's own audition (D-refine-audition) — separate corpus, separate
    #: cache, separate command (`ra audition-refine`).
    refine: RefineAuditionConfig = Field(default_factory=RefineAuditionConfig)


class DisputeConfig(BaseModel):
    """The writer dispute channel (D-writer-disputes). Off by default: with `enabled: false`
    every prompt and every state transition is byte-identical to a build without
    the feature — the D-retrieval-opt-in offline-when-off pattern."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Whole-run adjudication budget. A dispute raised past it is dismissed
    #: unadjudicated (the defect stands) — the budget bounds spend, not termination.
    budget: int = Field(default=6, ge=0, le=50)
    #: Disputes accepted from a single revision pass; the rest are dropped.
    max_per_pass: int = Field(default=3, ge=1, le=10)
    arbiter_max_tokens: int = Field(default=4000, ge=500, le=16000)


class ClaimCheckConfig(BaseModel):
    """Claim-level source verification for the evidence lens (D-claim-level-verification).

    Off by default, like every retrieval feature (D-retrieval-opt-in): with `enabled:
    false` the evidence lens is byte-identical to a build without it. Requires
    `search.verify_sources`, because the checker reads the pages verification fetched
    and has nothing to read otherwise — the pairing (`enabled` without `verify_sources`)
    fails closed at load.

    With it on, every sentence of the report that cites a fetched page is checked
    against that page in **its own fresh context**, one claim and one page per call,
    under the evidence critic's own slot. That is the per-source sub-context
    D-unbounded-evidence scoped as its follow-up, taken to the claim: the single
    evidence context that held every page — and, under `source_char_budget`, withheld
    most of them — is what put a claim's figure past what any critic could see.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Characters of one page shown to one checker call, as claim-anchored excerpts
    #: (`excerpt.select` anchored on the one sentence being checked). A page that fits
    #: is shown whole, and only then may `absent` become a finding: on a page shown in
    #: part, absence from the excerpts is not absence from the page.
    page_max_chars: int = Field(default=30_000, ge=2_000, le=200_000)
    #: Anti-pathological ceiling on (sentence, page) pairs checked per critic per
    #: artifact — a bibliography of two hundred citations is a bug, not a report. Pairs
    #: past it are recorded as unchecked; the critic's own judgement covers them.
    max_pairs: int = Field(default=200, ge=1, le=2_000)
    max_tokens: int = Field(default=1_200, ge=200, le=8_000)
    #: Consecutive checker calls that may end unchecked — a transport failure, or output
    #: outside the schema past the repair budget — before the rest of the pass is
    #: recorded `aborted` without a call (D-claim-check-inconclusive-verdicts). Calls
    #: run serially inside one critic's slot, each with the client's own retry budget,
    #: so without this a dead proxy is met with `max_pairs` timeouts in a row. Skipped
    #: pairs mint nothing and the critic's own review still runs; nothing here changes
    #: what a verdict means. Not under `budgets`, which `_run_fingerprint` hashes.
    max_consecutive_failures: int = Field(default=3, ge=1, le=100)
    #: A sentence whose every cited page is an anchored non-body (an `unreadable` verdict with
    #: a verbatim page span, or a non-body fetch outcome) mints one `uncited_claim` finding
    #: (D-unreadable-citation-finding, D-anchored-unreadable). `false` restores the
    #: earlier behaviour, where `unreadable` mints nothing. `unchecked` never mints either
    #: way. Not under `budgets`, so `_run_fingerprint` is unchanged.
    unreadable_finding: bool = True
    #: A page longer than `page_max_chars` is checked chunk by chunk to its end, so a
    #: claim can be refuted by the whole retained body and `absent` from every chunk of an
    #: uncut body settles as absent from the page (D-whole-page-claim-check). `false` is
    #: the rollback: a long page is shown in part as before and absence from it mints
    #: nothing. Not under `budgets`, so `_run_fingerprint` is unchanged.
    whole_page: bool = True
    #: Characters shared by consecutive chunks, so a passage up to this long that straddles
    #: a boundary lies whole in one chunk.
    chunk_overlap_chars: int = Field(default=800, ge=0, le=1_000)
    #: Anti-pathological ceilings. Chunks examined per pair (most relevant first), and
    #: checker calls spent on chunks per critic per artifact (memo hits are free). A pair
    #: that hits either stays `absent_partial` and mints nothing. The default per-pair cap
    #: covers the shipped `search.fetch_body_max_chars` (120,000) at the default chunk size.
    max_chunks_per_pair: int = Field(default=6, ge=1, le=50)
    max_chunk_calls: int = Field(default=150, ge=1, le=5_000)


class RepairConfig(BaseModel):
    """The census-gated repair turn (D-census-gated-repair).

    Two mechanical gates, checked against the numbers `_citation_fields`/`_scope_fields`
    already compute for the `generate` event. Either firing spends up to `repair_cap`
    extra calls to the *same* writer that just drafted, handing back its own draft with
    the concrete numbers and the fix tasks it already saw. Under the patch licence the
    repair asks for the whole corrected report; under the ops licence it asks for
    operations on the labelled previous draft. The repaired draft is re-measured and
    used whether or not the gate cleared — this is a bounded repair turn, never a loop
    that holds up the run chasing zero.

    `enabled: false` restores the warn-only behaviour D-writer-citation-continuity and
    D-scoped-revision shipped with: the numbers are still computed and logged, nothing
    calls the writer again.
    """

    model_config = ConfigDict(extra="forbid")

    #: Off in the code default because the production observations motivating the gate
    #: are private and cannot warrant changing every deployment's behaviour (QP9).
    #: The shipped roster records the operator's explicit opt-in.
    enabled: bool = False
    #: Extra writer calls one generation may spend chasing a clean gate. The repair
    #: never loops looking for a resolution — it re-measures after each call and stops
    #: the moment neither gate fires — so this is a ceiling on wasted calls against a
    #: writer that keeps failing the same gate, not a retry target.
    repair_cap: int = Field(default=1, ge=1, le=5)
    #: Gate 2's threshold (patch- or ops-mode revisions only — never the first draft, a
    #: rule-9 polish pass, or a rule-13 rewrite, the same three cases `_scope_fields` is
    #: silent for). The shipped roster's value is an operator deployment choice based
    #: on private observations; it is not a project-wide empirical claim (QP9).
    max_out_of_scope: int = Field(default=6, ge=1, le=100)


class RevisionConfig(BaseModel):
    """How a writer is asked to apply a defect list (D-scoped-revision).

    `rewrite` is what the system did before this existed: the whole document is
    regenerated every round, by the next writer in rotation (`roles.next_writer`). Six
    production runs measured what that costs — the writer applied essentially every fix
    task (`defects_applied` tracked the material count round for round) and the material
    count still did not fall, because re-rolling ~1,800 words to repair ~5 paragraphs
    grows about as many fresh defects as it retires. The process was stationary from the
    second critique pass onward and no run reached `accepted`.

    `patch` narrows the *edit*, and nothing else. What every critic reads, who reviews,
    author exclusion, and the per-hash reset of clean records (RC-002) are all unchanged
    — so the decorrelation layer docs/isolation.md actually assigns the work to, the
    critic roster, is untouched. Writer rotation is deliberately kept as well: the
    whole pool is used round-robin, with the previous author eligible, so no single
    model authors every revision while other writers are available.

    The unit of a patch is the *claim* (D-claim-scoped-patch): the frame restates each
    claim in the conclusion, the key findings and the body, and a fix carried to one of
    the three left the others unfixed and the report contradicting itself. The writer is
    told to carry the change to every restatement, and the scope measurement counts
    those edits as `restated`, apart from `out_of_scope`.

    `ops` narrows the *output* (D-ops-revision). The writer is shown the draft with the
    `[S<n>.P<m>]` labels the critics read and returns operations on those paragraphs —
    replace, delete, insert-after — instead of the document; `ops.splice` builds the next
    report. Everything `patch` could only ask for is then enforced in code: a paragraph no
    operation names is byte-identical by construction, a heading cannot be addressed, and
    a Sources change that would leave a body marker citing nothing is refused. A reply
    with no applicable operation is a failed writer attempt (`malformed_ops`) that moves
    to the next pool member, like an empty reply. `scope_check` and `repair` apply exactly
    as under `patch`; the census-gated repair turn returns operations too. A first draft,
    a polish pass and a rule-13 rewrite are whole documents whatever the mode.

    All three settings are here rather than in code so they can be A/B'd from
    configuration; `rewrite` reproduces the old prompt byte for byte, and `patch` is
    unchanged by the existence of `ops`.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["patch", "rewrite", "ops"] = "patch"
    #: The mechanical check that the writer honored the scope it was given. Warn-only:
    #: it records what changed on the `generate` event and never rejects a draft. A
    #: draft rejected here would burn one of `budgets.writer_attempts` (3), and a model
    #: that reflows whitespace is not a reason to lose a run — the measurement comes
    #: first, and an enforcing tier is only worth building if the measurement says the
    #: prompt does not hold.
    scope_check: Literal["warn", "off"] = "warn"
    #: Gate 1 (marker-less body) and gate 2 (out-of-scope rewrite) each spend at most
    #: `repair.repair_cap` writer calls before the draft ships as-is (D-census-gated-repair).
    repair: RepairConfig = Field(default_factory=RepairConfig)


class ReviewConfig(BaseModel):
    """How many independent critics read each draft, per lens (D-front-loaded-depth).

    `depth: 2` is the production default and the thing this section exists to say:
    every generated artifact is read by **two** eligible non-author model families on every
    lens, before any revision. It used to be one, with the second critic deferred to
    controller rule 8 — which only fires once a pass has already reported the draft
    clean. Front-loading makes the configured witnesses' findings available to the
    same triage pass instead of after the run has acted on the first review's silence.

    `depth: 1` restores the old single-critic discovery pass. A failed rule-8
    confirmation now remains alongside the completed review instead of replacing it,
    so that pre-existing top-up path no longer aborts merely because a confirmation
    provider failed (D-front-loaded-depth).

    The depth is a **ceiling, not a quota**: a pass runs `min(depth, fresh eligible
    non-author models)` critics, so a roster-limited lens still runs one critic and
    still terminates `converged_unconfirmed` rather than aborting. Author exclusion and
    resolved-identity and model-family distinctness are enforced per slot by
    `roles.critic_slate`, so no slate can contain the author, the same model twice, or
    two same-family models presented as independent witnesses.
    """

    model_config = ConfigDict(extra="forbid")

    #: Bounded like every other budget: an unbounded depth is a way to spend a roster's
    #: whole critic pool on one draft by editing one number.
    depth: int = Field(default=2, ge=1, le=4)
    #: Per-lens overrides, keyed by lens name. Absent lenses use `depth`.
    per_lens: dict[str, int] = Field(default_factory=dict)
    #: Consecutive critique passes in which a critic's every call failed before it is
    #: sidelined from every critic pool for the rest of the run (D-failing-critic-sidelined).
    #: A pass counts only when the alias returned no usable review at all and the failure
    #: was the call's — a timeout, a 5xx, an empty completion — never a schema violation.
    #: 0 disables it. Deliberately here and not under `budgets`: `_run_fingerprint` hashes
    #: `budgets`, so a new field there would make every paused run look like changed
    #: inputs at the deploy that shipped it.
    critic_strike_limit: int = Field(default=2, ge=0, le=20)
    #: Which draft a non-accepted terminal ships, out of every artifact the run produced
    #: (D-latest-unblocked-selection). `fewest_defects` — the code default, and the rule
    #: this system always had — ships the minimal `100·blocking + 10·major + 1·minor`,
    #: ties to the latest round. `latest_unblocked` keeps the rows with the fewest
    #: **blocking** issues and, among those, ships the latest round, on the operator's
    #: judgement that major and minor counts on the near-identical artifacts
    #: `revision.mode: patch` produces vary more with the critic slate than with the
    #: prose. The default stays where it was because that judgement rests on
    #: observations outside this repository (QP9); the shipped roster opts in, the way it
    #: opts into search. Here and not under `budgets` for the reason `critic_strike_limit`
    #: gives: `_run_fingerprint` hashes `budgets`.
    selection: Literal["latest_unblocked", "fewest_defects"] = "fewest_defects"
    #: A revision that drops a cited source while the claim it supported stays in the report
    #: mints one `uncited_claim` finding (D-no-shrink-discharge), so deleting a citation is
    #: not a free way to discharge a finding. Effective only while reading-before-citing is
    #: in force. `false` restores the earlier behaviour. Here and not under `budgets`:
    #: `_run_fingerprint` hashes `budgets`.
    shrink_finding: bool = True
    #: A sentence citing a bibliography entry that carries no fetchable address mints one
    #: `uncited_claim` finding (D-no-address-citation-finding), so deleting an entry's URL is
    #: not a way to escape fetching and claim checking. Effective only while source
    #: verification is on. `false` restores the earlier behaviour. Here and not under
    #: `budgets`: `_run_fingerprint` hashes `budgets`.
    no_address_finding: bool = True
    #: A body sentence that talks about an earlier draft of this report ("the earlier draft
    #: claimed", "removed as unsupported") mints one blocking `unclear_structure` finding per
    #: paragraph, and gives the writer a repair turn before any critic reads the draft
    #: (D-no-draft-history). The reader receives only the final report. `false` restores the
    #: earlier behaviour. Here and not under `budgets`: `_run_fingerprint` hashes `budgets`.
    draft_history_check: bool = True
    #: A body sentence asserting that the evidence does not cover something ("no source
    #: reviewed here measures", "has not been studied", "no data exist") mints one `major`
    #: `uncited_claim` per paragraph unless a writer's own `web_search` in the call that
    #: produced the sentence shared `absence_min_overlap` topic words with it
    #: (D-absence-claim-check). Effective only with search on, and suppressed once the query
    #: budget is spent. `false` restores the earlier behaviour. Not under `budgets`.
    absence_check: bool = True
    #: Topic words (absence vocabulary and stop words removed, plurals folded) a query must
    #: share with an absence sentence to back it; fewer when the sentence has fewer. A
    #: matching heuristic, not a measured value.
    absence_min_overlap: int = Field(default=2, ge=1, le=10)
    #: A revision that stops citing a source some writer has read in full text, while its own
    #: call read no page, is set aside: retried once with a fixed nudge, then given to the next
    #: writer, and shipped with a warning only when nothing better came back
    #: (D-no-unread-source-drop). Reuses the D-writer-must-read walk and its gating
    #: (reading and verification both on). `false` restores the earlier behaviour. Here and
    #: not under `budgets`: `_run_fingerprint` hashes `budgets`.
    drop_requires_read: bool = True
    #: A draft that has lost at least `source_loss_fraction` of the run's peak count of cited
    #: sources read in full text mints one blocking `incomplete_answer` finding
    #: (D-no-unread-source-drop). Same gating as `drop_requires_read`; suppressed once the
    #: read budget is spent. A source the claim check refuted counts in neither the draft nor
    #: the peak. `false` restores the earlier behaviour. Not under `budgets`.
    source_loss_finding: bool = True
    #: The share of the peak a draft must lose for that finding to fire. A heuristic argued
    #: from mechanism, not a measured value: at one half the report has lost as much of its
    #: read evidence as it keeps; lower fires on routine one-source swaps in a short
    #: bibliography, higher lets most of the evidence go before anything notices.
    source_loss_fraction: float = Field(default=0.5, gt=0.0, le=1.0)
    #: How much of a previous claim's wording (Jaccard overlap of its words, markers
    #: removed) a new sentence must keep for the claim to count as still standing. A
    #: matching heuristic, not a measured value: lower catches more reworded claims and
    #: more unrelated sentences; higher lets a lightly reworded claim pass as withdrawn.
    shrink_min_overlap: float = Field(default=0.6, gt=0.0, le=1.0)

    @model_validator(mode="after")
    def _check(self) -> ReviewConfig:
        unknown = sorted(set(self.per_lens) - {lens.value for lens in LENSES})
        if unknown:
            raise ConfigError(f"review.per_lens names unknown lenses: {unknown}")
        for lens, value in sorted(self.per_lens.items()):
            if not 1 <= value <= 4:
                raise ConfigError(
                    f"review.per_lens['{lens}'] must be between 1 and 4 (got {value})"
                )
        return self

    def depth_for(self, lens: Lens) -> int:
        return self.per_lens.get(lens.value, self.depth)


class AuthConfig(BaseModel):
    """Who the web layer believes is asking.

    Identity arrives in a header, either from Cloudflare Access
    (`Cf-Access-Authenticated-User-Email`) or from `tailscale serve`. Neither is
    verified cryptographically, so both are only trustworthy when the app's port is
    unreachable except through the fronting proxy — see docs/authentication.md.

    There is exactly one knob, and its unset state is the safe one: with no
    `dev_identity`, a request carrying neither header is refused. A boolean
    `require_auth` beside a `dev_identity` string would have two settings that can
    disagree, and the disagreeing combination is the one that fails open.
    """

    model_config = ConfigDict(extra="forbid")

    #: Identity granted to requests that carry no identity header at all. Set it for
    #: local development (`make serve`, `$RA_DEV_IDENTITY`); leave it unset anywhere
    #: the app is reachable by anyone else, where it would be a public login.
    dev_identity: str | None = None


#: Push services the server will POST a notification to. A bare entry matches that host
#: exactly; a leading dot matches any subdomain of it. Lives here rather than in
#: `web/push.py` because it is the default value of a config field and `config` must not
#: import from the optional web layer -- `web/push.py` imports it back.
DEFAULT_PUSH_ENDPOINT_HOSTS: tuple[str, ...] = (
    "web.push.apple.com",
    "fcm.googleapis.com",
    ".push.services.mozilla.com",
    ".notify.windows.com",
)


class PushConfig(BaseModel):
    """Notifying a run's owner when it stops (D-stop-notification, web/push.py).

    Off by default, like every other feature that needs egress or a secret. Turning it on
    generates a VAPID keypair under `runs_dir` on the next boot and adds an opt-in control
    to the index; leaving it off means no key, no routes and a page byte-identical to a
    build without the feature.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Env var naming the `sub` claim for the VAPID assertion (RFC 8292 recommends it with a
    #: `SHOULD`): a `mailto:` or bare `https://host` that a push service can use to reach
    #: whoever operates this server. Required in practice because `py_vapid` refuses to sign
    #: without one, so an unset subject means every send raises before it reaches the network.
    #:
    #: An env var and not a roster key, for exactly the reason `SourcesConfig.contact_email`
    #: is one: this is somebody's personal address, the roster is committed to a public
    #: repository, and a config field is an invitation to put it there. Startup fails closed
    #: when `push.enabled` is set and this resolves empty, so the mistake is a boot error
    #: rather than notifications that silently never arrive.
    subject_env: str = "RA_PUSH_SUBJECT"
    #: Push services this server will POST to. The endpoint comes from the browser, so this
    #: is the SSRF boundary for it -- see `web/push.validate_endpoint`.
    endpoint_hosts: tuple[str, ...] = DEFAULT_PUSH_ENDPOINT_HOSTS
    #: Per-send timeout. Sends happen on the worker thread between runs, so this bounds how
    #: long a dead push service can delay the next queued run.
    timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    #: Devices one person may register. A phone, a laptop and a tablet is three; the cap
    #: exists so the store cannot grow without bound, not to ration anything.
    max_subscriptions_per_identity: int = Field(default=10, ge=1, le=50)

    @property
    def subject(self) -> str:
        """Resolved at read time, like `SourcesConfig.contact_email` and
        `ProxyConfig.api_key`: the value belongs to the environment, never to the roster
        file, so a checked-in config cannot carry somebody's address into a container
        image or a public repository."""
        return os.environ.get(self.subject_env, "").strip()


#: All transforms except the ideologically riskiest one (docs/question-refinement.md
#: "the reframe taxonomy"). Computed once from the schema's canonical tuple so the two
#: never drift apart.
_DEFAULT_REFINE_TRANSFORMS = frozenset(REFINE_TRANSFORMS) - {"question_behind_the_question"}


class RefineConfig(BaseModel):
    """Pre-run reframing suggestions (D-question-refinement, docs/question-refinement.md). Off by
    default: with `enabled: false` the web edge behaves byte-identically to a build
    without the feature, matching the D-retrieval-opt-in/D-writer-disputes opt-in pattern.

    Deliberately **excluded** from `graph._run_fingerprint`: refinement lives entirely
    at the web edge and never reaches the graph (the fingerprint hashes `question`,
    `seed`, `roster`, and `budgets` only — see graph.py), so a config change here
    cannot invalidate a resumed run. `question.txt` always holds exactly the text that
    ran, whether or not it was ever offered a suggestion.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Empty means "use `roster.orchestrator_alias`" — see `effective_alias`. A
    #: dedicated alias lets a deployment route refinement at a different backend/
    #: resource pool than run traffic (see the design's isolation accounting).
    alias: str = ""
    max_suggestions: int = Field(default=3, ge=1, le=3)
    #: Provider-level request timeout for the refine call specifically — NOT
    #: `budgets.timeout_seconds`, which is the roster-wide default baked into the
    #: shared `OpenAI` client. See `LLMClient`'s per-call `timeout` kwarg.
    timeout_seconds: float = Field(default=5.0, ge=0.5, le=15)
    cache_entries: int = Field(default=256, ge=16, le=4096)
    cache_ttl_seconds: int = Field(default=900, ge=60, le=86400)
    #: Refinement-specific rate limit, separate from `submit_rate_max` — a person
    #: pausing to type triggers many more refine calls than run submissions.
    rate_max: int = Field(default=10, ge=1, le=100)
    rate_window_seconds: int = Field(default=60, ge=1, le=3600)
    concurrency: int = Field(default=2, ge=1, le=4)
    offer_entries: int = Field(default=512, ge=64, le=8192)
    offer_ttl_seconds: int = Field(default=1800, ge=300, le=7200)
    #: Best-effort damper on orphaned semaphore permits after a timed-out call — not
    #: a guarantee (see `web/refine.py`'s docstring on the honesty of this layering).
    orphan_linger_seconds: int = Field(default=30, ge=0, le=300)
    #: Which of the six taxonomy transforms the model is even told about.
    #: `question_behind_the_question` is excluded by default — see the module-level
    #: docstring above and docs/question-refinement.md.
    enabled_transforms: set[str] = Field(default_factory=lambda: set(_DEFAULT_REFINE_TRANSFORMS))

    @model_validator(mode="after")
    def _check_transforms(self) -> RefineConfig:
        unknown = self.enabled_transforms - set(REFINE_TRANSFORMS)
        if unknown:
            raise ConfigError(f"refine.enabled_transforms names unknown transforms: {sorted(unknown)}")
        return self

    def effective_alias(self, roster: Roster) -> str:
        """The alias the refine call actually uses: the explicit override, else the
        orchestrator's — refinement wants an orchestrator-class model (bounded,
        cheap judgment), not writer-class reach."""
        return self.alias or roster.orchestrator_alias


class EvidenceReaderConfig(BaseModel):
    """The per-source evidence reader behind `read_source` (D-writer-evidence-card).

    Off by default: with `enabled: false` — or with either `search.read_sources` or
    `search.verify_sources` off, the gating every reading feature uses — `read_source`
    hands the writer the page's first `search.read_max_chars` characters exactly as
    before, and no prompt byte, tool definition or event field changes.

    With it on, a writer's `read_source` runs one fresh, isolated call over the page's
    whole retained body (up to `search.fetch_body_max_chars`, chunked) under the writer's
    own alias, and hands back an **evidence card**: verbatim passages of the page, each
    mechanically checked to occur in the body, plus closed-vocabulary labels. No
    model-authored free text reaches the writer. Any failure falls back to the raw
    opening, recorded as a fallback and never shown as a card.

    No load-time rule, in the manner of `search.read_cited_sources`: the switch is inert
    until reading and verification are both on, and a config that reads without
    verifying must keep loading. Not under `budgets`, which `_run_fingerprint` hashes.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Characters of retained body one reader call is shown. A body longer than this is
    #: split into consecutive chunks that overlap by `chunk_overlap_chars`, one call each,
    #: so a passage straddling a boundary is whole in one of them. A context-size bound on
    #: principle #6 grounds (docs/isolation.md), not a spend one.
    chunk_chars: int = Field(default=40_000, ge=4_000, le=400_000)
    chunk_overlap_chars: int = Field(default=800, ge=0, le=20_000)
    #: Passages one card carries, across all chunks, after verification and merging.
    max_passages: int = Field(default=8, ge=1, le=40)
    #: Longest passage kept. A longer quote is dropped, never clipped: a verbatim prefix
    #: can lose the qualification at the end of the sentence it was cut from.
    passage_max_chars: int = Field(default=1_500, ge=100, le=10_000)
    #: Shortest passage kept: a two-word "quote" is trivially verbatim and evidences
    #: nothing.
    passage_min_chars: int = Field(default=20, ge=1, le=1_000)
    #: Characters of passages one card may show the writer — what `read_char_budget`
    #: is then charged for the read, in place of the raw opening's length.
    card_max_chars: int = Field(default=5_000, ge=500, le=100_000)
    #: Whole-run ceiling on reader calls (one per chunk). Anti-pathological: a writer
    #: loop re-reading pages under ever-new purposes must not become unbounded calls.
    #: Past it, every read falls back to the raw opening.
    max_calls: int = Field(default=300, ge=1, le=10_000)
    #: Consecutive reader calls that may fail before the reader is switched off for the
    #: rest of the run, so a dead proxy costs a few timeouts rather than one per read.
    max_consecutive_failures: int = Field(default=3, ge=1, le=100)
    max_tokens: int = Field(default=6_000, ge=500, le=32_000)
    #: Per-attempt timeout for one reader call; `None` keeps `budgets.timeout_seconds`.
    timeout_seconds: float | None = Field(default=None, gt=0, le=3_600)

    @model_validator(mode="after")
    def _coherent(self) -> EvidenceReaderConfig:
        if self.chunk_overlap_chars * 2 >= self.chunk_chars:
            raise ValueError(
                "fail closed: evidence_reader.chunk_overlap_chars must be under half of "
                "evidence_reader.chunk_chars, or consecutive chunks would mostly repeat"
            )
        if self.passage_max_chars > self.card_max_chars:
            raise ValueError(
                "fail closed: evidence_reader.passage_max_chars must not exceed "
                "evidence_reader.card_max_chars, or a kept passage could never be shown"
            )
        if self.passage_min_chars > self.passage_max_chars:
            raise ValueError(
                "fail closed: evidence_reader.passage_min_chars must not exceed "
                "evidence_reader.passage_max_chars"
            )
        return self


class CallTimeouts(BaseModel):
    """Per-role overrides of `budgets.timeout_seconds` for one call attempt
    (D-role-call-timeouts).

    One timeout cannot fit both roles. A writer draft on a slow upstream host legitimately
    generates for 10–20 minutes, and a 300-second cut throws that work away and bills it
    anyway, because the upstream keeps generating after the client hangs up. A critic
    call that runs past three minutes is almost always a runaway to its output cap, and
    waiting 300 seconds for it holds up the whole critique pass. `None` keeps the client
    default for that role, so a config without this section behaves exactly as before.

    `critic_seconds` covers the critique call, its repair turns, and the claim checks run
    under the evidence critic's slot. Every other call — support manifest, disputes,
    arbiter, orchestrator, probes — keeps `budgets.timeout_seconds`.

    Not under `budgets`: `_run_fingerprint` hashes `budgets`, and a new field there would
    abandon every paused run at the deploy that shipped it.
    """

    model_config = ConfigDict(extra="forbid")

    writer_seconds: float | None = Field(default=None, gt=0, le=7200)
    critic_seconds: float | None = Field(default=None, gt=0, le=7200)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    roster: Roster
    budgets: Budgets = Field(default_factory=Budgets)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    revision: RevisionConfig = Field(default_factory=RevisionConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    audition: AuditionConfig = Field(default_factory=AuditionConfig)
    seed: SeedConfig = Field(default_factory=SeedConfig)
    disputes: DisputeConfig = Field(default_factory=DisputeConfig)
    claim_check: ClaimCheckConfig = Field(default_factory=ClaimCheckConfig)
    refine: RefineConfig = Field(default_factory=RefineConfig)
    push: PushConfig = Field(default_factory=PushConfig)
    call_timeouts: CallTimeouts = Field(default_factory=CallTimeouts)
    evidence_reader: EvidenceReaderConfig = Field(default_factory=EvidenceReaderConfig)
    runs_dir: Path = Path("runs")
    retention_days: int = 14
    #: How often the web server's background sweep content-purges runs past
    #: `retention_days`, so reclaiming disk does not depend on someone running
    #: `ra purge` by hand. The sweep drops reports/critiques only (the bulk), keeping
    #: the decision record longer, exactly like `purge --content-only`. Set to 0 to
    #: turn the automatic sweep off and go back to a manual/cron `purge`.
    retention_sweep_interval_seconds: float = 3600.0
    #: How many times in a row the process may auto-resume a run on startup without it
    #: making progress. Bounds a run that fails deterministically: without a cap, every
    #: restart would pick it up, fail the same way, and restart again forever.
    max_resume_attempts: int = 3
    #: How many times in a row a run may be *deferred* — refused by startup validation
    #: before anything about the run itself was read (D-deferred-not-abandoned) — before
    #: it is abandoned like any other run recovery gave up on. A separate budget from
    #: `max_resume_attempts` because it bounds a different thing: that cap asks "is this
    #: run broken", and three failures answer it, while this one asks "is the deployment
    #: still coming back", where the honest answer takes far longer than three restarts.
    #: Deliberately generous rather than absent — QP7 wants every loop capped, and an
    #: uncapped one would leave a permanently misconfigured deployment silently
    #: accumulating runs that never reach a terminal state for anyone to notice. A
    #: deferral costs one startup validation and no tokens, so 20 restarts is cheap
    #: insurance against a long outage and still terminates.
    max_deferred_attempts: int = 20
    #: Backpressure on submission (RC-007). Concurrency already bounds token *spend*,
    #: but not how many runs may pile up waiting, nor the run directories each one
    #: writes on the way in. A cap on the queue's waiting depth turns a burst into
    #: HTTP 429s instead of unbounded memory and disk. Set to 0 to leave it unbounded.
    max_queue_depth: int = 32
    #: Submissions allowed per authenticated identity inside
    #: `submit_rate_window_seconds`. Set to 0 to disable the limit. Every submission
    #: now carries an identity — an unauthenticated request never reaches the queue —
    #: so there is no shared fallback bucket left to spill into.
    submit_rate_max: int = 20
    submit_rate_window_seconds: float = 60.0
    max_report_chars: int = 60_000
    max_question_chars: int = 4_000
    #: anchor every critic quote to the paragraph it cites, closing the last
    #: free-text channel from critic to writer
    require_verbatim_spans: bool = True

    @model_validator(mode="after")
    def _check_claim_check(self) -> Config:
        if self.claim_check.enabled and not self.search.verify_sources:
            # The checker reads the pages verification fetched. Without verification
            # there are no pages, and an "enabled" checker that silently checked nothing
            # would report every claim unchecked while looking switched on.
            raise ConfigError(
                "fail closed: claim_check.enabled requires search.verify_sources — the "
                "claim checker reads the pages source verification fetches"
            )
        return self

    @classmethod
    def load(cls, path: str | Path | None = None) -> Config:
        p = Path(path) if path else default_config_path()
        if not p.exists():
            raise ConfigError(
                f"config file not found: {p}\n"
                f"searched: $RA_CONFIG, {', '.join(str(c) for c in CONFIG_SEARCH_PATH)}"
            )
        data = yaml.safe_load(p.read_text()) or {}
        return cls.model_validate(data)


def validate_roster_health(config: Config, identities: dict[str, str]) -> list[str]:
    """Fail-closed structural checks + soft warnings. Returns the warning list.

    `identities` maps alias -> resolved provider/model/version string (RA-017).
    Distinctness is enforced at the *resolved* level, not the alias level: two
    aliases pointing at the same underlying model do not count as two reviewers.
    """
    roster = config.roster
    if not roster.writers:
        raise ConfigError("fail closed: writer pool is empty")

    warnings: list[str] = []

    unresolved = [a for a in roster.all_aliases if a not in identities]
    if unresolved:
        raise ConfigError(f"fail closed: could not resolve identities for {unresolved}")

    # A lens must always have at least one model that can review *any* writer's
    # output; otherwise some tick would have zero eligible non-author critics.
    for lens in LENSES:
        pool_ids = {identities[a] for a in roster.critics_for(lens)}
        for writer in roster.writers:
            eligible = pool_ids - {identities[writer]}
            if not eligible:
                raise ConfigError(
                    f"fail closed: lens '{lens.value}' has no eligible non-author critic "
                    f"when '{writer}' is the author"
                )
            eligible_families = {model_family(identity) for identity in eligible}
            if len(eligible_families) < 2:
                warnings.append(
                    f"lens '{lens.value}' is roster_limited when '{writer}' authors "
                    f"(only {len(eligible_families)} eligible model family) — acceptance will degrade to "
                    f"converged_unconfirmed"
                )
        if len(pool_ids) < len(roster.critics_for(lens)):
            warnings.append(
                f"lens '{lens.value}' has aliases resolving to the same underlying model; "
                f"they do not count as distinct reviewers"
            )
        families = {model_family(identities[a]) for a in roster.critics_for(lens)}
        if len(families) < 2:
            warnings.append(
                f"lens '{lens.value}' critic pool shares one model family {sorted(families)} — "
                f"weak independence (correlated blind spots)"
            )

    # Dispute arbiters (D-writer-disputes) must be neither the disputing writer nor the critic
    # that raised the finding. Fail OPEN with a warning, not closed: a dispute with
    # no eligible arbiter is dismissed at runtime and the defect stands — the status
    # quo ante — so an uncoverable pair costs a privilege, never a safety property.
    if config.disputes.enabled:
        all_ids = set(identities.values())
        for lens in LENSES:
            for writer in roster.writers:
                for critic in roster.critics_for(lens):
                    pair = {identities[writer], identities[critic]}
                    if not (all_ids - pair):
                        warnings.append(
                            f"disputes: no arbiter identity exists when '{writer}' disputes a "
                            f"'{lens.value}' finding raised by '{critic}' — such disputes will "
                            f"be dismissed unadjudicated"
                        )
    return warnings


def model_family(identity: str) -> str:
    """Coarse model-family key taken from the model *name*, ignoring the provider or
    serving-backend prefix: 'openrouter/google/gemma-4-31b-it' and
    'ollama_chat/gemma4:26b-a4b-it-q8_0' are both 'gemma'.

    Keying on the prefix instead would read two namespaces at once — the org for a
    three-segment identity, the backend for a two-segment one — and so call those two
    Gemma checkpoints different families.
    """
    stem = identity.split("/")[-1].split(":")[0].lower()
    match = _FAMILY_STEM.match(stem)
    return match.group(0) if match else stem


_family = model_family
