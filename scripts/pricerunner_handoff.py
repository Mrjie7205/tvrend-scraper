"""采集英国 PriceRunner 公开日价。目标和原始响应仅在临时工作区中处理。"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from email.utils import parsedate_to_datetime
import gzip
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

ENDPOINT = "https://www.pricerunner.com/uk/api/product-information-edge-rest/public/pricehistory/product"
LONDON = ZoneInfo("Europe/London")
SOURCE = "pricerunner_uk_history"
REJECTED_HISTORY = "rejectedPriceHistory"


class CaptureError(Exception):
    """仅含可公开的故障类别。"""


def registry(raw):
    obj = json.loads(raw)
    if not isinstance(obj, dict) or set(obj) != {"products", "merchants"}:
        raise CaptureError("目标清单结构无效")
    for values in obj.values():
        if (not isinstance(values, list) or not values or
                any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+", v) for v in values) or
                len(set(values)) != len(values)):
            raise CaptureError("目标清单包含无效或重复标识")
    return sorted(obj["products"]), sorted(obj["merchants"])


def window(start, through, today):
    def parse(text):
        parsed = date.fromisoformat(text)
        if parsed.isoformat() != text:
            raise CaptureError("日期须为 YYYY-MM-DD")
        return parsed
    end = parse(through) if through else today
    begin = parse(start) if start else end - timedelta(days=2)
    if begin > end or end > today:
        raise CaptureError("英国日期范围无效")
    return begin, end


def numeric_json(obj):
    # 保留实数的 JSON 数值类型及小数精度，便于独立回放原始 price 字段。
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise CaptureError("来源含非有限数值")
        return str(obj)
    if isinstance(obj, list):
        return "[" + ",".join(numeric_json(v) for v in obj) + "]"
    if isinstance(obj, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + numeric_json(v) for k, v in obj.items()) + "}"
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class RateGate:
    def __init__(self):
        self.condition = threading.Condition()
        self.next = 0.0
        self.failure_reason = None
        self.requests = 0

    @property
    def stopped(self):
        return self.failure_reason is not None

    def slot(self):
        with self.condition:
            while True:
                if self.stopped:
                    raise CaptureError(self.failure_reason)
                delay = self.next - time.monotonic()
                if delay <= 0:
                    self.next = time.monotonic() + 0.6
                    self.requests += 1
                    return
                self.condition.wait(delay)

    def defer(self, seconds):
        with self.condition:
            self.next = max(self.next, time.monotonic() + seconds)
            self.condition.notify_all()

    def stop(self, public_reason):
        with self.condition:
            # pool.map 按输入顺序取结果：先被读到的等待者也应报告首个终止原因。
            # 仅保存本模块生成的脱敏文本，不保留异常对象、源响应或请求 URL。
            if not self.stopped:
                self.failure_reason = public_reason
            self.condition.notify_all()
            return self.failure_reason


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(header):
    try:
        if re.fullmatch(r"[0-9]+", header):
            delay = int(header)
        else:
            delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        delay = 65
    return max(65, delay)


def valid_pence(value):
    """量化只用于检验等值，返回的来源行始终保留原始金额。"""
    if type(value) not in (int, float, Decimal, str):
        return False
    try:
        amount = Decimal(str(value))
        return amount.is_finite() and amount > 0 and amount == amount.quantize(Decimal("0.01"))
    except DecimalException:
        return False


def reject_json_constant(_):
    # 裸 NaN / Infinity 不是合法 JSON，不能将其改写为字符串再封装。
    raise CaptureError("PriceRunner 响应 JSON 格式无效")


def trimmed_response(body, pid, mid, begin, end):
    if (not isinstance(body, dict) or str(body.get("productId")) != pid or
            not isinstance(body.get("merchants"), list) or not isinstance(body.get("history"), list)):
        raise CaptureError("响应商品身份或字段异常")
    if REJECTED_HISTORY in body:
        raise CaptureError("来源响应含交接保留字段")
    if body["history"] and body.get("currencyCode") != "GBP":
        raise CaptureError("英国响应币种不符")
    for merchant in body["merchants"]:
        if not isinstance(merchant, dict) or not re.fullmatch(r"[0-9]+", str(merchant.get("id"))):
            raise CaptureError("商户发现响应异常")
    retained = []
    rejected = []
    for row in body["history"]:
        if not isinstance(row, dict) or (mid and str(row.get("merchantId")) != mid):
            raise CaptureError("逐店响应身份不符")
        if mid and (("productId" in row and str(row["productId"]) != pid) or
                    ("currencyCode" in row and row["currencyCode"] != "GBP")):
            raise CaptureError("逐店响应商品身份或币种不符")
        stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise CaptureError("来源缺少观察时区")
        if begin <= stamp.astimezone(LONDON).date() <= end:
            if mid and not valid_pence(row.get("price")):
                rejected.append(row)
            else:
                retained.append(row)
    result = {**body, "history": retained}
    if rejected:
        result[REJECTED_HISTORY] = rejected
    return result


class Client:
    def __init__(self, begin, end):
        self.begin, self.end = begin, end
        self.gate = RateGate()
        self.open = build_opener(NoRedirect()).open

    def fetch(self, pair):
        pid, mid = pair
        query = urlencode({"merchantId": mid, "selectedInterval": "INFINITE_DAYS", "filter": "NATIONAL"})
        req = Request(f"{ENDPOINT}/{pid}/UK/DAY?{query}", headers={
            "Accept": "application/json", "User-Agent": "TvREND-UK-PriceResearch/1.0"})
        try:
            for attempt in range(1, 4):
                self.gate.slot()
                try:
                    with self.open(req, timeout=30) as response:
                        if response.headers.get_content_type() != "application/json":
                            raise CaptureError("上游未返回日价 JSON")
                        body = trimmed_response(json.load(response, parse_float=Decimal, parse_constant=reject_json_constant),
                                                pid, mid, self.begin, self.end)
                    return dict(product_id=pid, merchant_id=mid, status=200, attempts=attempt, body=body)
                except HTTPError as exc:
                    with exc:
                        if exc.code in (404, 410):
                            return dict(product_id=pid, merchant_id=mid, status=exc.code, attempts=attempt, body=None)
                        if exc.code == 429 and attempt < 3:
                            self.gate.defer(retry_delay(exc.headers.get("Retry-After", "")))
                            continue
                        if exc.code < 500 or attempt == 3:
                            raise CaptureError(f"PriceRunner HTTP {exc.code}，未发布部分批次") from None
                except IncompleteRead:
                    if attempt == 3:
                        raise CaptureError("PriceRunner 响应读取中断，已用完重试") from None
                except (TimeoutError, URLError, ConnectionError):
                    if attempt == 3:
                        raise CaptureError("PriceRunner 网络请求未完成") from None
                time.sleep(2**attempt)
        except CaptureError as exc:
            reason = str(exc)
        except (json.JSONDecodeError, UnicodeDecodeError):
            reason = "PriceRunner 响应 JSON 格式无效"
        except (ValueError, KeyError, TypeError, ArithmeticError):
            reason = "PriceRunner 响应字段格式校验失败"
        except Exception:
            reason = "PriceRunner 响应处理失败"
        raise CaptureError(self.gate.stop(reason)) from None


def capture(path, client, products, merchants, begin, end, run, attempt):
    metadata = dict(schema=1, source=SOURCE, region="UK", requested_from=begin.isoformat(), requested_through=end.isoformat(),
                    run_id=run, run_attempt=attempt, products=products, merchants=merchants)
    allowed = set(merchants)
    pairs = []
    count = 0
    rejected_count = 0
    first = True
    with path.open("xb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
        gz.write((numeric_json(metadata)[:-1] + ',"responses":[').encode())

        def append(item):
            nonlocal first
            if not first:
                gz.write(b",")
            first = False
            gz.write(numeric_json(item).encode())

        with ThreadPoolExecutor(max_workers=3) as pool:
            print("正在核对英国商品可见商户。", flush=True)
            for entry in pool.map(client.fetch, ((p, "") for p in products)):
                append(entry)
                if entry["body"]:
                    known = allowed.intersection(str(m["id"]) for m in entry["body"]["merchants"])
                    pairs.extend((entry["product_id"], mid) for mid in sorted(known))
            print("正在读取英国逐店日价。", flush=True)
            for i, entry in enumerate(pool.map(client.fetch, pairs), 1):
                append(entry)
                if entry["body"]:
                    count += len(entry["body"]["history"])
                    rejected_count += len(entry["body"].get(REJECTED_HISTORY, ()))
                if i * 4 // len(pairs) != (i-1) * 4 // len(pairs):
                    print("逐店采集进度 {}%。".format(25*(i*4//len(pairs))), flush=True)
        if not count:
            raise CaptureError("本批期间未取得有效逐店日价，未发布")
        trailer = '],"request_count":' + str(client.gate.requests)
        # 旧接收器会拒绝不认识的顶层字段，避免忽略隔离区。正常回执不增加字段。
        if rejected_count:
            trailer += ',"rejected_price_count":' + str(rejected_count)
        gz.write((trailer + "}").encode())


def encrypt(plaintext, certificate, output):
    args = ["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER", "-recip", str(certificate),
            "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256", "-in", str(plaintext), "-out", str(output)]
    if subprocess.run(args, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL).returncode:
        raise CaptureError("CMS 加密失败")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    products, merchants = registry(os.environ.pop("PRICERUNNER_FETCH_IDS"))
    cert = os.environ.pop("PRICERUNNER_ENCRYPT_CERT_PEM")
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not all(re.fullmatch(r"[1-9][0-9]*", x) for x in (run, attempt)):
        raise CaptureError("运行身份无效")
    begin, end = window(os.environ.get("FROM_DAY",""), os.environ.get("THROUGH_DAY",""), datetime.now(LONDON).date())
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as workspace:
        tmp = Path(workspace)
        pem = tmp/"recipient.pem"
        pem.write_text(cert, encoding="ascii")
        # 在发出任何请求前，用一个无业务数据的小文件检验证书和加密算法可用。
        probe = tmp/"probe"
        probe.write_bytes(b"test")
        encrypt(probe, pem, tmp/"probe.cms")
        payload = tmp/"batch.json.gz"
        capture(payload, Client(begin,end), products, merchants, begin,end,run,attempt)
        sealed = tmp/"batch.cms"
        encrypt(payload, pem, sealed)
        with sealed.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        os.replace(sealed, args.output)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        for key,value in (("from_day",begin.isoformat()),("through_day",end.isoformat()),("attempt",attempt),
                          ("sha256",digest),("bytes",str(args.output.stat().st_size))):
            print(f"{key}={value}",file=f)


if __name__ == "__main__":
    try:
        main()
    except CaptureError as exc:
        print(str(exc), flush=True)
        raise SystemExit(1) from None
    except Exception:
        # URL、源 JSON 与标识均不可随异常堆栈进入公库日志。
        print("密封批次未能完成，请核实输入配置、数据契约与运行环境。", flush=True)
        raise SystemExit(1) from None
