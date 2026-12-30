"""从挪威公开电视类目读取页面；遇拒绝即结束本轮，只接受完整的真实分页。"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import math
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit

from .adapters import elkjop as market
from .adapters.base import CatalogItem


def receipt_path():
    return Path(os.environ.get("ELKJOP_PUBLIC_RECEIPT", "catalog_artifacts/elkjop_no/public-report.json"))


def save(report):
    dest = receipt_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def retry_delay(header: str, now: datetime) -> int | None:
    """无指示时等 60 秒；无效指示不猜测，过长的等待留给下轮。"""
    if not header:
        return 60
    if header.isascii() and header.isdigit() and len(header) <= 10:
        return max(1, int(header))
    try:
        when = parsedate_to_datetime(header)
        if when.tzinfo is not None:
            return max(1, math.ceil((when - now).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        pass
    return None


async def public_challenge(page):
    title = await page.title()
    text = (await page.locator("body").inner_text(timeout=4000))[:8192]
    return bool(re.search(
        r"security checkpoint|verify you are human|verifiser at du er et menneske|captcha|"
        r"checking your browser|access denied|just a moment", title + "\n" + text, re.I,
    ))


async def read_page(page, url, year, page_no, report):
    while True:
        note = {"year": year, "page": page_no}
        report["requests"].append(note)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        code = response.status if response else None
        note["httpStatus"] = code
        if code == 200:
            if await public_challenge(page):
                raise ValueError("source_access_challenge")
            if not public_page_matches(url, page.url):
                raise ValueError("unexpected_category_redirect")
            return note
        if code != 429:
            raise ValueError("source_http_refusal_or_error")
        header = (response.headers.get("retry-after") or "").strip()
        if header and header.isascii() and len(header) <= 64 and re.fullmatch(r"[A-Za-z0-9 :,\-]+", header):
            note["retryAfter"] = header
        delay = retry_delay(header, datetime.now(UTC))
        # 每轮最多延后一次，只请求原页。长限流与访问验证均立即交付失败凭据。
        if report.get("rateLimitWaitSeconds") is not None or delay is None or delay > 90:
            raise ValueError("source_rate_limited")
        if not public_page_matches(url, page.url):
            raise ValueError("unexpected_category_redirect")
        if await public_challenge(page):
            raise ValueError("source_access_challenge")
        report["rateLimitWaitSeconds"] = delay
        save(report)
        await asyncio.sleep(delay)


def public_page_matches(requested, final):
    first, last = urlsplit(requested), urlsplit(final)
    return (
        last.scheme == "https"
        and last.netloc == first.netloc == "www.elkjop.no"
        and last.path.rstrip("/") == first.path.rstrip("/")
        and sorted(parse_qsl(last.query)) == sorted(parse_qsl(first.query))
    )


def checked_page_range(text, previous_end, expected_total, cards):
    span = market._parse_range(text)
    if not span:
        raise ValueError("missing_visible_page_range")
    start, end, total = span
    if (
        start != previous_end + 1
        or not start <= end <= total
        or len(cards) != end - start + 1
        or expected_total is not None
        and expected_total != total
    ):
        raise ValueError("page_range_or_card_count_mismatch")
    return end, total


def product(card, year):
    url = urlsplit(card["href"])
    m = re.fullmatch(r"/product/tv-lyd-og-smarte-hjem/tv-og-tilbehor/tv/[^/]+/([0-9]{5,9})/?", url.path)
    sku = str(card["sku"])
    if url.scheme != "https" or url.netloc != "www.elkjop.no" or not m or m[1] != sku:
        raise ValueError("invalid_listing_identity")
    title = card["title"].strip()
    raw = " ".join(dict.fromkeys(filter(None, (title, card["text"].strip()))))
    brand, source_brand = market._brand_from_text(title), market._source_brand_from_text(title)
    found_year = market._year_from_text(title)
    if not title or not brand or (found_year is not None and found_year != year):
        raise ValueError("brand_or_model_year_mismatch")
    price = market._price_nok(card["currentPrice"])
    eur = market.price_to_eur(price, "NOK")
    return CatalogItem(
        brand,
        raw,
        market._canonical_url(card["href"]),
        market._size_from_text(raw),
        eur,
        price,
        "NOK" if price else "",
        eur,
        {
            "elkjop_sku": sku,
            "model_year": year,
            "filter_year": year,
            "source_brand": source_brand,
            "fx_rate_date": market.ECB_RATE_DATE,
        },
    )


async def collect(page):
    report = {
        "runId": os.environ.get("GITHUB_RUN_ID"),
        "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "sourceSha": os.environ.get("GITHUB_SHA"),
        "market": "elkjop_no",
        "startedAt": datetime.now(UTC).isoformat(),
        "status": "in_progress",
        "requests": [],
        "complete": False,
        "countsByYear": {},
        "items": 0,
    }
    save(report)
    items, seen = [], set()
    try:
        for year in market.TARGET_YEARS:
            end, total, page_no = 0, None, 0
            brands = Counter()
            priced = 0
            while total is None or end < total:
                page_no += 1
                if page_no > 150:
                    raise ValueError("pagination_bound")
                if report["requests"]:
                    await asyncio.sleep(2)
                url = market._page_url(year, page_no)
                note = await read_page(page, url, year, page_no, report)
                await page.locator("a[data-testid='product-card']").first.wait_for(timeout=8000)
                cards = await page.evaluate(market._JS_EXTRACT)
                end, total = checked_page_range(await page.evaluate(market._JS_RANGE_TEXT), end, total, cards)
                note.update(cards=len(cards), end=end, total=total)
                for card in cards:
                    item = product(card, year)
                    if item.extra["elkjop_sku"] in seen:
                        raise ValueError("duplicate_listing")
                    seen.add(item.extra["elkjop_sku"])
                    brands[item.extra["source_brand"].casefold()] += 1
                    priced += int((item.price_local or 0) > 0)
                    items.append(item)
                report["items"] = len(items)
                save(report)
                if market.MAX_ITEMS and len(items) >= market.MAX_ITEMS:
                    report["status"] = "limited"
                    return items[: market.MAX_ITEMS]
            if end < market.MIN_EXPECTED_PER_YEAR or not market.REQUIRED_SOURCE_BRANDS <= set(brands):
                raise ValueError("year_or_brand_coverage_incomplete")
            if not priced:
                raise ValueError("no_local_prices_for_year")
            report["countsByYear"][str(year)] = end
            report.setdefault("pricedByYear", {})[str(year)] = priced
        report.update(status="validated", complete=True)
        return items
    except Exception as exc:
        code = (
            str(exc)
            if type(exc) is ValueError and re.fullmatch(r"[a-z_]{1,64}", str(exc))
            else "public_page_unavailable"
        )
        report.update(status="rejected", reason=code)
        raise RuntimeError(code) from None
    finally:
        report["finishedAt"] = datetime.now(UTC).isoformat()
        save(report)
