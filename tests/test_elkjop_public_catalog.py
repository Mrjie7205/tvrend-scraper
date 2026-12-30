"""公开目录必须能证明每页的真实身份、末页和商品数量。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from catalog_scrape import elkjop_public as public


def test_only_complete_page_ranges_and_same_market():
    url = public.market._page_url(2026)
    assert public.public_page_matches(url, url)
    assert not public.public_page_matches(url, "https://www.elkjop.no/")
    assert public.checked_page_range("1–2 av 3 produkter", 0, None, [1, 2]) == (2, 3)
    for text, old, expected, cards in (
        ("1–3 av 3 produkter", 0, None, [1, 2]),
        ("2–3 av 3 produkter", 2, 3, [1, 2]),
        ("3–3 av 4 produkter", 2, 3, [1]),
    ):
        with pytest.raises(ValueError):
            public.checked_page_range(text, old, expected, cards)


def test_rate_limit_stops_with_retry_header_and_no_other_request(tmp_path, monkeypatch):
    dest = tmp_path / "report.json"
    monkeypatch.setenv("ELKJOP_PUBLIC_RECEIPT", str(dest))
    page = SimpleNamespace(
        goto=AsyncMock(return_value=SimpleNamespace(status=429, headers={"retry-after": "3600"}))
    )
    with pytest.raises(RuntimeError, match="source_rate_limited"):
        asyncio.run(public.collect(page))
    d = json.loads(dest.read_bytes())
    assert (
        page.goto.await_count == 1
        and not d["complete"]
        and d["requests"] == [{"year": 2025, "page": 1, "httpStatus": 429, "retryAfter": "3600"}]
    )


def test_explicit_challenge_is_not_retried_or_opened_in_another_context(tmp_path, monkeypatch):
    dest = tmp_path / "report.json"
    monkeypatch.setenv("ELKJOP_PUBLIC_RECEIPT", str(dest))
    page = SimpleNamespace(
        goto=AsyncMock(return_value=SimpleNamespace(status=200)),
        title=AsyncMock(return_value="Security checkpoint"),
        locator=lambda s: SimpleNamespace(inner_text=AsyncMock(return_value="")),
    )
    with pytest.raises(RuntimeError, match="source_access_challenge"):
        asyncio.run(public.collect(page))
    assert page.goto.await_count == 1 and json.loads(dest.read_bytes())["status"] == "rejected"


def test_source_only_product_ids_and_vat_prices():
    card = {
        "href": "https://www.elkjop.no/product/tv-lyd-og-smarte-hjem/tv-og-tilbehor/tv/lg-55-test/912297",
        "sku": "912297",
        "title": 'LG 55" G5 TV (2025)',
        "text": 'LG 55" G5 TV (2025)',
        "currentPrice": "24 990.-",
    }
    item = public.product(card, 2025)
    assert item.price_local == 24990 and item.currency == "NOK" and item.extra["elkjop_sku"] == "912297"
    with pytest.raises(ValueError):
        public.product({**card, "sku": "912298"}, 2025)
    with pytest.raises(ValueError):
        public.product(card, 2026)


@pytest.mark.parametrize("header,delay", [("4", 4), ("", 60)])
def test_rate_limit_waits_once_for_same_page_then_stops(header, delay, tmp_path, monkeypatch):
    monkeypatch.setenv("ELKJOP_PUBLIC_RECEIPT", str(tmp_path / "report.json"))
    wait = AsyncMock()
    monkeypatch.setattr(public.asyncio, "sleep", wait)
    url = public.market._page_url(2025)
    page = SimpleNamespace(url=url, title=AsyncMock(return_value="Too Many Requests"),
                           locator=lambda selector: SimpleNamespace(inner_text=AsyncMock(return_value="Try later")),
                           goto=AsyncMock(return_value=SimpleNamespace(status=429, headers={"retry-after": header})))
    report = {"requests": []}
    with pytest.raises(ValueError, match="source_rate_limited"):
        asyncio.run(public.read_page(page, url, 2025, 1, report))
    wait.assert_awaited_once_with(delay)
    assert [c.args[0] for c in page.goto.await_args_list] == [url, url]
    assert report["rateLimitWaitSeconds"] == delay


def test_http_date_delay_and_invalid_header():
    now = public.datetime(2026, 12, 28, 10, tzinfo=public.UTC)
    assert public.retry_delay("Mon, 28 Dec 2026 10:00:17 GMT", now) == 17
    assert public.retry_delay("60 seconds", now) is None


@pytest.mark.parametrize("challenge,expected_requests", [(False, 2), (True, 1)])
def test_short_rate_limit_wait_requires_ordinary_page(monkeypatch, tmp_path, challenge, expected_requests):
    monkeypatch.setenv("ELKJOP_PUBLIC_RECEIPT", str(tmp_path / "report.json"))
    wait = AsyncMock()
    monkeypatch.setattr(public.asyncio, "sleep", wait)
    url = public.market._page_url(2026)
    page = SimpleNamespace(url=url, title=AsyncMock(return_value="Security Checkpoint" if challenge else "TV"),
                           locator=lambda selector: SimpleNamespace(inner_text=AsyncMock(return_value="TV")),
                           goto=AsyncMock(side_effect=[SimpleNamespace(status=429, headers={"retry-after": "5"}),
                                                      SimpleNamespace(status=200)]))
    if challenge:
        with pytest.raises(ValueError, match="source_access_challenge"):
            asyncio.run(public.read_page(page, url, 2026, 1, {"requests": []}))
        wait.assert_not_awaited()
    else:
        note = asyncio.run(public.read_page(page, url, 2026, 1, {"requests": []}))
        wait.assert_awaited_once_with(5)
        assert note["httpStatus"] == 200
    assert page.goto.await_count == expected_requests
