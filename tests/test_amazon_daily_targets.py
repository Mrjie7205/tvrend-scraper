"""公开目录测试只使用合成商品号、虚构品牌与型号。"""
import csv
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import amazon_daily_targets as targets

DAY = date(2025, 2, 2)


def asin(index):
    return f"B{index:09d}"


def write_catalog(folder, country, day, entries, edit=None):
    filename = folder / f"amazon_{country.lower()}_{day:%Y%m%d}.csv"
    currency = "GBP" if country == "GB" else "EUR"
    rows = []
    for key, priced in entries:
        rows.append(dict(asin=key, platform="Amazon", country=country,
                         scraped_at=f"{day.isoformat()}T12:00:00Z", raw_text="Sample television",
                         url=f"https://www.{targets.host(country)}/dp/{key}",
                         currency=currency if priced else "", price_local="400" if priced else "",
                         price_eur="400" if priced else "", price_hint_eur="400" if priced else ""))
    if edit:
        edit(rows)
    with filename.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    return filename


class TestDailyTargets(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.catalog = self.root / "catalog"
        self.catalog.mkdir()
        self.entries = [(asin(i), i != 5) for i in range(100)]
        for country in ("DE","GB","IT","ES"):
            write_catalog(self.catalog, country, DAY, self.entries)

    def test_calendar_window_candidates_and_manifest(self):
        for lag, extra in ((6,601), (7,701)):
            past = [(asin(i),True) for i in range(100)] + [(asin(extra),True), (asin(800),False)]
            write_catalog(self.catalog, "ES", DAY-timedelta(days=lag), past)
        dest = self.root / "out"
        plan = targets.generate(self.catalog, DAY, dest)
        self.assertTrue(plan["ready"])
        self.assertEqual(DAY.isoformat(), plan["day"])
        self.assertEqual({"DE":1,"GB":1,"IT":1,"ES":2},plan["counts"])
        self.assertEqual(plan,json.loads((dest/"plan.json").read_bytes()))
        for code in plan["counts"]:
            src=self.catalog/f"amazon_{code.lower()}_{DAY:%Y%m%d}.csv"
            self.assertEqual(hashlib.sha256(src.read_bytes()).hexdigest(), plan["catalog_sha256"][code])
        with (dest/"targets.csv").open(encoding="utf-8-sig",newline="") as handle:
            due=[(r["asin"],r["reason"]) for r in csv.DictReader(handle) if r["country"]=="ES"]
        self.assertEqual({(asin(5),targets.LISTED),(asin(601),targets.RECENT)},set(due))
        self.assertEqual(5,len(plan["history_missing"]["ES"]))
        with self.assertRaises(FileExistsError):
            targets.generate(self.catalog,DAY,dest)

    def test_unready_market_never_leaves_partial_list(self):
        (self.catalog/f"amazon_de_{DAY:%Y%m%d}.csv").unlink()
        dest=self.root/"out"
        plan=targets.generate(self.catalog,DAY,dest)
        self.assertFalse(plan["ready"])
        self.assertIn("DE",plan["errors"])
        self.assertFalse((dest/"targets.csv").exists())
        independent=targets.generate(self.catalog,DAY,self.root/"es-only","ES")
        self.assertTrue(independent["ready"])
        self.assertEqual({"ES":1},independent["counts"])
        self.assertEqual(6,len(independent["history_missing"]["ES"]))

    def test_invalid_country_day_row_count_currency_or_identity_rejected(self):
        changes = {
            "duplicate": lambda rows: rows.__setitem__(0,dict(rows[1])),
            "short":lambda rows:rows.pop(),
            "wrong_day":lambda rows:rows[0].update(scraped_at="2025-02-01T12:00:00Z"),
            "market":lambda rows:rows[0].update(country="IT"),
            "currency":lambda rows:rows[0].update(currency="GBP"),
            "amount":lambda rows:rows[0].update(price_local="NaN"),
            "wrong_sku":lambda rows:rows[0].update(asin=asin(999)),
            "untrusted_host":lambda rows:rows[0].update(url=f"https://www.amazon.es.invalid/dp/{asin(0)}"),
            "nonstandard_port":lambda rows:rows[0].update(url=f"https://www.amazon.es:1234/dp/{asin(0)}"),
        }
        for label,edit in changes.items():
            with self.subTest(label=label):
                write_catalog(self.catalog,"ES",DAY,self.entries,edit)
                plan=targets.generate(self.catalog,DAY,self.root/label)
                self.assertFalse(plan["ready"])
                self.assertIn("ES",plan["errors"])
                self.assertFalse((self.root/label/"targets.csv").exists())
        write_catalog(self.catalog,"ES",DAY,[(a,False) for a,_ in self.entries])
        self.assertIn("ES", targets.generate(self.catalog,DAY,self.root/"blank")["errors"])

    def test_matching_groups_stay_country_brand_and_model_specific(self):
        mapping=self.root/"mapping"
        mapping.mkdir()
        fields=["country","brand","model","platform","url","active"]
        with (mapping/"channel_links.csv").open("w",encoding="utf-8",newline="") as handle:
            writer=csv.DictWriter(handle,fieldnames=fields); writer.writeheader()
            for index,brand,model,active,country in [
                (5,"Ejemplo","55Q","true","ES"),(401,"Ejemplo","55Q","true","ES"),
                (402,"Ejemplo","55Q","false","ES"),(403,"Otra","55Q","true","ES"),
                (404,"Ejemplo","65Q","true","ES"),(405,"Ejemplo","55Q","true","IT")]:
                writer.writerow(dict(country=country,brand=brand,model=model,active=active,platform="Amazon",
                                     url=f"https://www.{targets.host(country)}/dp/{asin(index)}"))
        dest=self.root/"out"
        targets.generate(self.catalog,DAY,dest)
        with (dest/"targets.csv").open(encoding="utf-8-sig",newline="") as handle:
            actual=[r for r in csv.DictReader(handle) if r["country"]=="ES"]
        self.assertEqual([(asin(5),"1","catalog"),(asin(401),"3","mapped_alternative")],
                         [(r["asin"],r["rank"],r["source_role"]) for r in actual])

    def test_priced_sibling_never_erases_an_evidenced_candidate(self):
        day={asin(1):False, asin(2):True}
        history={asin(1):10,asin(3):9,asin(2):11}
        groups=[{asin(1), asin(2), asin(3), asin(4)}]
        found={r["asin"]:r for r in targets.market_targets("ES",day,history,groups)}
        self.assertEqual({asin(1),asin(3),asin(4)},set(found))
        self.assertEqual(targets.LISTED,found[asin(1)]["reason"])
        self.assertEqual(targets.RECENT,found[asin(3)]["reason"])
        self.assertGreater(found[asin(4)]["rank"],found[asin(1)]["rank"])

    def test_strict_iso_date(self):
        self.assertEqual(DAY,targets.iso_day("2025-02-02"))
        for value in ("20250202","2025-W05-7","2025-02-30"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                targets.iso_day(value)


if __name__ == "__main__":
    unittest.main()
