"""Keeping only one country's postings from a global board.

The cost that matters is the per-advert detail call (SmartRecruiters, Workday):
it must never be spent on a posting abroad, so those two connectors filter at
the source. Every other provider ships the whole catalogue in one request, so
the pipeline filters the result afterwards.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eu_job_feeds import pipeline
from eu_job_feeds.connectors.smartrecruiters import SmartRecruitersConnector
from eu_job_feeds.connectors.workday import WorkdayConnector, WorkdayTarget
from eu_job_feeds.http import RateLimitedClient
from eu_job_feeds.models import FetchOutcome, RawJob
from eu_job_feeds.registry import CompanyEntry, Registry

from .conftest import FakeClient

TARGET = WorkdayTarget("acme", "wd3", "Careers")
LIST_URL = "/wday/cxs/acme/Careers/jobs"


class TestRegistryField:
    def test_country_is_normalised_to_upper_case(self) -> None:
        entry = CompanyEntry(name="Acme", provider="greenhouse", slug="acme", country="ch")
        assert entry.country == "CH"

    def test_default_is_no_filter(self) -> None:
        assert CompanyEntry(name="Acme", provider="greenhouse", slug="acme").country is None

    @pytest.mark.parametrize("bad", ["switzerland", "C", "1H", ""])
    def test_a_value_that_is_not_an_iso_code_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError):
            CompanyEntry(name="Acme", provider="greenhouse", slug="acme", country=bad)


def sr_entry(posting_id: str, country: str) -> dict:
    return {
        "id": posting_id,
        "name": f"Planner {posting_id}",
        "location": {"city": "Somewhere", "country": country, "fullLocation": "Somewhere"},
    }


class TestSmartRecruiters:
    def test_the_list_url_carries_the_country(self) -> None:
        url = SmartRecruitersConnector().list_url("Eurofins", country="CH")
        assert url.endswith("&country=ch")

    def test_no_country_means_the_url_is_unchanged(self) -> None:
        assert "country" not in SmartRecruitersConnector().list_url("Eurofins")

    async def test_detail_is_never_fetched_for_a_posting_abroad(self) -> None:
        """Even if the API answered with a stray foreign posting."""
        page = {"totalFound": 2, "content": [sr_entry("1", "ch"), sr_entry("2", "us")]}
        client = FakeClient({
            "postings?limit": (200, json.dumps(page)),
            "postings/": (200, "{}"),
        })
        outcome = await SmartRecruitersConnector().fetch(client, "Acme", country="CH")

        assert outcome.complete is True
        assert [j.external_id for j in outcome.jobs] == ["1"]
        detail_calls = [c for c in client.calls if "limit" not in c]
        assert detail_calls == ["https://api.smartrecruiters.com/v1/companies/Acme/postings/1"]
        assert "country=ch" in client.calls[0]


def workday_page(total: int, postings: list[dict]) -> str:
    return json.dumps({"total": total, "jobPostings": postings})


def facets(parameter: str = "locationCountry", countries=(("Switzerland", "id-ch"), ("India", "id-in"))):
    return json.dumps({
        "total": 5,
        "jobPostings": [{"title": "x", "externalPath": "/job/x_1"}],
        "facets": [
            {"facetParameter": "timeType", "values": [{"descriptor": "Full time", "id": "t"}]},
            {
                "facetParameter": "locationMainGroup",
                "values": [
                    {
                        "facetParameter": parameter,
                        "descriptor": "Country",
                        "values": [{"descriptor": n, "id": i, "count": 1} for n, i in countries],
                    }
                ],
            },
        ],
    })


def swiss_posting(n: int) -> dict:
    return {"title": f"Supply Chain Analyst {n}", "externalPath": f"/job/Zug/Analyst_{n}", "locationsText": "Zug"}


class TestWorkday:
    async def test_the_country_facet_is_applied_to_every_page(self) -> None:
        client = FakeClient({
            LIST_URL: [
                (200, facets()),
                (200, workday_page(1, [swiss_posting(1)])),
                (200, '{"total": 1, "jobPostings": []}'),
            ],
            "/job/": (200, "{}"),
        })
        outcome = await WorkdayConnector().fetch(client, TARGET, country="CH")

        assert outcome.complete is True
        assert len(outcome.jobs) == 1
        # first call reads the facets, the rest ask for Switzerland only
        assert client.posted[0][1]["appliedFacets"] == {}
        assert client.posted[1][1]["appliedFacets"] == {"locationCountry": ["id-ch"]}
        assert client.posted[2][1]["appliedFacets"] == {"locationCountry": ["id-ch"]}

    async def test_a_differently_named_country_facet_is_found(self) -> None:
        client = FakeClient({
            LIST_URL: [
                (200, facets(parameter="Location_Country")),
                (200, workday_page(0, [])),
            ],
        })
        outcome = await WorkdayConnector().fetch(client, TARGET, country="CH")
        assert outcome.complete is True
        assert client.posted[1][1]["appliedFacets"] == {"Location_Country": ["id-ch"]}

    async def test_no_posting_in_the_country_is_a_complete_empty_read(self) -> None:
        client = FakeClient({LIST_URL: (200, facets(countries=(("India", "id-in"),)))})
        outcome = await WorkdayConnector().fetch(client, TARGET, country="CH")
        assert outcome.complete is True
        assert outcome.jobs == []
        assert len(client.posted) == 1  # nothing was walked

    async def test_a_site_without_a_country_facet_is_skipped_not_read_unfiltered(self) -> None:
        no_facet = json.dumps({"total": 9000, "jobPostings": [], "facets": [
            {"facetParameter": "timeType", "values": [{"descriptor": "Full time", "id": "t"}]}
        ]})
        client = FakeClient({LIST_URL: (200, no_facet)})
        outcome = await WorkdayConnector().fetch(client, TARGET, country="CH")
        assert outcome.complete is False
        assert "country facet" in (outcome.error or "")
        assert len(client.posted) == 1  # the 9000 postings were not walked

    async def test_without_a_country_nothing_changes(self) -> None:
        client = FakeClient({LIST_URL: [(200, workday_page(0, []))]})
        outcome = await WorkdayConnector().fetch(client, TARGET)
        assert outcome.complete is True
        assert client.posted[0][1]["appliedFacets"] == {}


def raw(external_id: str, *, country: str | None = None, location: str | None = None) -> RawJob:
    return RawJob(
        provider="greenhouse",
        external_id=external_id,
        title="Data Analyst",
        source_url=f"https://example.test/{external_id}",
        description_text="Hiring.",
        country_code=country,
        location=location,
    )


def complete(*jobs: RawJob) -> FetchOutcome:
    return FetchOutcome(provider="greenhouse", slug="acme", complete=True, jobs=list(jobs))


class TestPipelineFilter:
    def test_keeps_only_the_country(self) -> None:
        out = pipeline.filter_country(
            complete(raw("1", country="CH"), raw("2", country="DE"), raw("3", location="Zürich, Switzerland")),
            "CH",
        )
        assert [j.external_id for j in out.jobs] == ["1", "3"]

    def test_a_posting_with_no_known_place_is_not_kept(self) -> None:
        out = pipeline.filter_country(complete(raw("1", location="Remote")), "CH")
        assert out.jobs == []

    def test_no_country_means_no_filter(self) -> None:
        outcome = complete(raw("1", country="DE"))
        assert pipeline.filter_country(outcome, None) is outcome

    def test_an_incomplete_read_is_left_untouched(self) -> None:
        outcome = FetchOutcome(provider="greenhouse", slug="acme", complete=False, error="boom")
        assert pipeline.filter_country(outcome, "CH") is outcome

    def test_a_complete_read_with_no_swiss_posting_still_closes_old_ones(self) -> None:
        """Filtered-out is the same as absent: the lifecycle counts the miss."""
        from eu_job_feeds.lifecycle import merge

        stored, _ = merge([], complete(raw("1", country="CH")), company_name="Acme")
        filtered = pipeline.filter_country(complete(raw("1", country="DE")), "CH")
        after, stats = merge(stored, filtered, company_name="Acme")
        assert after[0].consecutive_misses == 1
        assert stats.newly_closed == 0  # needs a second miss


async def test_run_update_applies_the_registry_country(tmp_path: Path, monkeypatch) -> None:
    class Fake:
        def list_url(self, slug: str) -> str:
            return f"https://example.test/{slug}"

        async def fetch(self, client, slug, *, already_detailed=frozenset()) -> FetchOutcome:
            return complete(raw("1", country="CH"), raw("2", country="US"))

    monkeypatch.setitem(pipeline.CONNECTORS, "greenhouse", Fake())
    registry = Registry(companies=[
        CompanyEntry(name="Acme", provider="greenhouse", slug="acme", country="CH"),
    ])
    async with RateLimitedClient() as client:
        summary = await pipeline.run_update(
            registry,
            data_dir=tmp_path / "data",
            db_path=tmp_path / "jobs.sqlite",
            changes_path=tmp_path / "changes.json",
            client=client,
        )
    assert summary.new_jobs == 1


class TestSwissTowns:
    """A board filtered to one country drops what it cannot place."""

    @pytest.mark.parametrize(
        "place", ["Visp", "Allschwil", "Baar", "Kaiseraugst", "Schlieren", "Zofingen", "Saint-Prex"]
    )
    def test_swiss_sites_of_pharma_and_industry_are_placed(self, place: str) -> None:
        assert pipeline._in_country(raw("1", location=place), "CH")

    def test_a_town_in_another_country_is_not_swiss(self) -> None:
        assert not pipeline._in_country(raw("1", location="Barcelona"), "CH")
        assert not pipeline._in_country(raw("1", location="Suzhou, China"), "CH")

    def test_an_ambiguous_name_is_left_out_on_purpose(self) -> None:
        """`Baden` and `Stein` are towns in Germany too: better unplaced than wrongly Swiss."""
        assert not pipeline._in_country(raw("1", location="Stein"), "CH")


async def test_a_source_filtered_posting_is_not_filtered_again(tmp_path: Path, monkeypatch) -> None:
    """Workday's facet vouches for the posting; a skipped detail call leaves no country on it."""

    class FakeWorkday:
        async def fetch(self, client, target, *, already_detailed=frozenset(), country=None):
            assert country == "CH"
            return FetchOutcome(
                provider="workday", slug="acme", complete=True,
                jobs=[raw("/job/Kilchberg/x_1", location="Kilchberg")],  # no country, unknown town
            )

    monkeypatch.setattr(pipeline, "WorkdayConnector", FakeWorkday)
    registry = Registry(companies=[
        CompanyEntry(
            name="Acme", provider="workday", country="CH",
            workday={"tenant": "acme", "wd": "wd3", "site": "Careers"},
        ),
    ])
    async with RateLimitedClient() as client:
        summary = await pipeline.run_update(
            registry, data_dir=tmp_path / "data", db_path=tmp_path / "jobs.sqlite",
            changes_path=tmp_path / "changes.json", client=client,
        )
    assert summary.new_jobs == 1
