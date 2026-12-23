"""Per-host spacing: who shares a limiter, and how slow each host is read."""

from __future__ import annotations

from eu_job_feeds.http import RateLimitedClient


async def limiter_for(host: str):
    async with RateLimitedClient() as client:
        return await client._limiter(host)


async def test_every_workday_tenant_shares_one_limiter() -> None:
    async with RateLimitedClient() as client:
        a = await client._limiter("novartis.wd3.myworkdayjobs.com")
        b = await client._limiter("lonza.wd3.myworkdayjobs.com")
        c = await client._limiter("sulzer.wd502.myworkdayjobs.com")
    assert a is b is c
    assert a.min_interval >= 1.0


async def test_lever_is_read_at_the_crawl_delay_its_robots_txt_asks_for() -> None:
    for host in ("api.lever.co", "api.eu.lever.co"):
        assert (await limiter_for(host)).min_interval >= 1.0


async def test_personio_com_is_as_slow_as_personio_de() -> None:
    assert (await limiter_for("acme.jobs.personio.com")).min_interval >= 3.0
    assert (await limiter_for("acme.jobs.personio.de")).min_interval >= 3.0


class TestAntiBotChallenge:
    """A challenge is a block. The client must stop asking, never get around it."""

    @staticmethod
    def client_answering(handler):
        import httpx

        client = RateLimitedClient(max_retries=3)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        # No waiting in a test. A copy on the instance: the class attribute is shared.
        client.HOST_INTERVALS = {host: 0.0 for host in client.HOST_INTERVALS}
        client.DEFAULT_INTERVAL = 0.0
        return client

    async def test_a_challenge_is_not_retried(self) -> None:
        import httpx

        from eu_job_feeds.http import BlockedByChallenge

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(429, headers={"cf-mitigated": "challenge"}, text="<html>")

        client = self.client_answering(handler)
        try:
            with __import__("pytest").raises(BlockedByChallenge):
                await client.get_json("https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/x/jobs")
        finally:
            await client.aclose()
        assert len(calls) == 1

    async def test_the_blocked_host_is_not_asked_again_but_others_are(self) -> None:
        import httpx
        import pytest

        from eu_job_feeds.http import BlockedByChallenge

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host)
            if request.url.host.startswith("acme"):
                return httpx.Response(429, headers={"cf-mitigated": "challenge"})
            return httpx.Response(200, json={"ok": True})

        client = self.client_answering(handler)
        try:
            with pytest.raises(BlockedByChallenge):
                await client.get_json("https://acme.wd3.myworkdayjobs.com/a")
            with pytest.raises(BlockedByChallenge):
                await client.get_json("https://acme.wd3.myworkdayjobs.com/b")
            status, payload = await client.get_json("https://other.wd3.myworkdayjobs.com/a")
        finally:
            await client.aclose()
        assert calls == ["acme.wd3.myworkdayjobs.com", "other.wd3.myworkdayjobs.com"]
        assert status == 200 and payload == {"ok": True}

    async def test_an_ordinary_429_is_still_retried(self) -> None:
        import httpx

        attempts = []

        def handler(request: httpx.Request) -> httpx.Response:
            attempts.append(1)
            return httpx.Response(429 if len(attempts) < 3 else 200, json={"ok": True})

        client = self.client_answering(handler)

        async def no_wait(*a, **k):
            return None

        client._backoff = no_wait  # type: ignore[method-assign]
        try:
            status, _ = await client.get_json("https://api.example.test/x")
        finally:
            await client.aclose()
        assert status == 200
        assert len(attempts) == 3

    async def test_a_connector_reports_an_incomplete_read_not_an_empty_board(self) -> None:
        import httpx

        from eu_job_feeds.connectors.workday import WorkdayConnector, WorkdayTarget

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"cf-mitigated": "challenge"})

        client = self.client_answering(handler)
        try:
            outcome = await WorkdayConnector().fetch(client, WorkdayTarget("acme", "wd3", "Careers"))
        finally:
            await client.aclose()
        assert outcome.complete is False
