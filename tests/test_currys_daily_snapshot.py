"""日价目录证据只接受同批完整且可归属的明细。"""
from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from catalog_scrape.adapters.currys import CurrysCatalogAdapter
from catalog_scrape.currys_daily_snapshot import save_snapshot


@pytest.mark.parametrize("fault", ["missing_page", "repeated_id", "price_conflict", "no_card_time",
                                   "access_challenge", "prior_403", "wrong_day", "incomplete", "no_title"])
def test_invalid_snapshot_never_leaves_an_accepted_file(tmp_path, fault):
    times = ["2026-12-28T09:01:00+00:00", "2026-12-28T09:02:00+00:00"]
    observations, all_cards, pages = {}, {}, {}
    for offset in range(2):
        slug = f"lg-tv-{10280000+offset}"
        card = dict(href=f"/products/{slug}.html", slug=slug, title="LG 55 inch television", price="£500")
        all_cards[slug] = card
        observations[offset] = (times[offset], [deepcopy(card)])
        event = dict(http_status=200, initial_http_status=200, card_count=1,
                     pagination_evidence=dict(verified=True, trusted_total=2, current_page=offset+1))
        pages[str(offset)] = dict(attempts=[event], missing=False)
    report = dict(complete=True, end_observed=True, pages=pages, started_at="2026-12-28T09:00:00+00:00",
                  finished_at="2026-12-28T09:03:00+00:00",
                  completion_proof=dict(complete=True, trusted_total=2, unique_product_ids=2, last_start=1))
    if fault == "missing_page":
        del observations[1]
    elif fault == "repeated_id":
        observations[1] = observations[0]
    elif fault == "price_conflict":
        observations[1][1][0]["price"] = "£700"
    elif fault == "no_card_time":
        observations[1] = (None, observations[1][1])
    elif fault == "access_challenge":
        pages["1"]["attempts"][0]["connection_recovery"] = {"automatic_check": True}
    elif fault == "prior_403":
        pages["0"]["attempts"][0]["initial_http_status"] = 403
    elif fault == "wrong_day":
        observations[1] = ("2026-12-27T09:00:00+00:00", observations[1][1])
    elif fault == "no_title":
        observations[1][1][0]["title"] = ""
    else:
        report["complete"] = False
    output = tmp_path / "observed"
    with pytest.raises(ValueError):
        save_snapshot(output, report, observations, CurrysCatalogAdapter()._build_items(all_cards), 1)
    assert not output.exists()
