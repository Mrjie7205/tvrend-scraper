"""核验 Boulanger 主商品的身份及报价证据。未知状态进入待核。"""
from __future__ import annotations

import math
import re
import unicodedata
from urllib.parse import urlsplit


def _path(url):
    try:
        parsed = urlsplit(url or "")
        if (parsed.scheme == "https" and parsed.hostname in {"boulanger.com", "www.boulanger.com"}
                and parsed.username is None and parsed.password is None and parsed.port in {None, 443}):
            return parsed.path
    except ValueError:
        pass
    return ""


def product_ref(url):
    match = re.fullmatch(r"/ref/([0-9]+)/?", _path(url), re.I)
    return match.group(1) if match else ""


def is_tv_facet(url):
    path = _path(url)
    return path == "/c/televiseur" or path.startswith("/c/televiseur/")


def _fold(value):
    return unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().upper()


def _compact(value):
    return re.sub(r"[^A-Z0-9]", "", _fold(value))


def _retail_codes(brand, title):
    title = _fold(title)
    if brand == "SONY":
        bravia = re.findall(r"\b(\d{2,3})\s*BRAVIA\s*(\d+)(?:\s*(III|II|IV)\b)?", title)
        for size, family, generation in bravia:
            yield size + "BRAVIA" + family + generation
        if bravia:
            return
    for code in re.findall(r"\b(?:OLED|TMR|MRN|MRE|TQ|TU|QE|UE|XR|KD|KE)?\s*-?(\d{2,3}[A-Z][A-Z0-9]*(?:[ -]+(?:PRO|MAX|PLUS)\b)?)", title):
        yield _compact(code)


def _known_variant(brand, model, code):
    # 仅在相同货号已发布的商品标题中也能找到该渠道码时才使用这些地区命名规则。
    if brand == "SAMSUNG":
        code = re.sub(r"(?:AU|AT|DU)?XXC$", "", code)
        if code == model:
            return True
    if code.startswith(model) and re.fullmatch(r"[A-Z0-9]{1,4}", code[len(model):]):
        suffix = code[len(model):]
        if suffix in {"II", "III", "IV", "PRO", "PLUS", "MAX"} or "BRAVIA" in model:
            return False
        if brand == "SAMSUNG":
            return bool(re.fullmatch(r"(?:[0-9](?:[A-Z])?|[A-Z]XX[A-Z]|A)", suffix))
        if brand == "LG":
            return bool(re.fullmatch(r"[1-9][A-Z]{1,3}", suffix))
    patterns = {
        "SAMSUNG": (r"(\d{2,3}S9)[0-5]([A-Z])", r"(\d{2,3}QN[789])[0-4]([A-Z])",
                    r"(\d{2,3}M7)[024]([A-Z])", r"(\d{2,3}U80)(?:90|05)([A-Z])",
                    r"(\d{2,3}U700)[05]([A-Z])", r"(\d{2,3}F600)[05]"),
        "LG": (r"(\d{2,3}QNED8)[567]([A-Z])", r"(\d{2,3}QNED9)[03]([A-Z])",
               r"(\d{2,3}QNED7)[01]([A-Z])", r"(\d{2,3}QNED8)[04]([A-Z])"),
        "TCL": (r"(\d{2,3}[CPST]\d)9?([A-Z](?:PRO)?)",),
        "HISENSE": (r"(\d{2,3}[AEU]\d)9?([A-Z](?:PRO)?)",),
    }
    for pattern in patterns.get(brand, ()):
        left, right = re.fullmatch(pattern, model), re.fullmatch(pattern, code)
        if left and right and left.groups() == right.groups():
            return True
    return False


def matches_product(sku, title):
    brand = _fold(sku["brand"])
    if not re.search(r"\b" + re.escape(brand) + r"\b", _fold(title)):
        return False
    model = _compact(sku.get("model") or sku["product_name"])
    retail = set(_retail_codes(brand, sku.get("retail_sku") or ""))
    codes = set(_retail_codes(brand, title))
    # 渠道登记有时只提供不带 PRO/MAX 的裸码，不能覆盖商品实际版本。
    editions = ("PRO", "PLUS", "MAX")
    codes = {c for c in codes if all(c.endswith(e) == model.endswith(e) for e in editions)}
    if not codes:
        return False
    sizes = re.findall(r"\b(\d{2,3})\s*(?:[\"″]|POUCES?\b)", _fold(title))
    size = re.match(r"\d{2,3}", model)
    if size and sizes and set(sizes) != {size.group()}:
        return False
    if size:
        codes = {code for code in codes if re.match(r"\d{2,3}", code).group() == size.group()}
    if "BRAVIA" in model:
        # 明确的代际属于型号本身，禁止从 BRAVIA 8 II 回退到 BRAVIA 8。
        return model in codes
    if model in codes or retail & codes:
        return True
    reference = set(_retail_codes(brand, sku.get("reference_title", "")))
    return any(_known_variant(brand, model, code) for code in codes & reference)


def offer_issue(title, condition, availability):
    folded = _fold(title)
    if re.search(r"\b(?:RECONDITIONNE\w*|OCCASION|SECONDE VIE|EXPOSITION)\b", folded):
        return "non_new_offer"
    if re.search(r"\b(?:EPUISE\w*|INDISPONIBLE\w*|RUPTURE DE STOCK)\b", folded):
        return "unavailable_offer"
    if condition != "new":
        return "non_new_offer" if condition else "unknown_condition"
    if availability != "in_stock":
        return "unavailable_offer" if availability else "unknown_availability"
    return ""


def verified_offer(sku, title, price, source, observed_url, condition, availability, seller=""):
    ref = product_ref(sku["url"])
    if not ref or (source == "product_page" and product_ref(observed_url) != ref):
        return None, "wrong_landing_page"
    if source == "batch_catalog" and not is_tv_facet(observed_url):
        return None, "wrong_catalog_page"
    if not matches_product(sku, title):
        return None, "product_identity_mismatch"
    issue = offer_issue(title, condition, availability)
    if issue:
        return None, issue
    seller = str(seller or "").strip()
    if not seller:
        return None, "unknown_seller"
    try:
        amount = float(price)
    except (TypeError, ValueError):
        return None, "price_not_found"
    if not math.isfinite(amount) or amount <= 0:
        return None, "price_not_found"
    return {
        "Price": amount, "Currency": "EUR", "Page Title": title, "Source URL": sku["url"],
        "Final URL": observed_url, "Source Ref": ref, "Observation Source": source,
        "Seller": seller, "Condition": condition, "Availability": availability,
    }, ""
