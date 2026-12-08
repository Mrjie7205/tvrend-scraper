"""用虚构标识、隔离证书与固定响应核实公库交接，不访问来源站。"""
from datetime import date
from decimal import Decimal
from email.message import Message
import gzip
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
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
