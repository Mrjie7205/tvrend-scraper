"""按英国业务日补抓；例子中的 GitHub 对象及密文字节均为人工构造。"""
import base64
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pricerunner_schedule as guard


DAY = date(2026, 12, 9)
RUN = "42"
ATTEMPT = "2"
ROOT_PATH = f"handoffs/pricerunner/{DAY}"
CIPHER = b"synthetic ciphertext"
REV, COMMIT, MANIFEST_ID, CIPHER_ID = (c * 40 for c in "abcd")


def manifest(**fields):
    return {"schema": 1, "source": "pricerunner_uk_history", "requested_from": "2026-12-07",
            "requested_through": str(DAY), "run_id": RUN, "run_attempt": ATTEMPT,
            "ciphertext_sha256": hashlib.sha256(CIPHER).hexdigest(), "ciphertext_bytes": len(CIPHER), **fields}


def source(manifest_body=None, cipher_body=CIPHER, *, status="success", event="workflow_dispatch"):
    def github_blob(oid, body):
        return {"sha": oid, "encoding": "base64", "content": base64.b64encode(body).decode()}
    contents = [{"type": "file", "name": f"42-2.{ext}", "sha": oid, "size": size}
                for ext, oid, size in (("json", MANIFEST_ID, 300), ("cms", CIPHER_ID, len(cipher_body)))]
    remote = {
        "git/ref/heads/main": {"object": {"sha": REV}},
        f"contents/{ROOT_PATH}?ref={REV}": contents,
        f"git/blobs/{MANIFEST_ID}": github_blob(MANIFEST_ID, json.dumps(manifest_body or manifest()).encode()),
        f"git/blobs/{CIPHER_ID}": github_blob(CIPHER_ID, cipher_body),
        "actions/runs/42/attempts/2": {"id": 42, "run_attempt": 2, "status": "completed",
            "conclusion": status, "path": guard.WORKFLOW_PATH, "head_branch": "main",
            "event": event, "head_repository": {"full_name": guard.REPO}},
        "actions/runs/42/attempts/2/jobs?per_page=100": {"jobs": [{"name": "publish", "conclusion": "success",
            "steps": [{"name": "PriceRunner handoff commit " + COMMIT, "conclusion": "success"}]}]},
        "commits/" + COMMIT: {"commit": {"message": "PriceRunner handoff 42-2 [skip ci]"}, "files": [
            {"filename": f"{ROOT_PATH}/{f['name']}", "sha": f["sha"], "status": "added"} for f in contents]},
        "actions/runs/10": {"created_at": "2026-12-09T05:00:00Z"},
    }
    def get(path, *, optional=False):
        if path in remote:
            return remote[path]
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": remote.get("active", [])}
        if optional:
            return None
        raise KeyError(path)
    return remote, get


@pytest.mark.parametrize(("timestamp", "expected"), [
    ("2026-12-09T00:01:00Z", "2026-12-08"), ("2026-12-09T04:36:59Z", "2026-12-08"),
    ("2026-12-09T04:37:00Z", "2026-12-09"), ("2026-07-02T00:30:00+01:00", "2026-07-01"),
    ("2026-07-02T05:36:59+01:00", "2026-07-01"), ("2026-07-02T05:37:00+01:00", "2026-07-02"),
    ("2026-03-29T03:30:00Z", "2026-03-28"), ("2026-10-25T04:37:00Z", "2026-10-25"),
])
def test_primary_cutoff_uses_utc_but_pins_the_british_day(timestamp, expected):
    assert guard.due_day(timestamp).isoformat() == expected


def test_valid_current_main_proof_skips_both_fallback_and_queued_capture():
    _, get = source()
    assert guard.sealed_handoff(get, DAY) == "42-2"
    for mode, event, requested in [("watchdog","workflow_run",""), ("producer","schedule",""),
                                   ("producer","workflow_dispatch",str(DAY))]:
        assert guard.plan(mode,event,"10",requested,get)[:2] == (False,str(DAY))


@pytest.mark.parametrize("changes", [
    {"schema":True}, {"source":"other"}, {"requested_from":"2026-12-10"}, {"requested_from":"20261209"},
    {"requested_through":"2026-12-08"}, {"run_id":"41"}, {"run_attempt":"1"}, {"ciphertext_bytes":1},
    {"ciphertext_sha256":"0"*64}, {"extra":"unapproved"},
])
def test_invalid_or_mismatched_receipt_is_not_completion(changes):
    _,get=source(manifest(**changes))
    assert guard.plan("watchdog","schedule","10",get=get)[:2] == (True,str(DAY))


def test_empty_or_tampered_cipher_and_orphan_cannot_suppress_recovery():
    for cipher in (b"", b"X" * len(CIPHER)):
        _,get = source(cipher_body=cipher)
        assert guard.sealed_handoff(get,DAY) is None
    remote,get = source()
    remote[f"contents/{ROOT_PATH}?ref={REV}"].pop()
    assert guard.sealed_handoff(get,DAY) is None


@pytest.mark.parametrize("bad", ["failed","wrong_event","fork","branch","different_file","missing_step","wrong_attempt"])
def test_only_trusted_successful_publication_with_exact_git_blobs_counts(bad):
    remote,get=source(status="failure" if bad=="failed" else "success", event="pull_request" if bad=="wrong_event" else "schedule")
    owner=remote["actions/runs/42/attempts/2"]
    if bad=="fork":owner["head_repository"]["full_name"]="someone/other"
    if bad=="branch":owner["head_branch"]="other"
    if bad=="different_file":remote["commits/"+COMMIT]["files"][0]["sha"]="0"*40
    if bad=="missing_step":remote["actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"].clear()
    if bad=="wrong_attempt":owner["run_attempt"]=1
    assert guard.sealed_handoff(get,DAY) is None


def test_new_wakeup_can_retry_failed_attempt_and_does_not_assume_manual_history_covers_today():
    remote,get=source(status="failure")
    active={"status":"queued","head_branch":"main","event":"workflow_dispatch","display_title":"英国 PriceRunner 密封交接",
            "created_at":"2026-12-09T08:00:00Z","head_repository":{"full_name":guard.REPO}}
    remote["active"]=[active]
    assert guard.plan("watchdog","workflow_run","10",get=get)[0]
    active["display_title"]="PriceRunner daily 2026-12-09"
    assert not guard.plan("watchdog","workflow_run","10",get=get)[0]
    active["status"]="completed"
    assert guard.plan("watchdog","workflow_run","10",get=get)[0]
    active.update(status="in_progress",event="schedule",display_title="regular")
    assert not guard.plan("watchdog","workflow_run","10",get=get)[0]
    active["created_at"]="2026-12-09T00:10:00Z"
    assert guard.plan("watchdog","workflow_run","10",get=get)[0]


def test_fast_followup_does_not_start_a_second_capture_during_publication():
    remote, get = source()
    remote["actions/runs/42/attempts/2"].update(status="in_progress", conclusion=None)
    run, day, reason = guard.plan("watchdog", "workflow_run", "10", get=get)
    assert not run and day == str(DAY) and "尚未结束" in reason
    remote["actions/runs/42/attempts/2"].update(status="completed", conclusion="failure")
    assert guard.plan("watchdog", "workflow_run", "10", get=get)[0]


def test_manual_recheck_and_late_tickets():
    def forbidden(*args,**kwargs):
        pytest.fail("人工查询不应因既有交接而被跳过")
    assert guard.plan("producer","workflow_dispatch","10",get=forbidden)[:2]==(True,"")
    remote,get=source()
    remote["actions/runs/10"]["created_at"]="2026-12-10T08:00:00Z"
    assert guard.plan("producer","workflow_dispatch","10",str(DAY),get)[:2]==(False,str(DAY))
    with pytest.raises(ValueError):
        guard.plan("producer","workflow_dispatch","10","2026-12-11",get)


def test_unavailable_github_state_fails_closed():
    def outage(*args,**kwargs):
        raise RuntimeError("temporary GitHub outage")
    with pytest.raises(RuntimeError):
        guard.plan("watchdog","schedule","10",get=outage)


def test_watchdog_can_only_dispatch_the_main_producer_and_manual_probe_cannot_dispatch():
    wf = ROOT / ".github/workflows"
    watchdog = (wf/"pricerunner-watchdog.yml").read_text(encoding="utf-8")
    producer = (wf/"pricerunner-daily.yml").read_text(encoding="utf-8")
    assert "workflow_run:" not in producer
    for stem,name in [("daily-monitor","Boulanger"),("daily-monitor-currys","Currys"),("daily-monitor-elkjop","Elkjop")]:
        assert f"Daily Price Monitor - {name}" in watchdog
        assert f".github/workflows/{stem}.yml" in watchdog
        assert f"name: Daily Price Monitor - {name}" in (wf/(stem+".yml")).read_text(encoding="utf-8")
    assert "github.event.workflow_run.event == 'schedule'" in watchdog
    assert "github.event.workflow_run.head_repository.full_name == 'Mrjie7205/tvrend-scraper'" in watchdog
    assert "github.event_name != 'workflow_dispatch' && needs.check.outputs.needed == 'true'" in watchdog
    assert "secrets." not in watchdog and "actions/download-artifact" not in watchdog
    assert "actions: write" not in watchdog.split("  dispatch:")[0]
    assert "repos/Mrjie7205/tvrend-scraper/actions/workflows/pricerunner-daily.yml/dispatches" in watchdog
    assert "group: pricerunner-uk-daily" in producer and "needs.plan.outputs.needed == 'true'" in producer
    assert "THROUGH_DAY: ${{ needs.plan.outputs.day || inputs.through_day }}" in producer
    assert "PRICERUNNER_FETCH_IDS" not in producer.split("  capture:")[0]
