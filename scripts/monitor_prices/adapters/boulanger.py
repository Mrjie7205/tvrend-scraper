"""Boulanger 法国，核验主商品与可售新品报价。"""
from __future__ import annotations

import os
import re


from .base import BaseAdapter
from ..core import (
    close_playwright_resource,
    new_scraper_context,
)


from ..boulanger_identity import matches_product, product_ref, verified_offer


class BoulangerAdapter(BaseAdapter):
    platform_name = "Boulanger"
    locale_override = ("fr-FR", "Europe/Paris")
    wait_selectors = (".price__amount", ".price")
    navigation_wait_until = "commit"
    batch_price_enabled = True

    def batch_price_key(self, url: str) -> str:
        return product_ref(url)

    async def prepare_batch_prices(self, browser, skus: list[dict]) -> dict[str, tuple[float, str]]:
        """按五大品牌 facet 批量取价，未命中的少量链接再回退 PDP。"""
        from catalog_scrape.adapters.boulanger import BoulangerCatalogAdapter

        self.batch_evidence = {}
        self.catalog_report = {}
        self.batch_candidate_prices = {}  # 每轮重置，只交接本轮可比候选，不能借前次快照。

        ctx = await new_scraper_context(browser, country='FR', locale_override=self.locale_override)
        page = await ctx.new_page()
        catalog = BoulangerCatalogAdapter()
        try:
            items = await catalog.fetch_catalog(page)
        finally:
            if getattr(catalog, "blocked_status", None):
                self.catalog_report = {"blocked": True, "http_status": catalog.blocked_status}
            await close_playwright_resource(ctx, "Boulanger batch context")

        requested = {product_ref(sku["url"]): sku for sku in skus}
        price_map = {}
        for item in items:
            ref = product_ref(item.url)
            sku = requested.get(ref)
            if not ref or not sku:
                continue
            for card in getattr(item, "extra", {}).get("offer_cards", []):
                offer, _ = verified_offer(
                    sku, card["title"], card["price"], "batch_catalog", card["page_url"],
                    card["condition"], card["availability"], card["seller"],
                )
                if offer is None:
                    continue
                previous = self.batch_evidence.get(ref)
                if previous is not None and any(previous.get(k) != offer[k] for k in ("Price", "Seller", "Page Title")):
                    # 同一货号的多个新品报价无法选出唯一主报价，留待详情页复核。
                    self.batch_evidence[ref] = {}
                    break
                self.batch_evidence[ref] = offer
        for ref, offer in self.batch_evidence.items():
            if offer:
                price_map[ref] = (offer["Price"], "EUR")

        self.batch_candidate_prices = dict(price_map)
        requested_keys = {self.batch_price_key(s["url"]) for s in skus}
        matched = sum(1 for key in requested_keys if key in price_map)
        coverage = matched / len(requested_keys) if requested_keys else 0.0
        min_items = int(os.environ.get("BOULANGER_BATCH_MIN_ITEMS", "180"))
        min_coverage = float(os.environ.get("BOULANGER_BATCH_MIN_COVERAGE", "0.50"))
        print(
            f"[monitor/Boulanger] 类目价格快照 {len(items)} 张商品卡，核准 {len(price_map)} 条，"
            f"命中 {matched}/{len(requested_keys)} ({coverage:.1%})"
        )
        if len(items) < min_items or coverage < min_coverage:
            print(
                f"[monitor/Boulanger] 快照未通过完整性闸门 "
                f"(items>={min_items}, coverage>={min_coverage:.0%})，回退 PDP"
            )
            return {}
        return price_map

    async def verified_product_offer(self, page, sku):
        ref = product_ref(sku["url"])
        if not ref or product_ref(page.url) != ref:
            return None, "wrong_landing_page"
        data = await page.evaluate(_PRIMARY_PRODUCT)
        final_url = data.get("url", "")
        if product_ref(final_url) != ref or (data.get("canonical") and product_ref(data["canonical"]) != ref):
            return None, "wrong_landing_page"
        heading = data.get("heading", "")
        if not matches_product(sku, heading):
            return None, "product_identity_mismatch"
        if not data.get("purchasable"):
            return None, "unavailable_offer"
        if data.get("conflict"):
            return None, "conflicting_primary_price"
        offers = []
        issue = "primary_offer_missing"
        for product in data.get("products", []):
            name = product.get("name") or ""
            if not matches_product(sku, name):
                continue
            if product.get("url") and product_ref(product["url"]) != ref:
                continue
            for item in product["offers"]:
                if item.get("url") and product_ref(item["url"]) != ref:
                    continue
                if item.get("currency") != "EUR":
                    continue
                condition = {"NewCondition": "new", "UsedCondition": "used",
                             "RefurbishedCondition": "refurbished"}.get(item.get("condition"), "")
                availability = {"InStock": "in_stock", "OutOfStock": "out_of_stock",
                                "SoldOut": "out_of_stock", "Discontinued": "discontinued",
                                "PreOrder": "preorder"}.get(item.get("availability"), "")
                if re.search(r"reconditionn|occasion|seconde vie|exposition", name, re.I):
                    issue = "non_new_offer"
                    continue
                offer, why = verified_offer(sku, heading, item.get("price"), "product_page",
                                            final_url, condition, availability, item.get("seller", ""))
                if offer:
                    offers.append(offer)
                else:
                    issue = why
        # 页面部分版本只有经销商自己的主购买框。该框必须独立提供新品、库存和
        # 单一当前总价，绝不以推荐区或整页搜价补齐任一字段。
        dom = data.get("buyBox")
        if dom:
            from catalog_scrape.adapters.boulanger import BoulangerCatalogAdapter
            value = BoulangerCatalogAdapter._strict_card_price(dom["price"])
            offer, why = verified_offer(sku, heading, value, "product_page", final_url,
                                        dom["condition"], dom["availability"], dom["seller"])
            if offer:
                # 同一卖家的结构化主报价与可见购买按钮相矛盾时不发布。市场中的其他卖家独立报价。
                same_seller = [o for o in offers if o["Seller"].casefold() == offer["Seller"].casefold()]
                if same_seller and not any(o["Price"] == offer["Price"] for o in same_seller):
                    return None, "conflicting_primary_price"
                return offer, ""
            elif not offers:
                issue = why
        if not offers:
            return None, issue
        if len({(o["Price"], o["Seller"]) for o in offers}) != 1:
            return None, "ambiguous_primary_offer"
        return offers[0], ""

    async def extract_price(self, page):
        # Boulanger 必须通过含目标型号及 ref 的入口，通用页面选择器无法辨认主报价。
        return None


_PRIMARY_PRODUCT = r"""
() => {
  const objects = [];
  const add = v => {
    if (Array.isArray(v)) v.forEach(add);
    else if (v && typeof v === 'object') {
      objects.push(v);
      if (v['@graph']) add(v['@graph']);
    }
  };
  document.querySelectorAll('script[type="application/ld+json"]').forEach(el => {
    try { add(JSON.parse(el.textContent)); } catch (_) {}
  });
  const nodes = new Map(objects.filter(o => o['@id']).map(o => [o['@id'], o]));
  const resolve = o => o && typeof o === 'object' && Object.keys(o).length === 1
      && o['@id'] ? nodes.get(o['@id']) || o : o;
  const types = o => [o && o['@type']].flat().filter(Boolean).map(t => String(t).split('/').pop());
  const absolute = u => {
    if (!u) return '';
    try { return new URL(u, location.href).href; } catch (_) { return 'invalid'; }
  };
  const label = s => typeof s === 'string' ? s.split('/').pop() : '';
  const products = objects.filter(p => types(p).includes('Product')).map(p => ({
    url: absolute(p.url), name: p.name,
    offers: [p.offers].flat().filter(Boolean).map(resolve).filter(o => types(o).includes('Offer'))
      .map(o => ({
        url: absolute(o.url), price: o.price, currency: o.priceCurrency,
        condition: label(o.itemCondition || p.itemCondition), availability: label(o.availability),
        seller: typeof o.seller === 'string' ? o.seller : resolve(o.seller)?.name || '',
      })),
  }));
  // 同意弹窗也有 h1，逗号组合选择器会按 DOM 顺序取到弹窗标题。
  const main = document.querySelector('main, [role="main"]') || document.body;
  const excluded = 'aside, article.product-list__product, [class*="recommend"], [class*="similar"], ' +
    '[class*="compare"], [class*="accessor"], [class*="cross-sell"], dialog, [role="dialog"], nav';
  const visible = e => e.getClientRects().length > 0;
  const headings = [...main.querySelectorAll('h1')].filter(e => visible(e) && !e.closest(excluded));
  const heading = headings.find(e => e.matches('.product-label__title')) ||
    (headings.length === 1 ? headings[0] : null);
  const follows = (a,b) => Boolean(a && b && (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING));
  const boundary = [...main.querySelectorAll('h2,h3,h4')].find(el => follows(heading, el) &&
    /comparer avec des produits similaires|vous aimerez aussi|produits recommandés/i.test(el.innerText));
  const inPrimary = el => !el.closest(excluded) && follows(heading, el) &&
    (!boundary || follows(el, boundary)) && visible(el);
  const buttons = [...main.querySelectorAll('button, a, [role="button"], input[type="submit"]')]
    .filter(e => inPrimary(e) && !e.matches(':disabled, [aria-disabled="true"]') && !e.closest('[inert]') &&
      /^ajouter au panier(?:\s|[•·–—-]|$)/i.test((e.innerText || e.value || e.getAttribute('aria-label') || '').trim()));
  // 线上自营和第三方主购买按钮都可直接给出自己的成交总价。只读这个按钮和它
  // 前面的主卖家声明；顶部粘性导航、月供、划线价、返利和“其他报价”不会成为成交价。
  const buttonAmounts = new Set();
  for (const b of buttons) {
    const m = (b.innerText || b.value || b.getAttribute('aria-label') || '').trim()
      .match(/^ajouter au panier\s*[•·–—-]?\s*(\d[\d\s\u202f\u00a0]*(?:[,.]\d{2})?\s*€(?:\d{2})?)\s*$/i);
    if (m) buttonAmounts.add(m[1].replace(/\s+/g, ''));
  }
  let mainSeller = '';
  let conflict = false;
  if (buttons.length) {
    const sellers = new Set();
    const sellerLine = /^produit\s+neuf\s+vendu\s*(?:et|&)\s*expédié\s+par\s+(.+)$/i;
    for (const e of main.querySelectorAll('p, span, div, li, a, strong')) {
      if (!inPrimary(e) || !buttons.some(b=>follows(e,b))) continue;
      const txt = e.innerText || '';
      if (txt.length > 160) continue;
      const m = txt.trim().replace(/\s+/g,' ').match(sellerLine);
      if (!m) continue;
      // 更大的父容器可能还包含评分/价格；只接受承载整句卖家声明的最小元素。
      if ([...e.children].some(c => sellerLine.test((c.innerText || '').trim().replace(/\s+/g,' ')))) continue;
      const seller = m[1].trim();
      if (seller.length <= 80 && !/[€•|]|prix actuel|ajouter au panier|autre offre/i.test(seller)) sellers.add(seller);
    }
    if (sellers.size === 1) mainSeller = [...sellers][0];
    if (buttonAmounts.size === 1) {
      const amount = s => Number(s.replace(/\s+/g,'').replace(/€(\d\d)$/,'\u002e$1').replace('€','').replace(',','.'));
      const expected = amount([...buttonAmounts][0]);
      for (const el of main.querySelectorAll('p,span,div,dd')) {
        if (!inPrimary(el) || !buttons.some(b=>follows(el,b))) continue;
        const txt = (el.innerText || '').trim();
        if (txt.length > 50) continue;
        const m = txt.match(/^prix actuel\s*[:\-]?\s*(\d[\d\s]*(?:[,.]\d{2})?\s*€(?:\d{2})?)$/i);
        if (m && amount(m[1]) !== expected) conflict = true;
      }
    }
  }
  const boxes = [...document.querySelectorAll('main [itemprop="offers"], main [data-testid="buybox"], ' +
    'main [data-test="buybox"], main .product-purchase, main .product-buybox, main .buybox')]
    .filter(b => b.offsetParent !== null && !b.closest('article, aside, [class*="recommend"], ' +
      '[class*="similar"], [class*="accessor"], [class*="compare"], [class*="cross-sell"]'));
  let buyBox = null;
  if (buttonAmounts.size === 1 && mainSeller) {
    buyBox = {price: [...buttonAmounts][0], condition:'new', availability:'in_stock', seller:mainSeller};
  }
  if (!buyBox && boxes.length === 1 && inPrimary(boxes[0]) && buttons.some(b => boxes[0].contains(b))) {
    const box = boxes[0];
    const value = sel => {
      const e = box.querySelector(sel);
      return (e?.getAttribute('content') || e?.getAttribute('href') || e?.innerText || '').trim();
    };
    const priceEls = [...box.querySelectorAll('.price__main .price__amount, [data-testid="current-price"]')]
      .filter(e => e.offsetParent !== null && !e.closest('del, s, [class*="installment"], [class*="old-price"]'));
    const text = box.innerText || '';
    const stock = value('[itemprop="availability"]') + ' ' + text;
    const condition = value('[itemprop="itemCondition"]') + ' ' + text;
    const cart = [...box.querySelectorAll('button:not(:disabled):not([aria-disabled="true"])')]
      .some(b => b.offsetParent !== null && /ajouter au panier/i.test((b.innerText || '')+' '+(b.getAttribute('aria-label') || '')));
    if (priceEls.length === 1 && !/à partir de|dès\s/i.test(text)) {
      buyBox = {price: priceEls[0].innerText,
        condition: /\b(?:neuf|neuve|NewCondition)\b/i.test(condition) &&
          !/reconditionn|occasion|exposition|seconde vie/i.test(condition) ? 'new' : '',
        availability: !/rupture|indisponible|épuisé|outofstock|précommande/i.test(stock) &&
          (/\bInStock\b|en stock/i.test(stock) || cart) ? 'in_stock' : '',
        seller: value('[itemprop="seller"], [class*="seller-name"]')};
    }
  }
  return {url: location.href, canonical: document.querySelector('link[rel="canonical"]')?.href || '',
          heading: (heading?.innerText || '').trim(), products, buyBox,
          purchasable: buttons.length > 0 && buttonAmounts.size <= 1, conflict};
}
"""
