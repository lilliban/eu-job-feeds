# Decisions

Numbered, with the context, what else was considered, what was chosen, and what
it costs. The costs are stated because someone will inherit these choices and
deserves to know what they are paying for.

---

## 1. Personio is validated by its XML root element, never by its status code

**Context.** Every other provider answers a request for an unknown company with
a 404. Personio redirects to `www.personio.com` and returns its marketing site.
Captured while building this, from `zzznotarealcompanyzzz.jobs.personio.de/xml`:
a redirect to `https://personio.com` and 33 KB of HTML. The status was 429 in
that capture and 200 in others — neither says anything about whether the company
exists.

**Alternatives.** (a) Trust the status code. (b) Check the final URL after
redirects. (c) Parse the body and require the Personio root element.

**Decision.** (c). `PersonioConnector._parse_root` returns the root only if the
document parses as XML *and* its root tag is `workzag-jobs`. Anything else means
"no board here".

**Consequences.** A connector trusting the status code would have declared that
every company in the world has a Personio board, and the dataset would have
filled with marketing HTML under real company names. The cost is that a future
change to Personio's XML root breaks the connector outright — which is the right
failure: loud and total, rather than quiet and wrong. The response body is also
read in full before it can be rejected, so a 1.7 MB marketing page is downloaded
to be discarded. A cheap substring pre-check avoids the parse but not the
download.

The same function refuses documents containing `<!DOCTYPE` or `<!ENTITY`.
`xml.etree` expands internal entities, and a job board has no reason to declare
any.

---

## 2. The canonical company name lives in the registry, never in a connector

**Context.** Connectors know slugs. Greenhouse says `datadog`; a person searching
the dataset types `Datadog`. Postings filed under a name nobody types are
postings nobody finds.

**Alternatives.** (a) Derive the name from the slug (`slug.title()`). (b) Use
whatever display name the provider returns. (c) Curate it in the registry.

**Decision.** (c). `registry/companies.yaml` holds `name`, and `build_posting`
takes `company_name` as a required argument. `Registry.name_for` falls back to
the raw slug — never a title-cased guess — when a board is unknown.

**Consequences.** (a) fails on the cases that matter: `BoschGroup` becomes
"Boschgroup" and `amazingcarecareers` becomes "Amazingcarecareers". (b) is
inconsistent — only Greenhouse, Recruitee and Workable return a name at all, and
they disagree about formatting ("SmartRecruiters Inc" vs "SmartRecruiters").
The cost is real: **adding a company is a manual step.** Discovery can propose
entries, but a human names them. That is the intended trade.

---

## 3. The lifecycle acts only on complete reads

**Context.** A posting closes after two consecutive reads that did not return
it. The failure mode is comparing the archive against a read that was not the
whole catalogue — a partial page walk, a timeout, or a filtered subset — which
closes everything outside the comparison.

**Alternatives.** (a) Count a miss whenever a posting is absent. (b) Count a miss
unless the request threw. (c) Have connectors declare explicitly whether they
walked the entire feed, and act only on that.

**Decision.** (c). `FetchOutcome.complete` is set by each connector, and
`lifecycle.merge` returns the archive untouched when it is false — no misses
counted, no timestamps moved, nothing closed.

`complete` is true for a clean 404 (the board genuinely does not exist) and for
an empty-but-valid response such as Lever's `200 []`. It is false for 5xx, 429,
transport errors, an unexpected payload shape, and a paginated walk that ended
short of `totalFound`.

**Consequences.** A provider having a bad day costs nothing: the data goes stale
rather than wrong. The cost is that a company that genuinely removes every
posting while its provider is also erroring keeps stale postings until a clean
read happens. Stale beats deleted.

Note that `complete` deliberately says nothing about whether advert *text* was
fetched — see #7.

---

## 4. Postings are keyed by the provider's id, not by `content_hash`

**Context.** The contract defines `content_hash` over title, company and the
first 500 characters of requirements. Location is not in it. Measured on
Datadog's real board: **29 hashes are shared by 83 of the 429 postings** — the
same role posted in several cities. `Commercial Account Executive` in Seoul,
Sydney and Denver is one hash and three adverts.

**Alternatives.** (a) Key the archive by `content_hash` and let the file hold one
row per hash. (b) Key by the provider's id and allow duplicate hashes in the
file. (c) Change the hash to include location.

**Decision.** (b), with (c) rejected outright — the hash is in production in the
consumer and cannot change. `lifecycle.identity` keys on `provider:external_id`,
and `external_id` is stored in each posting as a new field, which the contract
permits.

**Consequences.** With (a), 83 of Datadog's postings would collapse into 29 and
the dataset would report 375 openings where 429 exist; worse, which city
survived would depend on read order. With (b) **a consumer may see two rows
sharing a `content_hash`** — which is exactly what the contract says that field
is for, since it calls it the deduplication key. Files are slightly larger.

`external_id` is optional on load with an empty default, and `stored_identity`
falls back to `source_url`, so an archive written before the field existed keeps
matching instead of being treated as entirely new and closed.

---

## 5. Failed discoveries are remembered for 30 days

**Context.** Knowing a company has no public ATS is a useful result: it saves
seven probes on every run. Recording it permanently means a company that adopts
Greenhouse next month is never found again.

**Alternatives.** (a) Do not remember. (b) Remember permanently. (c) Remember
with an expiry.

**Decision.** (c), 30 days, in `registry/negative.json`.

Two answers are never written down:

- `ProbeResult.ERROR` — a timeout or a 429 answered nothing. Caching it would
  turn a moment's outage into a month of silence. Personio 429s readily, so this
  is not hypothetical.
- `ProbeResult.AMBIGUOUS` — see #6.

**Consequences.** A company adopting an ATS is found within 30 days rather than
immediately. The file grows by one line per confirmed miss and is purged of
expired entries on each discovery run.

---

## 6. SmartRecruiters can never prove a company absent

**Context.** An unknown company and a company with no open roles both return
`200` with an empty list. There is no way to distinguish them.

Separately, and undocumented: **the company identifier is case-sensitive.**
`bosch` returns 0 postings; `BoschGroup` returns 4713. Both are `200`. This is a
silent failure of exactly the kind the other traps are.

**Alternatives.** (a) Treat an empty list as "not found". (b) Treat it as
"found". (c) Add a third answer.

**Decision.** (c). `ProbeResult.AMBIGUOUS` is returned, surfaced to the operator,
and never cached. Slugs are treated as opaque and case-preserving everywhere —
in the registry, in URLs, and in filenames (`store._safe_stem` only replaces
characters a path cannot hold).

**Consequences.** SmartRecruiters companies must be confirmed by a person. That
is slower, and it is the only honest option available.

---

## 7. Advert text is fetched under a budget, and that does not affect `complete`

**Context.** SmartRecruiters and Workday return no advert text in their list
responses. One extra request per posting means 4713 requests for Bosch and 2000
for NVIDIA, on every run.

**Alternatives.** (a) Fetch every body every run. (b) Never fetch bodies.
(c) Fetch only bodies not already stored, under a per-run ceiling.

**Decision.** (c). `already_detailed_ids` returns the ids whose text is already
on disk; connectors skip those and stop after `DETAIL_BUDGET` (250 for
SmartRecruiters, 200 for Workday).

Crucially, this does **not** change `complete`. The list walk decides which
postings exist; a posting whose text has not been fetched is still present, and
the lifecycle must not close it.

**Consequences.** A first run against a large board leaves most postings without
`description` — NVIDIA showed 10% coverage on its first pass — and they fill in
over subsequent runs. Steady state costs almost nothing. A posting whose text
the company later edits is not re-read, so **descriptions can go stale**; that
is the real cost, and it is accepted because the title, location and URL stay
fresh and those are what a search filters on.

---

## 8. Workday is not a `Connector`

**Context.** Every other provider identifies a company with one opaque slug.
Workday needs three independent parts: tenant, data-centre number (`wd1`…`wd5`),
and career-site name. None is derivable from the others. A wrong site name on the
right tenant answers 422; some tenants answer 401 regardless. Both were observed
on real tenants (`sap`, `adidas`, `siemens`).

**Alternatives.** (a) Encode the triple into one slug string and parse it back.
(b) Give Workday its own type and code path.

**Decision.** (b). `WorkdayTarget` is a frozen dataclass; `WorkdayConnector` does
not inherit from `Connector`, and `CONNECTORS` does not contain it.

Discovery for Workday is **manual only**. Brute-forcing `wd1`–`wd5` against a
list of common site names is dozens of requests per company with an almost
always negative result, and it would look like abuse.

**Consequences.** The pipeline has one `if entry.provider == "workday"` branch.
That is a fair price for not smuggling a tuple through a string. Workday coverage
grows only as fast as someone adds entries by hand.

Also of note: **`limit` is capped at 20** — anything larger is a 400 — so
NVIDIA's 2000 openings are 100 POSTs before any detail call.

---

## 9. Only the four contract currencies are ever emitted

**Context.** The contract lists `EUR | USD | GBP | CHF | null`. European adverts
also quote SEK, NOK, PLN and CZK.

**Alternatives.** (a) Emit whatever currency was found. (b) Emit the amounts with
a null currency. (c) Emit nothing when the currency is outside the contract.

**Decision.** (c). `extract_salary` recognises the other currencies precisely so
it can *refuse* them rather than mislabel them, and `build_posting` clears
`salary_min`/`salary_max` whenever `salary_currency` is null.

**Consequences.** Nordic and Polish salaries are dropped even when clearly
stated. (a) risks a consumer comparing 500000 SEK against 50000 EUR as if they
were the same unit; (b) produces numbers with no unit, which is worse than
silence. Adding a currency is a one-line change once the consumer agrees.

---

## 10. Hourly and daily rates are not annualised; monthly rates are

**Context.** The contract has no field for a pay period, so every figure has to
mean the same thing.

**Decision.** Yearly figures pass through; monthly are multiplied by 12; weekly
by 52 when the provider states the period as structured data. **Hourly and daily
rates produce nothing.**

**Consequences.** Converting an hourly rate needs contracted hours, which no
provider reliably gives — a part-time role would be inflated to a full-time
salary. Monthly is unambiguous, and Recruitee states the period in a structured
field (`{"min": "2850", "period": "month", "currency": "EUR"}`), so nothing is
inferred. Contract and freelance roles quoted by the day are simply absent from
salary filters.

---

## 11. One file per company, stable byte-for-byte, with a monthly orphan branch

**Context.** A single JSON document rewritten every run makes each commit a full
copy of the dataset. Four runs a day for a year is a repository nobody wants to
clone.

**Alternatives.** (a) One document. (b) One file per company. (c) One file per
company plus periodic history pruning.

**Decision.** (c). `data/{provider}/{slug}.json`, fixed field order
(`models.FIELD_ORDER`), postings sorted by `(content_hash, source_url)`, `indent=2`,
trailing newline. `write_company` compares against what is on disk and returns
False when nothing changed, so the workflow commits only real differences.

History is collapsed monthly by `prune-history.yml`, which first publishes the
current dataset as a Release asset and then rebuilds the branch as an orphan with
a single commit.

**Consequences.** A run that changes nothing produces no commit at all. The cost
of pruning is that **per-commit history is lost**: "when exactly did this posting
appear" is answerable only to the granularity of the monthly snapshots. The
snapshots exist precisely so the data itself is never lost. Anyone tracking the
branch must expect a force-push once a month.

The sort key includes `source_url` because `content_hash` is not unique (#4);
sorting on the hash alone would leave the order of same-role-different-city
postings undefined and produce spurious diffs.

---

## 12. `first_seen_at` and `last_seen_at` are truncated to the day

**Context.** `last_seen_at` is rewritten for every posting on every successful
read. At full precision and four runs a day, **every company file changes four
times a day even when no posting does** — which defeats the entire reason for
one-file-per-company, and buries real changes in noise.

**Alternatives.** (a) Full precision, accept the churn. (b) Update the field only
when something else changed. (c) Truncate to midnight UTC.

**Decision.** (c). `models.seen_stamp` returns `2026-08-02T00:00:00+00:00`.

**Consequences.** (b) was rejected because it makes the field lie: it would no
longer mean "the last read that saw this". (c) keeps the meaning, to the day, and
makes an unchanged company file byte-identical between runs on the same day —
verified: a second consecutive run reports `Company files changed: 0`. The value
remains a full ISO 8601 datetime, so a consumer parsing it as one is unaffected.
The cost is that time-of-day is not recoverable; the file-level `updated_at`
records the actual read time.

---

## 13. Rate limiting is per host, with Personio slowed deliberately

**Context.** Greenhouse and Ashby are unrelated services. A global limiter would
make a request to one wait on the other, multiplying the run time by the number
of providers for no one's benefit.

**Decision.** `RateLimitedClient` keeps one limiter per host, defaulting to 0.34 s
between requests. Recruitee and Personio give every company a subdomain, so those
collapse onto the registrable suffix — limiting by full hostname would be no limit
at all. Each Workday tenant is a separate deployment and keeps its own limiter.

**Personio is spaced at 3 seconds.** Roughly two dozen requests at 2 s spacing was
enough to get *every* slug 429ed for several minutes, including ones that had
worked moments earlier. This was measured, not assumed.

Retries use full jitter (`random.uniform(0, min(2·2ⁿ, 30))`) and honour
`Retry-After`. Jitter matters because several connectors hit one host in
parallel and a fixed backoff would have them all retry on the same tick.

**Consequences.** Personio is the slowest provider by a wide margin. Only 408,
425, 429 and 5xx are retried; 401/403/404/422 are real answers and are returned
to the connector to interpret.

---

## 14. `requirements_raw` is recovered by splitting the body at a heading

**Context.** Greenhouse, Ashby, Lever and Workday ship one undivided body.
Without a split, `requirements_raw` would be null everywhere except Recruitee
and Workable — and since the contract defines `content_hash` over the
requirements, an always-empty third component would collapse every same-titled
role of a company into one hash.

**Alternatives.** (a) Leave it null. (b) Copy the description into it. (c) Split
at the first requirements-style heading, in several languages.

**Decision.** (c), with (b) as the fallback for the hash only when no heading
exists. Measured: 402 of Datadog's 429 bodies contain such a heading. Coverage
went from 0% to 93% on Greenhouse and 85% to 95% on Ashby.

**Consequences.** This is a regex over prose and it will mis-split sometimes.
When no heading matches, the body stays whole as the description and
`requirements_raw` is null rather than guessed. Two findings came out of building
it and are worth recording:

- NVIDIA's Workday adverts head their requirements `What we need to see:`, which
  no generic pattern would include.
- **Typographic apostrophes are more common than ASCII ones** — 67 vs 50 in one
  Recruitee board. Matching only `'` silently left `requirements_raw` null on 12
  of Ashby's 18 affected postings. Every pattern now accepts `’‘´'`.

---

## 15. Salary and experience extraction refuse by default

**Context.** A wrong salary is worse than a missing one: a consumer filtering on
`salary_min >= 40000` silently drops the right jobs and keeps the wrong ones,
with no error anywhere.

**Decision.** A number becomes a salary only when an explicit currency marker is
attached, *and* it falls in a plausible annual band (8 000 – 2 000 000), *and* it
is not followed by a counting noun. `tra 500 e 1000 clienti` fails all three;
`tra 50.000 e 100.000 clienti` fails the last one. Years of experience require an
experience keyword within about 70 characters, so `founded 3 years ago` and `a 5
year plan` produce nothing.

Structured provider data always wins over regex: Personio's `yearsOfExperience`
(`"7-10"`) and Recruitee's salary object are used directly.

**Consequences.** Coverage is lower than a permissive parser would report. That
is the intended trade — see the coverage table in the README, which is measured
rather than estimated. `RAL 35.000 - 45.000` without a currency yields nothing,
even though a human would read it as euros, because inferring the currency from
the language of the advert is a guess.

---

## 16. No LLM anywhere

**Context.** The normalisation rules are, in order of cost: structured provider
data, then regex, then nothing.

**Decision.** No model is called. A field that cannot be derived is null.

**Consequences.** Some fields stay sparse — `languages` in particular sits around
10% on English-language boards. An LLM would raise that number and make it
unauditable, non-deterministic between runs (breaking the byte-stability in #11),
and dependent on a paid API, which the zero-cost constraint forbids. A null is
honest; a plausible invention is not.

---

## 17. Workday's `total` is not trusted as proof a walk is complete

**Context.** Found on NVIDIA, the only Workday tenant registered: `total` on
the list endpoint reported 2000 while the tenant's real catalogue held 3237.
Every offset past 2000 kept answering with a full, non-empty page — never the
empty page a genuinely exhausted walk gives — just recycling postings already
collected. The connector took `len(postings) >= total` as proof the walk was
done, reported `complete=True` on 2000 of 3237 postings, and the lifecycle
(#3) went on to close the other 1237 across two runs as if they no longer
existed. Verified live: a "closed" posting's own URL answered `200`, and its
`externalPath` was absent from every page the connector could reach, capped or
not — the index behind the endpoint was silently capping its own result
window below what `total` claimed.

**Alternatives.** (a) Trust `total` as before. (b) Stop paginating only on an
empty page, ignoring `total` entirely. (c) Trust `total`, but confirm it with
exactly one extra request once reached.

**Decision.** (c). Once the walk believes `len(postings) >= total`, `fetch`
sends one more page request. An empty answer confirms `total` was honest,
`complete=True`. A non-empty answer means the index is capping results below
the real catalogue, and the outcome is reported `complete=False` — per #3, an
incomplete read leaves the archive untouched rather than closing what the walk
could not reach.

**Consequences.** (b) would work but pays for it on every one of the many
small Workday tenants that terminate cleanly via `total`, re-fetching pages
that add nothing new until an empty one finally shows up. (c) costs exactly
one extra request, only on tenants where `len(postings)` reaches `total` at
all. The real cost is that a tenant this large, once capped, can never be
walked to completion through this endpoint: NVIDIA's dataset is honestly stuck
at whatever the index will still hand back, correct but permanently partial,
until a facet-partitioned walk (splitting the query by `jobFamilyGroup`, each
slice its own sub-2000 window) is built — not done here, and out of scope for
the single tenant it would currently matter for.

The 1237 postings wrongly marked closed by this bug, in the two runs before
the fix, were corrected by hand in `data/workday/nvidia.json` once found:
`is_closed` and `consecutive_misses` reset, since the lifecycle itself cannot
retroactively undo a closure it was wrongly told to make.

---

## 18. The postings archive moved from git-committed JSON to a SQLite Release asset

**Context.** One file per company (#11) was chosen to keep commits small, but
the dataset still committed to `main` four times a day, every day. `registry/`
changes rarely; the postings themselves change on nearly every run. A separate
mechanism already existed for publishing the whole dataset as a Release asset
(`prune-history.yml`, monthly) — the precedent for treating a Release, not
git, as where bulk data lives.

**Alternatives.** (a) Keep committing JSON, rely on the monthly prune alone.
(b) Write both JSON (to git) and SQLite (to a Release), keeping two
representations in sync. (c) Stop committing postings to git entirely; publish
`jobs.sqlite` to a continuously-updated `latest` Release asset instead, and
read it back at the start of the next run as the only source of prior state.

**Decision.** (c). `sqlite_store.py` rebuilds `state/jobs.sqlite` from scratch
every run (same reasoning as #11's whole-file rewrite: reconciling row-level
diffs against postings that can close and reopen is exactly the bug class this
project avoids by staying simple), gzips it, and the `update.yml` workflow
uploads it — plus `state/changes.json`, the run's new/closed postings — to the
Release tagged exactly `latest`. Git keeps only `registry/` and
`data/index.json` (`store.py` now writes only the latter). `changes.json` is
overwritten every run, with no historical trail beyond the last one.

The table's primary key is `(source_board, slug, row_key)`, where `row_key` is
`external_id` (or `source_url` when blank) — not just `(source_board,
row_key)`, which is all `lifecycle.identity` needs when every company has its
own file. The file boundary used to be what kept two companies on the same
board from colliding on `external_id`; one shared table has to make that
boundary explicit, or two Greenhouse orgs with numerically-overlapping ids
would silently overwrite each other's rows. This is a genuine strengthening of
#4's identity scheme, not a restatement of it.

**Consequences.** Per-commit history of the postings is gone entirely, not
merely compacted monthly (b) would have kept it in git while adding a second
representation to keep consistent for no clear benefit, and was rejected on
that basis. `jobs.sqlite` itself carries no dated history beyond what
`prune-history.yml` now also attaches to its monthly snapshot releases (added
in the same change, so the monthly full-dataset backup does not silently
disappear). A consumer wanting "what changed three runs ago" cannot get it
from `changes.json` — only from re-diffing snapshot releases by hand. The
`latest` tag must always be addressed explicitly (`gh release view/download/
upload latest`); omitting it resolves to GitHub's most-recently-published
release, which after a `prune-history.yml` run would silently be the wrong,
dated `snapshot-YYYY-MM` one instead.

---

## 19. Zefix seeds discovery; SA/GmbH only, batched forever, added without review

**Context.** The registry held 55 hand-added companies. Growing it by pasting
names into a chat does not scale. Zefix — the Swiss central commercial
register — lists every active legal entity and is queryable for free, without
an account, via SPARQL on `https://lindas.admin.ch/query` (graph
`https://lindas.admin.ch/foj/zefix`, refreshed daily). Measured live against
the real endpoint while building this: **794,210** active entities. Two facts
that only showed up by querying it, not by reading documentation:

- `schema:identifier` is not one-to-one with a company — most carry two or
  three identifier URIs (UID, CHID, a legacy register number). Joining on it
  without filtering to the UID-shaped one (`FILTER(CONTAINS(STR(?idUri),
  "/UID/"))`) triples every row: 1,629,570 rows vs 543,190 distinct companies,
  confirmed by comparing `COUNT` against `COUNT(DISTINCT ...)`.
- Zefix carries **no employee count or any size signal**. The eCH-0097 legal
  form is the only available proxy for "a real company" — and it is a weak
  one: AG/SA (`0106`, 251,133) plus GmbH/Sagl (`0107`, 292,057) alone is
  543,190, well over half of every active entity in the register.

**Alternatives considered.**
1. *Scale of the sweep* — (a) probe all 794,210 entities against every ATS
   provider, (b) filter to a legal-form subset first, (c) do (b) and never
   attempt a complete sweep, treating the backlog as permanent.
2. *Priority within the filtered set* — (a) rank by an inferred size signal,
   (b) no ranking, stable batches in UID order.
3. *Registry entry trust* — (a) require human confirmation before a
   Zefix-sourced hit is added, (b) add automatically like a `discover --write`
   hit, (c) add automatically with its own `source` value and Zefix's own
   legal name.

**Decision.** 1c, 2b, 3c. Probing all 794,210 entities against 7 providers is
on the order of 5.5 million requests — the same shape of abuse the project
already refused for Workday (#8), just at a different scale. SA/GmbH narrows
the field to 543,190, still worked through in daily batches
(`zefix-discover.yml`, `--batch-size` default 200) that never finish and are
not meant to: new companies get incorporated continuously, so this is a
standing background process, not a one-off migration.

No ranking beyond the legal-form cut: there is no size signal in the data to
rank by, and inventing one (e.g. treating AG as "bigger" than GmbH) would be a
guess dressed up as a measurement — worse than admitting the limitation.
Companies already in the registry are always skipped first (`_already_known`
in `cli.py`, matching on name or on `discovery.candidate_slugs`), so the
batches spend their budget on genuinely new ground.

Zefix-sourced hits are added to the registry with `source="zefix"` and no
human review — a deliberate, narrow exception to #2 ("adding a company is a
manual step"). The exception is safe specifically because the *name* is no
longer a guess: it comes from `schema:legalName` in an authoritative
government register, not a slug or an ATS's inconsistent display name. Volume
makes manual review impractical at this scale, and `enabled: false` already
exists as the correction mechanism for anything wrong.

**Consequences.** A weekly `zefix-sync.yml` snapshot (`state/zefix.sqlite`,
published the same way as `jobs.sqlite.gz` on the `latest` release, per #18)
is the source of truth for what is pending; a company's row keeps
`processed_at IS NULL` until a daily batch reaches it, so coverage grows by
about 200/day — reaching the full 543,190 once takes years, and that is
accepted, not a bug to fix later. `write_snapshot` is an **upsert**, unlike
`sqlite_store.write_database`'s full rebuild: a company still active on a
re-sync must keep whatever `processed_at` it already has, or every weekly
sync would silently re-open the discovery queue for the entire register.
Wikidata/OpenStreetMap enrichment and Common Crawl page-linking, both named in
the original brief for this phase, are deliberately **not** built here: they
resolve a company to its website, which has no consumer until the career-page
crawler (a later phase) exists to use it. The cost of the automatic-add
exception: a wrong entry (a name collision, a slug that happens to answer for
the wrong company) sits in the registry until a person notices and disables
it — there is no automatic correctness check beyond "the ATS provider
answered for this slug".

**Addendum, measured on the first real batch.** `discovery.candidate_slugs`
includes a bare-first-word fallback for a multi-word name (`"inter"` for
"Inter-Skript AG in Liquidation") — reasonable when a person reviews the hit
(`eu-job-feeds discover`), not when it goes straight into the registry
unreviewed. The first 20-company batch hit this exactly: 2 of 5 automatic
adds were false positives, both via that fallback — "Inter-Skript AG in
Liquidation" (a Swiss company **in liquidation**) matched an unrelated
Brazilian company's Greenhouse board via the generic slug "inter"; "Art
Contacts Sàrl" matched an unrelated German company's Personio board via
"art". `zefix_discover`'s automatic path now calls
`zefix.safe_candidate_slugs`, which drops that fallback and tries only
candidates that encode the whole name. This also loses true positives whose real slug happens to be the first word
alone (e.g. "ALSO Holding AG" -> `also`, found correctly in the same batch)
— accepted, since a collision on an entire company name is far rarer than on
one common word of it. The company is not lost forever: it is marked
processed and will not be retried by `zefix-discover` again, but remains
reachable through a manual `eu-job-feeds discover "Company Name"` (a human
reviews the hit before it is added) or through a later phase that resolves a
company to its actual domain instead of guessing from its name.

**Second addendum: `safe_candidate_slugs` still collides, and the first
production week ran neither workflow at all.** Two further things, both
measured, not assumed.

First, dropping the bare-first-word fallback narrows the risk but does not
remove it: `safe_candidate_slugs` still tries the whole name squashed
together, and a short, common first name can still produce a short, common
slug on its own. Verified live against Workable (which, uniquely among the
providers, echoes a company's own display name back — `WorkableConnector.
account_name`, unused until now): of 10 `source="discovered"` entries
re-checked a week after being added, 7 were correct (`Aleph Alpha` ->
`"Aleph"`, `Grafana Labs` -> `"Grafana"`, etc.) and **3 were wrong** —
`workable/cube` (added for "Cube Dev") answers for "CUBE Edu Services Pte
Ltd"; `workable/ergon` (added for "Ergon Informatik") answers for "ERGON
FOODS"; `workable/soda` (added for "Soda Data") very likely answers for an
unrelated "SoDA". A 30% error rate on this small, reverified sample is a
real number, not a worst case to round down from. The other ~10 risky
entries live at the time (Ashby, Lever, Recruitee, SmartRecruiters) are not
yet checkable this way — none of those providers' list endpoints return a
company display name, so confirming them needs a different signal, not yet
built.

Second, `zefix-sync.yml` (`timeout-minutes: 30`) and `zefix-discover.yml`
(`timeout-minutes: 45`) were given time limits picked before either had ever
been run for real. The actual first full Zefix pull took 49m47s; every
scheduled `zefix-sync` run in its first week (2 of 2) and every scheduled
`zefix-discover` run (7 of 7) was silently killed by its own timeout,
confirmed from the Actions run history by each run's wall-clock duration
landing within seconds of its configured limit. Because the timeout fires
mid-job, neither the registry commit nor the snapshot re-upload step was
ever reached — so the batch's probing work was also thrown away each time,
not merely delayed, and the Zefix discovery queue made zero measured
progress in its first week in production. Fixed by raising both limits with
real margin (90 and 60 minutes) and lowering `zefix-discover`'s default
batch size from 200 to 100, since Personio's 3s-per-request floor
(decision #13) was the dominant cost at the old batch size. The lesson
generalizes: a `timeout-minutes` picked before measurement is a guess, and
an unmonitored scheduled workflow can fail silently and completely, 100% of
the time, for as long as nobody checks its run history.

**Third addendum: round-hour cron schedules did not fire at all.** The day
after the timeout fix shipped, neither `zefix-sync.yml` (`cron: "0 4 * * 1"`)
nor `zefix-discover.yml`'s nearby `"30 5 * * *"` produced a run by 90+
minutes past their scheduled time — not cancelled, not queued, simply never
triggered. GitHub's own documentation already warns that schedules landing
on a round hour or half-hour are the most congested and the most likely to
be delayed or silently dropped; `update.yml`'s existing `"17 */6 * * *"`
(minute 17, never changed from the project's first commit) was already
avoiding this, and its run history backs that up — a 100% fire rate across
40+ scheduled runs, against zero fires for either Zefix schedule on their
first opportunity after the timeout fix. Moved both, and `prune-history.yml`
(also on the hour), to arbitrary off-peak minutes. The lesson: a schedule
that looks reasonable can be silently unreliable for a structural reason
with nothing to do with this project's own code, and `update.yml` already
contained the fix as a convention nobody had written down or carried over
to the workflows added after it.

---

## 20. `posted_date` is truncated to `YYYY-MM-DD`; `country_code` needed no change

**Context.** job_matcher asked for two things, both framed the right way: only
capture what the ATS already provides as structured data, never derive or
guess. Audited both against every connector's real payload rather than
assumed.

**`country_code`.** Already structured-first everywhere it can be:
Ashby reads `address.postalAddress.addressCountry` ("USA"), Lever reads
`entry.country`, Recruitee reads `entry.country_code`, SmartRecruiters reads
`location.country` ("pl"), Workable reads `locations[].countryCode`, Workday
reads `country.descriptor` from the detail call (subject to the same
per-run detail budget as advert text, #7). `normalize_country_code` already
accepts ISO-2, ISO-3, and country names in several languages, so whatever
shape a provider sends is handled. **Greenhouse and Personio have no country
field anywhere in their public payloads** — confirmed by reading their actual
JSON/XML, not assumed — so for these two, `split_location` on the free-text
`location` string remains the only source, same as before. No code to write:
the request was already satisfied for every provider that has the data.

**`posted_date`.** Also already read from a structured field by every
connector — never derived from free text — but passed through verbatim, and
providers disagree on shape: Workable sends a bare date (`2026-07-13`), most
others a full ISO 8601 datetime (`2026-07-14T08:29:20.852Z`), Lever an epoch
in milliseconds that its own connector already converts to ISO 8601. A
consumer filtering "postings from the last N days" had to handle several
shapes for what is conceptually one value.

**Decision.** Add `normalize.dates.normalize_posted_date`, called once in
`build_posting`: takes the leading `YYYY-MM-DD` off whatever ISO-shaped
string the connector produced. A value that does not start with a date is
dropped to `None` rather than passed through — same reasoning as #15: a field
whose contract promises `YYYY-MM-DD` is worse off holding something else than
holding nothing. This only ever reformats a value already sourced from
structured data; it invents nothing a connector did not already read from the
ATS.

**Consequences.** `posted_date` values written from this point on are always
exactly `YYYY-MM-DD` or `None` — never a value with a time component, never a
provider-specific shape. Postings already on record keep whatever timestamp
shape they were written with until the next read refreshes them (`build_posting`
runs on every fetch, so steady state converges within the lifecycle's normal
two-miss window at worst). No connector or RawJob field changed — this is
purely a normalisation step, consistent with "regex over text is the
fallback, never the first resort" from the brief: here, the data was never
textual guessing to begin with, only unformatted.

---

## 21. `tags` is new; only Recruitee fills it, and it is not called "skills"

**Context.** job_matcher's third request: a structured skills list, when the
ATS exposes one as tags rather than only inside free-text requirements, so a
skill-match query can run without an LLM call where the data already allows
it. Checked every connector's real payload for anything tag- or skill-shaped,
not assumed.

**What is actually there.** Only **Recruitee** has a genuinely structured,
always-present field for this: `offers[].tags`, a plain list of strings.
Greenhouse has `metadata`, a company-configured custom-field list (already
used for `contract_type` via its "Time Type" entry) — some companies *could*
add a field named "Skills" there, but nothing marks any entry as meaning
that; detecting one by matching likely names ("Skills", "Tech Stack",
"Required Skills", ...) would be exactly the kind of guessing the request
asked not to do, since a false match would misreport an unrelated custom
field as skills. Lever's `categories` (commitment/department/location/team),
Personio's `occupation`/`occupationCategory`, and Workable's `function`/
`industry` are job-classification fields, not skills lists. Ashby, SmartRecruiters
and Workday expose nothing comparable in their list or detail payloads.

**Decision.** Add `tags: list[str]` to `RawJob` and `JobPosting` (schema
addition, same basis as `external_id` in #4 — the contract permits new
fields). Populated only by `RecruiteeConnector`, straight from `offers[].tags`,
filtered to non-empty strings. Every other connector leaves it at the default
empty list — no custom-field name-matching anywhere.

**Deliberately not called `skills`.** Recruitee's `tags` is a general-purpose
label a company can use however it wants — diversity flags, urgency
markers, internal routing codes, as well as skills. Naming the field `skills`
would assert a meaning the source does not guarantee, the same category of
error the second addendum to #19 is about (trusting a signal further than it
actually supports). The field is named for what it verifiably is — the ATS's
own tags, verbatim — and a consumer still has to decide whether a given
tag reads as a skill; that judgment is exactly what this field cannot make
for them, and no provider's data lets it be made automatically today.

**Consequences.** `tags` is `[]` for the large majority of postings (six of
seven providers never set it, and it is empty for untagged Recruitee offers
too) — not a shortfall to fix, since nothing exists to read for the others.
Any future provider found to expose a real, unambiguously-named skills field
should populate this same field, not a new one, keeping one shape for "the
ATS's own structured tags" across providers.


## 22. Swiss focus: country filter, detail text carried over, and where the collector stops

**Context.** The Swiss feed held about 170 open postings, a handful relevant.
Three causes, found by reading the code and the archive:

1. `lifecycle.merge` rebuilt every still-open posting from the fresh read and
   kept only four fields. SmartRecruiters and Workday skip the per-advert detail
   call for adverts already stored (`already_detailed_ids`), so the fresh read
   carried no text and the stored text was overwritten with nothing. The archive
   never held more adverts with text than one run's detail budget (250 for
   SmartRecruiters): Bosch 297 of 5464, SGS 290 of 4931, Delivery Hero 316 of 1139.
   Every run re-spent the same budget on the same adverts.
2. Several registry entries pointed at the wrong ATS (Novartis, Alcon, Logitech,
   Lonza and others were registered on Workable or SmartRecruiters; the Workable
   accounts exist but hold 0 postings; the real catalogues are on Workday).
3. A global board (Novartis, Eurofins, Unilever) read in full is thousands of
   postings and, for Workday and SmartRecruiters, one detail call each.

**Decision.**

- `merge` rebuilds a posting from its stored text, source URL, contract type,
  start date and country when the connector skipped the detail call
  (`_detail_was_skipped`). Everything derived from the text is recomputed, so
  `content_hash` is unchanged. An advert re-read with text still replaces the
  stored one: companies edit adverts in place.
- `CompanyEntry.country` (ISO alpha-2, optional). Workday filters at the source
  with the tenant's own country facet, SmartRecruiters with `country=`; both
  before any detail call. Every other provider reads everything in one request
  and is filtered afterwards in `pipeline.filter_country`. The filter only ever
  runs on a complete read, so a posting that disappears from the filtered read
  closes after two misses like any other. A Workday site with no country facet is
  reported as an incomplete read and skipped, never read unfiltered. A posting
  whose country cannot be established is not kept.
- Disabled, not deleted: the empty Workable shells, the dead Recruitee
  `debiopharm`, and SmartRecruiters `lonza`. `enabled: false` keeps the record,
  so discovery does not add them back.
- Lever: a `404` on `api.lever.co` is checked against `api.eu.lever.co` before it
  is read as "no such board". Personio: `fetch` tries `.jobs.personio.com` when
  `.de` has no feed (`probe` does not, see #13). Lever is spaced at 1s, the
  `Crawl-delay` its robots.txt asks for.
- The webhook URL is the credential: logs carry the host only. Workflow inputs
  reach the shell through `env:`, not by interpolation.

**Where the collector stops.**

- **Anti-bot challenge.** Cloudflare answers some clients with a challenge page
  (`cf-mitigated: challenge`, under status 429). Measured on Workday tenants from
  one machine: the Python client was challenged, one `curl` request to the same
  URL was not. The collector does not try to get past a challenge, which would
  mean pretending to be a different client. `RateLimitedClient` raises
  `BlockedByChallenge` on the first one, never retries it, and asks that host
  nothing more for the run; the read is incomplete, so nothing is closed. Workday
  tenants now share one limiter at one request a second: a burst over two dozen
  tenants was enough to be challenged on most of them.
- **robots.txt.** Checked before adding a source. `api.smartrecruiters.com` says
  `User-agent: * / Disallow: /` (only LinkedInBot is allowed). No new
  SmartRecruiters entry was added on this basis. The 20 that were already in the
  registry are untouched; whether they stay is a decision for the owner, not a
  side effect of this change. Workday tenants allow their site path and disallow
  only `/refreshFacet/`; Greenhouse disallows `/embed/`; Lever, Workable,
  Recruitee and Personio publish no restriction on the API paths.

**Consequences.** The first run after this change still reads the text of
adverts it has never seen; from the second run on, only new adverts cost a detail
call. `update --only ...` rebuilds the database from the companies it queried,
so rows of every other company disappear from `jobs.sqlite`: leave the manual
`only` input of the workflow empty in production.
