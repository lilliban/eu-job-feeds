"""The Telegram shortlist: Swiss postings that match the search, nothing else.

Same rule as the webhook: inert unless configured, and a failure never reaches
the caller. The bot token sits in the request URL, so it must never be logged.
"""

from __future__ import annotations

import logging

from eu_job_feeds.models import JobPosting
from eu_job_feeds.telegram import (
    MAX_LISTED,
    MESSAGE_LIMIT,
    build_messages,
    is_interesting,
    notify_telegram,
    shortlist,
)

from .conftest import FakeClient

TOKEN = "123456:SECRET-TOKEN-VALUE"
CHAT = "42"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def posting(
    title: str = "Data Analyst",
    *,
    country: str | None = "CH",
    external_id: str = "1",
    company: str = "Acme",
    contract: str | None = None,
    seniority: str | None = None,
    closed: bool = False,
    city: str | None = "Zürich",
) -> JobPosting:
    return JobPosting(
        content_hash="abc123",
        title=title,
        company_name=company,
        source_url=f"https://example.com/jobs/{external_id}",
        source_board="greenhouse",
        external_id=external_id,
        country_code=country,
        city=city,
        contract_type_norm=contract,
        seniority=seniority,
        is_closed=closed,
        first_seen_at="2026-09-24T00:00:00+00:00",
        last_seen_at="2026-09-24T00:00:00+00:00",
    )


class TestWhatIsInteresting:
    def test_a_swiss_role_that_matches(self) -> None:
        for title in (
            "Data Analyst",
            "Senior BI Developer",
            "Demand Planner",
            "Supply Chain Analyst (m/f/d)",
            "Inventory Analyst",
            "S&OP Analyst",
            "Machine Learning Engineer",
            "Datenanalyst",
            "Pianificatore della domanda",
            "Responsable chaîne d'approvisionnement",
        ):
            assert is_interesting(posting(title)), title

    def test_other_countries_are_left_out(self) -> None:
        assert not is_interesting(posting("Data Analyst", country="DE"))
        assert not is_interesting(posting("Data Analyst", country=None))

    def test_a_closed_posting_is_left_out(self) -> None:
        assert not is_interesting(posting("Data Analyst", closed=True))

    def test_unrelated_titles_are_left_out(self) -> None:
        for title in ("Head Chef", "Metadata Librarian", "Ability Coach", "Kindergarten Teacher"):
            assert not is_interesting(posting(title)), title

    def test_an_internship_counts_even_with_an_unrelated_title(self) -> None:
        assert is_interesting(posting("Marketing Intern"))
        assert is_interesting(posting("Praktikum Kommunikation"))
        assert is_interesting(posting("Project Support", contract="internship"))
        assert is_interesting(posting("Project Support", seniority="Entry level"))

    def test_juniors_and_internships_come_first(self) -> None:
        ordered = shortlist(
            [
                posting("Data Analyst", company="Aaa", external_id="1"),
                posting("Data Analyst Intern", company="Zzz", external_id="2"),
            ]
        )
        assert [p.external_id for p in ordered] == ["2", "1"]


class TestInertByDefault:
    async def test_no_credentials_is_a_noop(self, monkeypatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        client = FakeClient({})
        assert await notify_telegram(client, [posting()]) is False
        assert client.posted == []

    async def test_only_one_of_the_two_is_a_noop(self, monkeypatch) -> None:
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        client = FakeClient({})
        assert await notify_telegram(client, [posting()], token=TOKEN) is False
        assert client.posted == []

    async def test_nothing_interesting_sends_nothing(self) -> None:
        client = FakeClient({})
        sent = await notify_telegram(
            client, [posting("Head Chef")], token=TOKEN, chat_id=CHAT
        )
        assert sent is False
        assert client.posted == []


class TestSending:
    async def test_a_message_is_posted_with_the_shortlist(self) -> None:
        client = FakeClient({URL: (200, "{}")})
        sent = await notify_telegram(
            client,
            [posting("Data Analyst"), posting("Head Chef", external_id="2")],
            token=TOKEN,
            chat_id=CHAT,
        )
        assert sent is True
        assert len(client.posted) == 1
        url, body = client.posted[0]
        assert url == URL
        assert body["chat_id"] == CHAT
        assert body["parse_mode"] == "HTML"
        assert "Data Analyst" in body["text"]
        assert "Head Chef" not in body["text"]
        assert "https://example.com/jobs/1" in body["text"]

    async def test_the_environment_is_used_when_nothing_is_passed(self, monkeypatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
        client = FakeClient({URL: (200, "{}")})
        assert await notify_telegram(client, [posting()]) is True

    async def test_markup_in_a_title_is_escaped(self) -> None:
        text = build_messages([posting('Data <b>Analyst</b> & "Co"')])[0]
        assert "<b>Analyst</b>" not in text
        assert "&lt;b&gt;Analyst&lt;/b&gt;" in text


class TestSizeLimits:
    def test_long_lists_split_into_messages_under_the_limit(self) -> None:
        many = [
            posting("Data Analyst " + "x" * 120, external_id=str(i), company="C" * 60)
            for i in range(MAX_LISTED)
        ]
        messages = build_messages(many)
        assert len(messages) > 1
        assert all(len(m) <= MESSAGE_LIMIT + 200 for m in messages)

    def test_past_the_cap_the_rest_is_summarised(self) -> None:
        many = [posting(external_id=str(i)) for i in range(MAX_LISTED + 7)]
        text = "\n".join(build_messages(many))
        assert "altri 7" in text
        assert text.count("https://example.com/jobs/") == MAX_LISTED


class TestFailuresStayQuiet:
    async def test_a_rejected_message_returns_false(self) -> None:
        client = FakeClient({URL: (401, "{}")})
        assert await notify_telegram(client, [posting()], token=TOKEN, chat_id=CHAT) is False

    async def test_a_transport_error_returns_false_and_does_not_raise(self) -> None:
        class Boom(FakeClient):
            async def post_json(self, url, json_body, **kwargs):
                raise RuntimeError(f"connection failed for {url}")

        sent = await notify_telegram(Boom({}), [posting()], token=TOKEN, chat_id=CHAT)
        assert sent is False


class TestTheTokenStaysOutOfTheLogs:
    async def test_no_log_line_carries_the_token(self, caplog) -> None:
        class Boom(FakeClient):
            async def post_json(self, url, json_body, **kwargs):
                raise RuntimeError(f"connection failed for {url}")

        with caplog.at_level(logging.DEBUG):
            await notify_telegram(Boom({}), [posting()], token=TOKEN, chat_id=CHAT)
            await notify_telegram(
                FakeClient({URL: (500, "{}")}), [posting()], token=TOKEN, chat_id=CHAT
            )
            await notify_telegram(
                FakeClient({URL: (200, "{}")}), [posting()], token=TOKEN, chat_id=CHAT
            )
        assert caplog.records
        assert TOKEN not in caplog.text
        assert "SECRET" not in caplog.text


class TestGermanRequirement:
    def test_adverts_asking_for_good_german_are_left_out(self) -> None:
        for text in ("Fluent in German and English.", "Sehr gute Deutschkenntnisse"):
            p = posting("Data Analyst").model_copy(update={"requirements_raw": text})
            assert not is_interesting(p), text

    def test_optional_german_stays(self) -> None:
        for text in ("Fluent English, German is a plus.", "Fluent in English or German."):
            p = posting("Data Analyst").model_copy(update={"description": text})
            assert is_interesting(p), text
