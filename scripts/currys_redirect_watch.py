"""反复跳回分类页的旧商品按周复核，正式 active 状态由商品映射维护。"""

import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

from monitor_prices.retail_identity import eligible_replacement, excluded_condition, listing_id, url_label


def catalogs(root):
    snapshots = []
    for path in sorted((root / "catalog").glob("currys_gb_????????.csv"), reverse=True):
        day = path.stem[-8:]
        if not re.fullmatch(r"\d{8}", day):
            continue
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        ids = {listing_id("Currys", r.get("url")) for r in rows}
        if not (
            len(rows) >= 300
            and len(ids) == len(rows)
            and "" not in ids
            and all(
                (r.get("platform"), r.get("country"), (r.get("scraped_at") or "")[:10].replace("-", ""))
                == ("Currys", "GB", day)
                for r in rows
            )
        ):
            continue
        snapshots.append((path, ids, rows))
        if len(snapshots) == 3:
            break
    return snapshots


def present(m, snapshots):
    ref = listing_id("Currys", m["url"])
    return any(
        ref in ids
        or any(
            c["brand_raw"] == m["brand"] and eligible_replacement(m, c["url"], c["raw_text"]) for c in rows
        )
        for _, ids, rows in snapshots
    )


def next_day(observed, ref):
    # 首次分散到接下来的七日；常规周复核完成后，同一货号在相同星期再次到期。
    weekday = int(ref) % 7
    return (observed + timedelta(days=(weekday - observed.weekday()) % 7 or 7)).isoformat()


def build(root, samples, mapped, previous=None):
    snapshots = catalogs(root)
    watch = {}
    latest = samples[0]
    day = date.fromisoformat(latest["date"])
    if len(snapshots) != 3:
        return {"version": 1, "watch": {}, "catalogs": [], "runId": latest["id"]}
    saved = (previous or {}).get("watch", {})
    for link, m in mapped.items():
        ref = listing_id("Currys", link)
        status = latest["states"].get(link)
        old = saved.get(link)
        if (
            not ref
            or not status
            or excluded_condition(url_label(link))
            or status == "success"
            or present(m, snapshots)
        ):
            continue
        if old and (old.get("brand"), old.get("model"), old.get("ref")) == (m["brand"], m["model"], ref):
            # 原先被延期的日子不能当成又一次站点拒绝；已到期但页面受阻时下一周仍可复核。
            if status == "redirect_unverified" and link in latest["categoryRedirects"]:
                old = {**old, "lastRedirect": latest["date"], "nextProbe": next_day(day, ref)}
            elif status in ("access_blocked", "rate_limited", "challenge_unresolved"):
                old = {**old, "nextProbe": (day + timedelta(days=7)).isoformat()}
            elif not status.lower().startswith("deferred:") and status not in (
                "identity_unresolved",
                "not_observed",
            ):
                continue
            watch[link] = old
        elif len(samples) == 7 and all(
            s["states"].get(link) == "redirect_unverified" and link in s["categoryRedirects"] for s in samples
        ):
            watch[link] = {
                "ref": ref,
                "brand": m["brand"],
                "model": m["model"],
                "lastRedirect": latest["date"],
                "nextProbe": next_day(day, ref),
                "proofRuns": [s["id"] for s in samples],
            }
    return {
        "version": 1,
        "runId": latest["id"],
        "watch": watch,
        "catalogs": [{"file": p.name, "sha256": sha256(p.read_bytes()).hexdigest()} for p, _, _ in snapshots],
    }


def prepare(root, out):
    from retail_monitor_gaps import gh, mappings, REPO

    seed = root / "mapping/currys_redirect_watch.json"
    previous = json.loads(seed.read_bytes()) if seed.is_file() else {}
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # 只接本仓 main 的常规日抓附件，候选、PR和手动小样本不能改主线调度。
        runs = gh(
            "actions/workflows/daily-monitor-currys.yml/runs?branch=main&event=schedule&status=completed&per_page=10"
        )["workflow_runs"]
        for run in runs:
            if (
                run["head_branch"] != "main"
                or run["event"] != "schedule"
                or (run.get("head_repository") or {}).get("full_name") != REPO
            ):
                continue
            rid = run["id"]
            name = f"listing-coverage-currys-{rid}-{run['run_attempt']}"
            matches = [
                a
                for a in gh(f"actions/runs/{rid}/artifacts?name={name}")["artifacts"]
                if a["name"] == name and not a["expired"]
            ]
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError("旧探测状态附件不唯一")
            raw = gh(f"actions/artifacts/{matches[0]['id']}/zip", binary=True)
            if matches[0].get("digest") and "sha256:" + sha256(raw).hexdigest() != matches[0]["digest"]:
                raise ValueError("旧探测状态附件校验失败")
            with ZipFile(BytesIO(raw)) as z:
                if "redirect-watch.json" not in z.namelist():
                    continue
                candidate = json.loads(z.read("redirect-watch.json"))
            if candidate.get("runId") != str(rid) or candidate["version"] != 1:
                raise ValueError("旧探测状态运行身份不符")
            previous = candidate
            break
    today = datetime.now(UTC).date().isoformat()
    scoped = mappings((root / "mapping/channel_links.csv").read_bytes(), "Currys")
    snapshots = catalogs(root)
    remaining = {}
    for link, entry in previous.get("watch", {}).items():
        m = scoped.get(link)
        if (
            m
            and len(snapshots) == 3
            and (entry["brand"], entry["model"], entry["ref"])
            == (m["brand"], m["model"], listing_id("Currys", link))
            and not present(m, snapshots)
        ):
            remaining[link] = entry
    previous["watch"] = remaining
    deferred = [
        link for link, e in remaining.items() if date.fromisoformat(e["nextProbe"]).isoformat() > today
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps({**previous, "deferred": deferred}, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    print(f"仍处于七次跳类目观察的 active 链接 {len(remaining)} 个，本轮实际延期 {len(deferred)} 个。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        prepare(args.root, args.out)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        # 降频只是辅助策略。凭证缺失时交还原日程，不把整家门店的正常商品停掉。
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps({"version": 1, "deferred": [], "watch": {}, "reason": "watch_unavailable"}) + "\n",
            encoding="utf8",
        )
        print(f"无法核实旧链接日程，本轮采用普通 active 清单（{type(exc).__name__}）。")
