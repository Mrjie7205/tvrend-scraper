"""PriceRunner 自动调度的只读门禁；只读取本公库的清单、密文与 Actions 回执。"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


REPO = "Mrjie7205/tvrend-scraper"
WORKFLOW = "pricerunner-daily.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
LONDON = ZoneInfo("Europe/London")
PRIMARY = time(4, 37)
OWNER = re.compile(r"([1-9][0-9]{0,19})-([1-9][0-9]{0,5})")
PUBLIC_FIELDS = {"schema", "source", "requested_from", "requested_through", "run_id", "run_attempt",
                 "ciphertext_sha256", "ciphertext_bytes"}


class PendingHandoff(Exception):
    """密文已提交，关联工作流还没有最终结果。"""


def iso_day(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return parsed


def due_day(created_at: str) -> date:
    # 以本次运行的创建时刻固定目标。04:37 UTC 前，上一采价日仍可补齐。
    # 使用固定 UTC 主时刻，再取英国业务日；队列跨午夜不会把旧任务改成新任务。
    value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("运行创建时间须包含时区")
    utc = value.astimezone(timezone.utc)
    slot = datetime.combine(utc.date(), PRIMARY, timezone.utc)
    if utc < slot:
        slot -= timedelta(days=1)
    return slot.astimezone(LONDON).date()


def api(path, *, optional=False):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "TvREND-PriceRunner-schedule"}
    if token := os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    req = Request(f"https://api.github.com/repos/{REPO}/{path}", headers=headers)
    try:
        with urlopen(req, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        if optional and exc.code == 404:
            return None
        raise RuntimeError(f"GitHub 元数据读取失败（HTTP {exc.code}），本轮不判断缺价") from None


def blob(get, oid):
    if not re.fullmatch(r"[0-9a-f]{40}", oid):
        raise ValueError("无效 Git 对象")
    result = get(f"git/blobs/{oid}")
    if result["encoding"] != "base64" or result["sha"] != oid:
        raise RuntimeError("GitHub 返回了错误的 Git 对象")
    return base64.b64decode("".join(result["content"].split()), validate=True)


def valid_manifest(raw, day, run_id, attempt, size):
    try:
        item = json.loads(raw)
        if (not isinstance(item, dict) or set(item) != PUBLIC_FIELDS or type(item["schema"]) is not int or
                item["schema"] != 1 or item["source"] != "pricerunner_uk_history" or item["run_id"] != run_id or
                item["run_attempt"] != attempt or item["requested_through"] != day.isoformat() or
                iso_day(item["requested_from"]) > day or type(item["ciphertext_bytes"]) is not int or
                item["ciphertext_bytes"] != size or size <= 0 or
                not re.fullmatch(r"[0-9a-f]{64}", item["ciphertext_sha256"])):
            return None
        return item
    except (ValueError, TypeError, UnicodeError):
        return None


def committed_by_run(get, run_id, attempt, paths):
    attempt_url = f"actions/runs/{run_id}/attempts/{attempt}"
    owner = get(attempt_url, optional=True)
    if not owner or not (
        str(owner["id"]) == run_id and str(owner["run_attempt"]) == attempt
        and owner["path"] == WORKFLOW_PATH and owner["head_branch"] == "main"
        and owner["event"] in {"schedule", "workflow_dispatch"} and (owner.get("head_repository") or {}).get("full_name") == REPO
    ):
        return False
    if owner["status"] != "completed":
        # main 上先有两文件、Actions 状态随后落定。信息未定时不能启动第二次实抓。
        raise PendingHandoff
    if owner["conclusion"] != "success":
        return False
    jobs = get(attempt_url + "/jobs?per_page=100")
    commits = [step["name"].split()[-1] for job in jobs["jobs"] if job["name"] == "publish" and job["conclusion"] == "success"
               for step in job["steps"] if step["conclusion"] == "success"
               and re.fullmatch(r"PriceRunner handoff commit [0-9a-f]{40}", step["name"])]
    if len(commits) != 1:
        return False
    proof = get("commits/" + commits[0], optional=True)
    return bool(proof and proof["commit"]["message"].splitlines()[0] == f"PriceRunner handoff {run_id}-{attempt} [skip ci]"
                and {f["filename"]: f["sha"] for f in proof["files"] if f["status"] == "added"} == paths
                and len(proof["files"]) == 2)


def sealed_handoff(get, day):
    # github.sha 可能早于正在运行的人工采集；对同一份最新 main 快照取路径与两个 blob。
    revision = get("git/ref/heads/main")["object"]["sha"]
    directory = f"handoffs/pricerunner/{day.isoformat()}"
    listing = get(f"contents/{directory}?ref={revision}", optional=True)
    files = {f["name"]: f for f in listing or [] if f["type"] == "file"}
    pending = False
    for name, info in files.items():
        stem, ext = os.path.splitext(name)
        owner = OWNER.fullmatch(stem)
        if ext != ".json" or not owner or not (cipher := files.get(stem + ".cms")):
            continue
        run_id, attempt = owner.groups()
        manifest = valid_manifest(blob(get, info["sha"]), day, run_id, attempt, cipher["size"])
        if not manifest:
            continue
        data = blob(get, cipher["sha"])
        paths = {f"{directory}/{name}": info["sha"], f"{directory}/{stem}.cms": cipher["sha"]}
        if len(data) != manifest["ciphertext_bytes"] or hashlib.sha256(data).hexdigest() != manifest["ciphertext_sha256"]:
            continue
        try:
            if committed_by_run(get, run_id, attempt, paths):
                return f"{run_id}-{attempt}"
        except PendingHandoff:
            pending = True
    if pending:
        raise PendingHandoff
    return None


def active_ticket(get, day):
    # 未指定用途的人工重查不能顶替当天任务；必要时只排一张在原互斥组内复查的票。
    runs = get(f"actions/workflows/{WORKFLOW}/runs?" + urlencode({"branch":"main", "per_page":100}))["workflow_runs"]
    for run in runs:
        if run["status"] == "completed" or run["head_branch"] != "main" or (run.get("head_repository") or {}).get("full_name") != REPO:
            continue
        if ((run["event"] == "schedule" and due_day(run["created_at"]) == day) or
                (run["event"] == "workflow_dispatch" and run["display_title"] == f"PriceRunner daily {day}")):
            return True
    return False


def plan(mode, event, run_id, automatic_day="", get=api):
    if mode == "producer" and event == "workflow_dispatch" and not automatic_day:
        return True, "", "手动采集，沿用请求日期窗口"
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run_id):
        raise ValueError("无效运行身份")
    cutoff = due_day(get(f"actions/runs/{run_id}")["created_at"])
    day = iso_day(automatic_day) if automatic_day else cutoff
    if day > cutoff:
        raise ValueError("自动目标尚未到当日主采时刻")
    try:
        sealed = sealed_handoff(get, day)
    except PendingHandoff:
        return False, str(day), "已有密文字节，发布运行尚未结束，等待下一信号复核"
    if sealed:
        return False, str(day), f"已有校验通过的交接 {sealed}"
    if mode == "watchdog" and active_ticket(get, day):
        return False, str(day), "该日已有自动采价任务排队或运行中"
    return True, str(day), "尚无校验通过的交接"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("watchdog", "producer"))
    args = parser.parse_args()
    run, day, reason = plan(args.mode, os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_RUN_ID"], os.environ.get("AUTOMATIC_DAY", ""))
    if args.mode == "watchdog" and os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        reason += "（手动只读演练）"
    print(f"{day or '手动'}：{reason}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"needed={str(run).lower()}\nday={day}", file=output)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(f"{day or '手动'}：{reason}", file=summary)


if __name__ == "__main__":
    main()
