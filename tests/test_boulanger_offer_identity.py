"""Boulanger 实际错页、翻新、代际和旧表迁移回归。"""
import asyncio
import csv
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from monitor_prices import prices_io
from monitor_prices.adapters.boulanger import BoulangerAdapter
from monitor_prices.boulanger_identity import matches_product, verified_offer
from price_publication import _read_csv


REF = "https://www.boulanger.com/ref/1220582"
FACET = "https://www.boulanger.com/c/televiseur/_usage~tv20oled"
SKU = {"brand": "LG", "product_name": "65G5", "url": REF}
TITLE = "TV OLED LG OLED65G5 (2025) 65 pouces"


def page(url=REF, title=TITLE, price=1990, condition="NewCondition", stock="InStock", canonical=REF):
    return SimpleNamespace(url=url, evaluate=AsyncMock(return_value={
        "url": url, "canonical": canonical, "heading": title, "purchasable": True,
        "products": [{"name": title, "url": url, "offers": [{
            "url": url, "price": price, "currency": "EUR", "condition": condition,
            "availability": stock, "seller": "Boulanger"}]}]}))


@pytest.mark.parametrize("url", [FACET, "https://www.boulanger.com/ref/9999999",
                                "https://other.invalid/ref/1220582", "https://www.boulanger.com/ref/1220582-item"])
def test_redirect_is_not_a_product_offer(url):
    p = page(url=url, price=64.99)
    offer, reason = asyncio.run(BoulangerAdapter().verified_product_offer(p, SKU))
    assert offer is None and reason == "wrong_landing_page"
    p.evaluate.assert_not_awaited()


@pytest.mark.parametrize("options", [{"title": "TV OLED LG 55G5 55 pouces"}, {"title": TITLE + " Reconditionné"},
                                    {"stock": "OutOfStock"}, {"stock": ""}, {"condition": "UsedCondition"},
                                    {"condition": ""}, {"canonical": FACET}])
def test_reject_size_condition_stock_and_canonical(options):
    offer, _ = asyncio.run(BoulangerAdapter().verified_product_offer(page(**options), SKU))
    assert offer is None


def test_verified_positive_and_multiple_primary_prices():
    p = page()
    adapter = BoulangerAdapter()
    record, reason = asyncio.run(adapter.verified_product_offer(p, SKU))
    assert reason == "" and (record["Price"], record["Source Ref"], record["Final URL"]) == (1990, "1220582", REF)
    offers = p.evaluate.return_value["products"][0]["offers"]
    offers.append(dict(offers[0], price=64.99, seller="marketplace"))
    assert asyncio.run(adapter.verified_product_offer(p, SKU))[1] == "ambiguous_primary_offer"


@pytest.mark.parametrize("brand,model,retail,good", [
    ("Sony", "65BRAVIA8", "TV OLED SONY 65 BRAVIA 8 II 65 pouces", False),
    ("Sony", "65BRAVIA8", "TV OLED SONY 65BRAVIA8 II 65 pouces", False),
    ("Sony", "65BRAVIA8", "TV OLED SONY 65BRAVIA8II 65 pouces", False),
    ("Sony", "65BRAVIA8II", "TV OLED SONY 65 BRAVIA 8 II 65 pouces", True),
    ("LG", "43QNED85B", "TV MINI LED LG 43QNED86B 43 pouces", True),
    ("LG", "43QNED80A", "TV LED LG 43QNED84A 2025 (108cm)", True),
    ("Samsung", "43U7000F", "TV LED SAMSUNG 43U7005F 43 pouces", True),
    ("Samsung", "77S90H", "TV OLED SAMSUNG TQ77S92H 77 pouces", True),
    ("TCL", "65C8L", "TV TCL 65C89L 65 pouces", True),
    ("TCL", "65C8L", "TV TCL 65C69L 65 pouces", False),
    ("Hisense", "65E7Q", "TV HISENSE 65E79Q PRO 65 pouces", False),
])
def test_retail_identity(brand, model, retail, good):
    sku = {"brand": brand, "product_name": model, "reference_title": retail}
    assert matches_product(sku, retail) is good


def test_batch_uses_own_card_ref_and_records_real_facet():
    record, _ = verified_offer(SKU, TITLE, 1990, "batch_catalog", FACET, "new", "in_stock", "Boulanger")
    assert record["Final URL"] == FACET and record["Source URL"] == REF
    assert not verified_offer(SKU, TITLE, 1990, "batch_catalog", REF, "new", "in_stock")[0]


def test_bare_registered_sku_cannot_override_pro_edition():
    sku = {"brand": "Hisense", "product_name": "65E7QPRO", "retail_sku": "65E79Q"}
    assert not matches_product(sku, "TV HISENSE 65E79Q 65 pouces")


def test_retail_alias_cannot_override_size_in_model_code():
    sku = {"brand": "LG", "product_name": "48C5", "retail_sku": "65C5"}
    assert not matches_product(sku, "TV OLED LG 65C5 (2025)")


def test_legacy_11_column_input_and_local_append_keep_history(tmp_path, monkeypatch):
    raw = tmp_path / "raw" / "prices.csv"
    raw.parent.mkdir()
    old = dict.fromkeys(prices_io.LEGACY_PRICES_COLUMNS, "")
    old.update(Date="2026-11-30", Platform="Boulanger", Price="1099")
    with raw.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=old)
        w.writeheader()
        w.writerow(old)
    assert _read_csv(raw.read_bytes())[0]["Source URL"] == ""
    monkeypatch.setattr(prices_io, "_root", lambda: tmp_path)
    monkeypatch.delenv("PRICE_PUBLICATION_DIR", raising=False)
    prices_io.append_prices([dict(old, **{"Source URL": REF, "Source Ref": "1220582"})])
    rows = _read_csv(raw.read_bytes())
    assert [r["Source Ref"] for r in rows] == ["", "1220582"]

@pytest.mark.parametrize("ref,brand,model,title,seller,joiner,amount,stock", [
    ("1238872", "TCL", "65C8L", "TV Mini LED TCL 65C89L 65 pouces", "Boulanger", "et", "1 399,00€", True),
    ("1220720", "LG", "48C5", "TV OLED LG OLED48C5 48 pouces", "icoza", "&amp;", "829,00€", True),
    ("1234660", "Samsung", "55S90F", "TV OLED SAMSUNG TQ55S90F 55 pouces", "Boulanger", "et", "429,00€", False),
])
def test_visible_main_purchase_action_not_recommendations(ref, brand, model, title, seller, joiner, amount, stock):
    # 行文和报价结构取自零售页：有卖家声明、旧价、会员返利和二手替代，缺货页只剩推荐商品按钮。
    from playwright.sync_api import sync_playwright
    from monitor_prices.adapters.boulanger import _PRIMARY_PRODUCT
    html = f"""<div role="dialog"><h1>Chez Boulanger, votre expérience, c'est notre priorité.</h1></div>
    <main><h1 class="product-label__title">{title}</h1><p>Produit neuf vendu {joiner} expédié par <a>{seller}</a></p>
    <p>Ancien Prix 1 499,00€</p><p>Remise fidélité 170€</p><p>1 autre offre Dès 1 345,93€</p>
    {'<p>Prix actuel ' + amount + '</p>' if ref == '1238872' else ''}
    {'<button>Ajouter au panier•' + amount + '</button>' if stock else '<p>Indisponible</p>'}
    <h2>Comparer avec des produits similaires</h2><button>Ajouter au panier • 429,00€</button></main>"""
    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("当前测试环境未安装 Chromium")
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(html)
            data = page.evaluate(_PRIMARY_PRODUCT)
        finally:
            browser.close()
    url = "https://www.boulanger.com/ref/" + ref
    data["url"] = url
    stub = SimpleNamespace(url=url, evaluate=AsyncMock(return_value=data))
    sku = {"brand":brand, "product_name":model, "url":url, "reference_title":title}
    offer, reason = asyncio.run(BoulangerAdapter().verified_product_offer(stub, sku))
    if stock:
        assert (offer["Price"], offer["Seller"]) == (1399 if ref == "1238872" else 829, seller)
    else:
        assert offer is None and reason == "unavailable_offer"


def test_real_card_requires_consistent_cart_evidence():
    from playwright.sync_api import sync_playwright
    from catalog_scrape.adapters.boulanger import _JS_EXTRACT

    html = """<article class="product-list__product">
      <a href="/ref/1238872">TV Mini LED TCL 65C89L</a>
      <div class="product-list__product-price-main"><span class="price__amount">1 399,00€</span></div>
      <button class="product-list__product-add-to-cart" data-offer-id="offer-1"
        data-product-id="1238872" data-product-price="1399.00" data-is-reconditioned="false"
        data-analytics_product_sap="1238872" data-analytics_offer_id="offer-1"
        data-analytics_product_condition="neuf" data-analytics_product_grade="neuf"
        data-analytics_product_is_bundle="false" data-analytics_product_seller="boulanger"
        data-analytics_product_availability="true">Ajouter au panier</button></article>"""
    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("当前测试环境未安装 Chromium")
        browser = pw.chromium.launch()
        try:
            tab = browser.new_page()
            tab.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            tab.goto(FACET)
            card, = tab.evaluate(_JS_EXTRACT)
            assert (card["offerPrice"], card["seller"], card["buttonPrice"]) == ("1 399,00€", "boulanger", "1399.00")
            for before, after in (
                ('data-product-id="1238872"', 'data-product-id="1238888"'),
                ('data-analytics_offer_id="offer-1"', 'data-analytics_offer_id="offer-2"'),
                ('grade="neuf"', 'grade="occasion"'),
                ('availability="true"', 'availability="false"'),
                ('is_bundle="false"', 'is_bundle="true"'),
                ('<button ', '<button disabled '),
            ):
                tab.set_content(html.replace(before, after))
                assert not tab.evaluate(_JS_EXTRACT)[0]["offerPrice"]
        finally:
            browser.close()


def test_blocked_catalog_does_not_fan_out_to_detail_pages():
    from catalog_scrape.adapters.boulanger import BoulangerCatalogAdapter
    from monitor_prices.run_daily import _catalog_blocks_pdp
    from unittest.mock import patch

    adapter = BoulangerAdapter()
    tab = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=400)))
    context = SimpleNamespace(new_page=AsyncMock(return_value=tab), close=AsyncMock())
    with patch("monitor_prices.adapters.boulanger.new_scraper_context", AsyncMock(return_value=context)), \
         patch("catalog_scrape.adapters.boulanger.capture_catalog_failure", AsyncMock()):
        with pytest.raises(RuntimeError, match="HTTP 400"):
            asyncio.run(adapter.prepare_batch_prices(None, [SKU]))
    assert tab.goto.await_count == 3
    assert _catalog_blocks_pdp(adapter, {"platform": "Boulanger"})
    catalog = BoulangerCatalogAdapter()
    catalog._record_http_status(429)
    assert catalog.blocked_status == 429


def test_known_seller_has_one_price_history_across_card_and_detail():
    key = ("65Q7F", "Boulanger", "9000947061")
    detail = prices_io.comparison_name(*key, "Electro Network")
    assert prices_io.comparison_name(*key, "electro_network") == detail
    assert prices_io.comparison_name(*key, "Icoza") != detail
