"""把日价任务已实际读取的完整 Currys 类目留作独立证据，不接入发布流程。"""
import csv
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from catalog_scrape.currys_pagination import catalog_product_id
from weekly_catalog_gate import identity, validate


def verified_rows(report, observed_pages, items, page_size):
    from catalog_scrape.adapters.currys import _clean_price_gbp
    proof = report.get("completion_proof") or {}
    total = proof.get("trusted_total")
    if (not report.get("complete") or not report.get("end_observed") or not proof.get("complete")
            or report.get("had_access_denials") or report.get("rate_limited") or report.get("blocked")
            or not isinstance(total, int) or total <= 0):
        raise ValueError("目录未完整验收或本轮存在访问限制")
    starts = list(range(0, total, page_size))
    if (sorted(observed_pages) != starts or proof.get("last_start") != starts[-1]
            or proof.get("unique_product_ids") != total or len(items) != total):
        raise ValueError("留存页位、末页或原生商品号数量不符")
    by_id = {catalog_product_id({"href": item.url}): item for item in items}
    rows, evidence = [], []
    seen = set()
    for offset in starts:
        ledger = report["pages"][str(offset)]
        attempts = ledger["attempts"]
        last = attempts[-1]
        if any(event.get("blocked") or event.get("rate_limited")
               or event.get("initial_http_status") in (401, 403, 429)
               or any((event.get("connection_recovery") or {}).get(k)
                      for k in ("automatic_check", "human_controls", "hard_block", "rate_limited"))
               for event in attempts):
            raise ValueError("页面曾遇访问限制")
        observed, cards = observed_pages[offset]
        page = last.get("pagination_evidence") or {}
        expected = min(page_size, total - offset)
        if (not observed or not page.get("verified") or page.get("trusted_total") != total
                or page.get("current_page") != offset // page_size + 1 or ledger.get("missing")
                or last.get("http_status") != 200 or len(cards) != expected or last.get("card_count") != expected):
            raise ValueError("来源页位、原始观测时间或卡片数缺证")
        evidence.append({"start": offset, "count": len(cards), "observedAt": observed,
                         "pagination": page})
        for card in cards:
            ref = catalog_product_id(card)
            item = by_id.get(ref)
            title = (card.get("title") or "").strip()
            if (not ref or ref in seen or item is None or not title or not item.raw_text or not item.brand_raw
                    or urlsplit(item.url).path != urlsplit(card["href"]).path):
                raise ValueError("卡片身份、标题或地址无法唯一对应")
            price_text = (card.get("price") or "").strip()
            amount = _clean_price_gbp(price_text)
            if amount != item.price_local:
                raise ValueError("留存的源价格与目录行不符")
            seen.add(ref)
            rows.append({"brand_raw": item.brand_raw, "raw_text": item.raw_text, "url": item.url,
                         "size_hint_inch": item.size_hint_inch, "price_hint_eur": item.price_hint_eur,
                         "price_local": item.price_local, "price_eur": item.price_eur, "currency": item.currency,
                         "platform": "Currys", "country": "GB", "scraped_at": observed,
                         "fx_rate_date": item.extra.get("fx_rate_date", ""),
                         "currys_id": ref, "card_title": title, "card_price_text": price_text,
                         "page_start": offset})
    return rows, evidence


def save_snapshot(destination, report, observed_pages, items, page_size):
    from catalog_scrape.run_weekly import OUTPUT_COLUMNS

    rows, evidence = verified_rows(report, observed_pages, items, page_size)
    start = datetime.fromisoformat(report["started_at"])
    finish = datetime.fromisoformat(report["finished_at"])
    date = datetime.fromisoformat(rows[0]["scraped_at"]).astimezone(UTC).strftime("%Y%m%d")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        folder = Path(scratch) / "bundle"
        folder.mkdir()
        csv_path = folder / f"currys_gb_{date}.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=(*OUTPUT_COLUMNS, "currys_id", "card_title", "card_price_text", "page_start"))
            writer.writeheader()
            writer.writerows(rows)
        file = validate(csv_path, "currys_gb", start, finish)
        receipt = {**identity("currys_gb"), "schemaVersion": 1, "kind": "daily_catalog_observation",
                   "sourceWorkflow": "daily-monitor-currys.yml", "startedAt": start.isoformat(),
                   "finishedAt": finish.isoformat(), "file": file, "pages": evidence,
                   "completionProof": report["completion_proof"]}
        (folder / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        folder.rename(destination)
