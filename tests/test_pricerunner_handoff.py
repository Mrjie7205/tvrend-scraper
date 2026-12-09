"""用虚构标识、隔离证书与固定响应核实公库交接，不访问来源站。"""
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from email.message import Message
import gzip
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import pricerunner_handoff as h


BEGIN = date(2026,7,2)


def raw(pid="101", mid="202"):
    return {"productId": int(pid), "currencyCode":"GBP",
            "merchants":[{"id":int(mid),"name":"Example shop","metadata":{"flag":True}},{"id":199}],
            "history":[{"offerId":"original","price":Decimal("123.40"),"timestamp":"2026-07-01T23:01:00Z","merchantId":int(mid)},
                       {"price":25,"timestamp":"2026-06-30T23:01:00Z","merchantId":int(mid)}],"extra":"source field"}


def http_error(code):
    header = Message();header["Retry-After"]="120"
    return HTTPError("https://example.invalid/secret",code,"example",header,io.BytesIO(b""))


class Response(io.BytesIO):
    def __init__(self, body):
        super().__init__(h.numeric_json(body).encode())
        self.headers=Message();self.headers["Content-Type"]="application/json"


def test_raw_responses_replay_market_identity_decimal_and_london_day():
    body=h.trimmed_response(raw(),"101","202",BEGIN,BEGIN)
    assert body["history"]==raw()["history"][:1]
    assert body["merchants"]==raw()["merchants"] and body["extra"]=="source field"
    encoded=h.numeric_json(body)
    assert '"price":123.40' in encoded and json.loads(encoded,parse_float=Decimal)==body
    with pytest.raises(h.CaptureError):
        h.trimmed_response(raw(),"101","199",BEGIN,BEGIN)
    with pytest.raises(h.CaptureError):
        h.trimmed_response({**raw(),"currencyCode":"EUR"},"101","202",BEGIN,BEGIN)


def test_date_range_and_strict_secret_schema():
    assert h.registry('{"products":["11"],"merchants":["22"]}')==(["11"],["22"])
    assert h.window("","",BEGIN)==(date(2026,6,30),BEGIN)
    assert h.window("2026-06-25","2026-07-01",BEGIN)==(date(2026,6,25),date(2026,7,1))
    with pytest.raises(h.CaptureError):
        h.window("2026-07-02","2026-07-03",BEGIN)
    for data in ['{"products":[],"merchants":["2"]}','{"products":[1],"merchants":["2"]}',
                 '{"products":["11","11"],"merchants":["2"]}','{"products":["$1"],"merchants":["2"]}']:
        with pytest.raises(h.CaptureError):
            h.registry(data)


def test_statuses_counts_and_stop(monkeypatch):
    c=h.Client(BEGIN,BEGIN)
    waits=[]
    monkeypatch.setattr(c.gate,"defer",waits.append)
    monkeypatch.setattr(c.gate,"slot",lambda:None)
    seq=[http_error(429),Response(raw()),http_error(410),http_error(404),http_error(403)]
    def reply(*args,**kwargs):
        v=seq.pop(0)
        if isinstance(v,Exception):raise v
        return v
    monkeypatch.setattr(c,"open",reply)
    assert c.fetch(("101","202"))["attempts"]==2 and waits==[120]
    assert c.fetch(("101","202"))==dict(product_id="101",merchant_id="202",status=410,attempts=1,body=None)
    assert c.fetch(("101",""))["status"]==404
    with pytest.raises(h.CaptureError,match="403"):
        c.fetch(("101","202"))
    assert c.gate.stopped


def test_three_attempts_then_refusal(monkeypatch):
    c=h.Client(BEGIN,BEGIN);waits=[]
    monkeypatch.setattr(c.gate,"slot",lambda:None)
    monkeypatch.setattr(c.gate,"defer",waits.append)
    def limited(*a,**kw): raise http_error(429)
    monkeypatch.setattr(c,"open",limited)
    with pytest.raises(h.CaptureError,match="429"):
        c.fetch(("101","202"))
    assert waits==[120,120] and c.gate.stopped


def test_first_fatal_reason_reaches_all_waiters_without_any_more_requests(monkeypatch):
    client = h.Client(BEGIN, BEGIN)
    in_request = threading.Event()
    both_waiting = threading.Event()
    waiters = set()
    wait = client.gate.condition.wait

    def observe_wait(timeout=None):
        waiters.add(threading.get_ident())  # RateGate 已持有 condition 锁
        if len(waiters) == 2:
            both_waiting.set()
        return wait(timeout)

    def forbidden(*args, **kwargs):
        in_request.set()
        assert both_waiting.wait(5)
        raise http_error(403)

    monkeypatch.setattr(client.gate.condition, "wait", observe_wait)
    monkeypatch.setattr(client, "open", forbidden)
    with ThreadPoolExecutor(max_workers=3) as pool:
        source = pool.submit(client.fetch, ("101", "202"))
        assert in_request.wait(5)
        client.gate.defer(60)
        queued = [pool.submit(client.fetch, ("103", "204")) for _ in range(2)]
        # 先读等待者，复现旧版 pool.map 盖住真正错误的顺序。
        for future in [*queued, source]:
            with pytest.raises(h.CaptureError) as error:
                future.result(timeout=5)
            assert str(error.value) == "PriceRunner HTTP 403，未发布部分批次"
    assert client.gate.requests == 1
    assert client.gate.stop("PriceRunner 网络请求未完成") == "PriceRunner HTTP 403，未发布部分批次"


def test_short_read_retries_then_retains_the_complete_original_response(monkeypatch):
    client = h.Client(BEGIN, BEGIN)
    class Broken(Response):
        def read(self, *args):
            raise IncompleteRead(b"private-partial-content", 12345)
    replies = iter([Broken(raw()), Broken(raw()), Response(raw())])
    calls, delays = [], []
    monkeypatch.setattr(client.gate, "slot", lambda: calls.append(1))
    monkeypatch.setattr(client, "open", lambda *a, **kw: next(replies))
    monkeypatch.setattr(h.time, "sleep", delays.append)
    row = client.fetch(("101", "202"))
    assert len(calls) == row["attempts"] == 3 and delays == [2, 4]
    assert row["body"] == h.trimmed_response(raw(), "101", "202", BEGIN, BEGIN)
    assert not client.gate.stopped


@pytest.mark.parametrize(("issue", "reason", "expected_attempts"), [
    ("short_read", "PriceRunner 响应读取中断，已用完重试", 3),
    ("network", "PriceRunner 网络请求未完成", 3),
    ("json", "PriceRunner 响应 JSON 格式无效", 1),
    ("timestamp", "PriceRunner 响应字段格式校验失败", 1),
    ("wrong_merchant", "逐店响应身份不符", 1),
    ("unknown", "PriceRunner 响应处理失败", 1),
])
def test_failure_categories_do_not_reveal_input_or_exception_details(monkeypatch, issue, reason, expected_attempts):
    client = h.Client(BEGIN, BEGIN)
    marker = "https://private.invalid/credential-12345"
    calls, delays = [], []
    def reply(*args, **kwargs):
        calls.append(1)
        if issue == "short_read":
            raise IncompleteRead(marker.encode(), 12345)
        if issue == "network":
            raise h.URLError(marker)
        if issue == "unknown":
            raise RuntimeError(marker)
        if issue == "json":
            stream = Response(raw())
            stream.seek(0); stream.truncate(); stream.write(marker.encode()); stream.seek(0)
            return stream
        value = raw()
        value["history"][0]["timestamp" if issue == "timestamp" else "merchantId"] = marker
        return Response(value)
    monkeypatch.setattr(client.gate, "slot", lambda: None)
    monkeypatch.setattr(client, "open", reply)
    monkeypatch.setattr(h.time, "sleep", delays.append)
    with pytest.raises(h.CaptureError) as error:
        client.fetch(("101", "202"))
    assert str(error.value) == client.gate.failure_reason == reason
    assert error.value.__context__ is None
    assert len(calls) == expected_attempts
    assert delays == ([2, 4] if expected_attempts == 3 else [])


def test_payload_captures_discovery_missing_and_known_merchant_only(tmp_path):
    c=h.Client(BEGIN,BEGIN)
    def response(pair):
        c.gate.requests+=1
        pid,mid=pair
        status=404 if pid=="102" else 200
        body=h.trimmed_response(raw(),pid,mid,BEGIN,BEGIN) if status==200 else None
        return dict(product_id=pid,merchant_id=mid,status=status,attempts=1,body=body)
    c.fetch=response
    f=tmp_path/"proof.gz"
    h.capture(f,c,["101","102"],["202"],BEGIN,BEGIN,"100","1")
    data=json.loads(gzip.decompress(f.read_bytes()),parse_float=Decimal)
    assert data["schema"]==1 and data["request_count"]==3
    assert [(r["product_id"],r["merchant_id"],r["status"]) for r in data["responses"]]==[
        ("101","",200),("102","",404),("101","202",200)]
    assert data["responses"][0]["body"]["merchants"][1]["id"]==199
    assert data["responses"][-1]["body"]["history"][0]["price"]==Decimal("123.40")


@pytest.mark.skipif(not shutil.which("openssl"),reason="需要 OpenSSL CMS")
def test_authenticated_cms_round_trip_and_wrong_key(tmp_path):
    def generate(name):
        key,cert=tmp_path/(name+".key"),tmp_path/(name+".pem")
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-keyout",str(key),"-out",str(cert),
                        "-nodes","-days","1","-subj","/CN=test.invalid"],check=True,capture_output=True)
        return key,cert
    key,cert=generate("one");other_key,other_cert=generate("two")
    plain=tmp_path/"proof";plain.write_bytes(gzip.compress(b'{"fictional":123.40}'))
    sealed=tmp_path/"proof.cms";h.encrypt(plain,cert,sealed)
    def decrypt(key,cert):
        return subprocess.run(["openssl","cms","-decrypt","-binary","-inform","DER","-in",str(sealed),
                               "-recip",str(cert),"-inkey",str(key)],capture_output=True)
    assert decrypt(key,cert).stdout==plain.read_bytes() and decrypt(other_key,other_cert).returncode!=0
    content=sealed.read_bytes()
    sealed.write_bytes(content[:-1]+bytes([content[-1]^1]))
    assert decrypt(key,cert).returncode!=0
