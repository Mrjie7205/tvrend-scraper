"""只读计划、按真实 UTC 日核验，以及 main 上防覆盖的 Amazon 国别发布。"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from time import sleep
import zipfile
from urllib.parse import urlencode

import amazon_artifact_gate as gate

REPO = "Mrjie7205/tvrend-scraper"
WORKFLOW = "daily-amazon.yml"
MAX_ATTEMPTS = 3
COOLDOWN = timedelta(hours=3)
LEDGER = Path("catalog/amazon-recovery")


def gh(path, *, binary=False):
    p = subprocess.run(["gh", "api", f"repos/{REPO}/" + path], capture_output=True)
    if p.returncode:
        raise RuntimeError("读取 Amazon 工作流证据失败，本轮不启动新的采集")
    return p.stdout if binary else json.loads(p.stdout)


def selected(value):
    if not value or value.strip().lower() == "auto":
        return list(gate.COUNTRIES)
    parts = [v.strip().lower() for v in value.split(",")]
    if len(parts) != len(set(parts)) or not set(parts) <= set(gate.COUNTRIES):
        raise ValueError("国家参数须为 de、gb、it、es 的不重复子集")
    return [c for c in gate.COUNTRIES if c in parts]


def file_info(root, country, day):
    filename = f"amazon_{country}_{day:%Y%m%d}.csv"
    first = datetime.combine(day, time.min, UTC).isoformat()
    end = (datetime.combine(day, time.min, UTC) + timedelta(days=1)).isoformat()
    data = gate.inspect_csv(root / "catalog" / filename, country, first, end, check_identity=True)
    if data["pricedRowCount"] < 1:
        raise ValueError("no_actual_prices")
    return data


def recent_activity(day, branch, current_run, current_attempt):
    """失败/取消也按实际进入抓取步骤计次；过午夜创建与上一 attempt 均计入。"""
    since = (day - timedelta(days=1)).isoformat()
    names = {f"Scrape amazon_{c}": c for c in gate.COUNTRIES}
    tried = {c: {} for c in gate.COUNTRIES}
    proofs = []
    for ref in dict.fromkeys(["main", branch]):
        query = urlencode({"branch": ref, "created": f"{since}..{day.isoformat()}", "per_page": 100})
        response = gh(f"actions/workflows/{WORKFLOW}/runs?" + query)
        if response["total_count"] > len(response["workflow_runs"]):
            raise RuntimeError("Amazon 运行列表不完整，本轮停止")
        for run in response["workflow_runs"]:
            if (
                run["event"] not in ("schedule", "workflow_dispatch")
                or run["head_branch"] != ref
                or (run.get("head_repository") or {}).get("full_name") != REPO
            ):
                continue
            rid = str(run["id"])
            for number in range(1, int(run["run_attempt"]) + 1):
                if (rid, str(number)) == (current_run, current_attempt):
                    continue
                jobs = gh(f"actions/runs/{rid}/attempts/{number}/jobs?per_page=100")
                if jobs["total_count"] != len(jobs["jobs"]):
                    raise RuntimeError("Amazon 国家任务列表不完整")
                for job in jobs["jobs"]:
                    c = names.get(job["name"])
                    if not c:
                        continue
                    for step in job["steps"]:
                        if (
                            not step["name"].startswith("Scrape Amazon catalog")
                            or step.get("conclusion") == "skipped"
                            or not step.get("started_at")
                        ):
                            continue
                        start = gate.parse_time(step["started_at"])
                        if any(s["name"] == "核对票据、当前尝试及 UTC 日期" for s in job["steps"]):
                            # 两步之间恰好跨午夜时，来源步骤会再次检票并在联网前退出。
                            if start.date() != gate.parse_time(run["created_at"]).date():
                                continue
                        if day - timedelta(days=1) <= start.date() <= day:
                            tried[c][rid, str(number)] = start
                # 兼容启用本规则之前的 main 日抓，没有国别回执时从其正式验收附件认领。
                if ref == "main" and run["status"] == "completed":
                    # 新版已联网但 Git 提交未完成时，仍从独立验收附件恢复服务商冷却。
                    new_workflow = any(j["name"] == "Validate Amazon country results" for j in jobs["jobs"])
                    markets = [c for c in gate.COUNTRIES if (rid, str(number)) in tried[c]]
                    proofs.append((rid, number, run["head_sha"], markets if new_workflow else []))
    return tried, proofs


def prior_evidence(root, runs, day, wanted, holds):
    valid, uncertain = {}, set()
    for rid, attempt, sha, markets in runs:
        recorded = list((root / LEDGER).glob(f"*/{rid}-{attempt}.json"))
        recover_limits = markets and not recorded
        if not (wanted.keys() - valid.keys()) and not recover_limits:
            continue
        name = f"amazon-validation-{rid}-{attempt}"
        assets = gh(f"actions/runs/{rid}/artifacts?name={name}&per_page=100")["artifacts"]
        found = [a for a in assets if a["name"] == name and not a.get("expired")]
        if not found:
            if recover_limits:
                # 确已接触来源，却没有可验证的状态。仅保留涉及国家，等待运维核实。
                uncertain.update(markets)
            continue
        if len(found) != 1:
            raise ValueError("验收附件归属不唯一")
        raw = gh(f"actions/artifacts/{found[0]['id']}/zip", binary=True)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            report = json.loads(z.read("report.json"))
        if (str(report["runId"]), str(report["runAttempt"]), report["headSha"]) != (rid, str(attempt), sha):
            raise ValueError("验收附件运行身份不符")
        if recover_limits:
            for c in markets:
                m = report["markets"][c]
                if m.get("sourceLimit"):
                    limit = gate.validated_limit(m["sourceLimit"])
                    until = gate.parse_time(limit["notBefore"])
                    holds[c] = max(holds.get(c, until), until)
                elif m.get("reasonCode") in ("missing_or_invalid_artifact", "invalid_source_limit"):
                    uncertain.add(c)
        for c in wanted.keys() - valid.keys():
            m = report["markets"].get(c, {})
            if (
                m.get("status") == "validated"
                and m.get("file") == f"amazon_{c}_{day:%Y%m%d}.csv"
                and m.get("sha256") == wanted[c]
            ):
                valid[c] = m
    return valid, uncertain


def saved_evidence(root, day, activity=None):
    proven = {}
    holds = {}
    for path in sorted((root / LEDGER).glob("*/*.json")):
        record = json.loads(path.read_bytes())
        for c, m in record["markets"].items():
            if c not in gate.COUNTRIES:
                raise ValueError("国别回执无效")
            if activity is not None and m.get("sourceStartedAt"):
                start = gate.parse_time(m["sourceStartedAt"])
                if day - timedelta(days=1) <= start.date() <= day:
                    key = (record["runId"], record["runAttempt"])
                    activity[c][key] = max(activity[c].get(key, start), start)
            if record["observationDay"] == day.isoformat() and m.get("status") == "validated":
                proven[c] = m
            if m.get("sourceLimit"):
                until = gate.parse_time(m["sourceLimit"]["notBefore"])
                holds[c] = max(holds.get(c, until), until)
    return proven, holds


def plan(root, day, now, wanted, tried, proven, holds, uncertain=()):
    if now.date() != day:
        raise ValueError("任务已跨 UTC 日，拒绝启动或补写旧日采集")
    states = {}
    take = []
    for c in gate.COUNTRIES:
        filename = f"amazon_{c}_{day:%Y%m%d}.csv"
        path = root / "catalog" / filename
        existing = path.exists() or path.is_symlink()
        if existing:
            try:
                info = file_info(root, c, day)
            except (ValueError, OSError, UnicodeError, csv.Error):
                info = None
            if info and all(proven.get(c, {}).get(k) == v for k, v in info.items()):
                states[c] = {"status": "already_published", **info}
            else:
                states[c] = {"status": "held", "reasonCode": "existing_catalog_not_verified"}
            continue
        if c not in wanted:
            states[c] = {"status": "not_requested"}
            continue
        if c in uncertain:
            states[c] = {"status": "held", "reasonCode": "unverified_previous_source_result"}
            continue
        calls = tried.get(c, [])
        attempts = sum(t.date() == day for t in calls)
        until = holds.get(c)
        if calls:
            cooldown = max(calls) + COOLDOWN
            until = max(until, cooldown) if until else cooldown
        if attempts >= MAX_ATTEMPTS:
            states[c] = {"status": "held", "reasonCode": "daily_attempt_limit", "attempts": attempts}
        elif until and now < until:
            states[c] = {
                "status": "held",
                "reasonCode": "cooldown",
                "notBefore": until.isoformat(),
                "attempts": attempts,
            }
        else:
            states[c] = {"status": "planned", "priorAttempts": attempts}
            take.append(c)
    return {"observationDay": day.isoformat(), "requested": wanted, "selected": take, "markets": states}


def create_plan(root):
    now = datetime.now(UTC)
    rid = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    # 将目标固定为运行被创建的真实 UTC 日，延迟过午夜的旧票不会另起新一天采集。
    day = gate.parse_time(gh(f"actions/runs/{rid}")["created_at"]).date()
    wanted = selected(os.environ.get("AMAZON_COUNTRIES", ""))
    if day != now.date():
        raise ValueError("该票已跨 UTC 日，请使用今日票")
    tried, runs = recent_activity(day, os.environ["GITHUB_REF_NAME"], rid, attempt)
    proven, holds = saved_evidence(root, day, tried)
    prior = {}
    for c in gate.COUNTRIES:
        if c not in proven and (root / "catalog" / f"amazon_{c}_{day:%Y%m%d}.csv").exists():
            try:
                prior[c] = file_info(root, c, day)["sha256"]
            except (ValueError, OSError, UnicodeError, csv.Error):
                pass
    archived, uncertain = prior_evidence(root, runs, day, prior, holds)
    # 补抓阶段的明确访问限制也约束后续常规采集。某一站无法核对时，仅暂停该站。
    if os.environ.get("CHECK_OFFER_COOLDOWN") == "1":
        from amazon_offer_cooldown import prior as prior_cooldown
        for c in wanted:
            if c in proven or c in archived:
                continue
            try:
                limit = prior_cooldown(c.upper())
                if limit:
                    holds[c] = max(holds.get(c, limit), limit)
            except Exception:
                print(f"::warning::{c} 的补抓冷却记录暂时无法核对。")
                uncertain.add(c)
    proven.update(archived)
    p = plan(
        root, day, now, wanted, {c: times.values() for c, times in tried.items()}, proven, holds, uncertain
    )
    p.update(runId=rid, runAttempt=attempt)
    sha = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip()
    matrix = [{"market": "amazon_" + c, "country": c} for c in p["selected"]]
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for k, v in {
            "plan": json.dumps(p, separators=(",", ":")),
            "main_sha": sha,
            "day": day.isoformat(),
            "matrix": json.dumps({"include": matrix or [{"country": "none", "market": "none"}]}),
            "has_work": str(bool(matrix)).lower(),
        }.items():
            print(f"{k}={v}", file=out)
    print(json.dumps(p, ensure_ascii=False))


def assess(report, original):
    report["observationDay"] = original["observationDay"]
    report["requested"] = original["requested"]
    report["selected"] = original["selected"]
    for c, state in original["markets"].items():
        if c not in original["selected"]:
            report["markets"][c] = state
    ok = lambda c: report["markets"][c]["status"] in {"validated", "already_published"}
    report["dayComplete"] = all(ok(c) for c in gate.COUNTRIES)
    report["complete"] = all(ok(c) for c in original["requested"]) and (
        not original["selected"] or report["scrapeResult"] == "success"
    )
    return report


def validate(artifacts, staged, report_dir, original, scrape_result):
    rid = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    sha = os.environ["GITHUB_SHA"]
    report = gate.collect(
        artifacts,
        staged,
        report_dir,
        rid,
        attempt,
        sha,
        scrape_result,
        countries=original["selected"],
        day=original["observationDay"],
    )
    assess(report, original)
    gate.write_json(report_dir / "report.json", report)
    return report


def require_origin(url):
    allowed = {f"https://github.com/{REPO}", f"https://github.com/{REPO}.git"}
    if url.strip().lower() not in {v.lower() for v in allowed}:
        raise ValueError("正式发布仅接受本公库的 origin")


def publish(root, artifacts, original, scrape_result):
    """单国目录只追加。主线推进后，重取最新目录与保留期，绝不覆盖或强推。"""
    if os.environ.get("GITHUB_REPOSITORY") != REPO or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("仅允许本仓 main 写入正式目录")

    def git(*args, check=True):
        return subprocess.run(["git", "-C", root, *args], check=check, capture_output=True, text=True)

    require_origin(git("remote", "get-url", "origin").stdout)
    if git("status", "--porcelain", "--untracked-files=no").stdout:
        raise ValueError("待发布仓库不干净")
    rid = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if not all(re.fullmatch(r"[1-9][0-9]*", x) for x in (rid, attempt)):
        raise ValueError("无效运行身份")
    day = date.fromisoformat(original["observationDay"])
    with tempfile.TemporaryDirectory() as temp:
        staging = Path(temp) / "stage"
        out = Path(temp) / "report"
        verified = validate(artifacts, staging, out, original, scrape_result)
        for retry in range(1, 6):
            git("fetch", "--no-tags", "origin", "refs/heads/main")
            git("checkout", "--quiet", "--detach", "FETCH_HEAD")
            report = json.loads(json.dumps(verified))
            changed = []
            record = LEDGER / day.isoformat() / f"{rid}-{attempt}.json"
            if (root / record).exists():
                previous = json.loads((root / record).read_bytes())
                if (
                    previous["runId"] != rid
                    or previous["runAttempt"] != attempt
                    or previous["headSha"] != report["headSha"]
                    or previous["selected"] != report["selected"]
                ):
                    raise ValueError("同一尝试已有不符回执")
                for c in previous["selected"]:
                    a, b = previous["markets"][c], report["markets"][c]
                    if (a.get("candidateSha256", a.get("sha256")), a.get("sourceLimit")) != (
                        b.get("sha256"),
                        b.get("sourceLimit"),
                    ):
                        raise ValueError("重放候选与原回执不符")
                for c, m in previous["markets"].items():
                    if (
                        m.get("status") in {"validated", "already_published"}
                        and file_info(root, c, day)["sha256"] != m["sha256"]
                    ):
                        raise ValueError("既有回执不再匹配正式目录")
                return previous
            current_proofs, _ = saved_evidence(root, day)
            for c in original["selected"]:
                m = report["markets"][c]
                if m["status"] != "validated":
                    continue
                rel = Path("catalog") / m["file"]
                dest = root / rel
                if dest.exists() or dest.is_symlink():
                    # 即使竞争者写入同名不同字节，也不动其记录；留待验收，不假报发布。
                    candidate_sha = m["sha256"]
                    report["publishFiles"].remove(m["file"])
                    try:
                        current = file_info(root, c, day)
                    except (OSError, ValueError, UnicodeError, csv.Error):
                        current = None
                    if current and all(current_proofs.get(c, {}).get(k) == v for k, v in current.items()):
                        m.update(status="already_published", **current, candidateSha256=candidate_sha)
                    else:
                        m.update(
                            status="held",
                            reasonCode="destination_already_exists",
                            candidateSha256=candidate_sha,
                        )
                    continue
                shutil.copyfile(staging / m["file"], dest)
                changed.append(str(rel))
                old = sorted(
                    p
                    for p in (root / "catalog").glob(f"amazon_{c}_*.csv")
                    if re.fullmatch(rf"amazon_{c}_[0-9]{{8}}\.csv", p.name)
                )
                for f in old[:-14]:
                    if f == dest:
                        raise ValueError("拒绝归档过期回补文件")
                    git("rm", "--", str(f.relative_to(root)))
            latest_plan = json.loads(json.dumps(original))
            for c, previous_state in original["markets"].items():
                if previous_state["status"] != "already_published":
                    continue
                try:
                    intact = file_info(root, c, day)["sha256"] == previous_state["sha256"]
                except (OSError, ValueError, UnicodeError, csv.Error):
                    intact = False
                if not intact:
                    latest_plan["markets"][c] = {
                        "status": "held",
                        "reasonCode": "previously_verified_file_changed",
                    }
            assess(report, latest_plan)
            if not original["selected"]:
                return report
            gate.write_json(root / record, report)
            changed.append(str(record))
            git("-c", "core.autocrlf=false", "add", "--", *changed)
            for f in changed:
                name = Path(f).as_posix()
                if (
                    git("hash-object", "--no-filters", name).stdout.strip()
                    != git("rev-parse", ":" + name).stdout.strip()
                ):
                    raise ValueError("暂存的发布文件字节与候选不同")
            git(
                "-c",
                "user.name=tvrend-scraper bot",
                "-c",
                "user.email=actions@github.com",
                "commit",
                "-m",
                f"chore: daily amazon catalog {rid} [skip ci]",
            )
            commit = git("rev-parse", "HEAD").stdout.strip()
            if git("push", "origin", "HEAD:refs/heads/main", check=False).returncode == 0:
                git("fetch", "--no-tags", "origin", "refs/heads/main")
                git("merge-base", "--is-ancestor", commit, "FETCH_HEAD")
                for f in changed:
                    name = Path(f).as_posix()
                    if (
                        git("rev-parse", commit + ":" + name).stdout
                        != git("rev-parse", "FETCH_HEAD:" + name).stdout
                    ):
                        raise ValueError("推送后交接文件已改变")
                return report
            if retry < 5:
                sleep(retry * 3)
        raise RuntimeError("主线冲突后重试失败，候选留存于 Actions 附件")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["plan", "validate", "publish", "check-day"])
    ap.add_argument("--root", type=Path, default=Path("."))
    ap.add_argument("--artifacts", type=Path, default=Path("_amazon_download"))
    ap.add_argument("--report", type=Path, default=Path("_amazon_validation"))
    a = ap.parse_args()
    if a.action == "plan":
        create_plan(a.root)
        return
    p = json.loads(os.environ["AMAZON_PLAN"])
    if a.action == "check-day":
        if (p.get("runId"), p.get("runAttempt")) != (
            os.environ["GITHUB_RUN_ID"],
            os.environ["GITHUB_RUN_ATTEMPT"],
        ):
            raise ValueError("计划不属于当前尝试，请等待允许时间后新派任务或重跑全部任务")
        stamp = datetime.now(UTC)
        if p["observationDay"] != stamp.date().isoformat():
            raise ValueError("采集站点前已跨 UTC 日，拒绝回填")
        if started := os.environ.get("AMAZON_SOURCE_START_FILE"):
            Path(started).write_text(stamp.isoformat(), encoding="utf-8")
        return
    if a.action == "publish":
        report = publish(a.root, a.artifacts, p, os.environ["SCRAPE_RESULT"])
        gate.write_json(a.report / "report.json", report)
    else:
        with tempfile.TemporaryDirectory() as temp:
            report = validate(a.artifacts, Path(temp), a.report, p, os.environ["SCRAPE_RESULT"])
    print(json.dumps(report, ensure_ascii=False))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(
            f"实际 UTC 观察日 {report['observationDay']}，本轮要求 {', '.join(report['requested'])}。"
            f"本次范围通过：{report['complete']}，四国当日齐全：{report['dayComplete']}。\n",
            file=summary,
        )
        print("| 国家 | 本轮状态 | 有价 / 目录行 | 本轮结论 |\n|---|---|---:|---|", file=summary)
        for c, m in report["markets"].items():
            print(
                f"| {c.upper()} | {m['status']} | {m.get('pricedRowCount', 0)} / {m.get('rowCount', 0)} | {m.get('reasonCode', '')} |",
                file=summary,
            )


if __name__ == "__main__":
    main()
