"""从公开市场目录生成当天需复核的商品链接。输入和输出均不包含内部型号库。"""
import argparse
import csv
import hashlib
import io
import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from amazon_artifact_gate import COUNTRIES, inspect_csv, is_priced_row

FIELDS = ("country", "asin", "url", "rank", "reason", "source_role")
LISTED = "listed_without_price"
RECENT = "recent_price_missing"


def host(country):
    return "amazon." + ("co.uk" if country == "GB" else country.lower())


def listing_id(url, country):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in (host(country), "www." + host(country)):
        return None
    match = re.fullmatch(r"/(?:[^/]+/)?(?:dp|gp/product)/([A-Z0-9]{10})(?:/[^?#]*)?", parsed.path)
    return match[1] if match else None


def load_catalog(path, country, observed_day):
    start = datetime.combine(observed_day, time.min, tzinfo=UTC)
    end = datetime.combine(observed_day, time.max, tzinfo=UTC)
    metadata = inspect_csv(path, country.lower(), start.isoformat(), end.isoformat(), check_identity=True)
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != metadata["sha256"]:
        raise ValueError("目录在校验期间发生变化")
    prices = {}
    currency = "GBP" if country == "GB" else "EUR"
    for row in csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True):
        if None in row or None in row.values():
            raise ValueError("商品行与表头列数不符")
        if listing_id(row["url"], country) != row["asin"]:
            raise ValueError("商品号与本站合法商品链接不一致")
        prices[row["asin"]] = is_priced_row(row, currency)
    if not metadata["pricedRowCount"]:
        raise ValueError("目录没有有效本币报价")
    return prices, metadata["sha256"]


def mapped_groups(path):
    groups = defaultdict(set)
    if not path.exists():
        return groups
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not {"country", "brand", "model", "platform", "url", "active"} <= set(reader.fieldnames or ()):
            raise ValueError("公共链接表缺少必要字段")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError("公共链接行与表头列数不符")
            c = row["country"].strip().upper()
            if (row["platform"].strip().casefold() != "amazon" or c.lower() not in COUNTRIES
                    or row["active"].strip().casefold() not in ("true", "1", "yes")):
                continue
            brand, model = (row[k].strip().casefold() for k in ("brand", "model"))
            asin = listing_id(row["url"], c)
            if brand and model and asin:
                groups[c, brand, model].add(asin)
    return groups


def market_targets(country, day_prices, prior_positive, groups):
    # 同一 ASIN 今日有价就无需二次访问。其他 ASIN 即使被映射到同一型号也不因此丢弃。
    reasons = {a: LISTED for a, priced in day_prices.items() if not priced}
    reasons.update({a: RECENT for a in prior_positive if a not in day_prices})
    seed = set(reasons)
    ranks = {a: 2 for a in seed}
    for group in groups:
        supported = group & seed
        if not supported:
            continue
        # 有多个直接入口时优先选最近见过正价的链接，最后按 ASIN 保证顺序可复现。
        first = min(supported, key=lambda a: (-prior_positive.get(a, 0), a))
        if not any(day_prices.get(a) for a in group):
            ranks[first] = 1
        for a in group - seed:
            if day_prices.get(a):
                continue
            alias_reason = reasons[first]
            if a not in reasons or alias_reason == RECENT:
                reasons[a] = alias_reason
            ranks[a] = 3
    targets = [dict(country=country, asin=a, url=f"https://www.{host(country)}/dp/{a}",
                    rank=ranks[a], reason=reason, source_role="catalog" if a in seed else "mapped_alternative")
               for a, reason in reasons.items()]
    return sorted(targets, key=lambda r: (r["rank"], r["reason"] != RECENT, r["asin"]))


def generate(catalog, day, destination, country=None):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"请使用新的输出目录：{destination}")
    markets = COUNTRIES if country is None else (country.lower(),)
    if any(c not in COUNTRIES for c in markets):
        raise ValueError("未知市场")
    counts = {c.upper(): 0 for c in markets}
    plan = dict(day=day.isoformat(), ready=False, catalog_sha256={}, counts=counts, history_missing={}, errors={})
    mapping = catalog.parent / "mapping" / "channel_links.csv"
    plan["using_public_mapping"] = mapping.is_file()
    try:
        groups = mapped_groups(mapping)
    except (OSError, csv.Error, ValueError) as exc:
        groups = {}
        plan["errors"]["mapping"] = f"{type(exc).__name__}：公共链接表无法校验"
    targets = []
    for lowercase in markets:
        c = lowercase.upper()
        try:
            current_path = catalog / f"amazon_{lowercase}_{day:%Y%m%d}.csv"
            current, digest = load_catalog(current_path, c, day)
            plan["catalog_sha256"][c] = digest
            recent = {}
            missing = []
            for lag in range(6, 0, -1):
                prior = day - timedelta(days=lag)
                path = catalog / f"amazon_{lowercase}_{prior:%Y%m%d}.csv"
                if not path.exists():
                    missing.append(prior.isoformat())
                    continue
                previous, _ = load_catalog(path, c, prior)
                recent.update({a: prior.toordinal() for a, priced in previous.items() if priced})
            plan["history_missing"][c] = missing
            current_groups = [asins for (country, _, _), asins in groups.items() if country == c]
            rows = market_targets(c, current, recent, current_groups)
            counts[c] = len(rows)
            targets.extend(rows)
        except OSError as exc:
            name = Path(exc.filename).name if exc.filename else ""
            plan["errors"][c] = f"{type(exc).__name__}: {name}"
        except (ValueError, csv.Error) as exc:
            plan["errors"][c] = f"{type(exc).__name__}: {exc}"
    plan["ready"] = not plan["errors"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "out"
        stage.mkdir()
        if plan["ready"]:
            with (stage/"targets.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(targets)
        (stage/"plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2)+"\n", encoding="utf8")
        stage.rename(destination)
    return plan


def iso_day(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("日期必须使用 YYYY-MM-DD")
    return parsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--date", type=iso_day, required=True)
    parser.add_argument("--country", choices=[c.upper() for c in COUNTRIES])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = generate(args.catalog, args.date, args.out, args.country)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ready"] else 1)
