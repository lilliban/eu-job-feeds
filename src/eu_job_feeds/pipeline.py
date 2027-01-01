"""Run one update: read every registered company, merge, write, summarise."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import sqlite_store
from .changes import CHANGES_PATH, write_changes
from .connectors import CONNECTORS, WorkdayConnector
from .http import RateLimitedClient
from .lifecycle import MergeStats, already_detailed_ids, merge
from .models import FetchOutcome, JobPosting, RawJob, seen_stamp
from .normalize import normalize_country_code, split_location
from .notify import notify_new_postings
from .telegram import notify_telegram
from .registry import CompanyEntry, Registry
from .sqlite_store import DB_PATH, CompanyPostings
from .store import DATA_DIR, read_unhealthy_since, write_index

log = logging.getLogger(__name__)

#: How many companies are read at once. Spacing is enforced per host anyway, so
#: this only bounds memory and how many hosts are in flight together.
DEFAULT_CONCURRENCY = 6

#: A source that gave nothing for this long is listed in the run summary. One bad
#: run is normal (an outage, a challenge); several days usually mean the company
#: moved to another system or the registry entry is wrong.
UNHEALTHY_AFTER_DAYS = 3


@dataclass
class RunSummary:
    companies_queried: int = 0
    companies_written: int = 0
    new_jobs: int = 0
    closed_jobs: int = 0
    reopened_jobs: int = 0
    total_jobs: int = 0
    #: provider -> list of "slug: reason" for reads that did not complete.
    failures: dict[str, list[str]] = field(default_factory=dict)
    skipped: int = 0
    #: Sources with no usable answer for `UNHEALTHY_AFTER_DAYS` or more, as
    #: "provider/slug: reason since date".
    unhealthy: list[str] = field(default_factory=list)

    def record(self, entry: CompanyEntry, stats: MergeStats) -> None:
        self.companies_queried += 1
        if stats.skipped:
            self.skipped += 1
            reason = stats.errors[0] if stats.errors else "incomplete read"
            self.failures.setdefault(entry.provider, []).append(f"{entry.key}: {reason}")
            return
        if stats.new or stats.newly_closed or stats.reopened:
            self.companies_written += 1
        self.new_jobs += stats.new
        self.closed_jobs += stats.newly_closed
        self.reopened_jobs += stats.reopened
        self.total_jobs += stats.total

    def as_markdown(self) -> str:
        """The summary appended to the Actions job page."""
        lines = [
            "## eu-job-feeds update",
            "",
            f"- Companies queried: **{self.companies_queried}**",
            f"- Companies with changes: **{self.companies_written}**",
            f"- New postings: **{self.new_jobs}**",
            f"- Newly closed: **{self.closed_jobs}**",
            f"- Reopened: **{self.reopened_jobs}**",
            f"- Postings on record: **{self.total_jobs}**",
            f"- Incomplete reads (nothing closed for these): **{self.skipped}**",
        ]
        if self.failures:
            lines += ["", "### Providers that failed", ""]
            for provider, entries in sorted(self.failures.items()):
                lines.append(f"- **{provider}** ({len(entries)}):")
                lines += [f"  - {e}" for e in entries[:10]]
                if len(entries) > 10:
                    lines.append(f"  - …and {len(entries) - 10} more")
        else:
            lines += ["", "No provider failures."]
        if self.unhealthy:
            lines += [
                "",
                f"### Sources giving nothing for {UNHEALTHY_AFTER_DAYS}+ days ({len(self.unhealthy)})",
                "",
                "No open postings can simply mean no openings; a failing read cannot.",
                "",
            ]
            lines += [f"- {s}" for s in sorted(self.unhealthy)]
        return "\n".join(lines) + "\n"


def _in_country(job: RawJob, country: str) -> bool:
    """True when the posting is located in `country`. Unknown counts as not in it."""
    code = normalize_country_code(job.country_code) or split_location(job.location)[1]
    return code == country.upper()


def filter_country(outcome: FetchOutcome, country: str | None) -> FetchOutcome:
    """Keep only the postings located in `country`.

    Applied to a *complete* read, so it is safe for the lifecycle: a posting that
    is now abroad, or whose place cannot be established, is simply absent from
    the read and closes after two misses like any other. An incomplete read is
    returned untouched, because it changes nothing anyway.
    """
    if not country or not outcome.complete:
        return outcome
    kept = [job for job in outcome.jobs if _in_country(job, country)]
    if len(kept) != len(outcome.jobs):
        log.info(
            "%s/%s: kept %d of %d postings located in %s",
            outcome.provider, outcome.slug, len(kept), len(outcome.jobs), country,
        )
    return outcome.model_copy(update={"jobs": kept})


async def _fetch_one(
    client: RateLimitedClient,
    entry: CompanyEntry,
    stored: list[JobPosting],
) -> FetchOutcome:
    detailed = already_detailed_ids(stored)

    if entry.provider == "workday":
        assert entry.workday is not None  # guaranteed by CompanyEntry validation
        # Filtered at the source by the tenant's own country facet. Not filtered
        # again here: a posting whose detail call was skipped has no country of its
        # own in the read, and the facet already vouches for it.
        return await WorkdayConnector().fetch(
            client, entry.workday.to_target(), already_detailed=detailed, country=entry.country
        )

    connector = CONNECTORS.get(entry.provider)
    if connector is None:
        return FetchOutcome(
            provider=entry.provider,
            slug=entry.key,
            complete=False,
            error=f"no connector for provider {entry.provider!r}",
        )
    if getattr(connector, "supports_country", False):
        # Filtered at the source, before the per-advert detail call (SmartRecruiters).
        return await connector.fetch(
            client, entry.slug or "", already_detailed=detailed, country=entry.country
        )
    # The rest read everything in one request, so filtering the result costs nothing.
    outcome = await connector.fetch(client, entry.slug or "", already_detailed=detailed)
    return filter_country(outcome, entry.country)


async def run_update(
    registry: Registry,
    *,
    data_dir: Path = DATA_DIR,
    db_path: Path = DB_PATH,
    changes_path: Path = CHANGES_PATH,
    concurrency: int = DEFAULT_CONCURRENCY,
    client: RateLimitedClient | None = None,
) -> RunSummary:
    """Read every enabled company and write what changed."""
    entries = list(registry.enabled())
    summary = RunSummary()
    stamp = seen_stamp()
    index: list[dict] = []
    #: Read once, up front, rather than per company: it is one shared file, and
    #: nothing here mutates it, so every concurrent task can read it safely.
    prior = sqlite_store.load_all(db_path)

    #: Read before `write_index` replaces the file at the end of the run.
    unhealthy_since = read_unhealthy_since(data_dir=data_dir)

    owned_client = client is None
    http = client or RateLimitedClient()
    gate = asyncio.Semaphore(concurrency)
    #: Postings first seen on this run, across every company. Populated inside
    #: `one()`; safe to share across the concurrent tasks below because nothing
    #: awaits between the read and the append (see `RateLimitedClient` for the
    #: same reasoning applied to `index.append`).
    new_postings: list[JobPosting] = []
    closed_postings: list[JobPosting] = []
    db_rows: list[CompanyPostings] = []

    async def one(entry: CompanyEntry) -> None:
        stored = prior.get((entry.provider, entry.key), [])
        async with gate:
            try:
                outcome = await _fetch_one(http, entry, stored)
            except Exception as exc:  # a connector bug must not sink the whole run
                log.exception("%s/%s: unhandled error", entry.provider, entry.key)
                outcome = FetchOutcome(
                    provider=entry.provider,
                    slug=entry.key,
                    complete=False,
                    error=f"unhandled: {exc!r}",
                )

        postings, stats = merge(
            stored, outcome, company_name=entry.name, seen_at=stamp
        )
        summary.record(entry, stats)
        new_postings.extend(stats.new_postings)
        closed_postings.extend(stats.closed_postings)
        db_rows.append(CompanyPostings(entry.provider, entry.key, postings))

        open_count = sum(1 for p in postings if not p.is_closed)
        record = {
            "company_name": entry.name,
            "source_board": entry.provider,
            "slug": entry.key,
            "job_count": len(postings),
            "open_job_count": open_count,
            "updated_at": stamp,
            "last_read_complete": not stats.skipped,
        }
        if stats.skipped or not open_count:
            since = unhealthy_since.get((entry.provider, entry.key), stamp)
            record["unhealthy_since"] = since
            days = (date.fromisoformat(stamp[:10]) - date.fromisoformat(since[:10])).days
            if days >= UNHEALTHY_AFTER_DAYS:
                reason = "read failing" if stats.skipped else "no open postings"
                summary.unhealthy.append(
                    f"{entry.provider}/{entry.key}: {reason} since {since[:10]}"
                )
        index.append(record)

    try:
        await asyncio.gather(*(one(e) for e in entries))
        await notify_new_postings(http, new_postings)
        await notify_telegram(http, new_postings)
    finally:
        if owned_client:
            await http.aclose()

    write_index(index, data_dir=data_dir)
    sqlite_store.write_database(db_rows, db_path)
    write_changes(new_postings, closed_postings, changes_path)
    return summary
