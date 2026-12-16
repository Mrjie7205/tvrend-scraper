"""英挪原生采价的零售货号、销售码和显式不可比条件。不从价格猜测商品状态。"""

from __future__ import annotations

from pathlib import PurePosixPath
import re
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

CODE = {
    "lg": r"(?:oled\d{2,3}[a-z0-9]{4,12}|\d{2,3}(?:nano|qned|ua|ur|ut|nu|mrg|lq|lf|lb|uq|lx)[a-z0-9]{3,14})",
    "samsung": r"(?:mre|qe|ue|gq|tq|hg)\d{2,3}[a-z][0-9a-z]{2,16}",
    "sony": r"(?:(?:k|kd|xr|kdl)[ -]?\d{2,3}[a-z][a-z0-9]{2,13}|\d{2,3}xr\d{2}m\d)",
    "hisense": r"\d{2,3}[a-z][a-z0-9]{0,12}tuk(?:[ -]pro)?",
    "tcl": r"\d{2,3}(?:[a-z]\d|mqled|qm|rm)[a-z0-9]{1,10}(?:[ -]uk(?:x\d)?)?",
}


def listing_id(channel, url):
    try:
        p = urlsplit(url or "")
    except ValueError:
        return ""
    host = {"Currys": "www.currys.co.uk", "Elkjop": "www.elkjop.no"}.get(channel)
    if p.scheme != "https" or p.netloc != host:
        return ""
    path = (
        r"/products/[^/]+-([0-9]{8})\.html" if channel == "Currys" else r"/product/(?:[^/]+/)+([0-9]{5,9})/?"
    )
    m = re.fullmatch(path, p.path)
    return m[1] if m else ""


def model_codes(brand, text):
    pattern = CODE.get(brand.casefold())
    if not pattern:
        return set()
    return {
        re.sub(r"[ -]", "", c).upper()
        for c in re.findall(r"(?<![a-z0-9])(" + pattern + r")(?![a-z0-9])", unquote(str(text)).casefold())
    }


def url_label(url):
    stem = unquote(PurePosixPath(urlsplit(url or "").path).name)
    return re.sub(r"-[0-9]{8}\.html$", "", stem)


def excluded_condition(title):
    text = re.sub("[-_]+", " ", unquote(title or "").casefold())
    if re.search(r"\b(bundle|sound ?bar|pakke med|lydplanke|inkludert soundbar)\b", text):
        return "bundle_or_accessory"
    if re.search(
        r"\b(refurbished|renewed|pre owned|reconditioned|open box|outlet|brukt|bruktvare|demovare|"
        r"second hand|grade [abc])\b",
        text,
    ):
        return "used_or_refurbished"
    return ""


def currys_identity_issue(sku, final_url, title):
    requested = sku.get("url", "")
    ref = listing_id("Currys", requested)
    if not ref or ref != listing_id("Currys", final_url):
        return "listing_id_mismatch"
    # 供给源的标题或链接带明确套装/二手时，不当作跟踪基础型号的新机单品。
    for name in (url_label(requested), url_label(final_url), title):
        if excluded_condition(name):
            return excluded_condition(name)
    expected = model_codes(sku.get("brand", ""), url_label(requested))
    current = model_codes(sku.get("brand", ""), title)
    final = model_codes(sku.get("brand", ""), url_label(final_url))
    if expected and final and not expected.intersection(final):
        return "retail_model_mismatch"
    certified = expected.intersection(final)
    # 32 英寸 The Frame 的英版 PDP 沿用同号、同完整型号 URL，仅在标题省略 UXXU 零售后缀。
    truncated_title = sku.get("brand", "").casefold() == "samsung" and any(
        code.endswith("UXXU") and code[:-4] in current for code in certified
    )
    if (
        current
        and not truncated_title
        and any(group and not current.intersection(group) for group in (expected, final))
    ):
        return "retail_model_mismatch"
    return ""


def eligible_replacement(original, new_url, new_title):
    """替换 URL 的要求严于记录既有货号；只认同一显式销售码、同渠道单机。"""
    if not listing_id("Currys", new_url):
        return False
    source = url_label(original["url"])
    if excluded_condition(source) or excluded_condition(url_label(new_url)) or excluded_condition(new_title):
        return False
    old = model_codes(original["brand"], source)
    new = model_codes(original["brand"], new_title)
    return (
        len(old) == len(new) == 1 and old == new and new == model_codes(original["brand"], url_label(new_url))
    )


class SourceStopped(RuntimeError):
    """原站明确拒绝本次交易，后续不能改走详情页取价。"""

    def __init__(self, reason, channel_wide=False):
        super().__init__(reason)
        self.reason, self.channel_wide = reason, channel_wide


def structured_offer(documents, channel, ref, amount, currency):
    states = set()
    for raw in documents:
        try:
            doc = json.loads(raw)
        except (ValueError, TypeError):
            continue
        nodes = (
            doc
            if isinstance(doc, list)
            else (
                [doc] + doc.get("@graph", [])
                if isinstance(doc, dict) and isinstance(doc.get("@graph", []), list)
                else []
            )
        )
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            sku = str(node.get("sku") or "")
            purl = listing_id(channel, node.get("url"))
            if (
                not (ref and (sku == ref or purl == ref))
                or (sku and sku.isdigit() and sku != ref)
                or (purl and purl != ref)
            ):
                continue
            offers = node.get("offers") or []
            for offer in offers if isinstance(offers, list) else [offers]:
                if (
                    not isinstance(offer, dict)
                    or offer.get("@type") not in ("Offer", None)
                    or offer.get("priceCurrency") != currency
                ):
                    continue
                try:
                    if Decimal(str(offer.get("price"))) != Decimal(str(amount)):
                        continue
                except (ValueError, InvalidOperation):
                    continue
                seller = offer.get("seller") or {}
                name = seller.get("name", "") if isinstance(seller, dict) else ""
                condition = str(offer.get("itemCondition") or node.get("itemCondition") or "").split("/")[-1]
                avail = str(offer.get("availability") or "").split("/")[-1]
                states.add((str(name).strip(), condition, avail))
    if len(states) != 1:
        return {}, "ambiguous_seller_or_offer" if states else ""
    seller, condition, availability = states.pop()
    allowed = {
        "Currys": {
            "currys",
            "currys plc",
            "currys group limited",
            "currys retail limited",
            "currys retail ltd",
        },
        "Elkjop": {"elkjøp", "elkjøp norge", "elkjøp norge as", "elkjop", "elkjop norge as"},
    }
    if seller and seller.casefold().rstrip(".") not in allowed[channel]:
        return {}, "third_party_seller"
    if condition and condition != "NewCondition":
        return {}, "non_new_offer"
    if availability and availability not in ("InStock", "LimitedAvailability"):
        return {}, "not_currently_in_stock"
    return {
        "Seller": seller,
        "Condition": "new" if condition else "",
        "Availability": "in_stock" if availability else "",
    }, ""
