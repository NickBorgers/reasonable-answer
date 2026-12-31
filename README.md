<p align="center">
  <img src="docs/assets/logo.png" alt="reasonable-answer" width="140">
</p>

# reasonable-answer

[![PR Validation](https://github.com/NickBorgers/reasonable-answer/actions/workflows/pr-validation.yml/badge.svg)](https://github.com/NickBorgers/reasonable-answer/actions/workflows/pr-validation.yml)
[![Docker Release](https://github.com/NickBorgers/reasonable-answer/actions/workflows/docker-release.yml/badge.svg)](https://github.com/NickBorgers/reasonable-answer/actions/workflows/docker-release.yml)

Takes a question (and optionally a seed report) and produces a higher-quality report whose
argument is *sound* — where "sound" means **no eligible reviewer can find a material defect**,
not that anyone asserted it was good.

New here? Start with [docs/concepts.md](./docs/concepts.md) — the approachable tour of *why* the
system is shaped this way. The design specs are in [docs/DESIGN.md](./docs/DESIGN.md), and the
whole set is published at <https://nickborgers.github.io/reasonable-answer/>. This README is
about running it.

## How it works, in one paragraph

Models take turns **writing** and **critiquing** a report, and a report is never critiqued — on any
dimension — by the model that wrote it. By default, three lenses (logic / evidence / completeness)
read every draft, each through two cross-family critics; `review.depth` and `review.per_lens`
configure that depth. Each critic runs in a fresh, authorship-blind context and emits issues against
a closed schema. A mechanical
triage step clamps severities to category floors, turns the issues into depersonalized fix-tasks for
the next writer, and projects a content-free count summary for a **blind referee**. The referee — a
deterministic controller, assisted by an LLM whose only authority is a cosmetic-polish judgment —
decides continue / finalize / abort, and it never sees the report.

## Quick start

The repo is a devcontainer: clone, open, run the tests.

```bash
make test      # full offline suite — no network, no API keys
make doctor    # resolve every roster alias against the LiteLLM proxy, report health
make audition  # measure whether each rostered critic can actually perform its lens
make serve     # web interface on http://127.0.0.1:8080
make run Q="Does a four-day work week increase productivity?"
```

With a seed artifact to improve. The seed does not have to be markdown — a PDF,
a Word document, a web page, `.txt` or `.html` is converted at ingest:

```bash
make run Q="Is this analysis sound?" SEED=draft.md
make run Q="Is this analysis sound?" SEED=q3-report.pdf
make run Q="Is this analysis sound?" SEED=https://example.org/whitepaper
```

Conversion is best-effort and aims at one thing: recovering the `#` headings that
critics cite loci against, and the `## Sources` list the evidence lens verifies. Where a
format carries no heading structure — a bare `.txt`, most PDFs — the seed is accepted
with a warning rather than rejected, and critics fall back to paragraph-level loci.
PDF support needs the optional extra: `uv sync --extra ingest`.

Or directly:

```bash
uv run ra run -q "your question" --seed draft.md --config config/roster.yaml -v
uv run ra run -q "your question" --seed https://example.org/report.pdf
uv run ra doctor
uv run ra audition
uv run ra purge <run_id> [--content-only]
uv run ra expired
uv run ra export <run_id> [--format md|html] [-o out.html]
```

## Web interface

`make serve`, or `ra serve --host 0.0.0.0 --port 8080` in a container. Submit a question, watch
the loop converge live, and browse your own past runs — the index is scoped to whoever is asking.
A served run with an `owner.txt` record is public to read: no sign-in is required, and holding its
run id is enough. Ownerless run directories are not exposed by the web interface.

The run page streams the pipeline's own event log over server-sent events, so you see each round
as it happens — which model wrote the draft, which critic drew which lens, what each one found,
and which controller rule fired:

```
round 2   writer deepseek-v4-flash
  logic         glm-5.2          2 issues
  evidence      glm-5.2          clean
  completeness  gemma4           clean
  1 major  ->  rule 14  generate  material issues remain
```

**Callers are identified by a header, and it is trusted rather than verified.** It comes from
whatever fronts the app — `Cf-Access-Authenticated-User-Email` from Cloudflare Access, or the
`Tailscale-User-*` headers from `tailscale serve` — and a request carrying neither is refused on
every route but `/healthz`, the `GET`s under `/runs/`, and `GET /static/icons/<name>`. Run reads are
public for served runs carrying an `owner.txt` record: holding a run id is the credential for reading
that run, so a finished report can be shared with anyone (D-id-as-credential). The fixed icon route
serves only the repository's public artwork (D-public-icons). Ownerless run directories return 404.
Every write still needs an identity. Runs belong to whoever submitted them: your index shows only
your own runs, and only its owner can resume a run.

Because the header is not verified, anyone who can reach the port directly can claim to be any
user. `ra serve` binds `127.0.0.1` by default and `compose.yaml` publishes only to loopback for
that reason: keep the proxy the only way in. See [docs/authentication.md](docs/authentication.md)
for the Cloudflare Access setup, and [D-identity-header](docs/decisions/D-identity-header.md) for what that
trade does and does not buy.

Showing reports and critiques to a *human* does not weaken the isolation design — blindness is
about what enters a *model's* context. The UI is a window onto the audit trail, which is the
reason the pipeline keeps one.

### Installing it on a phone

Behind `tailscale serve` the app is served over HTTPS, which makes it a *secure context* — so
Chrome offers **Install app** and iOS Safari's **Share → Add to Home Screen** gives a standalone
window with its own icon, no browser chrome, and the theme colour following light or dark mode.

Reaching it as plain `http://<tailnet-ip>:8080` will not offer installation. Service workers and
installability require a secure context; that is a browser rule, not a missing feature here, and
the page behaves identically apart from the missing offer. (`http://localhost` counts as secure,
so `make serve` does exercise the whole path locally.)

The service worker caches the icons, the manifest and a small offline page — **and nothing else**.
Runs are live data, so offline you get the offline page rather than a stale run status, and a run
page is never stored on the device at all. See [D-installable-pwa](docs/decisions/D-installable-pwa.md) for why that is a
structural property rather than a rule someone has to remember.

The icons are the project logo. To use your own, replace the PNGs in
`src/reasonable_answer/web/static/icons/` keeping the same filenames and pixel sizes, and restart
— no Python to touch, and nothing to clear on already-installed devices. See
[the README in that directory](src/reasonable_answer/web/static/icons/README.md) for what each
file has to be, and `scripts/make-icons.py` if you want its generated placeholder set — a plain
check on the accent-blue plate — instead.

## Sharing a result

Anyone who holds a run id can open that run — signed in or not — because every `GET` under
`/runs/` answers an unauthenticated caller (D-id-as-credential). So the URL a reader is looking at is the one
they can hand to someone, inside the tailnet or Access audience or outside it: sharing is handing
over a **link**. A **file** is the durable alternative — for a recipient who cannot reach the
host, or a copy that must outlive the run's retention sweep. Every export carries
the report *and* its review record — status, sourcing label, which round shipped, the reviewers
whose clean records key to that exact artifact, and any outstanding defects. As prose, an
`accepted` report and a `needs_human_review` one look identical; that difference is the whole
product, so it travels with the text (D-verdict-attached).

The report is rendered on exactly one page — `/runs/<id>/report` — and that is where all of this
lives, folded behind **Save, share or check this report** at the end of the text so the answer
comes first (D-plain-front-door). `/runs/<id>` is the run itself: the verdict, the round-by-round
trail, `audit.json`, `Ask this again`, and a link to the report.

| from the report page | what you get |
|---|---|
| **Copy markdown** | report + record on the clipboard, for a message or a doc |
| **Download .md** | the same thing as a file |
| **Download .html** | one self-contained page — no font, script, stylesheet or image is fetched when it is opened |
| **audit.json** | the whole trail behind the verdict: rounds, reviewers, every event |
| **Print → Save as PDF** | the same page with a print stylesheet: no nav, no buttons, serif body, forced light colours, the record as a final page |

PDF is the browser's own print path rather than a server-side renderer — no extra dependency, and
the printed page cannot drift from the page you printed it from, because it is one stylesheet.
Dark mode is explicitly reset for print, so a phone in dark mode does not produce black pages.

`GET /runs/<id>/report.md` is untouched and remains the raw shipped artifact, for anything that
hashes or diffs a report — a route rather than a button, since beside **Download .md** it offered
the same text minus the review record. Note that `purge --content-only` deletes `final.md`, so an
export is what outlives the retention sweep.

## Docker

```bash
docker compose up -d
```

~236 MB, `python:3.12-slim`, runs as uid 10001. Three things it needs:

| | why |
|---|---|
| the host can reach the LiteLLM proxy | assumed, not configured here — on this network that means the host is on the tailnet |
| a volume at `/data/runs` | holds the audit trail *and* the SQLite checkpoints; resumability dies without it |
| `roster.yaml` at `/etc/ra/roster.yaml` | change models without rebuilding |

The image bakes [config/roster.default.yaml](./config/roster.default.yaml) at that path, so it starts
with no mount at all — that copy leaves every opt-in that needs a reachable proxy or a credential
(search, refinement) off. `docker compose` mounts [config/roster.yaml](./config/roster.yaml) over it,
which is where this deployment's opt-ins live.

Use a **named volume** if you can. A bind-mounted host directory arrives owned by root while the
container runs unprivileged; the app detects this at startup and tells you what to chown rather
than failing on your first submission.

### The container is immutable at runtime

`compose.yaml` runs it `read_only`, with `cap_drop: ALL` and `no-new-privileges`, and the image
owns `/app` as **root** while the process runs as uid 10001. So the code cannot rewrite itself:
a compromised run has nowhere to leave anything that the next restart would execute — which
matters here more than usual, because restarts are routine (an interrupted run is re-enqueued at
boot). Root ownership of `/app` is not conditional on compose; it holds for a plain `docker run`
too.

Exactly two paths are writable: the `/data/runs` volume — the audit trail and the SQLite
checkpoints, which is all the app ever writes — and a 64 MB `noexec` `/tmp`. `/tmp` is needed
because Starlette spools an oversized multipart part to a temp file before FastAPI can reject it,
and because SQLite spills there.

`scripts/smoke-test-image.sh` asserts both properties against every built image, so neither can
regress quietly. Three consequences worth knowing:

- **`ra audition` cannot save its cache inside the container.** It writes `.ra-audition.json`
  relative to the working directory (`/data`), which is read-only. Run it from a checkout with
  `make audition`, or point `audition.cache_path` at `/data/runs/.ra-audition.json` in the mounted
  roster. *Reading* the cache — all that `ra doctor` and the roster eligibility checks do — is
  unaffected. The fixture corpus the command measures against does ship in the image
  (D-packaged-audition-corpus), so where the cache lands is the only thing left to arrange.
- **`ra export -o <path>`** must write somewhere under `/data/runs`.
- **`search.token_file`** is likewise `/data`-relative, so it is unreadable here. That was already
  true (the file is not in the image) and nothing depends on it: the env var wins by design, and
  `compose.yaml` supplies `BRAVE_SEARCH_API_KEY`.

What this does *not* cover is the image's provenance. `compose.yaml` builds from the checkout, so
the running code is whatever the host's working tree held — not the digest-verified image
`Docker Release` publishes to GHCR.

No database, no broker, no GPU, no model weights — all inference goes through the proxy.

**Behind a reverse proxy that strips a path prefix** (e.g. Cloudflare Access serving the app
under `/app` while `/` stays a public landing page), set `RA_ROOT_PATH=/app`. Gated
app-internal URLs — links, redirects, form actions, the PWA manifest and the service worker —
then carry the prefix and stay same-origin. Reader-facing run URLs and icon links instead use
`RA_PUBLIC_ROOT_PATH` when configured. The other deliberate exception is the static "how this
works" link in the header, which points off-origin at the published docs site; it is navigation only, carries
`rel="noreferrer"` so following it never hands a run id to that host, and fetches nothing, so
the CSP is unaffected. The app
still receives the stripped path, so the proxy is the ordinary
`location /app/ { proxy_pass http://ra:8080/; }` (the trailing slashes strip `/app/`). Unset,
it serves at the origin root exactly as before. The CSP is unchanged: this is purely
path-prefixing, not a relaxation. See D-base-path.

**To let a finished run be shared with anyone**, add `RA_PUBLIC_ROOT_PATH=/` and route
both `/runs/` and `/static/icons/` to the app path-preserving, without Access in front. Every
`GET` under `/runs/` —
the run page, the report, the exports, `audit.json`, the live stream — answers an
unauthenticated caller, so the URL a reader is looking at is the one they can send to
someone; every write stays behind the gate. Unset, it falls back to `RA_ROOT_PATH` and
nothing changes. The icon prefix serves only the fixed shipped artwork named by those pages; the
manifest, service worker and offline page remain under `RA_ROOT_PATH` and require identity. See
[D-id-as-credential](./docs/decisions/D-id-as-credential.md),
[D-public-icons](./docs/decisions/D-public-icons.md), and
[authentication.md](./docs/authentication.md).

**To be told when a run finishes**, turn it on in the roster and supply a contact address in
the environment:

```yaml
push:
  enabled: true
```

```bash
RA_PUSH_SUBJECT=mailto:you@example.com   # or a bare https://your.site
```

The address is the VAPID `sub` claim ([RFC 8292 §2.1](https://datatracker.ietf.org/doc/html/rfc8292#section-2.1))
— how a push service reaches whoever operates this server. The RFC *recommends* it (`SHOULD`); the
**hard requirement is `py_vapid`'s**, which refuses to sign a token whose `sub` is missing, so
startup fails closed rather than letting notifications silently never arrive. It is an env var and
not a roster key for the same reason `RA_CONTACT_EMAIL` is: the roster is committed, and this is a
personal address. A `mailto:` needs the scheme; an `https://` value must be a bare host with no
path.

On the next boot the app generates a VAPID keypair at `<runs_dir>/.vapid-private.pem` and the
header grows a **notify me** button — on every page, so it is there on the run page you land on
after starting something. Tap it once per device and a run that
stops — finished, or dead — pushes a notification naming the question and its status, which
opens the report. The button disappears once that device is subscribed: there is nothing left
to do, and turning notifications back off belongs to the OS, which owns the permission. There is nothing to register with anyone: no Firebase project, no APNs
certificate, no app store. The server needs outbound HTTPS to whichever push services your
`push.endpoint_hosts` allows; the default list covers Apple, Google, Mozilla and Microsoft
(`web.push.apple.com`, `fcm.googleapis.com`, `*.push.services.mozilla.com`,
`*.notify.windows.com`), so an egress policy that omits Firefox or Windows will break
subscriptions from those browsers even though the app accepts them. The page needs HTTPS,
which installation already required.

Two things to know. **Back up `.vapid-private.pem`** — every subscription is bound to the key
it was minted under, so losing it invalidates all of them silently, with no channel left to
ask the devices to re-subscribe. And **on an iPhone the app has to be on the home screen
first**: iOS gives push only to Home Screen web apps and only prompts in response to a direct tap
([WebKit, 2023](https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/)), and a
declined permission prompt can only be reset by deleting and reinstalling, so the button appears
only once it can actually work. See [D-stop-notification](./docs/decisions/D-stop-notification.md).

## Configuration

Everything lives in [config/roster.yaml](./config/roster.yaml). The roster is **role-structured**:

```yaml
roster:
  writers: [mistral-large-3, deepseek-v4-flash, nemotron-3.5-super-vl-120b-a12b]   # models that author reports
  orchestrator: mistral-large-3                                                       # blind referee (optional; default writers[0])
  critics:
    logic:        [mistral-large-3, gemma4, glm-5.2]
    evidence:     [glm-5.2, gemma4]
    completeness: [gemma4, glm-5.2]
```

Every entry is **open-weight** and small enough to load on the target local box (see
[docs/DESIGN.md](./docs/DESIGN.md) for the footprint table). `glm-5.2` is deliberately
*critic-only*: as a writer it would be barred from reviewing its own drafts, which would cost the
roster its best reviewer on every round it wrote — one round in three with the shipped three-writer
rotation (D-writer-rotation-pool).

The `orchestrator` decides only whether a cosmetic polish pass is worth running. It sees bounded
counts and returns one boolean. The shipped roster configures `mistral-large-3`; if the
orchestrator fails, the run simply skips polish.

Models are addressed as **LiteLLM proxy aliases**; the proxy is one OpenAI-compatible endpoint for
cloud and local models alike. At startup each alias is resolved to its underlying
`provider/model`, and **distinctness is enforced at that level** — two aliases pointing at one
model do not count as two independent reviewers.

Every lens wants **≥2 eligible non-author model families**. `make doctor` tells you whether you
have them:

| roster shape | strongest possible outcome |
|---|---|
| ≥2 eligible non-author families on every lens | `accepted` |
| some lens has only one family | `converged_unconfirmed`, naming the under-reviewed dimension |
| some lens has none | fails closed at startup |

Resolved identity still prevents aliases from duplicating one model, while the acceptance count is
over distinct model families: two checkpoints of the same base model remain one witness. `make
doctor` warns when author exclusion leaves a lens with only one eligible family.

Structural eligibility is necessary but not sufficient: a model can be non-author and distinct yet
still unable to perform its lens. `make doctor` therefore also reports each critic's **cached
audition status** alongside the structural check — but it never measures. `make audition` is what
measures, grading every rostered critic `fit` / `marginal` / `unfit` against fixtures and caching
the verdict. With `audition.enforce: true`, a critic assigned to a lens it holds a usable cached
**`unfit`** verdict on fails startup closed, before any tokens are spent; `marginal`, stale, and
not-yet-audited verdicts stay warnings, since they are absences of evidence rather than evidence of
incapacity. `make doctor` also warns when `enforce` is on but no assigned critic has a usable
verdict — an enforcement gate with nothing to read blocks nothing. (`audition.enabled` is not a
valid key; with `extra="forbid"` a roster still carrying it fails to load.)

Point `proxy.base_url` at any OpenAI-compatible endpoint. If yours needs a key, set
`LITELLM_API_KEY` (or change `api_key_env`).

## What the terminal statuses mean

| status | meaning | exit code |
|---|---|---|
| `accepted` | every lens cleared by ≥2 distinct non-author models on the identical final artifact | 0 |
| `converged_unconfirmed` | every lens cleared, but ≥1 lens had only one eligible reviewer | 0 |
| `exhausted_unresolved` | cap/stagnation reached with only non-blocking issues, or clean-but-unconfirmed | 1 |
| `needs_human_review` | cap/stagnation/cycle reached with **blocking** issues outstanding | 1 |
| `aborted` | fatal: model unavailable, or a review could not be completed at all | 1 |

A known-unacceptable artifact is never labelled `accepted` or `converged_unconfirmed` — that is a
tested property, not a convention.

**What to expect in practice.** With a strict roster, `accepted` is uncommon: a second reviewer on
a lens usually finds something the first did not, and each rewrite gives the next round new text to
object to. Runs that reach the cap ship the draft selected by `review.selection`, with the
outstanding defects listed in `final.json`. The code default, `fewest_defects`, ships the draft with
the lowest weighted defect score; `latest_unblocked`, which the shipped roster opts into, ships the
latest round among those with the fewest blocking issues. Raise `hard_cap`, or narrow the question,
if you want more convergence pressure.

**Retrieval (optional, off by default).** Set `search.enabled: true` in the roster and writers get a
`web_search` tool backed by the Brave Search API, so the URLs in `## Sources` are ones a search
actually returned rather than ones the model remembered. Credential: `$BRAVE_SEARCH_API_KEY`, or a
gitignored `brave.token` for local work. Startup fails closed if the key is missing *or* if any
writer cannot emit tool calls — that writer would still be told to produce a `## Sources` section
and would fill it from memory, and no downstream check can tell a remembered citation from a
retrieved one. Queries are counted across the run but unbounded by default; set
`search.query_budget` only when a deployment needs an explicit call cap. When a configured cap runs
out, the writer is told so explicitly rather than being handed silence.

**Source verification (optional, off by default).** Set `search.verify_sources: true` and
addressable cited URLs are deduplicated and attempted up to the anti-pathological
`search.max_source_urls` ceiling, then handed to the **evidence lens only** as untrusted data.
Unaddressable entries and addressable entries beyond the ceiling remain unchecked and are recorded
as not attempted. The ceiling prevents pathological model output from causing unbounded egress; it
is not a spend budget and should not bind on an ordinary bibliography. Page text in the critic
context is separately bounded by `search.source_char_budget`; every attempted source remains listed,
with later bodies marked `FETCHED, TEXT WITHHELD` when necessary. For attempted pages, this turns `fabricated_citation` and
`misrepresented_source` from judgements about plausibility into checks against the page. A cited URL
that returns a definitive not-found — HTTP 404 or 410 Gone — is treated as a
`fabricated_citation`, because that status establishes the URL does not resolve rather than that it
could not be read. Every other failed fetch is explicitly *not* treated as evidence of fabrication
— a 403, a timeout, a paywall, an unreadable content type, or an empty body means the fetch failed,
not that the source is fake, because sites block automated clients, paywall, and go offline. Reading
a cited **PDF** rather than reporting it as an unreadable content type is a separate opt-in tier
(`sources.enabled` and `sources.pdf.enabled`, both off by default and needing the `ingest` extra);
`search.verify_sources` alone does not read PDF bodies. This fetches URLs a model chose, which is
SSRF exposure by construction; it is expected to be constrained at the network layer, not here.

**Writer source reads (optional, off by default).** `search.verify_sources` lets the system read a
page to *check* a claim; it does not let it read one to *make* one. Set `search.read_sources: true`
(which requires `search.enabled`) and writers also get a `read_source` tool, so a claim can be
attached to text the writer actually read rather than to a one-line search snippet. A writer may
open only a URL a `web_search` result **in that same writer call** returned, a result an earlier,
failed attempt at the same draft was handed on from (`search.carry_max_results`, default 20;
D-failed-attempt-search-carry), or, when revising with
`search.verify_sources` also on, a URL the draft's own `## Sources` lists
(`search.read_cited_sources`, default on; D-writer-rereads-cited-sources) — there is no
arbitrary-URL reader, and a refused URL never reaches the network or costs budget. Calls are counted
but unbounded by default; optional `search.read_budget` adds a whole-run call cap. With `read_sources` and `verify_sources` both on, writers must read a page before citing it: each cited entry no writer has read in full text becomes a major mechanical `uncited_claim` finding, and `generate` events expose `cited_unread` (D-read-before-citing). Two character
bounds always apply: `search.read_char_budget` characters of page text in total (default 200,000),
and `search.read_max_chars` per page (default 6,000). Raising
`read_max_chars` above `fetch_body_max_chars` widens what the *writer* sees and nothing else — the
verification path and mechanical dispute adjudication stay clipped to the retained body cap,
`fetch_body_max_chars`. With reading and verification enabled, the default-on
`search.require_writer_reads` gate retries a writer that cites an unread page, then rotates through
the writer pool within the existing attempt budget (D-writer-must-read). `generate` records
`unread_retry`; if no read draft is obtained, the held draft ships rather than killing the run and
records `unread_accepted: 1`, while the mechanical finding still covers its unread citations.
Setting `search.require_writer_reads: false` disables this retry gate, but not the finding. The
same read-and-verify gate also compares consecutive drafts: if a revision drops a cited source but
keeps the claim it supported, the evidence lens mints a major `uncited_claim` unless the claim now
cites a newly added page that a writer read in full. Narrowing or removing the claim also discharges
the finding (D-no-shrink-discharge). `review.shrink_finding` (default true) is the rollback switch,
`review.shrink_min_overlap` (default 0.6) controls the claim-overlap match, and `shrink_check` events
record dropped/added sources, removed entries, and the number of findings.
With verification on, a sentence citing a bibliography entry that has no fetchable address also mints
a major `uncited_claim` (D-no-address-citation-finding); `review.no_address_finding` (default true) is
the rollback switch and `no_address_check` events count entries and findings.
A body paragraph that talks about an earlier draft of the report gets a bounded repair opportunity;
if the reference remains (or repair is unavailable), it gets a blocking finding because the reader
receives only the final report (D-no-draft-history);
`review.draft_history_check` (default true) is the rollback switch.
With search on, a body sentence asserting that the evidence does not cover something ("no source
reviewed here measures", "has not been studied", "no data exist") mints a major `uncited_claim`
unless the writer that wrote it ran a `web_search` sharing its topic words; it is suppressed once
the query budget is spent (D-absence-claim-check). `review.absence_check` (default true) is the
rollback switch, `review.absence_min_overlap` (default 2) the topic-word threshold, and
`absence_check` events count claims, backed claims and findings.
Under the same read-and-verify gate, a revision that read no page yet stops citing a page some writer
read in full text is retried, rotated and, if no writer reads, shipped with `drop_accepted: 1`
(D-no-unread-source-drop, `review.drop_requires_read`); and a draft that has lost at least
`review.source_loss_fraction` (default 0.5) of the run's peak count of read, cited sources gets one
blocking `incomplete_answer` finding (`review.source_loss_finding`, `source_loss_check` events).
A source the claim check refuted counts toward neither rule.
The evidence critic sees at most `fetch_max_chars` characters selected
from that body as claim-anchored excerpts. Reading
egresses through the same fetch boundary `verify_sources` uses, so the same network-layer caveat
applies, which is why the shipped roster leaves it off.

**Support manifest (optional, off by default).** Set `search.support_manifest: true` (which requires
`search.read_sources`) and each draft whose writer read a page is followed by one extra structured
call asking that writer where each cited claim's support actually sits — citation id, URL, locator,
verbatim span, claim. Every span is then checked *mechanically*, by string containment against the
report and the page bodies that were read; `search.support_max_chars` (default 60,000) bounds how
much already-read page text that pass is normally shown. The first readable body is always included
whole, so the effective ceiling is `support_max_chars + read_max_chars`; the pass reaches no network.
The result is written to
`runs/<id>/support/rNN.json` with a verdict per entry, and closed-vocabulary verdict counts go to
`events.jsonl`. It is **audit-side only**: no verdict becomes a defect, reaches a critic, or touches
the stop decision — the writer authors the manifest, so a manifest that fed acceptance would be a
writer grading its own review. `supported` means the chain is traceable, not that the claim is true,
and the output label is unchanged. See D-writer-source-reads.

**Registry tiers (optional, off by default).** A direct fetch can fail for reasons that say nothing
about whether the source is real: a paywalled journal or a newspaper refusing an automated client
returns `blocked`, not proof of fabrication. Set `sources.enabled: true` together with
`sources.identifiers.enabled: true`, and a citation carrying a DOI or PMID is looked up at
Crossref/OpenAlex, which answers the question that actually matters for fabrication — does this
source exist — without needing the paywalled body, and stops a real paywalled paper looking like an
invented one. (arXiv ids and PMCIDs are covered when arXiv and Europe PMC are added to
`sources.identifiers.providers`, or through the open-access tier below.) Set
`sources.open_access.enabled: true` as well and a free copy is read where one exists, labelled as a
mirror rather than the version of record. Neither tier sharpens `misrepresented_source`: an
abstract is not the source's text. See D-existence-vs-body.

**Known limitations.** Output is labelled *consensus-reviewed with in-artifact sourcing* by default
and *…with retrieved sourcing* when `search.enabled: true`. When `verify_sources` is also on the
label is not a posture at all but the run's **measured** coverage of the draft it shipped —
*consensus-reviewed — source review: 15 cited; 3 addressable; 3 existence confirmed; 3 source
bodies read (backing 3 cited entries); 12 not independently checked* — because a feature being
switched on says nothing about how much of a bibliography it reached
(D-observed-source-coverage). When the shipped draft has a recorded evidence lens measurement, its
exports and run page carry the full breakdown; otherwise they report no coverage rather than
rendering zeros. **None of it is fact-checked.** Verification establishes that
a cited source exists and, when a body can be read, that the page says something compatible with the
claim — not that the page is correct, and not that the roster chose good sources. A
registry-confirmed source whose body cannot be read proves existence only, and an open-access mirror
is disclosed as a different document from the cited page. An entry counted as not independently
checked is unverified, not suspect; a blocked or paywalled one was unreadable, not absent. A
definitive not-found was independently checked and establishes that the cited page is absent. With
verification off, whether a source supports the claim attached to it is unverified entirely. (See
D-in-artifact-citations/D-retrieval-opt-in/D-source-verification/D-existence-vs-body/D-observed-source-coverage
under [docs/decisions/](docs/decisions/) — one file per decision, named for its slug — and the
evidence section of [convergence.md](docs/convergence.md).)

**Writer disputes (optional, off by default).** Set `disputes.enabled: true` and a writer that
believes a fix-task is factually wrong can dispute it with evidence instead of falsifying the
report to satisfy it. A citation dispute whose quote checks out against the cited page (with
`verify_sources` on) is upheld mechanically — but only when the evidence URL was cited by the
**draft the finding was raised against**, captured as `defect_citation_scope` at triage time. A URL
the disputing writer's own revision newly added to `## Sources` is excluded from both the
mechanical check and the arbiter's evidence-fetch, so a writer cannot certify its own dispute at a
page no critic ever had access to (D-dispute-evidence-prior-draft). Anything else goes to a
fresh-context arbiter model that is neither the writer nor the critic that raised the finding, and
that defaults to the finding when uncertain. Upheld disputes suppress the re-raised finding for the
rest of the run (auditable in `events.jsonl`); everything else leaves the finding standing. See
[D-writer-disputes](docs/decisions/D-writer-disputes.md) and
[D-dispute-evidence-prior-draft](docs/decisions/D-dispute-evidence-prior-draft.md).

A critic's quote fields (`claim_span`, `related_span`) are verified to be verbatim text from
the artifact, so a critic cannot smuggle invented text to the next writer that way. Its
`rationale` and `instruction` are still critic-authored prose; they are length-bounded, carry no
provenance, and reach the writer inside an explicit untrusted-data fence, but they are not
mechanically derived. Replacing them with generated text from the structured fields would close
that channel completely at some cost in fix quality.

## Output

Each run writes `runs/<run_id>/` (mode 0700):

```
final.md              the report that shipped
final.json            terminal status, clean records, outstanding defects, warnings, build
owner.txt             who submitted it; absent means the web interface will not serve it
events.jsonl          every stage: startup, intake, generate, critique, triage, control
reports/              every draft, with its author
critiques/            every lens result, with provenance
disputes/             every writer dispute, with its grounds (when enabled)
support/              the support manifest per draft — claim/source spans the writer read — when
                      `search.support_manifest` is enabled; off by default, and requires
                      `search.read_sources`, so a shipped-config run writes nothing here
refinements/          the pre-run question-refinement record, when refinement ran
searches/rNN.jsonl    every writer web_search call in round NN: query, outcome, the URLs and
                      titles returned, writer and attempt — failed attempts included
                      (D-search-trail); served as `searches` in `audit.json`
signals/views.jsonl   what the blind orchestrator saw, per round
signals/decisions.jsonl  which rule fired, per round
```

`reports/`, `critiques/`, `disputes/`, `refinements/`, `support/` and `searches/` are
`store.CONTENT_DIRS`: the directories that hold sensitive material *when the corresponding feature
actually ran* (`support/`, `refinements/` and `searches/` can be empty). `ra purge <id> --content-only` drops whatever they hold and keeps
the decision record — and `owner.txt`, so a purged run stays in its owner's index.

Every run also stamps the commit it ran on, in `final.json` and on each `startup` event, so runs
can be sorted into before and after a given change — see
[docs/run-provenance.md](./docs/run-provenance.md) for the query.

`final.md` is the report on its own, which says nothing about how it ended. `ra export <run_id>`
joins it to `final.json` and writes the document you would actually give someone — see
[Sharing a result](#sharing-a-result).

## Speed is an anti-goal

The intended deployment is a slow local model. A run is many sequential model calls by design —
the three lenses parallelise, nothing else does. Resumability and the audit trail matter more than
latency.

## Development

```
src/reasonable_answer/
  taxonomy.py    categories, lenses, mechanical severity floors
  schemas.py     every boundary type; OrchestratorView is the isolation-critical one
  config.py      roster + budgets + fail-closed startup validation
  roles.py       who writes, who critiques, and the author-exclusion invariant
  llm.py         LiteLLM proxy client, identity resolution, structured-output ladder
  prompts.py     all prompts; untrusted data is fenced, roles never leak
  report.py      structural loci and artifact hashing
  critique.py    one lens, one critic, one call — and the in-call field-patch repair loop
  triage.py      mechanical: floors, counts, defect list, clean records, patch merging
  dispute.py     writer disputes: mechanical adjudication, arbiter eligibility
  controller.py  the 14-rule ordered stop decision — pure, deterministic, total
  graph.py       the LangGraph loop
  audition.py    measured critic capability: fixtures, metrics, cached verdicts
  refine_audition.py  the same auditioning discipline for the question-refinement surface
  fetch.py       the one egress point: source fetching, coverage tallies
  resolve/       the bibliographic-identifier ladder fetch falls back to: URL → identifier
                 extraction, registry lookups (Crossref, OpenAlex, Unpaywall, Europe PMC,
                 arXiv, CORE), and the paid rendering-provider tier
  search.py      writer retrieval: web_search, source reads, support manifest
  reading.py     the read_source writer tool and its per-generation URL allowlist
  evidence.py    the per-source evidence reader behind read_source: verbatim passages, no prose
  support.py     the support manifest: mechanical claim/source verification, no model
  ingest.py      seed conversion (PDF / docx / HTML / URL → markdown) at the edge
  textconv.py    shared PDF/docx/HTML → markdown conversion used by both ingest and fetch
  build.py       which build produced this run: commit + dirty-tree stamping (image/git/unknown)
  shutdown.py    cooperative shutdown: leans on the LangGraph checkpointer, not the grace period
  store.py       audit trail and retention
  export.py      report + review record, for markdown, self-contained HTML and print
  web/           FastAPI app: routes, auth middleware, SSE stream, question refinement
```

The test suite is offline: a scriptable fake proxy drives the whole graph, so the loop's safety
properties (author exclusion, fail-closed lenses, termination, orchestrator blindness) are tested
without a network. `tests/test_controller.py` sweeps the controller's input space for totality and
for the property that no rule generates at or beyond the hard cap.

Lint with `uv run ruff check src/ tests/`.

## CI and agentic review

Every PR gets a secret-free validation run (ruff, the offline suite on 3.11 and 3.12, a lockfile
check, `actionlint`, and a container build with a health-check smoke test), plus an agent review
whose panel the diff selects: **invariant** and **docs** run on every non-empty PR, and **security**,
**test**, and **quality** are added by path rules (see [docs/ci-pipeline.md](./docs/ci-pipeline.md)).
A deterministic judge aggregates their structured verdicts and writes the merge gate; it runs from
`main` with read-only permissions, so a PR cannot modify the code that judges it. Nothing in the
pipeline can push.

File an issue and an agent opens a PR for it; `/review` forces a fresh review
cycle on a PR.

The `invariant` reviewer is the one that earns its keep here: `docs/` is normative spec, so it
checks that a change preserves author exclusion, orchestrator blindness, fail-closed lenses,
severity floors, and termination — and blocks a change that alters one of those behaviors without
updating the spec and recording the decision.

- [docs/ci-pipeline.md](./docs/ci-pipeline.md) — what runs, and which properties are load-bearing
- [docs/ci-setup.md](./docs/ci-setup.md) — runner registration, secrets, branch protection
