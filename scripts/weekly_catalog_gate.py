"""每次只交接一个渠道的本轮目录；晚到的工作流不能覆盖较新的目录。"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

from price_publication import _validate_origin


REPOSITORY = "Mrjie7205/tvrend-scraper"
MARKETS = {
    "boulanger_fr": ("Boulanger", "FR"),
    "currys_gb": ("Currys", "GB"),
    "elkjop_no": ("Elkjop", "NO"),
    **{f"amazon_{c}": ("Amazon", c.upper()) for c in ("de", "gb", "it", "es")},
}


def channels(value):
    markets = []
    for name in value.lower().split(","):
        name = name.strip()
        matches = [key for key, (brand, _) in MARKETS.items() if name in {key, brand.lower()}]
        if not matches:
            raise ValueError("渠道名称无效")
        markets.extend(matches)
    return list(dict.fromkeys(markets))


def timestamp():
    return datetime.now(timezone.utc).replace(microsecond=0)


def identity(market):
    return dict(market=market, runId=os.environ["GITHUB_RUN_ID"],
                runAttempt=os.environ["GITHUB_RUN_ATTEMPT"], headSha=os.environ["GITHUB_SHA"],
                sourceRef=os.environ["GITHUB_REF"], repository=os.environ["GITHUB_REPOSITORY"])


def checksum(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("目录交接只能读取普通文件")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate(path, market, start, end):
    if not re.fullmatch(market + r"_\d{8}\.csv", path.name):
        raise ValueError("目录文件名和渠道不一致")
    digest = checksum(path)
    count = 0
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source, strict=True):
            if (row["platform"], row["country"]) != MARKETS[market]:
                raise ValueError("单渠道目录混入其他市场")
            observed = datetime.fromisoformat(row["scraped_at"].replace("Z", "+00:00"))
            if not start <= observed <= end or observed.astimezone(timezone.utc).strftime("%Y%m%d") != path.stem[-8:]:
                raise ValueError("目录日期和本轮真实观测时间不符")
            url = row["url"].strip()
            site = {"boulanger_fr": "boulanger.com", "currys_gb": "currys.co.uk", "elkjop_no": "elkjop.no"}.get(market)
            item = urlsplit(url)
            if site and (item.scheme != "https" or item.netloc not in {site, "www." + site}):
                raise ValueError("商品链接不属于本渠道")
            if market == "currys_gb" and (row.get("currency") != "GBP" or not row.get("price_local", "").strip() and row.get("price_hint_eur", "").strip()):
                raise ValueError("英国新目录缺少英镑原币依据")
            if not url or url in seen or not row["raw_text"].strip():
                raise ValueError("目录缺商品身份或商品链接重复")
            seen.add(url)
            count += 1
    if not count:
        raise ValueError("本轮目录为空")
    return dict(file=path.name, rowCount=count, sha256=digest)


def start(market, checkpoint, catalog):
    previous = {p.name: checksum(p) for p in catalog.glob(market + "_*.csv")}
    checkpoint.write_text(json.dumps(dict(identity(market), baseline=previous,
                                          startedAt=timestamp().isoformat())), encoding="utf8")


def stage(market, checkpoint, catalog, output):
    info = json.loads(checkpoint.read_bytes())
    if any(info[k] != v for k, v in identity(market).items()):
        raise ValueError("目录基线属于其他作业")
    files = [p for p in catalog.glob(market + "_*.csv") if checksum(p) != info["baseline"].get(p.name)]
    if len(files) != 1:
        raise ValueError("只允许交付一份新采集的渠道日目录")
    source, = files
    end = timestamp()
    metadata = validate(source, market, datetime.fromisoformat(info["startedAt"]), end)
    manifest = dict(identity(market), schemaVersion=1, startedAt=info["startedAt"],
                    finishedAt=end.isoformat(), files=[metadata], scrapeOutcome="success")
    output.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output / source.name)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    print(json.dumps(manifest))


def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()


def publish(market, folder):
    expected = identity(market)
    if expected["repository"] != REPOSITORY or expected["sourceRef"] != "refs/heads/main":
        raise ValueError("只允许本仓主线发布")
    _validate_origin(Path.cwd(), REPOSITORY)
    report = json.loads((folder / "manifest.json").read_bytes())
    if (report.get("schemaVersion") != 1 or report.get("scrapeOutcome") != "success"
            or any(report.get(k) != v for k, v in expected.items())):
        raise ValueError("目录来源和本轮运行身份不符")
    evidence, = report["files"]
    name = evidence["file"]
    if not re.fullmatch(market + r"_\d{8}\.csv", name):
        raise ValueError("交接路径不属于本渠道")
    start_time, end = (datetime.fromisoformat(report[k]) for k in ("startedAt", "finishedAt"))
    if end > timestamp() or evidence != validate(folder / name, market, start_time, end):
        raise ValueError("目录校验和或观测时间不符")
    target = Path("catalog") / name
    # 固定每个文件的原始 Git 对象，接受其他分区已经推进的主线。
    def version(rev):
        return git("ls-tree", rev, "--", target.as_posix())
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("不允许目录重定向")
    original = version(expected["headSha"])
    for _ in range(4):
        git("fetch", "--quiet", "--no-tags", "origin", "refs/heads/main")
        git("checkout", "--quiet", "--detach", "FETCH_HEAD")
        if target.parent.is_symlink() or target.is_symlink():
            raise ValueError("不允许目录重定向")
        if target.exists() and checksum(target) == evidence["sha256"]:
            print("本轮目录已在正式主线，重复接收无需写入")
            return
        if version("HEAD") != original:
            raise ValueError("同日目录已由其他运行更新，保留两份证据并中止覆盖")
        shutil.copyfile(folder / name, target)
        git("-c", "core.autocrlf=false", "add", "--", target.as_posix())
        if git("rev-parse", ":" + target.as_posix()) != git("hash-object", "--no-filters", target.as_posix()):
            raise ValueError("暂存文件字节已变化")
        git("-c", "user.name=tvrend-scraper bot", "-c", "user.email=actions@github.com",
            "commit", "--only", "-m", f"chore: weekly catalog {market} {expected['runId']}/{expected['runAttempt']} [skip ci]",
            "--", target.as_posix())
        if subprocess.run(["git", "push", "origin", "HEAD:refs/heads/main"]).returncode == 0:
            git("fetch", "--quiet", "--no-tags", "origin", "refs/heads/main")
            if version("HEAD") != version("FETCH_HEAD"):
                raise ValueError("推送后目录回读不符")
            return
    raise RuntimeError("主线竞争未解决，保留已验收的目录附件")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "start", "stage", "publish"))
    parser.add_argument("--market", choices=MARKETS)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.command == "plan":
        print(json.dumps(channels(os.environ["CHANNELS"])))
    elif args.command == "publish":
        publish(args.market, args.input)
    else:
        checkpoint = Path(os.environ["RUNNER_TEMP"]) / f"weekly-{args.market}.json"
        if args.command == "start":
            start(args.market, checkpoint, Path("catalog"))
        else:
            stage(args.market, checkpoint, Path("catalog"), args.output)
