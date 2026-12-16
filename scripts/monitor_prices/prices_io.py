"""价格 CSV 读写 + 历史价格查表。

输入清单:mapping/channel_links.csv(6 列:brand,model,country,platform,url,active;
由上游私库匹配后推入,active=true 才抓)。

输出:raw/prices.csv;每次抓完按 Date 只保留最近 N 天(滚动窗口,N 由环境变量
PRICES_KEEP_DAYS 控制,默认 45)——完整历史由私库 enrich 留存,public 只当近窗。
Actions 设置 PRICE_PUBLICATION_DIR 后只输出本轮产物，主表由独立发布阶段统一合并。
"""
from __future__ import annotations

import csv
import math
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

# 价格滚动窗口:public 只保留最近这么多天(完整历史在私库)。可用 PRICES_KEEP_DAYS 覆盖。
# 45(非 30):给私库 enrich 连续失败留更宽容错垫,降低"超窗永久丢史"风险。
DEFAULT_KEEP_DAYS = 45

# 列结构保持跟 TV_Price_Monitor 一致,便于历史数据无缝拼接
LEGACY_PRICES_COLUMNS = (
    "Date",
    "Time",
    "Brand",
    "Product Name",
    "Country",
    "Platform",
    "Price",
    "Currency",
    "Page Title",
    "Status",
    "Price_Trend",
)
EVIDENCE_COLUMNS = ("Source URL", "Final URL", "Source Ref", "Observation Source",
                    "Seller", "Condition", "Availability")
PRICES_COLUMNS = LEGACY_PRICES_COLUMNS + EVIDENCE_COLUMNS


def _root() -> Path:
    """Channel-Prices/ 目录绝对路径。"""
    return Path(__file__).resolve().parents[2]


def channel_links_path() -> Path:
    return _root() / "mapping" / "channel_links.csv"


def prices_csv_path() -> Path:
    return _root() / "raw" / "prices.csv"


def _boulanger_catalog_titles(catalog_dir):
    from .boulanger_identity import product_ref

    titles = {}
    for path in sorted(catalog_dir.glob("boulanger_fr_????????.csv"), reverse=True):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                ref, title = product_ref(row.get("url")), (row.get("raw_text") or "").strip()
                if ref and title:
                    titles.setdefault(ref, title)
    return titles


def load_active_skus() -> list[dict]:
    """读 channel_links.csv 里 active=true 的 SKU。channel_links 不存在则返回空 list。

    Returns:
        list of dicts with keys: brand, product_name, country, platform, url
    """
    out: list[dict] = []
    src = channel_links_path()
    if not src.exists():
        print("[load] 无 channel_links.csv,跳过本次抓取(上游私库尚未推入清单)")
        return out
    total_rows = 0
    active_rows = 0
    skipped_no_url = 0
    catalog_titles = None
    with src.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            total_rows += 1
            if str(row.get("active", "true")).strip().lower() not in ("true", "1", "yes"):
                continue
            active_rows += 1
            url = (row.get("url") or "").strip()
            if not url:
                skipped_no_url += 1
                continue
            platform = (row.get("platform") or "").strip()
            sku_name = (row.get("sku") or "").strip()
            model_name = (row.get("model") or "").strip()
            # Elkjop 的 SKU 经常把尺寸与系列拆开；使用已匹配的尺寸化 model 避免不同尺寸被聚合去重。
            product_name = model_name if platform.lower() == "elkjop" else (sku_name or model_name)
            evidence = {}
            if platform.casefold() == "boulanger":
                from .boulanger_identity import product_ref
                if catalog_titles is None:
                    catalog_titles = _boulanger_catalog_titles(src.parent.parent / "catalog")
                product_name = model_name or sku_name
                evidence = {"model": model_name, "retail_sku": sku_name,
                            "reference_title": catalog_titles.get(product_ref(url), "")}
            out.append({
                "brand": (row.get("brand") or "").strip(),
                "product_name": product_name,
                "country": (row.get("country") or "FR").strip().upper(),
                "platform": platform,
                "url": url,
                **evidence,
            })
    if total_rows and active_rows and not out:
        raise RuntimeError(
            f"channel_links.csv 有 {total_rows} 行、{active_rows} 行 active=true，"
            f"但可抓 SKU 为 0（无 URL 行 {skipped_no_url}）。请检查清单 schema/读取逻辑。"
        )
    print(
        f"[load] channel_links.csv → {len(out)} active SKU "
        f"(rows={total_rows}, active={active_rows}, no_url={skipped_no_url})"
    )
    return out


def comparison_name(name, platform, ref="", seller=""):
    if str(platform).casefold() != "boulanger":
        return name
    if not ref or not seller:
        return ""
    merchant = str(seller).casefold().strip()
    # 同一商户在商品卡使用标识，在商品页使用展示名。
    if merchant == "electro_network":
        merchant = "electro network"
    return f"{name}|{ref}|{merchant}"


def load_latest_historical_prices() -> dict[str, float]:
    """{name}_{country}_{platform} → 最近一次有效 Success 价格。

    用来给本轮抓到的价格打 price_trend(降价 / 涨价 / 持平 / 新上线)。

    扫描 raw/ 下所有 prices*.csv:
      - 主表 prices.csv
      - 任何归档 prices_<period>.csv(冷启动的 prices_2026_q1_q2.csv 也算)
    按 Date + Time 比较观测时间，不把文件修改时间或回补追加顺序当作报价新旧。
    同一时刻仍保留原有后行优先语义；原始文件中的不同报价不受本查表影响。
    """
    out: dict[str, float] = {}
    latest_at: dict[str, datetime] = {}
    raw_dir = _root() / "raw"
    if not raw_dir.exists():
        return out

    sources = sorted(raw_dir.glob("prices*.csv"), key=lambda p: (p.name == "prices.csv", p.name))
    if not sources:
        return out

    n_total = 0
    for src in sources:
        try:
            with src.open("r", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    if row.get("Status") != "Success":
                        continue
                    p = row.get("Price")
                    if not p:
                        continue
                    try:
                        price = float(p)
                        observed_at = datetime.strptime(
                            f"{(row.get('Date') or '').strip()} {(row.get('Time') or '00:00:00').strip()}",
                            "%Y-%m-%d %H:%M:%S",
                        )
                        if not math.isfinite(price) or price <= 0:
                            continue
                    except (TypeError, ValueError):
                        continue
                    name = comparison_name(row.get("Product Name"), row.get("Platform"), row.get("Source Ref"), row.get("Seller"))
                    if not name:
                        continue
                    key = f"{name}_{row.get('Country')}_{row.get('Platform')}"
                    if key not in latest_at or observed_at >= latest_at[key]:
                        latest_at[key] = observed_at
                        out[key] = price
                    n_total += 1
        except Exception as e:
            print(f"[hist] {src.name} 读取异常: {e}")
            continue
    print(f"[hist] 扫了 {len(sources)} 个 prices*.csv,共 {n_total} 条 Success,"
          f"压缩成 {len(out)} 个 (model, country, platform) 的最新价")
    return out


def compute_price_trend(name: str, country: str, platform: str, new_price: float,
                        hist: dict[str, float]) -> str:
    key = f"{name}_{country}_{platform}"
    old = hist.get(key)
    if old is None:
        return "新上线"
    if new_price < old:
        return "降价"
    if new_price > old:
        return "涨价"
    return "持平"


def load_latest_historical_observations() -> dict[tuple[str, str, str, str], dict]:
    """按型号/国家/渠道/原币种冻结最近成功观测；旧11列主表不能证明同一 listing。"""
    latest = {}
    sources = sorted((_root() / "raw").glob("prices*.csv"), key=lambda p: (p.name == "prices.csv", p.name))
    for source in sources:
        with source.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("Status") != "Success":
                    continue
                try:
                    stamp = datetime.strptime(f"{row.get('Date', '')} {row.get('Time') or '00:00:00'}", "%Y-%m-%d %H:%M:%S")
                except (TypeError, ValueError):
                    continue
                # 最新成功行若含零值/坏价，保留其基线状态让比较跳过；不偷偷退回更旧正价。
                try:
                    price = float(row.get("Price", ""))
                    if not math.isfinite(price):
                        price = None
                except (TypeError, ValueError):
                    price = None
                currency = (row.get("Currency") or "").strip().upper()
                if not currency:
                    continue
                name = comparison_name(row.get("Product Name"), row.get("Platform"), row.get("Source Ref"), row.get("Seller"))
                if not name:
                    continue
                key = (name, (row.get("Country") or "").strip(), (row.get("Platform") or "").strip(), currency)
                value = {"price": price, "currency": currency, "observed_at": stamp.isoformat() + "+00:00", "source_file": source.name,
                         "identity_precision": "listing_ref_seller_currency" if row.get("Source Ref") and row.get("Platform") == "Boulanger" else "model_country_platform_currency"}
                if key not in latest or value["observed_at"] >= latest[key]["observed_at"]:
                    latest[key] = value
    return latest


class FrozenPriceHistory(dict):
    """保持旧浮点价字典接口，另挂只读使用的本轮历史快照。"""
    def __init__(self, prices: dict, observations: dict):
        super().__init__(prices)
        self.observations = observations


def append_prices(rows: Iterable[dict]) -> None:
    """本地追加主表；Actions 只交接本轮观测，避免携带旧主表覆盖远端。"""
    rows = list(rows)
    publication_dir = os.environ.get("PRICE_PUBLICATION_DIR", "")
    if publication_dir:
        # 延迟导入避免发布模块复用本文件列契约时形成循环依赖。
        from price_publication import PublicationError, RunIdentity, write_run_artifact

        try:
            max_skus = int(os.environ.get("MONITOR_MAX_SKUS", "0") or "0")
        except ValueError as exc:
            raise PublicationError("MONITOR_MAX_SKUS 不是非负整数") from exc
        manifest = write_run_artifact(
            rows, Path(publication_dir), RunIdentity.from_environment(os.environ), max_skus=max_skus,
        )
        print(f"[write] 本轮产物 {manifest['row_count']} 行 → {publication_dir}，等待独立发布")
        return
    if not rows:
        return
    path = prices_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists()
    if not write_header:
        # 本地旧 11 列价格文件先原子扩表，不能直接在旧表头后追加更宽的行。
        with path.open(encoding="utf-8-sig", newline="") as src:
            reader = csv.DictReader(src)
            if tuple(reader.fieldnames or ()) == LEGACY_PRICES_COLUMNS:
                from tempfile import NamedTemporaryFile
                with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                        dir=path.parent, delete=False) as tmp:
                    writer = csv.DictWriter(tmp, fieldnames=PRICES_COLUMNS)
                    writer.writeheader()
                    writer.writerows(reader)
                upgraded = tmp.name
            elif tuple(reader.fieldnames or ()) == PRICES_COLUMNS:
                upgraded = None
            else:
                raise ValueError("价格文件表头无法识别")
        if upgraded:
            os.replace(upgraded, path)
    with path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=PRICES_COLUMNS)
        if write_header:
            writer.writeheader()
        for r in rows:
            writer.writerow({c: r.get(c, "") for c in PRICES_COLUMNS})
    print(f"[write] 追加 {len(rows)} 行 → {path.relative_to(_root().parent)}")


def trim_prices_window(keep_days: int | None = None) -> None:
    """把 raw/prices.csv 只保留最近 keep_days 天(按 Date 列 YYYY-MM-DD)。

    public 仓只当"近窗",完整历史由私库 enrich 每天并入留存——private 同步频率(每天)
    远高于本窗口(默认 45 天),且 merge 是整行去重幂等。
    keep_days 默认读环境变量 PRICES_KEEP_DAYS,否则 45。别设太短(<14):price_trend
    需要每个 SKU 有近期价做基线。Date 解析不出的行保守保留(不误删)。
    """
    if os.environ.get("PRICE_PUBLICATION_DIR"):
        # 窗口必须依据发布时的最新主表；抓取机上的旧副本不能决定远端删哪些行。
        print("[trim] Actions 产物模式：由独立发布阶段统一整理价格窗口")
        return
    if keep_days is None:
        try:
            keep_days = int(os.environ.get("PRICES_KEEP_DAYS", DEFAULT_KEEP_DAYS))
        except (TypeError, ValueError):
            keep_days = DEFAULT_KEEP_DAYS

    path = prices_csv_path()
    if not path.exists():
        return
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = reader.fieldnames or list(PRICES_COLUMNS)
    if not rows:
        return

    def _date(r):
        try:
            return datetime.strptime((r.get("Date") or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    parsed = [(_date(r), r) for r in rows]
    dates = [d for d, _ in parsed if d is not None]
    if not dates:
        return  # 全部 Date 解析不出 → 不动,避免误删
    cutoff = max(dates) - timedelta(days=keep_days)
    kept = [r for d, r in parsed if d is None or d >= cutoff]  # 解析不出的保守保留
    n_drop = len(rows) - len(kept)
    if n_drop <= 0:
        return

    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)
    print(f"[trim] prices.csv 只留最近 {keep_days} 天(≥{cutoff}):删 {n_drop} 行,留 {len(kept)} 行")
