"""Amazon 按国分票与防覆盖发布；所有网络/源站数据均为离线夹具。"""

from datetime import UTC, date, datetime, timedelta
import asyncio
import csv
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import amazon_artifact_gate as gate
import amazon_recovery as recovery
from amazon_source_limits import observe, retry_until

DAY = date(2026, 12, 16)
NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
START = "2026-12-16T10:00:00+00:00"
END = "2026-12-16T10:25:00+00:00"
FIELDS = [
    "brand_raw",
    "raw_text",
    "url",
    "size_hint_inch",
    "price_hint_eur",
    "price_local",
    "currency",
    "price_eur",
    "platform",
    "country",
    "scraped_at",
    "asin",
]


def csv_file(path, c, amount="300", day=DAY):
    path.mkdir(parents=True, exist_ok=True)
    f = path / f"amazon_{c}_{day:%Y%m%d}.csv"
    with f.open("w", encoding="utf-8-sig", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=FIELDS)
        w.writeheader()
        for n in range(100):
            asin = f"B{n:09d}"
            w.writerow(
                dict(
                    asin=asin,
                    raw_text="Example TV",
                    brand_raw="TCL",
                    country=c.upper(),
                    platform="Amazon",
                    price_local=amount,
                    price_eur=amount,
                    price_hint_eur=amount,
                    currency=("GBP" if c == "gb" else "EUR") if amount else "",
                    url=f"https://www.amazon.{('co.uk' if c == 'gb' else c)}/dp/{asin}",
                    scraped_at=f"{day}T10:10:00Z",
                )
            )
    return f


def artifact(root, c, amount="300", day=DAY):
    d = root / f"amazon-result-{c}"
    f = csv_file(d, c, amount, day)
    start = START.replace(DAY.isoformat(), day.isoformat())
    end = END.replace(DAY.isoformat(), day.isoformat())
    m = {
        "schemaVersion": 1,
        "country": c,
        "runId": "987",
        "runAttempt": "1",
        "headSha": "sample",
        "startedAt": start,
        "finishedAt": end,
        "scrapeOutcome": "success",
        "status": "validated",
        **gate.inspect_csv(f, c, start, end),
    }
    gate.write_json(d / "manifest.json", m)
    return f


def plan(tmp, requested=None, tried=None, holds=None, proofs=None):
    return recovery.plan(
        tmp, DAY, NOW, requested or list(gate.COUNTRIES), tried or {}, proofs or {}, holds or {}
    )


@pytest.fixture
def ids(monkeypatch):
    for key, val in {
        "GITHUB_RUN_ID": "987",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": "sample",
        "GITHUB_REPOSITORY": recovery.REPO,
        "GITHUB_REF": "refs/heads/main",
    }.items():
        monkeypatch.setenv(key, val)


def test_real_day_and_accepted_digest_required(tmp_path):
    csv_file(tmp_path / "catalog", "de")
    csv_file(tmp_path / "catalog", "gb")
    proven = {c: recovery.file_info(tmp_path, c, DAY) for c in ("de", "gb")}
    result = plan(tmp_path, proofs=proven)
    assert result["selected"] == ["it", "es"]
    assert result["markets"]["de"]["status"] == "already_published"
    proven["gb"] = {**proven["gb"], "sha256": "f" * 64}
    assert plan(tmp_path, proofs=proven)["markets"]["gb"]["status"] == "held"
    with pytest.raises(ValueError, match="跨 UTC 日"):
        recovery.plan(tmp_path, DAY, NOW + timedelta(days=1), ["it"], {}, proven, {})
    csv_file(tmp_path / "catalog", "it", day=DAY - timedelta(days=1))
    assert "it" in plan(tmp_path, proofs=proven)["selected"]


def test_country_specific_spacing_cap_and_provider_hold(tmp_path):
    tries = {"gb": [NOW - timedelta(minutes=90)], "it": [NOW - timedelta(hours=i) for i in (4, 7, 10)]}
    p = plan(tmp_path, tried=tries, holds={"es": NOW + timedelta(days=2)})
    assert p["selected"] == ["de"]
    assert (
        p["markets"]["gb"]["reasonCode"] == "cooldown"
        and p["markets"]["it"]["reasonCode"] == "daily_attempt_limit"
    )
    assert p["markets"]["es"]["notBefore"] == (NOW + timedelta(days=2)).isoformat()
    early = NOW.replace(hour=1)
    p = recovery.plan(tmp_path, DAY, early, ["de"], {"de": [early - timedelta(hours=2)]}, {}, {})
    assert p["markets"]["de"]["reasonCode"] == "cooldown" and p["markets"]["de"]["attempts"] == 0


def test_manual_country_set_never_injects_or_expands():
    assert recovery.selected(" es, IT ") == ["it", "es"]
    for value in ("it,it", "gb,when", "*", "it;echo", "it,"):
        with pytest.raises(ValueError):
            recovery.selected(value)


def test_branch_validation_cannot_publish_or_claim_untested_market(tmp_path, ids, monkeypatch):
    a = tmp_path / "artifacts"
    artifact(a, "it")
    artifact(a, "de")
    canon = tmp_path / "main"
    (canon / "catalog").mkdir(parents=True)
    p = plan(canon, ["it", "es"])
    r = recovery.validate(a, tmp_path / "stage", tmp_path / "report", p, "failure")
    assert r["publishFiles"] == ["amazon_it_20261216.csv"] and not r["complete"]
    assert r["markets"]["de"]["status"] == "not_requested" and r["markets"]["es"]["status"] == "failed"
    assert not list((canon / "catalog").iterdir())
    monkeypatch.setenv("GITHUB_REF", "refs/heads/codex/qa")
    with pytest.raises(ValueError, match="仅允许"):
        recovery.publish(canon, a, p, "success")


def test_cross_midnight_and_empty_prices_remain_evidence_only(tmp_path, ids):
    a = tmp_path / "artifacts"
    artifact(a, "it", day=DAY + timedelta(days=1))
    artifact(a, "es", amount="")
    r = recovery.validate(a, tmp_path / "stage", tmp_path / "report", plan(tmp_path, ["it", "es"]), "success")
    assert not r["complete"] and r["publishFiles"] == []
    assert {r["markets"][c]["reasonCode"] for c in ("it", "es")} == {"wrong_observation_day_or_no_price"}


def test_explicit_refusal_stops_context_and_keeps_only_cooldown_fields(tmp_path):
    class Context:
        closed = 0

        def on(self, name, cb):
            assert name == "response"
            self.cb = cb

        async def close(self):
            self.closed += 1

    ctx = Context()
    f = tmp_path / "hold.json"
    observe(ctx, "https://www.amazon.it", f)

    def event(host, status, header=None):
        return SimpleNamespace(
            status=status,
            url="https://" + host + "/private-detail",
            headers={"retry-after": header},
            request=SimpleNamespace(
                resource_type="document",
                method="GET",
                is_navigation_request=lambda: True,
                frame=SimpleNamespace(parent_frame=None),
            ),
        )

    asyncio.run(ctx.cb(event("elsewhere.invalid", 429, "999999")))
    assert not f.exists()
    asyncio.run(ctx.cb(event("amazon.it", 429, "172800")))
    data = json.loads(f.read_bytes())
    assert (
        ctx.closed == 1
        and set(data) == {"status", "scope", "observedAt", "notBefore"}
        and data["status"] == 429
    )
    assert gate.parse_time(data["notBefore"]) - gate.parse_time(data["observedAt"]) == timedelta(days=2)
    assert retry_until(403, None, NOW) == NOW + timedelta(days=1)
    assert retry_until(503, "Fri, 18 Dec 2026 12:00:00 GMT", NOW) == NOW + timedelta(days=2)
    assert retry_until(200, None, NOW) is None


def test_provider_limits_not_lost_when_market_fails(tmp_path, ids, monkeypatch):
    inp = tmp_path / "run.json"
    src = tmp_path / "catalog"
    src.mkdir()
    gate.prepare(inp, "es", "987", "1", "sample", src)
    f = tmp_path / "hold.json"
    data = {"status": 429, "observedAt": START, "notBefore": "2026-12-18T10:00:00+00:00"}
    gate.write_json(f, data)
    monkeypatch.setenv("AMAZON_SOURCE_LIMIT_FILE", str(f))
    a = tmp_path / "artifacts"
    gate.stage(inp, src, a / "amazon-result-es", "failure")
    r = recovery.validate(a, tmp_path / "stage", tmp_path / "report", plan(tmp_path, ["es"]), "failure")
    assert r["markets"]["es"] == {"status": "failed", "reasonCode": "provider_stop", "sourceLimit": data}


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", cwd, *args], text=True, stderr=subprocess.DEVNULL).strip()


def test_local_bare_publication_preserves_prior_countries_replay_and_revert(tmp_path, ids, monkeypatch):
    monkeypatch.setattr(recovery, "require_origin", lambda url: None)  # 隔离裸仓替代生产origin
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    src = tmp_path / "repo"
    src.mkdir()
    git(src, "init", "--initial-branch=main")
    git(src, "config", "user.name", "offline")
    git(src, "config", "user.email", "offline@example.invalid")
    de = csv_file(src / "catalog", "de")
    gb = csv_file(src / "catalog", "gb")
    proven = {c: recovery.file_info(src, c, DAY) for c in ("de", "gb")}
    p = plan(src, ["it", "es"], proofs=proven)
    unchanged = {f: f.read_bytes() for f in (de, gb)}
    git(src, "add", "catalog")
    git(src, "commit", "-m", "baseline")
    git(src, "remote", "add", "origin", str(remote))
    git(src, "push", "origin", "HEAD:main")
    base_tree = git(src, "rev-parse", "HEAD^{tree}")
    a = tmp_path / "artifacts"
    artifact(a, "it")
    r = recovery.publish(src, a, p, "failure")
    assert (
        not r["complete"]
        and r["markets"]["it"]["status"] == "validated"
        and r["markets"]["es"]["status"] == "failed"
    )
    first = git(remote, "rev-parse", "main")
    assert first == git(src, "rev-parse", "HEAD")
    assert list(r["publishFiles"]) == ["amazon_it_20261216.csv"]
    assert all(f.read_bytes() == content for f, content in unchanged.items())
    assert recovery.publish(src, a, p, "failure") == r and git(remote, "rev-parse", "main") == first
    assert recovery.saved_evidence(src, DAY)[0]["it"]["sha256"] == r["markets"]["it"]["sha256"]
    # 仅在本测试自己的裸仓执行回滚，回退新目录及回执后原国家字节不变。
    git(src, "revert", "--no-edit", first)
    git(src, "push", "origin", "HEAD:main")
    assert git(remote, "rev-parse", "main^{tree}") == base_tree


def test_workflow_guards_include_retry_without_changing_original_channels():
    y = (ROOT / ".github/workflows/daily-amazon.yml").read_text(encoding="utf-8")
    assert all(
        x in y
        for x in (
            'cron: "0 4 * * *"',
            'cron: "17 11 * * *"',
            'cron: "43 18 * * *"',
            "group: daily-amazon-catalog",
            "cancel-in-progress: false",
        )
    )
    select, write = y.split("  publish:\n")
    assert "contents: write" not in select and "github.ref == 'refs/heads/main'" in write
    assert "SCRAPER_BROWSER_PROFILE=native" in select and "AMAZON_MIN_PREVIOUS_RATIO" in select


def test_archive_with_wrong_country_url_cannot_count_as_existing_success(tmp_path):
    f = csv_file(tmp_path / "catalog", "de")
    f.write_bytes(f.read_bytes().replace(b"www.amazon.de", b"www.amazon.es"))
    with pytest.raises(ValueError, match="listing_identity"):
        recovery.file_info(tmp_path, "de", DAY)
    assert plan(tmp_path)["markets"]["de"]["reasonCode"] == "existing_catalog_not_verified"


def test_publish_race_keeps_independently_verified_winner_and_other_country(tmp_path, ids, monkeypatch):
    monkeypatch.setattr(recovery, "require_origin", lambda url: None)  # 隔离裸仓替代生产origin
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    src = tmp_path / "repo"
    src.mkdir()
    git(src, "init", "--initial-branch=main")
    (src / "seed").write_text("start", encoding="utf8")
    git(src, "add", "seed")
    git(src, "-c", "user.name=qa", "-c", "user.email=qa@example.invalid", "commit", "-m", "baseline")
    git(src, "remote", "add", "origin", str(remote))
    git(src, "push", "origin", "HEAD:main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-b", "main", str(remote), str(other))
    (src / "catalog").mkdir()
    p = plan(src, ["it", "es"])
    a = tmp_path / "artifacts"
    artifact(a, "it")
    artifact(a, "es")
    incumbent = csv_file(other / "catalog", "it", amount="333")
    info = recovery.file_info(other, "it", DAY)
    gate.write_json(
        other / recovery.LEDGER / DAY.isoformat() / "888-1.json",
        {"observationDay": DAY.isoformat(), "markets": {"it": {"status": "validated", **info}}},
    )
    git(other, "add", "catalog")
    git(
        other,
        "-c",
        "user.name=qa",
        "-c",
        "user.email=qa@example.invalid",
        "commit",
        "-m",
        "approved competing data",
    )
    run = subprocess.run
    race = []

    def push_race(args, *rest, **kwargs):
        if not race and "push" in args and args[-1] == "HEAD:refs/heads/main":
            race.append(True)
            run(["git", "-C", other, "push", "origin", "HEAD:main"], check=True, capture_output=True)
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", push_race)
    monkeypatch.setattr(recovery, "sleep", lambda n: None)
    result = recovery.publish(src, a, p, "success")
    assert race and result["complete"] and result["markets"]["it"]["status"] == "already_published"
    assert result["publishFiles"] == ["amazon_es_20261216.csv"]
    assert (src / "catalog" / incumbent.name).read_bytes() == incumbent.read_bytes()
    assert git(remote, "rev-parse", "main^") == git(other, "rev-parse", "HEAD")


def test_reviewed_candidate_attempt_and_persisted_limit_survive_midnight(tmp_path):
    before = NOW.replace(hour=0, minute=15) - timedelta(hours=1)
    hold = (NOW + timedelta(days=2)).isoformat()
    receipt = {
        "runId": "444",
        "runAttempt": "1",
        "observationDay": before.date().isoformat(),
        "markets": {
            "it": {
                "status": "failed",
                "sourceStartedAt": before.isoformat(),
                "sourceLimit": {"notBefore": hold},
            }
        },
    }
    gate.write_json(tmp_path / recovery.LEDGER / before.date().isoformat() / "444-1.json", receipt)
    activity = {c: {} for c in gate.COUNTRIES}
    evidence, holds = recovery.saved_evidence(tmp_path, DAY, activity)
    assert activity["it"] == {("444", "1"): before}
    assert holds["it"] == gate.parse_time(hold) and not evidence
    result = plan(tmp_path, ["it"], {"it": list(activity["it"].values())}, holds)
    assert result["markets"]["it"]["status"] == "held" and result["markets"]["it"]["attempts"] == 0


def test_only_named_public_remote_is_writable():
    recovery.require_origin("https://github.com/Mrjie7205/tvrend-scraper.git")
    for url in [
        "https://example.invalid/Mrjie7205/tvrend-scraper",
        "https://github.com/other/tvrend-scraper.git",
        "file:///tmp/other",
    ]:
        with pytest.raises(ValueError, match="origin"):
            recovery.require_origin(url)


def test_partial_job_rerun_never_uses_a_previous_capture_plan(ids, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["recover", "check-day"])
    monkeypatch.setenv(
        "AMAZON_PLAN", json.dumps({"runId": "987", "runAttempt": "0", "observationDay": DAY.isoformat()})
    )
    start = tmp_path / "start"
    monkeypatch.setenv("AMAZON_SOURCE_START_FILE", str(start))
    with pytest.raises(ValueError, match="计划不属于"):
        recovery.main()
    assert not start.exists()


def test_only_top_level_market_navigation_and_explicit_delivery_post_can_suspend_a_country():
    from amazon_source_limits import source_scope

    def event(kind, path, method="GET", subframe=False, host="www.amazon.it"):
        req = SimpleNamespace(
            resource_type=kind,
            method=method,
            is_navigation_request=lambda: kind == "document",
            frame=SimpleNamespace(parent_frame=object() if subframe else None),
        )
        return SimpleNamespace(url="https://" + host + path, request=req, status=403)

    assert source_scope(event("document", "/s?k=tv"), "amazon.it") == "target_document"
    assert source_scope(event("document", "/dp/B000000001", subframe=True), "amazon.it") is None
    assert source_scope(event("xhr", "/gp/metrics"), "amazon.it") is None
    assert (
        source_scope(event("fetch", "/portal-migration/hz/glow/address-change", method="POST"), "amazon.it")
        == "delivery_request"
    )
    assert (
        source_scope(
            event("fetch", "/portal-migration/hz/glow/address-change/support", method="POST"), "amazon.it"
        )
        is None
    )
    assert (
        source_scope(event("fetch", "/portal-migration/hz/glow/address-change", method="GET"), "amazon.it")
        is None
    )
    assert source_scope(event("document", "/s?k=tv", host="www.amazon.es"), "amazon.it") is None


def test_late_preflight_and_cancelled_preparation_do_not_count_as_a_new_source_attempt(monkeypatch):
    def api(path):
        if "workflows/" in path:
            return {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "id": 987,
                        "run_attempt": 1,
                        "event": "schedule",
                        "head_branch": "main",
                        "head_repository": {"full_name": recovery.REPO},
                        "head_sha": "sample",
                        "status": "completed",
                        "created_at": "2026-12-15T23:59:59Z",
                    }
                ],
            }
        jobs = []
        for c, stamp, outcome in (
            ("de", "2026-12-15T23:59:59Z", "success"),
            ("it", "2026-12-16T00:00:00Z", "failure"),
            ("es", "2026-12-16T00:00:00Z", "skipped"),
        ):
            jobs.append(
                {
                    "name": f"Scrape amazon_{c}",
                    "steps": [
                        {"name": "核对票据、当前尝试及 UTC 日期"},
                        {"name": "Scrape Amazon catalog", "started_at": stamp, "conclusion": outcome},
                    ],
                }
            )
        return {"jobs": jobs, "total_count": len(jobs)}

    monkeypatch.setattr(recovery, "gh", api)
    tried, _ = recovery.recent_activity(DAY, "main", "988", "1")
    assert set(tried["de"]) == {("987", "1")} and not tried["it"] and not tried["es"]


def test_independent_main_receipt_recovers_retry_after_if_git_publication_failed(tmp_path, monkeypatch):
    import io
    import zipfile

    stats = {
        "runId": "987",
        "runAttempt": "1",
        "headSha": "sample",
        "markets": {
            "it": {
                "status": "failed",
                "sourceLimit": {"status": 429, "observedAt": START, "notBefore": "2026-12-19T10:00:00Z"},
            },
            "es": {"status": "failed", "reasonCode": "missing_or_invalid_artifact"},
        },
    }
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("report.json", json.dumps(stats))

    def api(path, *, binary=False):
        return body.getvalue() if binary else {"artifacts": [{"name": "amazon-validation-987-1", "id": 12}]}

    monkeypatch.setattr(recovery, "gh", api)
    holds = {}
    runs = [("987", 1, "sample", ["it", "es"])]
    ok, uncertain = recovery.prior_evidence(tmp_path, runs, DAY, {}, holds)
    assert not ok and uncertain == {"es"}
    p = recovery.plan(tmp_path, DAY, NOW, ["de", "it", "es"], {}, {}, holds, uncertain)
    assert p["selected"] == ["de"] and p["markets"]["it"]["notBefore"] == "2026-12-19T10:00:00+00:00"
    assert p["markets"]["es"]["reasonCode"] == "unverified_previous_source_result"
    monkeypatch.setattr(recovery, "gh", lambda path: {"artifacts": []})
    assert recovery.prior_evidence(tmp_path, runs, DAY, {}, {}) == ({}, {"it", "es"})
