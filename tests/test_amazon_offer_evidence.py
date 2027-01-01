"""匿名离线合成测试。只接受当前商品、当前卖家、当前可购买新品的当地报价。"""
import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import amazon_offer_evidence as evidence
import amazon_offer_probe as probe

ASIN = "B000000001"
OTHER = "B000000002"
URL = f"https://www.amazon.es/dp/{ASIN}"
TITLE = "Televisor de prueba 55 pulgadas"
SELLER = "Tienda Prueba"
ACTION = f"Añade al carrito del vendedor {SELLER} por un precio de 1.249,95 €"


def main_box(**changes):
    return dict(dict(title=TITLE, doc_title=TITLE, dom_asin=ASIN, selected_size="55 pulgadas",
                     form_asin=ASIN, form_currency="EUR", form_amount="1249.95", form_price="1.249,95 €",
                     prices=["1.249,95 €"], condition="Nuevo", used=False, buy=True,
                     unavailable=False, availability="En stock", seller=SELLER, summary="",
                     loc="28013", challenge=False, other=False), **changes)


def seller_card(**changes):
    return dict(dict(asin=ASIN, ids=[ASIN], seller=SELLER, action=ACTION, buy=True,
                     condition="Nuevo", raw_price="1.249,95 €",
                     summary="Nuevo\n1.249,95 €\nEn stock"), **changes)


def point(raw=None, **changes):
    return dict(dict(country="ES", asin=ASIN, url=URL, final_url=URL, dom_asin=ASIN,
                     title=TITLE, selected_size="55 pulgadas", raw=raw if raw is not None else main_box(),
                     status=200, state="ok", delivery_verified=True), **changes)


class TestOfferEvidence(unittest.TestCase):
    def test_spanish_new_price_is_not_a_monthly_instalment_or_shipping_total(self):
        offer, reason = evidence.main_offer(main_box(), ASIN, "EUR")
        self.assertEqual("", reason)
        self.assertEqual((1249.95, "EUR", SELLER, "new", ASIN),
                         (offer["price_local"], offer["currency"], offer["seller"], offer["condition"], offer["offer_asin"]))
        self.assertIsNone(offer["shipping"])

    def test_main_requires_matching_order_and_visible_price(self):
        for changes in [dict(buy=False), dict(form_asin=OTHER), dict(form_currency="GBP"),
                        dict(form_amount="1249.96"), dict(form_price="£1,249.95"),
                        dict(prices=["1.099,95 €"]), dict(prices=[]), dict(seller=""),
                        dict(unavailable=True), dict(condition="Como nuevo"), dict(used=True)]:
            with self.subTest(changes=changes):
                self.assertIsNone(evidence.main_offer(main_box(**changes), ASIN, "EUR")[0])

    def test_two_conflicting_current_visible_prices_do_not_prove_the_active_price(self):
        box = main_box(prices=["999,95 €", "1.249,95 €"])
        self.assertIsNone(evidence.main_offer(box, ASIN, "EUR")[0])

    def test_global_new_and_used_summaries_do_not_imply_a_new_primary_offer(self):
        for summary in ["Nuevo (3) desde 1.000,00 €", "Nuevo y usado desde 799,00 €"]:
            with self.subTest(summary=summary):
                box = main_box(condition="", summary=summary, schema_new=True,
                               condition_summary="Nuevo (3) desde 1.000,00 €")
                self.assertIsNone(evidence.main_offer(box, ASIN, "EUR")[0])

    def test_mixed_accordion_cannot_certify_unlabelled_active_condition(self):
        summary = "Comprar nuevo " + "Información de la entrega. " * 5 + " Comprar de segunda mano "
        self.assertIsNone(evidence.main_offer(main_box(condition="", summary=summary, new_section=False),
                                              ASIN, "EUR")[0])

    def test_other_seller_accepts_spanish_visible_amount_bound_to_the_same_action(self):
        for raw_price in ["1.249,95 €", ""]:
            with self.subTest(raw_price=raw_price):
                offer, _ = evidence.panel_offer(seller_card(raw_price=raw_price), ASIN, "EUR")
                self.assertIsNotNone(offer)
                self.assertEqual((SELLER, 1249.95, "EUR", "other", "new"),
                                 (offer["seller"], offer["price_local"], offer["currency"], offer["source"], offer["condition"]))
        other = seller_card(raw_price="", summary="Nuevo\nEnvío gratis\n1.249,95 €")
        self.assertIsNone(evidence.panel_offer(other, ASIN, "EUR")[0])

    def test_other_seller_requires_new_identity_same_seller_and_same_currency(self):
        for changes in [dict(condition=""), dict(condition="Usado - Como nuevo"),
                        dict(condition="Nuevo o reacondicionado"), dict(asin=""), dict(asin=OTHER),
                        dict(ids=[ASIN, OTHER]), dict(buy=False), dict(action="Añadir al carrito"),
                        dict(action=ACTION.replace("1.249,95 €", "1.199,95 €")),
                        dict(action=ACTION.replace("1.249,95 €", "£1,249.95")),
                        dict(seller="Otra Tienda"), dict(summary="No disponible")]:
            with self.subTest(changes=changes):
                self.assertIsNone(evidence.panel_offer(seller_card(**changes), ASIN, "EUR")[0])

    def test_other_seller_partial_name_is_not_an_identity_match(self):
        self.assertIsNone(evidence.panel_offer(seller_card(seller=SELLER + " Outlet"), ASIN, "EUR")[0])

    def test_other_seller_must_have_visible_seller_to_check_against_action(self):
        self.assertIsNone(evidence.panel_offer(seller_card(seller=""), ASIN, "EUR")[0])

    def test_foreign_amount_on_the_card_is_not_overridden_by_a_summary_price(self):
        self.assertIsNone(evidence.panel_offer(seller_card(raw_price="£1,249.95"), ASIN, "EUR")[0])

    def test_market_identity_delivery_and_panel_title(self):
        for changes in [dict(url=f"https://www.amazon.it/dp/{ASIN}"), dict(final_url=URL.replace(ASIN, OTHER)),
                        dict(dom_asin=OTHER), dict(delivery_verified=False), dict(status=403),
                        dict(raw=main_box(challenge=True)), dict(raw=main_box(selected_size="65 pulgadas"))]:
            with self.subTest(changes=changes):
                self.assertEqual([], evidence.normalize(point(**changes))["offers"])
        for panel in [dict(asin=OTHER, title=TITLE, rows=[seller_card()]),
                      dict(asin=ASIN, title=TITLE.replace("55","65"), rows=[seller_card()])]:
            with self.subTest(panel=panel):
                result=evidence.normalize(point(raw=main_box(buy=False),panel=panel))
                self.assertEqual([], result["offers"])

    def test_matching_panel_offer_is_deduplicated_by_seller_and_amount(self):
        entry = point(panel=dict(asin=ASIN, title=TITLE, rows=[seller_card()]))
        result=evidence.normalize(entry)
        self.assertEqual(1, len(result["offers"]))
        self.assertEqual("main", result["offers"][0]["source"])


class TestOfflineProbe(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_buy_box_and_spanish_seller_card(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("本机未安装测试用 Chromium")
            browser = await pw.chromium.launch()
            try:
                ctx = await browser.new_context(offline=True, service_workers="block")
                page = await ctx.new_page()
                await page.set_content(f"""<title>{TITLE}</title><h1 id="productTitle">{TITLE}</h1>
                  <input id="ASIN" value="{ASIN}"><div id="buybox">
                  <div id="availability">En stock</div><span id="conditionInfoFeature_feature_div">Nuevo</span>
                  <span id="sellerProfileTriggerId">{SELLER}</span>
                  <span class="a-price a-text-price"><span class="a-offscreen">2.499,90 €</span></span>
                  <span class="priceToPay"><span class="a-offscreen">1.249,95 €</span></span>
                  <form><input name="items[0.base][asin]" value="{ASIN}">
                  <input name="items[0.base][customerVisiblePrice][currencyCode]" value="EUR">
                  <input name="items[0.base][customerVisiblePrice][displayString]" value="1.249,95 €">
                  <input name="items[0.base][customerVisiblePrice][amount]" value="1249.95">
                  <button id="add-to-cart-button">Añadir</button></form></div>
                  <section id="aod-container"><h2 id="aod-asin-title-text">{TITLE}</h2>
                  <div id="aod-asin-block-asin" data-asin="{ASIN}"></div><div id="aod-offer">
                  <div id="aod-offer-heading">Nuevo</div><div class="a-price"><span class="a-offscreen">1.249,95 €</span></div>
                  <div id="aod-offer-soldBy"><a>{SELLER}</a></div><input name="asin" value="{ASIN}">
                  <button aria-label="{ACTION}">Añadir al carrito</button></div></section>""")
                detail = await page.evaluate(probe.DETAIL)
                panel = await page.evaluate(probe.PANEL)
                self.assertEqual(["1.249,95 €"], detail["prices"])
                self.assertEqual(ASIN, detail["form_asin"])
                self.assertEqual(1249.95, evidence.main_offer(detail, ASIN, "EUR")[0]["price_local"])
                self.assertEqual((TITLE, ASIN, 1), (panel["title"], panel["asin"], len(panel["rows"])))
                self.assertEqual(SELLER, evidence.panel_offer(panel["rows"][0], ASIN, "EUR")[0]["seller"])
                await page.locator("#add-to-cart-button").evaluate("(b)=>b.disabled=true")
                self.assertIsNone(evidence.main_offer(await page.evaluate(probe.DETAIL), ASIN, "EUR")[0])
                # 同一行外部输入仍是目标 ASIN，实际购买表单却属于另一尺寸。
                await page.locator("#aod-offer button").evaluate("""(button, other) => {
                    const form=document.createElement("form");
                    const identity=document.createElement("input");
                    identity.type="hidden"; identity.name="asin"; identity.value=other;
                    button.replaceWith(form);form.append(identity,button);
                }""", OTHER)
                mixed = await page.evaluate(probe.PANEL)
                self.assertIsNone(evidence.panel_offer(mixed["rows"][0], ASIN, "EUR")[0])
            finally:
                await browser.close()

    async def test_probe_returns_without_reading_or_opening_panel_on_http_refusal(self):
        page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=429)),evaluate=AsyncMock())
        row = await probe.observe(page, probe.MARKETS["ES"], ASIN)
        self.assertEqual("http_stop", row["state"])
        page.evaluate.assert_not_awaited()

    async def test_changed_page_after_opening_panel_is_rejected(self):
        for changes in [dict(dom_asin=OTHER), dict(loc="00000"),dict(challenge=True)]:
            with self.subTest(changes=changes):
                detail = main_box(other=True)
                fresh = dict(detail, **changes)
                panel = dict(asin=ASIN,title=TITLE,rows=[seller_card()])
                page = MagicMock()
                page.url = URL
                page.goto = AsyncMock(return_value=SimpleNamespace(status=200))
                page.wait_for_timeout = AsyncMock()
                page.evaluate = AsyncMock(side_effect=[copy.deepcopy(detail),copy.deepcopy(detail),panel,fresh])
                page.locator.return_value.first.click = AsyncMock()
                page.locator.return_value.first.wait_for = AsyncMock()
                row = await probe.observe(page, probe.MARKETS["ES"], ASIN)
                self.assertNotIn("panel",row)


if __name__ == "__main__":
    unittest.main()
