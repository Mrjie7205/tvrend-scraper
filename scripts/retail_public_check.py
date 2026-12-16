"""对清单中点名的公开商品页作一次原生浏览器读取，拒绝或限流即停止该渠道。"""

import argparse
import asyncio
import csv
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from monitor_prices.retail_identity import (
    currys_identity_issue,
    listing_id,
    model_codes,
    structured_offer,
    url_label,
)


def sales_value(documents, ref, sku, url):
    amounts = set()
    verified_codes = model_codes(sku["brand"], url_label(url))
    for doc in documents:
        try:
            d = json.loads(doc)
        except (ValueError, TypeError):
            continue
        nodes = (
            d
            if isinstance(d, list)
            else [d]
            + (d.get("@graph", []) if isinstance(d, dict) and isinstance(d.get("@graph"), list) else [])
        )
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            parts = [str(node.get("mpn") or ""), str(node.get("model") or ""), str(node.get("name") or "")]
            current = model_codes(sku["brand"], " ".join(parts))
            if current and verified_codes and not current.intersection(verified_codes):
                continue
            source_id = listing_id("Currys", node.get("url"))
            retailer_sku = str(node.get("sku") or "")
            if source_id and source_id != ref or retailer_sku.isdigit() and retailer_sku != ref:
                continue
            if ref not in (source_id, retailer_sku) and not (current and current == verified_codes):
                continue
            offers = node.get("offers") or []
            for offer in offers if isinstance(offers, list) else [offers]:
                if (
                    not isinstance(offer, dict)
                    or offer.get("@type", "Offer") != "Offer"
                    or offer.get("priceCurrency") != "GBP"
                ):
                    continue
                try:
                    price = Decimal(str(offer.get("price")))
                except InvalidOperation:
                    continue
                if price.is_finite() and 0 < price <= 100000:
                    amounts.add(price)
    return str(amounts.pop()) if len(amounts) == 1 else None


async def run(check_refs, output):
    from playwright.async_api import async_playwright

    refs = [s.strip() for s in check_refs.split(",")]
    if (
        not 1 <= len(refs) <= 25
        or len(set(refs)) != len(refs)
        or not all(re.fullmatch(r"\d{8}", s) for s in refs)
    ):
        raise ValueError("仅允许最多 25 个不重复的 Currys 登记商品号")
    with Path("mapping/channel_links.csv").open(encoding="utf-8-sig", newline="") as f:
        mapped = [
            r
            for r in csv.DictReader(f)
            if r["platform"] == "Currys" and r["country"] == "GB" and r["active"] == "true"
        ]
    source = {}
    for ref in refs:
        same = [m for m in mapped if listing_id("Currys", m["url"]) == ref]
        if len(same) != 1:
            raise ValueError("点名货号没有唯一有效映射")
        source[ref] = same[0]
    result = {
        "runId": os.environ.get("GITHUB_RUN_ID"),
        "sourceSha": os.environ.get("GITHUB_SHA"),
        "country": "GB",
        "platform": "Currys",
        "requested": refs,
        "rows": [],
        "stopped": None,
    }
    output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8")

    save()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            context = await browser.new_context(locale="en-GB", timezone_id="Europe/London")
            page = await context.new_page()
            for idx, ref in enumerate(refs):
                sku = source[ref]
                url = sku["url"]
                if idx:
                    await asyncio.sleep(2)
                row = {
                    "Source Ref": ref,
                    "Source URL": url,
                    "Brand": sku["brand"],
                    "Product Name": sku["model"],
                    "Observation Source": "product_page",
                    "observedAt": datetime.now(UTC).isoformat(),
                }
                result["rows"].append(row)
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    status = response.status if response else None
                    row["httpStatus"] = status
                    if status in (401, 403, 429, 503):
                        row["state"] = "source_stop"
                        result["stopped"] = status
                        retry = response.headers.get("retry-after", "")
                        if re.fullmatch(r"[A-Za-z0-9 :,\-]{1,64}", retry):
                            row["retryAfter"] = retry
                        break
                    if status != 200:
                        row["state"] = "http_unavailable"
                        continue
                    final = page.url
                    title = await page.title()
                    text = (await page.locator("body").inner_text(timeout=5000))[:18000]
                    if re.search(
                        r"verify you are human|security checkpoint|checking your browser|attention required|"
                        r"bear with us|access denied|just a moment|captcha",
                        title + "\n" + text,
                        re.I,
                    ):
                        row["state"] = "source_stop"
                        result["stopped"] = "access_challenge"
                        break
                    split = urlsplit(final)
                    if split.scheme != "https" or split.netloc != "www.currys.co.uk":
                        row["state"] = "unverified_redirect"
                        continue
                    row.update({"Final URL": final.split("?")[0].split("#")[0], "Page Title": title[:300]})
                    issue = currys_identity_issue(sku, final, title)
                    if issue:
                        row["state"] = issue
                        continue
                    codes = model_codes(sku["brand"], url_label(url))
                    if not codes or codes != model_codes(sku["brand"], title):
                        row["state"] = "retail_model_unverified"
                        continue
                    docs = await page.locator('script[type="application/ld+json"]').all_text_contents()
                    amount = sales_value(docs, ref, sku, final)
                    if not amount:
                        row["state"] = "no_unique_structured_price"
                        continue
                    facts, issue = structured_offer(docs, "Currys", ref, amount, "GBP")
                    if issue:
                        row["state"] = issue
                        continue
                    row.update(facts)
                    if not row.get("Availability") and re.search(
                        r"home delivery\s+available for delivery", text, re.I
                    ):
                        row["Availability"] = "in_stock"
                    row.update(Price=amount, Currency="GBP", salesCodes=sorted(codes))
                    row["state"] = (
                        "verified_new_in_stock"
                        if (
                            row.get("Condition") == "new"
                            and row.get("Availability") == "in_stock"
                            and row.get("Seller")
                        )
                        else "quote_terms_unconfirmed"
                    )
                except Exception as error:
                    row["state"] = "navigation_or_parse_unavailable"
                    row["errorType"] = type(error).__name__
                finally:
                    save()
            await browser.close()
    finally:
        result["remainingNotAttempted"] = refs[len(result["rows"]) :]
        save()
    return 2 if result["stopped"] else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    raise SystemExit(asyncio.run(run(os.environ["RETAIL_REVIEW_REFS"], args.out)))
