from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import currys_redirect_watch as watch
from monitor_prices.retail_identity import listing_id


def test_seven_proved_redirects_and_three_absent_catalogs_are_both_required(tmp_path, monkeypatch):
    old = "https://www.currys.co.uk/products/tcl-55c7k-10212345.html"
    m = {"brand": "TCL", "model": "55C7K", "url": old}
    f = tmp_path / "catalog.csv"
    f.write_bytes(b"stand-in")
    monkeypatch.setattr(watch, "catalogs", lambda root: [(f, set(), []) for _ in range(3)])
    source = [
        {
            "id": str(n),
            "states": {old: "redirect_unverified"},
            "date": "2026-12-16",
            "categoryRedirects": [old],
        }
        for n in range(7)
    ]
    p = watch.build(tmp_path, source, {old: m})
    assert list(p["watch"]) == [old] and len(p["watch"][old]["proofRuns"]) == 7
    due = date.fromisoformat(p["watch"][old]["nextProbe"])
    assert 1 <= (due - date(2026, 12, 16)).days <= 7
    assert watch.next_day(due, "10212345") == date.fromordinal(due.toordinal() + 7).isoformat()
    source[-1]["categoryRedirects"] = []
    assert not watch.build(tmp_path, source, {old: m})["watch"]
    source[0]["states"][old] = "deferred: recurring_category_redirect"
    assert watch.build(tmp_path, source, {old: m}, p)["watch"] == p["watch"]
    source[0]["states"][old] = "success"
    assert not watch.build(tmp_path, source, {old: m}, p)["watch"]
    source[0]["states"][old] = "deferred: recurring_category_redirect"
    monkeypatch.setattr(
        watch, "catalogs", lambda root: [(f, {listing_id("Currys", old)}, []) for _ in range(3)]
    )
    assert not watch.build(tmp_path, source, {old: m}, p)["watch"]


def test_new_listing_with_same_exact_sales_code_releases_watch_not_nearby_code(tmp_path):
    old = {"brand": "LG", "url": "https://www.currys.co.uk/products/lg-oled55c64la-10212345.html"}
    new = {
        "brand_raw": "LG",
        "url": "https://www.currys.co.uk/products/lg-oled55c64la-10312345.html",
        "raw_text": "LG OLED55C64LA",
    }
    assert watch.present(old, [(tmp_path, set(), [new])])
    assert not watch.present(old, [(tmp_path, set(), [{**new, "raw_text": "LG OLED55C66LB"}])])
