"""按渠道货号复核当天及近期的真实采价；旧报告缺来源时保留身份歧义。"""
from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode
from zipfile import ZipFile
from monitor_prices.retail_identity import listing_id

REPO = "Mrjie7205/tvrend-scraper"
MARKETS = {"Currys": ("GB", "www.currys.co.uk", "daily-monitor-currys.yml"),
           "Elkjop": ("NO", "www.elkjop.no", "daily-monitor-elkjop.yml")}


def mappings(data, channel):
    result = {}
    for row in csv.DictReader(StringIO(data.decode("utf-8-sig"))):
        if row["platform"] != channel or row["country"] != MARKETS[channel][0] or row["active"].lower() not in ("true","1","yes"):
            continue
        ref = listing_id(channel,row["url"])
        if not ref or row["url"] in result:
            raise ValueError("正式清单中存在缺失货号或重复的完整链接")
        result[row["url"]] = row
    return result


def sample(channel, rid, source_map, prices, evidence, quality):
    by_model = defaultdict(list)
    by_ref = defaultdict(list)
    for link,row in source_map.items():
        by_model[row["brand"],row["model"]].append(link)
        by_ref[listing_id(channel,link),row["model"]].append(link)
    failures = defaultdict(set)
    safe_status = {str(r.get("Status") or "").removeprefix("Failed: ").lower() for r in prices if r.get("Status","").startswith("Failed:")}
    for incident in evidence:
        if str(incident.get("run_id"))!=str(rid) or (incident.get("platform"),incident.get("country"))!=(channel,MARKETS[channel][0]):
            continue
        link = incident.get("requested_url")
        ref = listing_id(channel,link) or str(incident.get("listing_id") or "")
        if link not in source_map:
            candidates = by_ref.get((ref,incident.get("product")),[])
            link = candidates[0] if len(candidates) == 1 else ""
        row = source_map.get(link)
        reason = str(incident.get("reason") or "")
        if row and incident.get("product")==row["model"] and reason in safe_status:
            failures[link].add(reason)
    rows = defaultdict(list)
    for row in prices:
        if (row["Platform"],row["Country"])!=(channel,MARKETS[channel][0]):
            raise ValueError("回执含其它渠道或国家")
        rows[row["Brand"],row["Product Name"]].append(row)
    result = {}
    for model,refs in by_model.items():
        group = rows[model]
        bad = Counter(r["Status"].removeprefix("Failed: ").lower() for r in group if r["Status"]!="Success")
        named = Counter(next(iter(failures[ref])) for ref in refs if len(failures[ref])==1)
        resolved = len(group)==len(refs) and bad==named
        for ref in refs:
            exact = [r for r in group if r.get("Source URL")==ref and r.get("Source Ref")==listing_id(channel,ref)]
            if len(exact)==1:
                state = "success" if exact[0]["Status"]=="Success" else exact[0]["Status"].removeprefix("Failed: ").lower()
            elif len(group)==len(refs)==1:
                state = "success" if group[0]["Status"]=="Success" else group[0]["Status"].removeprefix("Failed: ").lower()
            elif len(failures[ref])==1 and named[next(iter(failures[ref]))] <= bad[next(iter(failures[ref]))]:
                state = next(iter(failures[ref]))
            elif resolved and not failures[ref]:
                state = "success"
            else:
                state = "identity_unresolved" if group else "not_observed"
            result[ref]=state
    if quality["attempted"]!=len(prices) or sum(r["Status"]=="Success" for r in prices)!=quality["success"]:
        raise ValueError("官方运行分母与价格回执不符")
    return {"id":str(rid),"date":quality["latest_date"],"attempted":quality["attempted"],"success":quality["success"],
            "failed":quality["failed"],"states":result}


def gh(path,binary=False):
    data=subprocess.check_output(["gh","api",f"repos/{REPO}/"+path],stderr=subprocess.DEVNULL)
    return data if binary else json.loads(data)


def historic(run, channel, root, cache):
    rid,attempt = str(run["id"]),run["run_attempt"]
    name=f"monitor-{channel.lower()}-{rid}-{attempt}"
    assets=gh(f"actions/runs/{rid}/artifacts?"+urlencode({"name":name,"per_page":100}))["artifacts"]
    found=[a for a in assets if a["name"]==name and not a["expired"]]
    if len(found)!=1:
        raise ValueError(f"{rid} 没有可核实的渠道收据")
    raw=gh(f"actions/artifacts/{found[0]['id']}/zip",True)
    if found[0].get("digest") and found[0]["digest"]!="sha256:"+hashlib.sha256(raw).hexdigest():
        raise ValueError("官方附件校验失败")
    with ZipFile(BytesIO(raw)) as z:
        q=json.loads(z.read("monitor_artifacts/quality.json"))
        p=list(csv.DictReader(StringIO(z.read("monitor_artifacts/partial_prices.csv").decode("utf-8-sig"))))
        evidence=[json.loads(z.read(n)) for n in z.namelist() if n.startswith("failure_artifacts/") and n.endswith(".json")]
    sha=run["head_sha"]
    if sha not in cache:
        proc=subprocess.run(["git","-C",root,"show",sha+":mapping/channel_links.csv"],capture_output=True)
        if proc.returncode:
            from base64 import b64decode
            obj=gh("contents/mapping/channel_links.csv?ref="+sha)
            cache[sha]=b64decode(obj["content"],validate=False)
        else:
            cache[sha]=proc.stdout
    result=sample(channel,rid,mappings(cache[sha],channel),p,evidence,q)
    result.update(sourceSha=sha,attempt=attempt,artifactId=found[0]["id"],createdAt=run["created_at"])
    return result


def review(samples, latest_map):
    rows=[]
    for ref,m in latest_map.items():
        states=[s["states"].get(ref,"not_in_mapping") for s in samples]
        present=[s for s in states if s not in ("identity_unresolved","not_observed","not_in_mapping")]
        failures=sum(s!="success" for s in present)
        if states[0]=="success" and not failures:
            continue
        rows.append({"country":m["country"],"platform":m["platform"],"brand":m["brand"],"model":m["model"],
                     "listing_id":listing_id(m["platform"],m["url"]),"source_url":m["url"],"latest_status":states[0],"proved_runs":len(present),
                     "failed_runs":failures,"failed_each_run":len(present)==len(samples) and failures==len(samples),
                     "statuses_newest_first":"|".join(states)})
    return rows


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--channel",choices=MARKETS,required=True)
    ap.add_argument("--root",type=Path,default=Path("."))
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--before",help="最多包含该 UTC 时点创建的正式运行")
    ap.add_argument("--local",type=Path,help="可选，本轮新取得的 monitor_artifacts 目录")
    a=ap.parse_args(); channel=a.channel
    source_map=mappings((a.root/"mapping/channel_links.csv").read_bytes(),channel)
    runs=gh(f"actions/workflows/{MARKETS[channel][2]}/runs?branch=main&event=schedule&status=completed&per_page=30")["workflow_runs"]
    cap=a.before or "9999"
    cache={}; samples=[]
    if a.local:
        quality=json.loads((a.local/"quality.json").read_bytes())
        with (a.local/"partial_prices.csv").open(encoding="utf-8-sig",newline="") as f:
            p=list(csv.DictReader(f))
        rid=os.environ["GITHUB_RUN_ID"]
        evidence=[json.loads(f.read_bytes()) for f in (a.local.parent/"failure_artifacts").glob("*.json")]
        samples.append(sample(channel,rid,source_map,p,evidence,quality))
    chosen=[r for r in runs if r["head_branch"]=="main" and r["event"]=="schedule" and r["created_at"]<=cap
            and (r.get("head_repository") or {}).get("full_name")==REPO and str(r["id"])!=os.environ.get("GITHUB_RUN_ID")]
    for r in chosen[:7-len(samples)]:
        samples.append(historic(r,channel,a.root,cache))
    if not samples:
        raise ValueError("没有正式样本")
    a.out.mkdir(parents=True,exist_ok=True)
    rows=review(samples,source_map)
    fields=("country","platform","brand","model","listing_id","source_url","latest_status","proved_runs",
            "failed_runs","failed_each_run","statuses_newest_first")
    with (a.out/"listing-gaps.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(rows)
    s=[{**{k:v for k,v in item.items() if k!="states"},"byListing":dict(Counter(item["states"].values()))} for item in samples]
    summary={"channel":channel,"coverage":"每次完整运行独立计数；同日两轮分列；不能惟一指回旧商品号的行留待核实。",
             "runs":s,"failedAll":sum(r["failed_each_run"] for r in rows),"mapped":len(source_map)}
    (a.out/"coverage.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"{channel}: {len(source_map)} 个现行货号，{len(s)} 轮收据，{summary['failedAll']} 个逐轮失败")


if __name__=="__main__":
    main()
