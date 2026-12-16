"""用本地裸仓模拟一轮中两个渠道交错到达、失败、重试和过期覆盖。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import weekly_catalog_gate as gate


def git(*args):
    return subprocess.check_output(["git", *map(str, args)]).decode().strip()


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git("init", "-q", "--bare", "remote.git")
    git("init", "-q", "-b", "main", "repo")
    monkeypatch.chdir(tmp_path / "repo")
    git("config", "core.autocrlf", "false")
    git("remote", "add", "origin", tmp_path / "remote.git")
    git("-c","user.name=test","-c","user.email=test@example.invalid","commit","--allow-empty","-qm","base")
    git("push", "origin", "main")
    Path("catalog").mkdir()
    monkeypatch.setattr(gate, "_validate_origin", lambda *a: None)
    monkeypatch.setattr(gate, "timestamp", lambda: datetime(2026,12,16,18,30,tzinfo=timezone.utc))
    for k,v in dict(RUN_ID="12",RUN_ATTEMPT="1",SHA=git("rev-parse","HEAD"),
                    REF="refs/heads/main",REPOSITORY=gate.REPOSITORY).items():
        monkeypatch.setenv("GITHUB_"+k,v)

    def make(market, name, price=999):
        checkpoint = tmp_path / (name + ".json")
        folder = tmp_path / name
        gate.start(market, checkpoint, Path("catalog"))
        channel,cc=gate.MARKETS[market]
        url = "https://www.currys.co.uk/products/tv-12345678.html" if cc=="GB" else "https://www.boulanger.com/ref/123456"
        currency = "GBP" if cc=="GB" else "EUR"
        path = Path("catalog") / (market+"_20261216.csv")
        path.write_text(f"platform,country,scraped_at,url,raw_text,currency,price_local\n"
                        f"{channel},{cc},2026-12-16T18:30:00Z,{url},TV 55,{currency},{price}\n",encoding="utf8")
        gate.stage(market, checkpoint, Path("catalog"), folder)
        path.unlink()
        return folder
    return make


def test_isolated_publication(runner, monkeypatch):
    gb,fr="currys_gb","boulanger_fr"
    first=runner(gb,"first")
    late=runner(gb,"late",888)
    other=runner(fr,"other")
    bad=runner(fr,"wrong")
    next(bad.glob("*.csv")).write_text("incomplete")
    with pytest.raises(ValueError):
        gate.publish(fr,bad)
    gate.publish(gb,first)
    gate.publish(fr,other)
    head=git("rev-parse","HEAD")
    gate.publish(gb,first)
    with pytest.raises(ValueError,match="同日目录"):
        gate.publish(gb,late)
    assert git("rev-parse","HEAD")==head
    assert len(git("ls-tree","-r","--name-only","HEAD").splitlines())==2
    monkeypatch.setenv("GITHUB_REF","refs/heads/test")
    with pytest.raises(ValueError,match="主线"):
        gate.publish(fr,other)


@pytest.mark.parametrize("before,after", [("GBP","EUR"),("Currys","Wrong"),("currys.co.uk","currys.co.uk.invalid"),
                                         ("2026-12-16","2026-12-15")])
def test_invalid_observation(runner,before,after):
    folder=runner("currys_gb","candidate")
    path=next(folder.glob("*.csv"))
    path.write_text(path.read_text().replace(before,after))
    with pytest.raises(ValueError):
        gate.validate(path,"currys_gb",gate.timestamp(),gate.timestamp())
