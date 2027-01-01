"""跨日、重复、缺国与受限响应不能产生完整交接回执。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from amazon_offer_handoff import COUNTRIES, seal


class ReceiptTests(unittest.TestCase):
    def prepare(self, root):
        plan, raw = root/'plan', root/'raw'
        plan.mkdir()
        raw.mkdir()
        (plan/'plan.json').write_text(json.dumps({
            'ready': True, 'day': '2026-12-29', 'counts': dict.fromkeys(COUNTRIES, 1),
            'catalog_sha256': dict.fromkeys(COUNTRIES, 'c'*64),
            'history_missing': dict.fromkeys(COUNTRIES, [])}), encoding='utf-8')
        with (plan/'targets.csv').open('w', newline='', encoding='utf-8') as stream:
            w = csv.writer(stream)
            w.writerow(['country','asin'])
            for c in COUNTRIES:
                w.writerow([c,'B000000001'])
                (raw/f'{c}.jsonl').write_text(json.dumps(dict(
                    country=c, asin='B000000001', dom_asin='B000000001', status=200,
                    delivery_verified=True, observed_at='2026-12-29T08:00:00+00:00',
                    market_postcode='TEST', state='ok'))+'\n', encoding='utf-8')
        return plan, raw, root/'sealed', 'a'*40, 'b'*40, '1234', '1'

    def test_sealed_input(self):
        with TemporaryDirectory() as wd:
            args = self.prepare(Path(wd))
            r = seal(*args)
            self.assertEqual(set(r['sha256']),set(COUNTRIES))
            self.assertNotIn('TEST',(args[2]/'DE.jsonl').read_text())

    def test_incomplete_or_inconsistent_data_has_no_manifest(self):
        for change in ['empty','duplicate','date','asin','country','postcode','blocked']:
            with self.subTest(change=change), TemporaryDirectory() as wd:
                args = self.prepare(Path(wd))
                path = args[1]/'DE.jsonl'
                data = path.read_text()
                patch = {'date': {'observed_at':'2026-12-28T22:45:10Z'}, 'asin':{'dom_asin':'B000000003'},
                         'country':{'country':'ES'}, 'postcode':{'delivery_verified':False},
                         'blocked':{'state':'http_stop'}}.get(change,{})
                path.write_text('' if change=='empty' else data*2 if change=='duplicate'
                                else json.dumps({**json.loads(data), **patch}))
                with self.assertRaises(ValueError):
                    seal(*args)
                self.assertFalse((args[2]/'manifest.json').exists())
