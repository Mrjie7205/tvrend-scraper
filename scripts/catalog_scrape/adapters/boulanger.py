"""Boulanger 类目页反向拉:抓 boulanger.com 电视分类下 5 大品牌的全量商品。

抓取策略(2026-06 实测确定):
- 入口 = 品牌 facet `/c/televiseur/brand~<brand>`(总类目只显示精选 ~47,不全)
- Boulanger 是纯客户端渲染(CSR),plain requests 拿不到商品 → 必须用 Playwright
- 每个 facet 用 `?numPage=N` 分页:每页 ~40-49 个商品,Samsung 这种大类有 ~155 个
  共 4-5 页。循环到某页"无新增 ref"为止(带安全上限 MAX_PAGES)
- 每页内先滚到底触发懒加载,再用一段 JS 一次性抓 (href, 商品名文本, 价格)

DOM 关键点:
- 只遍历正式商品卡 `article.product-list__product`，每张卡只交付一个主商品 URL。
- Boulanger 会在商品卡中嵌入其他尺寸、替代型号、赠品和对比链接；这些链接不得
  继承外层卡片价格。主 URL 优先取图片轮播中出现次数最多的 ref，再回退到标题链接。
- 价格只从该正式商品卡内取当前价，排除划线原价和分期金额。

匹配的脏活留给 下游匹配环节,这里只交付原始文本 + URL + 价格。
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Sequence

from .base import BaseCatalogAdapter, CatalogItem
from catalog_scrape.diagnostics import capture_catalog_failure

# 品牌 facet 入口(我们关心的 5 大品牌)
BRAND_FACETS = ("samsung", "tcl", "lg", "hisense", "sony")

def _facet_url(brand: str, page: int) -> str:
    base = f"https://www.boulanger.com/c/televiseur/brand~{brand}"
    return base if page <= 1 else f"{base}?numPage={page}"

COOKIE_ACCEPT_SELECTOR = "#onetrust-accept-btn-handler"
PRODUCT_LINK_SELECTOR = "a[href*='/ref/']"

MAX_PAGES = 8          # 每品牌最多翻 8 页(~155 个商品 ≈ 4 页,留余量)
MAX_SCROLL_ROUNDS = 12  # 每页滚动触发懒加载的最大轮数

# 噪声过滤
RE_HAS_MODEL_LIKE = re.compile(r"[A-Z]\d|\d[A-Z]")  # 字母数字相邻 → 像 model name
RE_RATING_NOISE = re.compile(r"^\d[,.]\d/5\s*\(")    # "4,6/5 (16)"

# spec 描述前缀(这些不是商品名,是 hover tooltip)
SPEC_DESC_PREFIXES = (
    "fréquence", "frequence", "résolution", "resolution", "consommation",
    "rétroéclair", "retroeclair", "balayage", "luminosité", "luminosite", "native",
)

# 品牌识别白名单(从商品名里抠;TCL/LG 全大写,其他首字母大写)
BRAND_HINTS = (
    "SAMSUNG", "HISENSE", "SONY", "TCL", "LG",
    "PHILIPS", "PANASONIC", "GRUNDIG", "THOMSON", "SHARP", "BLAUPUNKT",
)

RE_INCH_POUCES = re.compile(r"(\d{2,3})\s*pouces?\b", re.IGNORECASE)
RE_INCH_QUOTE = re.compile(r"(\d{2,3})\s*[\"'']")
RE_CM = re.compile(r"(\d{2,3})\s*cm\b", re.IGNORECASE)


def _extract_brand(text: str) -> str:
    up = text.upper()
    for b in BRAND_HINTS:
        if b in up:
            return b if b in ("TCL", "LG") else b.title()
    return ""


def _extract_size_inch(text: str) -> float | None:
    m = RE_INCH_POUCES.search(text)
    if m:
        v = int(m.group(1))
        if 17 <= v <= 150:
            return float(v)
    m = RE_INCH_QUOTE.search(text)
    if m:
        v = int(m.group(1))
        if 17 <= v <= 150:
            return float(v)
    m = RE_CM.search(text)
    if m:
        v = int(m.group(1)) / 2.54
        if 17 <= v <= 150:
            return round(v)
    return None


# 同一正式 product card 一次性抓主 (href, text, price) 的 JS。
# 不能回退到“全页遍历所有 /ref/ 链接”：这会让嵌套的其他尺寸/替代型号
# 误用外层卡片价格，并在后续取最低价时覆盖真实价。
_JS_EXTRACT = r"""
() => {
  const out = [];
  const canonicalRef = href => {
    if (!href) return '';
    try {
      const parsed = new URL(href, window.location.origin);
      if (parsed.hostname !== window.location.hostname) return '';
      const match = parsed.pathname.match(/^\/ref\/(\d+)\/?$/i);
      if (!match) return '';
      return `${parsed.origin}/ref/${match[1]}${parsed.search || ''}`;
    } catch (_) {
      return '';
    }
  };
  const cards = [...new Set([
    ...document.querySelectorAll('.product-list__item-original > article.product-list__product'),
    ...document.querySelectorAll('article.product-list__product')
  ])];

  cards.forEach(card => {
    if (card.offsetParent === null) return;
    const links = [...card.querySelectorAll('a[href*="/ref/"]')]
      .filter(a => a.offsetParent !== null)
      .map(a => ({a, href: canonicalRef(a.getAttribute('href'))}))
      .filter(item => item.href);
    if (!links.length) return;

    // 图片轮播里的 ref 最稳定，且主商品通常会因多张图重复出现。
    const imageCounts = new Map();
    links
      .filter(item => item.a.matches('.product-list__product-image-link'))
      .forEach(item => imageCounts.set(item.href, (imageCounts.get(item.href) || 0) + 1));
    let href = '';
    if (imageCounts.size) {
      href = [...imageCounts.entries()].sort((a, b) => b[1] - a[1])[0][0];
    }

    // 少数卡片没有图片链接，再用“最像标题”的链接兜底。
    const titleCandidates = links
      .filter(item => !item.a.closest(
        '.flap, .product-list-stickers, [class*="option"], [class*="variant"], ' +
        '[class*="recommend"], [class*="accessor"], [class*="compare"]'
      ))
      .map(item => {
        const text = (item.a.innerText || '').trim().replace(/\n/g, ' ');
        let score = 0;
        if (/\bTV\b/i.test(text.slice(0, 30))) score += 100;
        if (/[A-Z]\d|\d[A-Z]/i.test(text)) score += 40;
        if (item.a.closest('.product-list__product-area-2')) score += 30;
        if (item.a.classList.contains('analytic-track-origin')) score += 10;
        score += imageCounts.get(item.href) || 0;
        return {...item, text, score};
      })
      .filter(item => item.text.length >= 8 && item.text.length <= 200)
      .sort((a, b) => b.score - a.score);
    if (!href && titleCandidates.length) href = titleCandidates[0].href;
    if (!href) return;

    const title = titleCandidates.find(item => item.href === href);
    const text = title ? title.text : '';
    let price = '';
    const isCurrent = el => {
      const style = window.getComputedStyle(el);
      return !style.textDecoration.includes('line-through') &&
        !el.closest('.price__crossed, .price__old, [class*="crossed"], [class*="old-price"], ' +
          '[class*="installment"]');
    };
    const mainCandidates = [...card.querySelectorAll(
      '.product-list__product-price-main .price__amount, .price__main .price__amount'
    )];
    const fallbackCandidates = [...card.querySelectorAll(
      '.price__amount, [class*="-price__amount"], [class*="price-amount"], ' +
      'span[class*="Price"], [data-test*="price"]'
    )];
    const priceEl = mainCandidates.find(isCurrent) ||
      fallbackCandidates.find(el => isCurrent(el) && el.children.length === 0);
    if (priceEl) price = (priceEl.innerText || '').trim().replace(/\n/g, ' ');
    // 用于每日采价的字段必须来自同一主卡，不能使用备选推荐、月供或多卖家起售价。
    const buyBox = card.querySelector('.product-list__product-price-main, .price__main');
    const own = el => el.closest('article.product-list__product') === card &&
      !el.closest('aside, [class*="recommend"], [class*="compare"], [class*="accessor"]');
    const primary = mainCandidates.filter(el => own(el) && isCurrent(el) && el.offsetParent !== null);
    const buttons = [...card.querySelectorAll('button.product-list__product-add-to-cart')]
      .filter(el => own(el) && el.getClientRects().length && !el.matches(':disabled, [aria-disabled="true"]'));
    const button = buttons.length === 1 ? buttons[0] : null;
    const attr = name => (button?.getAttribute('data-' + name) || '').trim();
    const details = key => attr('analytics_product_' + key);
    const id = new URL(href).pathname.split('/').pop();
    // 线上主卡的卖家、货号、成色和可售状态标在购买按钮上。按钮和卡片两处金额须一致。
    const same = attr('product-id') === id && details('sap') === id &&
      attr('offer-id') && attr('offer-id') === attr('analytics_offer_id');
    const fresh = details('condition') === 'neuf' && details('grade') === 'neuf' &&
      attr('is-reconditioned') === 'false' && details('is_bundle') === 'false';
    const available = details('availability') === 'true' &&
      /ajouter au panier/i.test(button?.getAttribute('aria-label') || button?.innerText || '');
    const qualified = same && fresh && available && primary.length === 1 &&
      !/à partir de|dès\s/i.test(buyBox?.innerText || '');
    out.push({href, text, price, offerPrice: qualified ? primary[0].innerText.trim() : '',
      buttonPrice: attr('product-price'), seller: details('seller')});
  });
  return out;
}
"""


class BoulangerCatalogAdapter(BaseCatalogAdapter):
    platform_name = "Boulanger"
    country = "FR"
    locale_override = ("fr-FR", "Europe/Paris")

    def _record_http_status(self, status):
        # 多个类目入口连续返回错误时，不再退回数百次商品页请求。
        self.bad_requests = getattr(self, "bad_requests", 0) + 1 if status == 400 else 0
        if status in (401, 403, 429) or self.bad_requests >= 3:
            self.blocked_status = status

    async def _scroll_to_load(self, page) -> int:
        """滚到底直到 /ref/ 链接数稳定。返回最终链接数。"""
        prev = -1
        stable = 0
        for _ in range(MAX_SCROLL_ROUNDS):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(1.5)
            cur = await page.locator(PRODUCT_LINK_SELECTOR).count()
            if cur == prev:
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
            prev = cur
        return prev

    async def _scrape_page(self, page, url: str, by_url: dict) -> int:
        """抓单个 numPage 页,累加 (canonical_url → list[(text, price)]) 到 by_url。
        返回这一页新增的 URL 数。"""
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = response.status if response else None
            self._record_http_status(status)
            if isinstance(status, int) and status >= 400:
                await capture_catalog_failure(
                    page, platform=self.platform_name, country=self.country,
                    stage='catalog_navigation', reason='http_error',
                    url=url, http_status=status, adapter=self,
                )
                self.incomplete = True
                return 0
        except Exception as e:
            await capture_catalog_failure(
                page, platform=self.platform_name, country=self.country,
                stage='catalog_navigation', reason='navigation_error',
                url=url, error=e, adapter=self,
            )
            self.incomplete = True
            print(f"    goto 失败: {str(e)[:80]}")
            return 0
        await asyncio.sleep(1.5)

        # cookie(只第一次有)
        try:
            if await page.is_visible(COOKIE_ACCEPT_SELECTOR, timeout=1500):
                await page.click(COOKIE_ACCEPT_SELECTOR)
                await asyncio.sleep(0.8)
        except Exception:
            pass

        await self._scroll_to_load(page)

        try:
            extracted = await page.evaluate(_JS_EXTRACT)
        except Exception as e:
            await capture_catalog_failure(
                page, platform=self.platform_name, country=self.country,
                stage='catalog_extraction', reason='extraction_error',
                url=url, error=e, adapter=self,
            )
            self.incomplete = True
            print(f"    JS 抓取失败: {str(e)[:80]}")
            return 0

        n_added = 0
        for item in extracted:
            href = item.get("href") or ""
            if not href:
                continue
            if not href.startswith("http"):
                href = "https://www.boulanger.com" + href
            canonical = href.split("#", 1)[0]
            text = (item.get("text") or "").strip()
            price = (item.get("price") or "").strip()
            value = self._strict_card_price(item.get("offerPrice", ""))
            button_price = item.get("buttonPrice", "")
            if (value is not None and text and item.get("seller")
                    and re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", button_price) and float(button_price) == value):
                self.offer_cards.setdefault(canonical, []).append({
                    "title": text, "price": value, "page_url": page.url, "seller": item["seller"],
                    "condition": "new", "availability": "in_stock",
                })
            if canonical not in by_url:
                n_added += 1
            by_url.setdefault(canonical, []).append((text, price))
        return n_added

    async def fetch_catalog(self, page) -> Sequence[CatalogItem]:
        self.offer_cards = {}
        self.bad_requests = 0
        self.blocked_status = None
        self.incomplete = False
        by_url: dict[str, list[tuple[str, str]]] = {}
        for brand in BRAND_FACETS:
            print(f"[catalog/Boulanger] === brand={brand} ===")
            for pg in range(1, MAX_PAGES + 1):
                url = _facet_url(brand, pg)
                n_added = await self._scrape_page(page, url, by_url)
                if self.blocked_status:
                    raise RuntimeError(f"Boulanger 类目访问中止 HTTP {self.blocked_status}，拒绝残缺目录")
                print(f"    numPage={pg}: 新增 {n_added} URL(累计 {len(by_url)})")
                # 周度全量匹配会替换渠道清单，分页失败不能等同于正常末页。
                if self.incomplete and os.environ.get("REQUIRE_FULL_WEEKLY_CATALOG") == "1":
                    raise RuntimeError("Boulanger 周目录分页采集失败，保留上一份目录")
                if n_added == 0 and pg > 1:
                    break  # 这一页没新增 → 该品牌翻完了
        print(f"[catalog/Boulanger] 5 品牌 × 分页跑完,共 {len(by_url)} 个 URL")

        return self._build_items(by_url)

    # ---------- 候选文本 → CatalogItem ----------
    @staticmethod
    def _strict_card_price(text):
        # 卡片仅接受一笔明确的欧元总价；保留原周目录的宽松候选价格口径。
        compact = re.sub(r"\s+", "", str(text or "")).upper().replace("EUR", "€")
        match = re.fullmatch(r"(\d+)(?:[,.](\d{2}))?€", compact) or re.fullmatch(r"(\d+)€(\d{2})?", compact)
        if not match:
            return None
        return float(match[1] + "." + (match[2] or "00"))

    @staticmethod
    def _pick_product_name(entries: list[tuple[str, str]]) -> str | None:
        best, best_score = None, -1
        for t, _ in entries:
            if len(t) < 8 or len(t) > 200:
                continue
            tl = t.lower()
            if any(tl.startswith(p) for p in SPEC_DESC_PREFIXES):
                continue
            if RE_RATING_NOISE.match(t):
                continue
            if not RE_HAS_MODEL_LIKE.search(t.upper()):
                continue
            score = 0
            if tl.startswith("tv "):
                score += 100
            if "tv" in tl[:10]:
                score += 30
            if 25 <= len(t) <= 100:
                score += 20
            if score > best_score:
                best, best_score = t, score
        return best

    @staticmethod
    def _pick_price_eur(entries: list[tuple[str, str]]) -> float | None:
        from collections import Counter
        prices = []
        for _, p in entries:
            if not p:
                continue
            cleaned = (p.replace("\xa0", " ").replace("€", "").replace("EUR", "")
                       .replace(" ", "").replace(",", ".").strip())
            m = re.search(r"\d+(?:\.\d+)?", cleaned)
            if not m:
                continue
            try:
                val = float(m.group(0))
                if 50 <= val <= 50000:
                    prices.append(val)
            except ValueError:
                pass
        if not prices:
            return None
        # JS 已经在单张正式商品卡里排除划线价。同一 URL 若因分页/入口
        # 重复出现，取出现次数最多的价格；并列时保留首次观测，不再让偶发低价胜出。
        counts = Counter(prices)
        max_count = max(counts.values())
        winners = {price for price, count in counts.items() if count == max_count}
        return next(price for price in prices if price in winners)

    def _build_items(self, by_url: dict[str, list[tuple[str, str]]]) -> list[CatalogItem]:
        items: list[CatalogItem] = []
        n_no_name = 0
        for url, entries in by_url.items():
            name = self._pick_product_name(entries)
            if not name:
                n_no_name += 1
                continue
            items.append(CatalogItem(
                brand_raw=_extract_brand(name),
                raw_text=name,
                url=url,
                size_hint_inch=_extract_size_inch(name),
                price_hint_eur=self._pick_price_eur(entries),
                extra={"offer_cards": self.offer_cards[url]} if url in getattr(self, "offer_cards", {}) else {},
            ))
        n_priced = sum(1 for it in items if it.price_hint_eur is not None)
        print(f"[catalog/Boulanger] {len(by_url)} URL · {len(items)} 商品 "
              f"({n_priced} 带价格 / 跳过 {n_no_name} 无名 URL)")
        return items
