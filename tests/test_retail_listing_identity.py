"""同货号改型号、套装、同价第三方以及两条同号 slug 的明确反例。"""

import csv
import json
from pathlib import Path
import sys
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import retail_monitor_gaps as gaps
from monitor_prices.adapters.elkjop import ElkjopAdapter
from monitor_prices.retail_identity import SourceStopped
from monitor_prices.retail_identity import currys_identity_issue, eligible_replacement, structured_offer
from retail_public_check import sales_value


def test_norway_limit_and_discontinued_without_price_are_terminal():
    adapter = ElkjopAdapter()
    item = "https://www.elkjop.no/product/tv-lyd-og-smarte-hjem/tv-og-tilbehor/tv/test/908922"
    limited = SimpleNamespace(ok=False, status=429)
    request = SimpleNamespace(get=AsyncMock(return_value=limited))
    with pytest.raises(SourceStopped, match="rate_limited") as stopped:
        asyncio.run(adapter.extract_price_direct(item, request))
    assert stopped.value.channel_wide and request.get.await_count == 1
    disabled = SimpleNamespace(
        ok=True,
        json=AsyncMock(
            return_value=[{"result": {"data": {"sellability": {"isDiscontinued": True}, "price": {}}}}]
        ),
    )
    request.get = AsyncMock(return_value=disabled)
    with pytest.raises(SourceStopped, match="source_unavailable") as gone:
        asyncio.run(adapter.extract_price_direct(item, request))
    assert not gone.value.channel_wide and request.get.await_count == 1


def url(slug, ref="10303347"):
    return "https://www.currys.co.uk/products/" + slug + "-" + ref + ".html"


def test_same_source_number_different_real_samsung_model():
    item = {"brand": "Samsung", "model": "65M80H", "url": url("samsung-m80h-65-ue65m80h")}
    actual = url("samsung-qn80h-65-ue65qn80h")
    assert (
        currys_identity_issue(item, actual, "Buy SAMSUNG QN80H 65 - UE65QN80H | Currys")
        == "retail_model_mismatch"
    )
    assert not eligible_replacement(item, actual, "SAMSUNG UE65QN80H")


def test_uk_suffix_omission_requires_the_same_certified_full_code_in_both_urls():
    old = url("samsung-frame-qe32ls03cbuxxu", "10248839")
    item = {"brand": "Samsung", "url": old}
    assert not currys_identity_issue(item, old, "The Frame QE32LS03CB | Currys")
    assert (
        currys_identity_issue(item, url("samsung-frame-qe32ls03cauxxu", "10248839"), "The Frame QE32LS03CB")
        == "retail_model_mismatch"
    )


def test_same_code_normal_slug_valid_but_neither_bundle_nor_neighbor_variant_can_substitute():
    item = {"brand": "LG", "url": url("lg-oled55c64la")}
    assert eligible_replacement(item, url("lg-new-title-oled55c64la"), "LG OLED55C64LA")
    assert not eligible_replacement(item, url("lg-new-title-oled55c66lb"), "LG OLED55C66LB")
    assert not eligible_replacement(
        {**item, "url": url("lg-oled55c64la-sound-bar-bundle")}, item["url"], "LG OLED55C64LA"
    )


def test_matching_source_offer_must_match_amount_id_and_seller():
    uri = url("samsung-qn80h-65-ue65qn80h")
    prod = {
        "@type": "Product",
        "sku": "10303347",
        "name": "SAMSUNG UE65QN80H",
        "url": uri,
        "offers": {
            "@type": "Offer",
            "seller": {"name": "Currys"},
            "price": "699",
            "priceCurrency": "GBP",
            "itemCondition": "https://schema.org/NewCondition",
            "availability": "https://schema.org/InStock",
        },
    }
    docs = [json.dumps(prod)]
    assert sales_value(docs, "10303347", {"brand": "Samsung"}, uri) == "699"
    facts, issue = structured_offer(docs, "Currys", "10303347", "699", "GBP")
    assert not issue and facts == {"Seller": "Currys", "Condition": "new", "Availability": "in_stock"}
    assert structured_offer(docs, "Currys", "10303348", "699", "GBP") == ({}, "")
    assert structured_offer(docs, "Currys", "10303347", "799", "GBP") == ({}, "")
    prod["offers"]["seller"] = {"name": "Another merchant"}
    assert structured_offer([json.dumps(prod)], "Currys", "10303347", "699", "GBP")[1] == "third_party_seller"


def test_actual_failure_is_not_spread_across_all_alias_urls():
    old, new = url("same-tv-old"), url("same-tv-new")
    mapped = {link: {"brand": "Samsung", "model": "65M80H", "url": link} for link in (old, new)}
    rows = [
        {"Brand": "Samsung", "Product Name": "65M80H", "Platform": "Currys", "Country": "GB", "Status": s}
        for s in ("Success", "Failed: redirect_unverified")
    ]
    inc = {
        "run_id": "7",
        "platform": "Currys",
        "country": "GB",
        "requested_url": old,
        "product": "65M80H",
        "reason": "redirect_unverified",
    }
    q = {"attempted": 2, "success": 1, "failed": 1, "latest_date": "2026-12-16"}
    assert gaps.sample("Currys", "7", mapped, rows, [inc], q)["states"] == {
        old: "redirect_unverified",
        new: "success",
    }
    result = gaps.sample(
        "Currys", "7", mapped, rows, [{**inc, "requested_url": "", "listing_id": "10303347"}], q
    )
    assert set(result["states"].values()) == {"identity_unresolved"}
