"""单国回执的独立性、已完成前缀、错误隔离与脱敏。"""
import asyncio
import csv
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import amazon_offer_probe as probe
from amazon_offer_evidence import normalize
from amazon_offer_handoff import seal, verified_plan

DAY = "2026-01-02"
A, B, C = ("B00000000" + str(n) for n in (1,2,3))


def observation(asin,day=DAY):
    title="Televisor sintético 42 pulgadas"
    url=f"https://www.amazon.es/dp/{asin}"
    return dict(country="ES",asin=asin,url=url,final_url=url,observed_at=day+"T10:00:00Z",status=200,
                state="ok",dom_asin=asin,title=title,selected_size="42",delivery_verified=True,
                raw=dict(title=title,dom_asin=asin,selected_size="42",condition="Nuevo",buy=True,
                         form_asin=asin,form_currency="EUR",form_price="499,00 €",prices=["499,00 €"],
                         form_amount="499.00",seller="Tienda ficticia",summary="Información sobre el envío. TEST_PRIVATE",
                         cookie="TEST_PRIVATE",availability="En stock. TEST_PRIVATE"),
                headers={"Authorization":"TEST_PRIVATE"})


class CountryReceiptTests(unittest.TestCase):
    def setUp(self):
        d=TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.plan=self.root/'plan'
        self.raw=self.root/'raw'
        self.plan.mkdir()
        self.raw.mkdir()
        self.file=self.raw/'ES.jsonl'
        self.progress=self.raw/'ES.progress.json'
        self.targets([A,B,C])

    def targets(self, ids):
        (self.plan/'plan.json').write_text(json.dumps(dict(day=DAY,ready=True,counts={"ES":len(ids)},
                catalog_sha256={"ES":"a"*64},history_missing={"ES":["2026-01-01"]})))
        with (self.plan/'targets.csv').open('w',newline='') as stream:
            w=csv.writer(stream);w.writerow(['country','asin'])
            w.writerows([['ES',a] for a in ids])

    def checkpoint(self,finished=True,**changes):
        self.progress.write_text(json.dumps(dict(country="ES",day=DAY,finished=finished,**changes)))

    def run_seal(self,outcome='success'):
        return seal(self.plan,self.raw,self.root/'out','b'*40,'c'*40,'13','1','ES',outcome)

    def lines(self,*values):
        self.file.write_bytes(b''.join(json.dumps(v).encode('utf8')+b'\n' for v in values))

    def test_one_market_with_history_gap_and_low_price_coverage_passes(self):
        self.checkpoint()
        others=[observation(B), observation(C)]
        for r in others:r['raw']['buy']=False
        self.lines(observation(A),*others)
        result=self.run_seal()
        self.assertEqual(('complete',{"ES":3},{"ES":1}),(result['status'],result['verified'],result['priced']))
        self.assertEqual({"ES":["2026-01-01"]},result["history_missing"])
        output=self.root/'out'/'ES.jsonl';self.assertEqual({'manifest.json','ES.jsonl'},{p.name for p in output.parent.iterdir()})
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(),result['sha256']['ES'])
        self.assertNotIn('TEST_PRIVATE',output.read_text(encoding='utf8'))
        self.assertEqual(normalize(observation(A))['offers'],normalize(json.loads(output.read_bytes().splitlines()[0]))['offers'])

    def test_timeout_keeps_success_and_ignores_truncated_utf8_tail(self):
        self.checkpoint(finished=False,active=[B])
        self.lines(observation(A))
        with self.file.open('ab') as stream: stream.write(b'{"country":"ES","title":"\xc3')
        r=self.run_seal('cancelled')
        self.assertEqual(('partial',1,{'truncated_tail':1},[B]),(r['status'],r['verified']['ES'],r['issues'],r['unfinished_asins']))

    def test_cross_day_wrong_country_and_unknown_asin_cannot_export_prices(self):
        self.checkpoint();self.lines(observation(A),observation(B,'2026-01-03'),dict(observation(C),country='IT'),
                                    observation("B000000009"))
        r=self.run_seal()
        self.assertEqual(('partial',1), (r['status'],r['attempted']['ES']))
        self.assertEqual({'unplanned_record':2,'wrong_utc_day':1},r['issues'])

    def test_verified_main_survives_later_panel_interruption_only_on_same_day(self):
        self.lines(observation(A))
        self.checkpoint(finished=False,active=[B],stop=dict(reason='http_stop',asin=B,httpStatus=503,
                        observedAt=DAY+'T11:01:00Z'))
        folder=self.raw/'ES.main';folder.mkdir()
        (folder/(B+'.json')).write_text(json.dumps(observation(B)),encoding='utf8')
        (folder/(C+'.json')).write_text(json.dumps(observation(C,'2026-01-03')),encoding='utf8')
        r=self.run_seal('failure')
        self.assertEqual(('partial',1,2,1),(r['status'],r['restored_main'],r['priced']['ES'],r['issues']['invalid_main_checkpoint']))
        self.assertEqual(B,r['stop']['asin'])

    def test_unfinished_panel_with_only_one_target_never_claims_complete(self):
        self.targets([A]); self.checkpoint(finished=False,active=[A])
        folder=self.raw/'ES.main';folder.mkdir()
        (folder/(A+'.json')).write_text(json.dumps(observation(A)),encoding='utf8')
        r=self.run_seal('cancelled')
        self.assertEqual(('partial',1,1),(r['status'],r['restored_main'],r['priced']['ES']))

    def test_duplicate_asin_is_quarantined_without_discarding_a_different_asin(self):
        self.checkpoint();self.lines(observation(A),observation(B),observation(B))
        r=self.run_seal()
        self.assertEqual(('partial',{'duplicate_asin':1},{'ES':1}),(r['status'],r['issues'],r['priced']))

    def test_hard_stop_preserves_existing_rows_and_latest_legal_retry_time(self):
        stop=dict(reason='http_stop',asin=B,httpStatus=429,observedAt=DAY+'T10:05:00Z')
        self.checkpoint(finished=False,active=[B],stop=stop)
        (self.raw/'ES.limit.json').write_text(json.dumps(dict(status=429,scope='target_document',
                observedAt=DAY+'T10:05:00Z',notBefore='2026-01-04T10:05:00Z')))
        self.lines(observation(A),dict(observation(C),observed_at=DAY+'T10:06:00Z'))
        r=self.run_seal('failure')
        self.assertEqual((1,B,429,'2026-01-04T10:05:00Z'),(r['priced']['ES'],r['stop']['asin'],r['stop']['httpStatus'],r['notBefore']))
        self.assertEqual({'after_stop':1},r['issues'])

    def test_no_source_verification_fails_even_if_all_targets_return_an_error(self):
        self.checkpoint();self.lines(*[dict(observation(a),state='request_error') for a in [A,B,C]])
        r=self.run_seal()
        self.assertEqual(('failed',3,0),(r['status'],r['attempted']['ES'],r['priced']['ES']))

    def test_no_tasks_and_clean_completion_is_a_zero_work_receipt(self):
        self.targets([]);self.checkpoint()
        r=self.run_seal()
        self.assertEqual(('complete',0,0),(r['status'],r['attempted']['ES'],r['priced']['ES']))

    def test_underlying_probe_failure_cannot_be_labeled_complete(self):
        self.checkpoint();self.lines(*[observation(a) for a in [A,B,C]])
        r=self.run_seal('failure')
        self.assertEqual(('partial',3),(r['status'],r['priced']['ES']))

    def test_one_country_plan_checks_only_its_own_public_receipt_and_cooldown(self):
        meta=dict(rowCount=100,pricedRowCount=1,file='f',sha256='a'*64)
        with patch('amazon_offer_handoff.saved_evidence',return_value=({'es':meta},{})), \
                patch('amazon_offer_handoff.file_info',return_value=meta) as read, \
                patch('amazon_offer_handoff.generate',return_value={'ready':True,'counts':{'ES':1},'history_missing':{'ES':['2026-01-01']}}) as make:
            prev=self.root/'previous.json'
            limit=dict(status=429,observedAt=datetime.now(UTC).isoformat(),notBefore=(datetime.now(UTC)+timedelta(days=2)).isoformat())
            prev.write_text(json.dumps(dict(schema=2,country='IT',sourceLimit=limit)))
            self.assertTrue(verified_plan(self.root,date.fromisoformat(DAY),self.plan,'ES',[prev])['ready'])
            read.assert_called_once_with(self.root,'es',date.fromisoformat(DAY))
            make.assert_called_once()
            prev.write_text(json.dumps(dict(schema=2,country='ES',sourceLimit=limit)))
            with self.assertRaisesRegex(ValueError,'冷却'): verified_plan(self.root,date.fromisoformat(DAY),self.plan,'ES',[prev])


class ProbeCheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_second_listing_records_longest_hold_and_no_third_request(self):
        with TemporaryDirectory() as temp:
            folder=Path(temp)
            today=datetime.now(UTC).date().isoformat()
            args=SimpleNamespace(directory=folder,day=today,prior=[],parallel=1)
            ctx=MagicMock()
            pg=MagicMock()
            pg.close=AsyncMock()
            ctx.new_page=AsyncMock(return_value=pg)
            ctx.close=AsyncMock()
            browser=SimpleNamespace(new_context=AsyncMock(return_value=ctx))
            hooks={}
            ctx.on.side_effect=lambda event, callback: hooks.update({event:callback})
            calls=[]
            async def visit(page,market,asin):
                calls.append(asin)
                if asin==B:
                    req=SimpleNamespace(frame=SimpleNamespace(page=pg,parent_frame=None),resource_type="document",
                                        is_navigation_request=lambda:True)
                    for delay in ("5","180000"):
                        hooks["response"](SimpleNamespace(status=429,url=f"https://www.amazon.es/dp/{asin}?s=TEST_PRIVATE",
                            request=req,headers={"retry-after":delay,"private-header":"TEST_PRIVATE"}))
                    return dict(observation(asin,today),state="request_error")
                return observation(asin,today)
            with patch.object(probe.am,"set_amazon_market_location",AsyncMock(return_value=True)), \
                    patch.object(probe,"observe",side_effect=visit),patch.object(probe.asyncio,"sleep",AsyncMock()):
                with self.assertRaises(RuntimeError):
                    await probe.run_market(browser,probe.MARKETS["ES"],[A,B,C],args)
            self.assertEqual([A,B],calls)
            self.assertEqual([A],[json.loads(line)["asin"] for line in (folder/"ES.jsonl").read_text().splitlines()])
            progress=json.loads((folder/"ES.progress.json").read_bytes());limit=json.loads((folder/"ES.limit.json").read_bytes())
            self.assertEqual((B,429,"http_stop"),(progress["stop"]["asin"],progress["stop"]["httpStatus"],progress["stop"]["reason"]))
            self.assertEqual({"scope","status","observedAt","notBefore"},set(limit))
            self.assertGreaterEqual((datetime.fromisoformat(limit["notBefore"])-datetime.fromisoformat(limit["observedAt"])).total_seconds(),180000)
            self.assertNotIn("TEST_PRIVATE",str(limit)+str(progress))
            ctx.close.assert_awaited_once()
            with self.assertRaisesRegex(RuntimeError,"冷却"):
                await probe.run_market(browser,probe.MARKETS["ES"],[C],args)


if __name__=="__main__":
    unittest.main()
