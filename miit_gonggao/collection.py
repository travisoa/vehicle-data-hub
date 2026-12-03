#!/usr/bin/env python3
"""统一采集公告参数页、解析字段和下载记录，供网站只读构建派生库。

默认种子来自减免车辆购置税目录最新批次的乘用车条目；目录顺序确定，因而每次可复现。
每个公告型号会查询所有正式公告批次。PDF 路径按“产品商标/目录车型/公告批次”分类，
数据库保留目录来源、公告接口原始记录、PDF 校验结果以及坐标解析后的公告参数。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_ROOT = Path(os.environ.get(
    "VEHICLE_DATA_HUB_ROOT", str(Path(__file__).resolve().parent.parent)
)).expanduser().resolve()
if not (UPSTREAM_ROOT / "miit_gonggao").is_dir():
    raise SystemExit(
        "未找到上游 vehicle-data-hub。请设置 VEHICLE_DATA_HUB_ROOT 指向其项目根目录。"
    )
for _path in (UPSTREAM_ROOT, Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from miit_gonggao import core, republished  # noqa: E402
from miit_gonggao.announcement_source import OFFICIAL, AnnouncementSource, EvidenceOfficialSource  # noqa: E402
from miit_gonggao.collection_run import PRODUCT_OUTCOMES, CollectionRun, unfinished_runs  # noqa: E402
from miit_gonggao.review_export import lookup_catalog, parse_gonggao_pdf  # noqa: E402

CATALOG_NAME = "减免车辆购置税的新能源汽车车型目录"
DEFAULT_CATALOG_DB = UPSTREAM_ROOT / "data" / "jianmian_catalog.sqlite"
DEFAULT_SITE_DB = UPSTREAM_ROOT / "data" / "announcement_site.sqlite"
# 下载记录与 PDF 均由本项目维护，relative_path 相对 UPSTREAM_ROOT。
DEFAULT_DOWNLOAD_ROOT = UPSTREAM_ROOT / "downloads" / "announcement_site"


@contextmanager
def database_lock(site_db: Path):
    """所有采集命令共用同一真实数据库路径的排他锁。"""
    site_db = site_db.expanduser().resolve()
    lock_path = site_db.with_name(site_db.name + ".ingestion.lock")
    with lock_path.open("a+b") as handle:
        try:
            if os.name == "nt":
                if lock_path.stat().st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"另一个采集进程持有锁：{lock_path}") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def refresh_collection_status(db_path: Path | None, *, catalog_db: Path, pdf_root: Path,
                              cache_dir: Path | None = None,
                              run_id: int | None = None, reason: str = "collection") -> None:
    """已提交批次的统计收尾；失败不得掩盖采集结果或原始中断异常。

    只在批次收尾调用，不放入逐产品下载事务。无文件的内存库没有持久快照。
    """
    if db_path is None:
        return
    try:
        from miit_gonggao.collection_status import refresh_after_collection

        refresh_after_collection(db_path, catalog_db=catalog_db, pdf_root=pdf_root, cache_dir=cache_dir,
                                 run_id=run_id, reason=reason)
    except Exception as exc:
        print(f"收录统计更新失败（采集记录已保留，旧统计可能过期）：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS ingestion_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    selector_json TEXT NOT NULL,
    selected_models INTEGER NOT NULL,
    query_failures INTEGER NOT NULL DEFAULT 0,
    download_failures INTEGER NOT NULL DEFAULT 0,
    non_pdf_documents INTEGER NOT NULL DEFAULT 0,
    awaiting_effective INTEGER NOT NULL DEFAULT 0,
    parse_failures INTEGER NOT NULL DEFAULT 0,
    publish_failures INTEGER NOT NULL DEFAULT 0,
    image_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS brands (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS vehicles (
    id INTEGER PRIMARY KEY,
    market_name TEXT NOT NULL,
    announcement_model_code TEXT NOT NULL UNIQUE,
    catalog_name TEXT NOT NULL,
    catalog_batch TEXT NOT NULL,
    catalog_category TEXT NOT NULL,
    catalog_seq TEXT,
    catalog_company TEXT
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    batch TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY,
    source_product_id TEXT NOT NULL UNIQUE,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id),
    brand_id INTEGER REFERENCES brands(id),
    batch_id INTEGER REFERENCES batches(id),
    company TEXT,
    trademark TEXT,
    model_code TEXT NOT NULL,
    product_name TEXT,
    raw_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    announcement_id INTEGER NOT NULL UNIQUE REFERENCES announcements(id),
    relative_path TEXT NOT NULL UNIQUE,
    is_pdf INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    sha256 TEXT,
    downloaded_at TEXT NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS announcement_fields (
    announcement_id INTEGER PRIMARY KEY REFERENCES announcements(id),
    fields_json TEXT NOT NULL,
    parse_error TEXT
);
CREATE TABLE IF NOT EXISTS announcement_observations (
    id INTEGER PRIMARY KEY,
    source_product_id TEXT NOT NULL,
    model_code TEXT NOT NULL,
    batch TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    relative_path TEXT,
    is_pdf INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    sha256 TEXT,
    fields_json TEXT,
    parse_error TEXT,
    status TEXT NOT NULL,
    error TEXT,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observations_product_batch
    ON announcement_observations(source_product_id, batch);
CREATE TABLE IF NOT EXISTS run_models (
    run_id INTEGER NOT NULL REFERENCES ingestion_runs(id),
    sort_order INTEGER NOT NULL,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id),
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    PRIMARY KEY (run_id, vehicle_id)
);
CREATE INDEX IF NOT EXISTS idx_announcements_vehicle ON announcements(vehicle_id);
CREATE INDEX IF NOT EXISTS idx_announcements_brand ON announcements(brand_id);
CREATE INDEX IF NOT EXISTS idx_announcements_batch ON announcements(batch_id);
CREATE INDEX IF NOT EXISTS idx_vehicles_market_name ON vehicles(market_name);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """创建业务库表，并为既有数据库补齐可向后兼容的运行状态列。"""
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(ingestion_runs)")}
    for column in ("awaiting_effective", "parse_failures", "publish_failures", "image_failures"):
        if column not in columns:
            # 历史轮次没有分项统计，NULL 表示未知，不能伪造为零。
            definition = "INTEGER NOT NULL DEFAULT 0" if column == "awaiting_effective" else "INTEGER"
            conn.execute(f"ALTER TABLE ingestion_runs ADD COLUMN {column} {definition}")


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def safe_part(value: object) -> str:
    return core.safe_part(str(value or "未分类"))


def latest_catalog_batch(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT batch FROM catalog_rows WHERE catalog = ? "
        "ORDER BY CAST(batch AS INTEGER) DESC LIMIT 1",
        (CATALOG_NAME,),
    ).fetchone()
    if not row:
        raise RuntimeError(f"目录库中没有 {CATALOG_NAME}；请先运行 jianmian sync")
    return str(row[0])


def select_models(
    catalog_db: Path,
    limit: int,
    catalog_batch: str | None = None,
    *,
    offset: int = 0,
    all_categories: bool = False,
    through_earlier_batches: bool = False,
    site_db: Path | None = None,
    exclude_existing: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    conn = sqlite3.connect(catalog_db)
    conn.row_factory = sqlite3.Row
    try:
        batch = catalog_batch or latest_catalog_batch(conn)
        category_clause = "" if all_categories else "AND category = '乘用车'"
        batch_clause = "CAST(batch AS INTEGER) <= CAST(? AS INTEGER)" if through_earlier_batches else "batch = ?"
        existing_clause = ""
        if exclude_existing and site_db and site_db.exists():
            conn.execute("ATTACH DATABASE ? AS announcement_site", (str(site_db),))
            existing_clause = (
                "AND NOT EXISTS (SELECT 1 FROM announcement_site.vehicles existing "
                "WHERE existing.announcement_model_code = catalog_rows.model_code)"
            )
        rows = conn.execute(
            "WITH candidates AS ("
            "  SELECT id, catalog, batch, category, seq, company, trademark, model_code, common_name, "
            "         ROW_NUMBER() OVER (PARTITION BY model_code "
            "             ORDER BY CAST(batch AS INTEGER) DESC, id) AS duplicate_rank "
            f"  FROM catalog_rows WHERE catalog = ? AND {batch_clause} AND model_code <> '' "
            f"  {category_clause}"
            f"  {existing_clause}"
            ") "
            "SELECT id, catalog, batch, category, seq, company, trademark, model_code, common_name "
            "FROM candidates WHERE duplicate_rank = 1 "
            "ORDER BY CAST(batch AS INTEGER) DESC, "
            "CASE category WHEN '乘用车' THEN 0 WHEN '专用车' THEN 1 WHEN '客车' THEN 2 "
            "WHEN '货车' THEN 3 ELSE 4 END, CAST(seq AS INTEGER), id LIMIT ? OFFSET ?",
            (CATALOG_NAME, batch, limit, offset),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        scope = f"第{batch}批及更早目录" if through_earlier_batches else f"第{batch}批目录"
        raise RuntimeError(f"{scope}中没有符合条件且未跳过的公告型号")
    label = f"{batch}及更早" if through_earlier_batches else batch
    return label, [{key: str(row[key] or "") for key in row.keys()} for row in rows]


def select_models_from_file(
    catalog_db: Path, list_path: Path, limit: int | None = None
) -> tuple[str, list[dict[str, str]]]:
    """按外部型号清单选取候选，字段与 select_models 对齐。

    清单一行一个车辆型号，`#` 开头为注释——正是 build_site_db.py 产出的
    catalog_gap_*.txt 的格式，让「盘点缺口 -> 补采」成为闭环。
    """
    wanted: list[str] = []
    seen: set[str] = set()
    for line in list_path.read_text(encoding="utf-8").splitlines():
        code = line.strip().upper()
        if not code or code.startswith("#") or code in seen:
            continue
        seen.add(code)
        wanted.append(code)
    if not wanted:
        raise RuntimeError(f"清单里没有可用的车辆型号：{list_path}")

    conn = sqlite3.connect(catalog_db)
    conn.row_factory = sqlite3.Row
    try:
        found: dict[str, dict[str, str]] = {}
        for start in range(0, len(wanted), 500):  # 分批，避免 SQL 变量数超限
            chunk = wanted[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                "WITH candidates AS (SELECT id, catalog, batch, category, seq, company, trademark, "
                "   model_code, common_name, ROW_NUMBER() OVER (PARTITION BY UPPER(model_code) "
                "     ORDER BY CAST(batch AS INTEGER) DESC, id) AS duplicate_rank "
                f"  FROM catalog_rows WHERE UPPER(model_code) IN ({placeholders})) "
                "SELECT id, catalog, batch, category, seq, company, trademark, model_code, common_name "
                "FROM candidates WHERE duplicate_rank = 1",
                chunk,
            ):
                found[str(row["model_code"] or "").upper()] = {k: str(row[k] or "") for k in row.keys()}
    finally:
        conn.close()

    missing = [code for code in wanted if code not in found]
    if missing:
        print(f"清单中 {len(missing)} 个型号不在目录库里，已跳过：{', '.join(missing[:5])}"
              f"{' ...' if len(missing) > 5 else ''}", file=sys.stderr)
    selected = [found[code] for code in wanted if code in found]
    if not selected:
        raise RuntimeError(f"清单里的型号在目录库中一个都没找到：{list_path}")
    if limit:
        selected = selected[:limit]
    return f"清单{list_path.name}", selected


def validate_frozen_models(path: Path, expected_sha256: str, *, offset: int = 0,
                           limit: int | None = None) -> dict[str, Any]:
    """校验原文清单并切片；不改写型号、不查网络、不依赖目录库。"""
    raw = path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) or actual != expected_sha256.lower():
        raise ValueError("冻结型号清单 SHA256 不匹配")
    if offset < 0 or (limit is not None and limit < 1):
        raise ValueError("offset 不得小于 0，limit 必须大于 0")
    models = raw.decode("utf-8").splitlines()
    if not models or any(not model or model != model.strip() for model in models):
        raise ValueError("冻结型号清单存在空行或首尾空白")
    if len(set(models)) != len(models):
        raise ValueError("冻结型号清单存在重复字面值")
    # 现有采集器按大写核对接口型号；冲突必须先解决，不能静默合并。
    if len({model.upper() for model in models}) != len(models):
        raise ValueError("冻结型号清单存在大小写冲突")
    if offset >= len(models):
        raise ValueError("offset 超出冻结清单范围")
    selected = models[offset:offset + limit if limit is not None else None]
    return {"sha256": actual, "total_models": len(models), "offset": offset,
            "limit": limit, "selected_count": len(selected), "models": selected}


def derive_catalog_category(model_code: str, product_name: str) -> str:
    """在变更公示型号不属于新能源目录时，用公告型号类别码提供最小分类。"""
    match = re.match(r"^[A-Za-z]+(\d)", model_code or "")
    if not match:
        return "未分类"
    code = match.group(1)
    if code in {"2", "7"}:
        return "乘用车"
    if code == "6":
        return "客车" if "客车" in product_name else "乘用车"
    if code in {"1", "3", "4"}:
        return "货车"
    if code == "5":
        return "专用车"
    return "未分类"


def _catalog_item(catalog_db: Path, model_code: str) -> dict[str, str] | None:
    # 用 closing 而不是 `with sqlite3.connect(...)`：后者只提交或回滚事务，从不关闭
    # 连接；本函数在变更公示模式下逐行调用，泄漏的连接与文件描述符会一直累积。
    with closing(sqlite3.connect(catalog_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT catalog, batch, category, seq, company, trademark, model_code, common_name "
            "FROM catalog_rows WHERE UPPER(model_code) = UPPER(?) "
            "ORDER BY CAST(batch AS INTEGER) DESC, id DESC LIMIT 1",
            (model_code,),
        ).fetchone()
    if not row:
        return None
    return {key: str(row[key] or "") for key in row.keys()}


def requested_interval(args: argparse.Namespace) -> tuple[float, float] | None:
    minimum, maximum = getattr(args, "min_interval", None), getattr(args, "max_interval", None)
    if minimum is None and maximum is None:
        return None
    if minimum is None or maximum is None:
        raise ValueError("--min-interval 和 --max-interval 必须同时提供")
    if not (math.isfinite(minimum) and math.isfinite(maximum) and 0 < minimum <= maximum):
        raise ValueError("请求间隔必须为有限数且满足 0 < min <= max")
    return minimum, maximum


@dataclass
class RequestPace:
    requested: tuple[float, float] | None
    default: tuple[float, float]
    warning: str = ""

    def slow_down(self, status: str) -> None:
        core.set_request_interval(self.default)
        self.warning = f"发生 {status}，本次执行后续请求恢复默认间隔 {self.default[0]}–{self.default[1]} 秒"


@contextmanager
def request_pace(args: argparse.Namespace):
    """只覆盖本进程的请求间隔，退出时一律恢复；不改 core.py 默认值。"""
    original = core.REQUEST_MIN_INTERVAL
    pace = RequestPace(requested_interval(args), original)
    try:
        if pace.requested is not None:
            core.set_request_interval(pace.requested)
        yield pace
    finally:
        core.set_request_interval(original)


def _begin_frozen_model(conn: sqlite3.Connection, run: CollectionRun,
                        index: int, item: dict[str, str], total: int) -> int:
    """仅调度线程认领型号并写入 SQLite；工作线程不接触业务库。"""
    conn.execute(
        "INSERT INTO vehicles(market_name, announcement_model_code, catalog_name, catalog_batch, "
        "catalog_category, catalog_seq, catalog_company) VALUES ('',?,'冻结型号清单','','','','') "
        "ON CONFLICT(announcement_model_code) DO NOTHING", (item["model_code"],))
    vehicle_id = int(conn.execute("SELECT id FROM vehicles WHERE announcement_model_code=?",
                                 (item["model_code"],)).fetchone()[0])
    run.begin_model(index, vehicle_id)
    print(f"[{index}/{total}] {item['common_name']} / {item['model_code']}", flush=True)
    return vehicle_id


def _collect_frozen_query_workers(conn: sqlite3.Connection, run: CollectionRun,
                                   selected: list[dict[str, str]], source: AnnouncementSource,
                                   workers: int, pace: RequestPace) -> tuple[int, int]:
    """有界并发查询，按冻结顺序单写结果；熔断后收齐已认领的在途查询。"""
    def query(model: str) -> list[dict[str, Any]]:
        try:
            return [row for row in source.query(model) if str(row.get("clxh") or "") == model]
        except Exception:
            # 不等主线程消费较早型号的结果，失败线程立即恢复全局保守节流。
            pace.slow_down("query_failed")
            raise

    attempted = announcements = consecutive_failures = 0
    stopped = False
    models = iter(enumerate(selected, start=1))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="frozen-query") as pool:
        pending = deque()

        def submit() -> bool:
            nonlocal attempted
            item_with_index = next(models, None)
            if item_with_index is None:
                return False
            index, item = item_with_index
            vehicle_id = _begin_frozen_model(conn, run, index, item, len(selected))
            pending.append((item["model_code"], vehicle_id, pool.submit(query, item["model_code"])))
            attempted += 1
            return True

        for _ in range(workers):
            if not submit():
                break
        while pending:
            model_code, vehicle_id, future = pending.popleft()
            try:
                rows = future.result()
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                run.query_failed(vehicle_id, message)
                print(f"  {model_code} 查询失败：{message}", file=sys.stderr, flush=True)
                consecutive_failures += 1
                if consecutive_failures >= 3 and not stopped:
                    stopped = True
                    print("连续 3 个型号查询失败，停止派发；收齐已认领的在途查询后结束本片，"
                          "其余型号仍为待查询。", file=sys.stderr, flush=True)
            else:
                consecutive_failures = 0
                if rows:
                    announcements += len(rows)
                    run.finish_model(vehicle_id, "partial", f"查询精确命中 {len(rows)} 条，参数页待下载和解析")
                    print(f"  {model_code} 精确命中 {len(rows)} 条；参数页待下载和解析。", flush=True)
                else:
                    run.finish_model(vehicle_id, "no_match")
                    print(f"  {model_code} 公告接口未找到精确型号。", flush=True)
            if not stopped:
                submit()
    return attempted, announcements


def _existing_vehicle_item(site_db: Path, model_code: str) -> dict[str, str] | None:
    if not site_db.exists():
        return None
    try:
        with closing(sqlite3.connect(site_db)) as conn:
            row = conn.execute(
                "SELECT market_name, catalog_name, catalog_batch, catalog_category, "
                "catalog_seq, catalog_company FROM vehicles "
                "WHERE UPPER(announcement_model_code) = UPPER(?)",
                (model_code,),
            ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    return {
        "common_name": str(row[0] or ""),
        "catalog": str(row[1] or ""),
        "batch": str(row[2] or ""),
        "category": str(row[3] or ""),
        "seq": str(row[4] or ""),
        "company": str(row[5] or ""),
        "trademark": "",
        "model_code": model_code,
    }


def select_republished_models(
    catalog_db: Path,
    site_db: Path,
    republished_rows: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """把正式发布的重发产品转为采集候选；已有型号必须保留并强制刷新。"""
    selected: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in republished_rows:
        model_code = str(row.get("model_code") or "").strip()
        model_key = model_code.upper()
        if not model_code or model_key in seen:
            continue
        seen.add(model_key)
        # 重发对象一定已在业务库里，它的目录归属是此前采集定下的，本轮只换参数页，
        # 不能让目录库的另一条同型号记录（如车船税目录）改写 catalog_* 和分类依据。
        base = _existing_vehicle_item(site_db, model_code) or _catalog_item(
            catalog_db, model_code
        ) or {
            "catalog": "正式发布重发",
            "batch": str(row.get("republished_batch") or ""),
            "category": derive_catalog_category(
                model_code, str(row.get("product_name") or "")
            ),
            "seq": "",
            "company": str(row.get("company") or ""),
            "trademark": str(row.get("trademark") or ""),
            "model_code": model_code,
            "common_name": model_code,
        }
        item = dict(base)
        item.update(
            {
                "model_code": model_code,
                "republished_batch": str(row.get("republished_batch") or ""),
                "local_batch": str(row.get("local_batch") or ""),
                "republished_product_id": str(row.get("product_id") or ""),
                "republished_company": str(row.get("company") or ""),
                "republished_trademark": str(row.get("trademark") or ""),
                "republished_product_name": str(row.get("product_name") or ""),
            }
        )
        selected.append(item)
    return selected


def batch_is_at_least(actual: str, expected: str) -> bool:
    """判断正式公告接口批次是否已达到记录批次；非数字批次仅接受完全相等。"""
    actual = actual.strip()
    expected = expected.strip()
    if actual.isdigit() and expected.isdigit():
        return int(actual) >= int(expected)
    return bool(actual and expected and actual == expected)


def select_republished_product_rows(
    rows: list[dict[str, Any]], candidates: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """只采集清单中的产品 ID，并逐产品核实当前正式批次。"""
    selected: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for candidate in candidates:
        product_id = str(candidate["product_id"]).strip()
        matching = [row for row in rows if str(row.get("cpid") or "").strip() == product_id]
        expected_batch = str(candidate["republished_batch"])
        if not matching:
            unresolved.append(
                f"记录第{expected_batch}批重新发布，正式接口现在查不到产品 ID {product_id}"
            )
            continue
        latest = core.filter_latest_batch(matching)[0]
        actual_batch = str(latest.get("gppc") or latest.get("pc") or "")
        if not batch_is_at_least(actual_batch, expected_batch):
            unresolved.append(
                f"产品 ID {product_id} 记录第{expected_batch}批，"
                f"正式接口当前最高为第{actual_batch or '未知'}批"
            )
            continue
        selected.append({
            **latest,
            "_republished": {
                "recorded_batch": expected_batch,
                "local_batch": str(candidate["local_batch"]),
                "product_id": product_id,
                "company": str(candidate.get("company") or ""),
                "trademark": str(candidate.get("trademark") or ""),
                "product_name": str(candidate.get("product_name") or ""),
            },
        })
    return selected, unresolved


def query_republished_candidate_batches(
    model_code: str, candidates: list[dict[str, Any]], source: AnnouncementSource = OFFICIAL
) -> list[dict[str, Any]]:
    """按清单的正式批次查询，避免无批次型号查询只返回旧版。"""
    rows_by_identity: dict[tuple[str, str, str], dict[str, Any]] = {}
    for batch in sorted({int(row["republished_batch"]) for row in candidates}):
        for row in source.query(model_code, batch):
            identity = (
                str(row.get("clxh") or "").strip().upper(),
                str(row.get("cpid") or "").strip(),
                str(row.get("gppc") or row.get("pc") or "").strip(),
            )
            rows_by_identity.setdefault(identity, row)
    return list(rows_by_identity.values())


def write_republished_snapshot(
    source: republished.RepublishedSource,
    *,
    selected: list[dict[str, str]],
    output_root: Path,
    verification: dict[str, list[dict[str, Any]]] | None = None,
) -> Path:
    snapshot_dir = output_root / core.ANNOUNCEMENT_SNAPSHOT_DIRNAME
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    scope = safe_part(source.snapshot_scope())
    limit = source.selection_limit if source.selection_limit is not None else "all"
    path = snapshot_dir / f"republished_seed_{scope}_offset{source.selection_offset}_limit{limit}_{stamp}.json"
    path.write_text(
        json.dumps(
            {
                "source": {
                    "origin": source.origin,
                    "generation": source.generation,
                    "batches": source.batches,
                    "stale_batches": source.stale_batches,
                    "notes": source.notes,
                },
                "total": len(source.rows),
                "total_candidates": source.candidate_total,
                "offset": source.selection_offset,
                "limit": source.selection_limit,
                "selected_product_ids": [row["product_id"] for row in source.rows],
                "rows": source.rows,
                "selected_models": selected,
                **({"verification": {
                    "counts": {name: len(items) for name, items in verification.items()},
                    **verification,
                }} if verification is not None else {}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def get_or_create_id(conn: sqlite3.Connection, table: str, value: str, column: str = "name") -> int:
    conn.execute(f"INSERT OR IGNORE INTO {table}({column}) VALUES (?)", (value,))
    row = conn.execute(f"SELECT id FROM {table} WHERE {column} = ?", (value,)).fetchone()
    assert row is not None
    return int(row[0])


def upsert_vehicle(conn: sqlite3.Connection, item: dict[str, str]) -> int:
    conn.execute(
        "INSERT INTO vehicles(market_name, announcement_model_code, catalog_name, catalog_batch, "
        "catalog_category, catalog_seq, catalog_company) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(announcement_model_code) DO UPDATE SET market_name=excluded.market_name, "
        "catalog_name=excluded.catalog_name, catalog_batch=excluded.catalog_batch, "
        "catalog_category=excluded.catalog_category, catalog_seq=excluded.catalog_seq, "
        "catalog_company=excluded.catalog_company",
        (
            item["common_name"], item["model_code"], item["catalog"], item["batch"],
            item["category"], item["seq"], item["company"],
        ),
    )
    return int(
        conn.execute(
            "SELECT id FROM vehicles WHERE announcement_model_code = ?", (item["model_code"],)
        ).fetchone()[0]
    )


def source_product_id(row: dict[str, Any]) -> str:
    value = str(row.get("cpid") or row.get("gid") or "").strip()
    if not value:
        raise ValueError(f"公告接口返回记录缺少产品 ID：{row.get('clxh', '')}")
    return value


def parse_pdf(pdf_path: Path, catalog_db: Path) -> tuple[dict[str, str], str]:
    try:
        fields = parse_gonggao_pdf(pdf_path)
        for key, value in lookup_catalog(catalog_db, fields.get("model_code", "")).items():
            fields.setdefault(key, value)
        return fields, ""
    except Exception as exc:  # 单份版式异常不影响其余公告入库
        return {}, f"{type(exc).__name__}: {exc}"


def relative_pdf_path(path: Path, pdf_root: Path) -> str:
    """业务库中的文档路径始终相对上游根，拒绝产生跨根或绝对路径。"""
    resolved_path = path.expanduser().resolve()
    resolved_root = pdf_root.expanduser().resolve()
    try:
        return resolved_path.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise RuntimeError(f"下载文件不在上游根目录内：{resolved_path}") from exc


class StoreOutcome(tuple):
    """store_announcement 的结果，仍可按 (ok, message) 解包。

    status 是单产品结局（见 collection_run.PRODUCT_OUTCOMES），image_failed 单列图片异常；
    调用方按这两个字段分类，不从文案里查找。成功时 status 默认为 downloaded。
    """

    status: str
    image_failed: bool

    def __new__(cls, ok: bool, message: str, image_failed: bool = False, *,
                status: str | None = None) -> "StoreOutcome":
        status = status or ("downloaded" if ok else "")
        if status not in PRODUCT_OUTCOMES or (status == "downloaded") != bool(ok):
            raise ValueError(f"store 结局与 ok 不一致：{ok!r} / {status!r}")
        outcome = super().__new__(cls, (ok, message))
        outcome.status = status
        outcome.image_failed = image_failed
        return outcome

    @property
    def message(self) -> str:
        return self[1]

    @property
    def has_pdf(self) -> bool:
        """取得了有效 PDF；解析失败的 PDF 也算，参数问题另行处理。"""
        return self.status in {"downloaded", "parse_failed"}


def record_announcement_observation(conn: sqlite3.Connection, *, row: dict[str, Any], batch: str,
                                    path: str | None, is_pdf: bool, byte_count: int, digest: str | None,
                                    fields: dict[str, str], parse_error: str, status: str, error: str) -> None:
    """只追加当次产品结果；由调用方所在事务提交，不推断任何车辆字段。"""
    conn.execute(
        "INSERT INTO announcement_observations(source_product_id,model_code,batch,raw_json,relative_path,"
        "is_pdf,bytes,sha256,fields_json,parse_error,status,error,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_product_id(row), str(row.get("clxh") or ""), batch,
         json.dumps(row, ensure_ascii=False, sort_keys=True), path, int(is_pdf), byte_count, digest,
         json.dumps(fields, ensure_ascii=False, sort_keys=True) if is_pdf else None,
         parse_error or None, status, error or None, utc_now()),
    )


def preserve_current_observation(conn: sqlite3.Connection, product_id: str) -> None:
    """更新旧产品之前留存原业务记录；已有相同快照时不重复伪造历史。"""
    conn.execute(
        "INSERT INTO announcement_observations(source_product_id,model_code,batch,raw_json,relative_path,"
        "is_pdf,bytes,sha256,fields_json,parse_error,status,error,observed_at) "
        "SELECT a.source_product_id,a.model_code,COALESCE(b.batch,''),a.raw_json,d.relative_path,"
        "COALESCE(d.is_pdf,0),COALESCE(d.bytes,0),d.sha256,f.fields_json,f.parse_error,"
        "'prior_current_snapshot',d.error,COALESCE(d.downloaded_at,a.first_seen_at) "
        "FROM announcements a LEFT JOIN batches b ON b.id=a.batch_id "
        "LEFT JOIN documents d ON d.announcement_id=a.id "
        "LEFT JOIN announcement_fields f ON f.announcement_id=a.id "
        "WHERE a.source_product_id=? AND NOT EXISTS (SELECT 1 FROM announcement_observations o "
        "WHERE o.source_product_id=a.source_product_id AND o.batch=COALESCE(b.batch,'') "
        "AND o.raw_json=a.raw_json AND COALESCE(o.relative_path,'')=COALESCE(d.relative_path,'') "
        "AND COALESCE(o.sha256,'')=COALESCE(d.sha256,'') "
        "AND COALESCE(o.fields_json,'')=COALESCE(f.fields_json,''))", (product_id,),
    )


def store_announcement(
    conn: sqlite3.Connection,
    *,
    row: dict[str, Any],
    vehicle_id: int,
    market_name: str,
    download_root: Path,
    pdf_root: Path,
    catalog_db: Path,
    source: AnnouncementSource = OFFICIAL,
) -> StoreOutcome:
    from miit_gonggao.images import publish_images, record_image_failure

    product_id = source_product_id(row)
    trademark = str(row.get("cpsb") or "未标注商标")
    batch = str(row.get("gppc") or row.get("pc") or "未标注批次")
    previous = conn.execute(
        "SELECT a.id FROM announcements a LEFT JOIN documents d ON d.announcement_id=a.id "
        "LEFT JOIN announcement_fields f ON f.announcement_id=a.id "
        "WHERE a.source_product_id=? AND (d.bytes>0 OR d.is_pdf=1 "
        "OR COALESCE(f.fields_json, '{}') <> '{}')", (product_id,),
    ).fetchone()
    folder = core.build_announcement_download_dir(
        download_root, trademark=trademark, vehicle_folder=market_name, batch=batch
    )
    snapshots = download_root / core.ANNOUNCEMENT_SNAPSHOT_DIRNAME
    snapshots.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="ingest-", dir=snapshots))
    keep_staging = False
    try:
        fields: dict[str, str] = {}
        parse_error = ""
        digest = None
        is_pdf = False
        byte_count = 0
        relative_path = f"failed/{safe_part(product_id)}"
        error = ""
        status = "downloaded"
        image_error = ""
        try:
            downloaded = source.download(row, staging)
            path, is_pdf, byte_count = downloaded
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            image_result = getattr(downloaded, "images", None)
            if image_result and image_result["failed"]:
                image_error = f"图片下载不完整：{image_result['failed']} 项失败；{image_result.get('error', '')}"
        except Exception as exc:
            error, status = f"下载失败：{type(exc).__name__}: {exc}", "download_failed"
            is_pdf, byte_count, digest = False, 0, None
        else:
            if is_pdf:
                try:
                    fields, parse_error = parse_pdf(path, catalog_db)
                except Exception as exc:
                    parse_error = f"{type(exc).__name__}: {exc}"
                if parse_error:
                    error, status = f"解析失败：{parse_error}", "parse_failed"
            else:
                error, status = "接口返回非 PDF，已存为 HTML", "non_pdf"
            # 所有完整下载都发布到上游规范目录；解析失败不改变原文件的 PDF 身份。
            try:
                folder.mkdir(parents=True, exist_ok=True)
                destination = folder / path.name
                if destination.exists() and hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                    # 保留末段产品 ID，供归档脚本识别；绝不覆盖旧站点库引用的文件。
                    destination = folder / f"{digest}_{path.name}"
                try:
                    os.link(path, destination)
                except FileExistsError:
                    if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                        raise RuntimeError("文档目标已存在且内容不同")
                relative_path = relative_pdf_path(destination, pdf_root)
                if error:
                    error = f"{error}；原文件：{relative_path}"
            except Exception as exc:
                # 发布失败不能把暂存路径作为正式文档写入；保留原文件供恢复并记录位置。
                keep_staging = True
                retained = relative_pdf_path(path, pdf_root)
                message = f"发布失败：{type(exc).__name__}: {exc}；原文件保留于 {retained}"
                record_announcement_observation(conn, row=row, batch=batch, path=retained, is_pdf=is_pdf,
                                                byte_count=byte_count, digest=digest, fields=fields,
                                                parse_error=parse_error, status="publish_failed", error=message)
                return StoreOutcome(False, message, status="publish_failed")

            # 失败重采不改写旧版本：图片与历史索引照常发布，已有的当前图片索引保持不变。
            replace_current = not (previous and error)
            try:
                publish_images(row, staging, folder, replace_current=replace_current)
            except Exception as exc:
                image_error = f"图片下载不完整：图片发布失败 {type(exc).__name__}: {exc}"
                # 写入失败索引后，后续采集按图片异常只重取图片；索引也写不进时才保留暂存目录待人工处理。
                if not record_image_failure(row, folder, image_error, replace_current=replace_current):
                    keep_staging = True
                    image_error += f"；暂存目录：{staging}"

        if previous and error:
            # 失败重采不改写任何旧版本，包括 HTML 和仅回填了目录字段的记录。
            record_announcement_observation(conn, row=row, batch=batch, path=relative_path if byte_count else None,
                                            is_pdf=is_pdf,
                                            byte_count=byte_count, digest=digest, fields=fields,
                                            parse_error=parse_error, status=status, error=error)
            return StoreOutcome(False, "; ".join(value for value in (error, image_error) if value),
                                bool(image_error), status=status)

        conn.execute("SAVEPOINT store_announcement")
        try:
            preserve_current_observation(conn, product_id)
            brand_id = get_or_create_id(conn, "brands", trademark)
            batch_id = get_or_create_id(conn, "batches", batch, "batch")
            conn.execute(
                "INSERT INTO announcements(source_product_id, vehicle_id, brand_id, batch_id, company, trademark, "
                "model_code, product_name, raw_json, first_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source_product_id) DO UPDATE SET vehicle_id=excluded.vehicle_id, "
                "brand_id=excluded.brand_id, batch_id=excluded.batch_id, company=excluded.company, "
                "trademark=excluded.trademark, model_code=excluded.model_code, "
                "product_name=excluded.product_name, raw_json=excluded.raw_json",
                (product_id, vehicle_id, brand_id, batch_id, str(row.get("qymc") or ""), trademark,
                 str(row.get("clxh") or ""), str(row.get("clmc") or ""),
                 json.dumps(row, ensure_ascii=False, sort_keys=True), utc_now()),
            )
            announcement_id = int(conn.execute(
                "SELECT id FROM announcements WHERE source_product_id=?", (product_id,),
            ).fetchone()[0])
            conn.execute(
                "INSERT INTO documents(announcement_id, relative_path, is_pdf, bytes, sha256, downloaded_at, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(announcement_id) DO UPDATE SET "
                "relative_path=excluded.relative_path, is_pdf=excluded.is_pdf, bytes=excluded.bytes, "
                "sha256=excluded.sha256, downloaded_at=excluded.downloaded_at, error=excluded.error",
                (announcement_id, relative_path, int(is_pdf), byte_count, digest, utc_now(), error),
            )
            if is_pdf:
                conn.execute(
                    "INSERT INTO announcement_fields(announcement_id, fields_json, parse_error) VALUES (?, ?, ?) "
                    "ON CONFLICT(announcement_id) DO UPDATE SET fields_json=excluded.fields_json, "
                    "parse_error=excluded.parse_error",
                    (announcement_id, json.dumps(fields, ensure_ascii=False, sort_keys=True), parse_error),
                )
            record_announcement_observation(conn, row=row, batch=batch, path=relative_path, is_pdf=is_pdf,
                                            byte_count=byte_count, digest=digest, fields=fields,
                                            parse_error=parse_error, status=status, error=error)
        except BaseException as exc:
            # RAISE(ROLLBACK) 等错误可能已经撤销整个事务；清理不能掩盖原始异常。
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK TO store_announcement")
                    conn.execute("RELEASE store_announcement")
                except sqlite3.Error as cleanup_error:
                    exc.add_note(f"保存点清理失败：{cleanup_error}")
            raise
        else:
            conn.execute("RELEASE store_announcement")
        # PDF 状态不因图片失败回滚；上层按 image_failed 单独统计图片异常。
        return StoreOutcome(is_pdf and not error, "; ".join(value for value in (error, image_error) if value),
                            bool(image_error), status=status)
    finally:
        if not keep_staging:
            try:
                shutil.rmtree(staging)
            except OSError as exc:
                print(f"暂存目录清理失败：{staging}: {exc}", file=sys.stderr)


def backfill_catalog_fields(conn: sqlite3.Connection, catalog_db: Path) -> int:
    """把已有公告页的目录补充字段合并进同一 JSON，便于网站只读一个参数入口。"""
    updated = 0
    rows = conn.execute(
        "SELECT f.announcement_id, f.fields_json, a.model_code FROM announcement_fields f "
        "JOIN announcements a ON a.id = f.announcement_id"
    ).fetchall()
    for announcement_id, fields_json, model_code in rows:
        fields = json.loads(fields_json)
        changed = False
        for key, value in lookup_catalog(catalog_db, model_code).items():
            if value and not fields.get(key):
                fields[key] = value
                changed = True
        if changed:
            conn.execute(
                "UPDATE announcement_fields SET fields_json = ? WHERE announcement_id = ?",
                (json.dumps(fields, ensure_ascii=False, sort_keys=True), announcement_id),
            )
            updated += 1
    return updated


def catalog_main(argv: list[str] | None = None, *, source: AnnouncementSource = OFFICIAL) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="固定产品清单模式：main.py gonggao collect --manifest <路径> --help。默认校验，--apply 才下载。",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="限制本轮处理量；目录模式按型号计、默认 100，"
             "正式发布重发模式按候选产品计、默认不限制（去重后型号数可能更少）",
    )
    parser.add_argument(
        "--catalog-batch",
        help="指定减免购置税目录批次；公告产品接口尚未同步最新目录时，传入可查询的上一批",
    )
    parser.add_argument(
        "--through-earlier-batches",
        action="store_true",
        help="从指定批次起向更早批次连续选取，用于凑足一个跨批次大组",
    )
    parser.add_argument(
        "--exclude-existing",
        action="store_true",
        help="跳过网站数据库中已经处理过的公告型号，避免跨目录批次重复采集",
    )
    parser.add_argument("--offset", type=int, default=0,
                        help="跳过候选池开头的型号数；正式发布重发模式按候选产品计")
    parser.add_argument(
        "-f", "--from-file", type=Path,
        help="按型号清单采集（一行一个车辆型号，# 开头为注释）；"
             "可直接用 build_site_db.py 产出的 dist/catalog_gap_*.txt",
    )
    parser.add_argument("--validate-frozen-models", type=Path,
                        help="只校验冻结型号清单及分片，不查询、不下载、不写业务库")
    parser.add_argument("--query-frozen-models", type=Path,
                        help="按冻结清单查询一片正式公告，记录证据；不下载参数页")
    parser.add_argument("--workers", type=core.positive_int, default=1,
                        help="冻结型号查询的工作线程数，1–8，默认1；所有线程共享HTTP节流，SQLite单写")
    parser.add_argument("--frozen-run-dir", type=Path, help="冻结型号查询证据目录，须为 var/runs 下的新目录")
    parser.add_argument("--frozen-sha256", help="冻结型号清单原始字节的 SHA256")
    parser.add_argument("--all-categories", action="store_true", help="覆盖乘用车、专用车、客车和货车")
    parser.add_argument(
        "--republished-from-status",
        action="store_true",
        help="按正式发布重发清单强制刷新：取自已落盘的收录统计记录，不重算；记录过期时拒绝",
    )
    parser.add_argument(
        "--republished-batch",
        action="append",
        default=[],
        metavar="批次",
        help="按正式公告批次现算重发清单，支持 409、405-409、405,407；可重复",
    )
    parser.add_argument(
        "--allow-stale-status",
        action="store_true",
        help="允许在统计记录过期时按历史记录执行重发刷新，结果可能漏项",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只生成重发清单快照并输出统计，不查询、不下载、不写业务库",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="配合 --dry-run：按型号查正式接口核实清单，分辨真重发与枚举缓存的假阳性；只读不下载",
    )
    parser.add_argument(
        "--min-interval", type=float,
        help="本进程请求最小间隔（秒），须与最大间隔同时给出；默认沿用 core 的 0.8–1.8",
    )
    parser.add_argument(
        "--max-interval", type=float,
        help="本进程请求最大间隔（秒），须与最小间隔同时给出；遇查询/下载失败、图片异常或非 PDF 恢复默认",
    )
    parser.add_argument("--no-images", action="store_true", help="只下载 PDF，不获取详情页原图")
    parser.add_argument("--catalog-db", type=Path, default=DEFAULT_CATALOG_DB)
    parser.add_argument("--site-db", type=Path, default=DEFAULT_SITE_DB)
    parser.add_argument("--report-dir", type=Path,
                        help="采集报告输出目录，默认 var/reports/（用自定义 --site-db 时跟随该库）")
    parser.add_argument("--no-report", action="store_true", help="跳过本轮的 Markdown 采集报告")
    parser.add_argument("--download-root", type=Path, default=DEFAULT_DOWNLOAD_ROOT)
    args = parser.parse_args(argv)
    if args.workers > 8:
        parser.error("--workers 必须为 1–8")
    if args.workers != 1 and not args.query_frozen_models:
        parser.error("--workers 大于1只适用于 --query-frozen-models")
    if (args.limit is not None and args.limit < 1) or args.offset < 0:
        parser.error("--limit 必须大于 0，--offset 不得小于 0")
    if args.validate_frozen_models:
        if not args.frozen_sha256:
            parser.error("--validate-frozen-models 需要 --frozen-sha256")
        if args.query_frozen_models or args.from_file or args.republished_from_status or args.republished_batch:
            parser.error("冻结清单校验不能与采集选择模式同时使用")
        try:
            result = validate_frozen_models(args.validate_frozen_models, args.frozen_sha256,
                                            offset=args.offset, limit=args.limit)
        except (OSError, UnicodeError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.query_frozen_models:
        if not args.frozen_sha256 or not args.frozen_run_dir or args.limit is None:
            parser.error("冻结型号查询必须指定 --frozen-sha256、--frozen-run-dir 和 --limit")
        if (args.from_file or args.republished_from_status or args.republished_batch or args.catalog_batch
                or args.through_earlier_batches or args.exclude_existing or args.dry_run or args.verify):
            parser.error("冻结型号查询不能与其他选择模式同时使用")
        try:
            args.frozen_selection = validate_frozen_models(args.query_frozen_models, args.frozen_sha256,
                                                            offset=args.offset, limit=args.limit)
        except (OSError, UnicodeError, ValueError) as exc:
            parser.error(str(exc))
        args.frozen_run_dir = args.frozen_run_dir.expanduser().resolve()
        runs_root = (UPSTREAM_ROOT / "var" / "runs").resolve()
        if not args.frozen_run_dir.is_relative_to(runs_root) or args.frozen_run_dir == runs_root:
            parser.error("--frozen-run-dir 必须为上游 var/runs 下的新目录")
        if args.frozen_run_dir.exists():
            parser.error("冻结型号轮次目录已存在，不能覆盖历史证据")
    elif args.frozen_sha256 or args.frozen_run_dir:
        parser.error("--frozen-sha256 或 --frozen-run-dir 需要冻结型号模式")
    try:
        requested_interval(args)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.catalog_db.exists() and not args.query_frozen_models:
        parser.error(f"目录数据库不存在：{args.catalog_db}")
    args.catalog_db = args.catalog_db.expanduser().resolve()
    args.site_db = args.site_db.expanduser().resolve()
    args.download_root = args.download_root.expanduser().resolve()
    try:
        args.download_root.relative_to(UPSTREAM_ROOT)
    except ValueError:
        parser.error(f"--download-root 必须位于上游项目内：{UPSTREAM_ROOT}")

    args.site_db.parent.mkdir(parents=True, exist_ok=True)
    with database_lock(args.site_db):
        if args.site_db.exists():
            with closing(sqlite3.connect(f"file:{args.site_db}?mode=ro", uri=True)) as conn:
                if unfinished_runs(conn):
                    raise RuntimeError("存在未完成采集，不能另起一轮")
        return _collect_catalog(args, parser, source)


def _collect_catalog(args: argparse.Namespace, parser: argparse.ArgumentParser,
                     source: AnnouncementSource = OFFICIAL) -> int:
    republish_mode = bool(args.republished_from_status or args.republished_batch)
    if args.republished_from_status and args.republished_batch:
        parser.error("--republished-from-status 与 --republished-batch 只能选一个来源")
    if args.allow_stale_status and not args.republished_from_status:
        parser.error("--allow-stale-status 只在 --republished-from-status 下有意义")
    if republish_mode and args.exclude_existing:
        parser.error("正式发布重发模式会强制刷新已有型号，不能与 --exclude-existing 同时使用")
    if republish_mode and args.from_file:
        parser.error("正式发布重发模式自带清单，不能与 -f/--from-file 同时使用")
    if args.dry_run and not republish_mode:
        parser.error("--dry-run 只在正式发布重发模式下可用")
    if args.verify and not args.dry_run:
        # 真正采集时 batch_is_at_least 已经逐条核实，再单独查一遍只是重复请求。
        parser.error("--verify 只在 --dry-run 下可用；实际采集本身就会核实接口批次")

    republished_source: republished.RepublishedSource | None = None
    republished_by_model: dict[str, list[dict[str, Any]]] = {}
    if republish_mode:
        try:
            if args.republished_from_status:
                republished_source = republished.from_status(
                    args.site_db, catalog_db=args.catalog_db, pdf_root=UPSTREAM_ROOT,
                    allow_stale=args.allow_stale_status,
                )
            else:
                republished_source = republished.from_batches(
                    args.site_db,
                    republished.parse_batches(args.republished_batch),
                    UPSTREAM_ROOT / "downloads" / "announcement_batches",
                )
        except republished.RepublishedError as exc:
            parser.error(str(exc))
        republished_source = republished_source.limited(args.limit, offset=args.offset)
        if not republished_source.rows:
            parser.error(
                f"跳过前 {args.offset} 个后没有重发候选；候选共 {republished_source.candidate_total} 个"
            )
        for row in republished_source.rows:
            republished_by_model.setdefault(str(row["model_code"]).upper(), []).append(row)
        for note in republished_source.notes:
            print(f"说明：{note}", flush=True)
        selected = select_republished_models(
            args.catalog_db, args.site_db, republished_source.rows
        )
        if not selected:
            parser.error("正式发布重发清单为空：本地没有被更高批次重新发布的产品")
        batch = republished_source.label
    elif args.query_frozen_models:
        batch = "冻结型号清单"
        selected = [{"model_code": model, "catalog": batch, "batch": "", "category": "",
                     "seq": "", "company": "", "trademark": "", "common_name": ""}
                    for model in args.frozen_selection["models"]]
    elif args.from_file:
        batch, selected = select_models_from_file(args.catalog_db, args.from_file, args.limit)
    else:
        batch, selected = select_models(
            args.catalog_db,
            args.limit or 100,
            args.catalog_batch,
            offset=args.offset,
            all_categories=args.all_categories,
            through_earlier_batches=args.through_earlier_batches,
            site_db=args.site_db,
            exclude_existing=args.exclude_existing,
        )
    args.site_db.parent.mkdir(parents=True, exist_ok=True)
    if not args.query_frozen_models:
        args.download_root.mkdir(parents=True, exist_ok=True)
    if republished_source is not None:
        verification = None
        if args.verify:
            print(f"开始按型号核实 {len(republished_source.rows)} 条候选（只读查询，不下载）……",
                  flush=True)

            def _report(index: int, total: int, model: str, bucket: str, _outcome: dict) -> None:
                if bucket != "confirmed":  # 真重发是常态，只报需要人看的三类
                    print(f"  [{index}/{total}] {model}：{bucket}", flush=True)

            with request_pace(args):
                verification = republished.verify_against_api(
                    republished_source.rows, source=source, on_result=_report)
            print("核实结果：" + "、".join(
                f"{name} {len(items)} 条" for name, items in verification.items()), flush=True)
        selection_path = write_republished_snapshot(
            republished_source,
            selected=selected,
            output_root=args.download_root,
            verification=verification,
        )
        if args.dry_run:
            by_batch = Counter(row["republished_batch"] for row in republished_source.rows)
            scope = (f"本轮清单 {len(republished_source.rows)} 个产品"
                     + (f"（候选共 {republished_source.candidate_total} 个）"
                        if republished_source.candidate_total != len(republished_source.rows) else ""))
            checked = ("已按接口核实；" if verification is not None
                       else "未查询官方接口，")
            print(f"{scope}，覆盖 {len(selected)} 个型号；"
                  + "、".join(f"第{batch_no}批 {count} 个" for batch_no, count in sorted(by_batch.items()))
                  + f"\n清单快照：{selection_path}\n预演模式：{checked}未下载 PDF，未写业务库。", flush=True)
            return 0
    elif args.query_frozen_models:
        raw = args.query_frozen_models.read_bytes()
        if hashlib.sha256(raw).hexdigest() != args.frozen_selection["sha256"]:
            raise RuntimeError("冻结清单在校验后发生变化")
        args.frozen_run_dir.mkdir(parents=True, exist_ok=False)
        selection_path = args.frozen_run_dir / "models.txt"
        selection_path.write_bytes(raw)
        (args.frozen_run_dir / "selection.json").write_text(
            json.dumps(args.frozen_selection, ensure_ascii=False, indent=2), encoding="utf-8")
        if source is OFFICIAL:
            source = EvidenceOfficialSource(args.frozen_run_dir / "query_evidence.jsonl")
    else:
        scope = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"batch{batch}".replace("及更早", "_and_earlier"))
        selection_path = args.download_root / f"seed_{scope}_{len(selected)}_offset{args.offset}.json"
        selection_path.write_text(
            json.dumps(
                {
                    "catalog": CATALOG_NAME,
                    "catalog_batch": batch,
                    "through_earlier_batches": args.through_earlier_batches,
                    "exclude_existing": args.exclude_existing,
                    "category": "全部" if args.all_categories else "乘用车",
                    "offset": args.offset,
                    "models": selected,
                },
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )

    conn = sqlite3.connect(args.site_db)
    ensure_schema(conn)
    selector = {
        "mode": "republished" if republish_mode else "catalog",
        "catalog": CATALOG_NAME,
        "catalog_batch": batch,
        "through_earlier_batches": args.through_earlier_batches,
        "exclude_existing": args.exclude_existing,
        "category": "全部" if args.all_categories else "乘用车",
        "limit": args.limit if republish_mode else (args.limit or 100),
        "offset": args.offset,
        "request_interval": list(requested_interval(args) or core.REQUEST_MIN_INTERVAL),
    }
    if args.query_frozen_models:
        selector.update({"mode": "frozen_query_only", "catalog": "冻结型号清单", "category": "",
                         "limit": args.limit,
                         "workers": args.workers,
                         "frozen_sha256": args.frozen_selection["sha256"],
                         "frozen_total_models": args.frozen_selection["total_models"],
                         "selection_snapshot": str(selection_path.relative_to(UPSTREAM_ROOT)),
                         "query_evidence": str((args.frozen_run_dir / "query_evidence.jsonl")
                                               .relative_to(UPSTREAM_ROOT))})
    if republished_source is not None:
        selector["republished"] = {
            "origin": republished_source.origin,
            "generation": republished_source.generation,
            "batches": republished_source.batches,
            "stale_batches": republished_source.stale_batches,
            "total": len(republished_source.rows),
            "total_candidates": republished_source.candidate_total,
            "selection_snapshot": str(selection_path),
            "selected_product_ids": [row["product_id"] for row in republished_source.rows],
        }
    # 回填可重复执行，放在认领轮次之前：回填失败或被中断时不留下未完成轮次挡住后续采集。
    backfilled = 0 if args.query_frozen_models else backfill_catalog_fields(conn, args.catalog_db)
    conn.commit()
    if backfilled:
        print(f"已补齐 {backfilled} 份既有公告的目录参数。", flush=True)
    run = CollectionRun(conn, catalog_db=args.catalog_db, pdf_root=UPSTREAM_ROOT, reason="catalog_collection",
                        db_path=args.site_db)
    run_id = run.claim(selector, len(selected))

    announcement_count = pdf_count = 0
    consecutive_frozen_failures = 0
    attempted_models = 0
    pace_warning = ""
    try:
        # 提速与 --no-images 只覆盖本进程；查询、下载、图片或非 PDF 异常会自动恢复默认间隔。
        with request_pace(args) as pace, core.image_downloads(not getattr(args, "no_images", False)):
            run.pace = pace
            if args.query_frozen_models and args.workers > 1:
                attempted_models, announcement_count = _collect_frozen_query_workers(
                    conn, run, selected, source, args.workers, pace)
                iteration = ()
            else:
                iteration = enumerate(selected, start=1)
            for index, item in iteration:
                if args.query_frozen_models:
                    vehicle_id = _begin_frozen_model(conn, run, index, item, len(selected))
                else:
                    vehicle_id = upsert_vehicle(conn, item)
                    run.begin_model(index, vehicle_id)
                    print(f"[{index}/{len(selected)}] {item['common_name']} / {item['model_code']}", flush=True)
                attempted_models += 1
                try:
                    if republish_mode:
                        rows = query_republished_candidate_batches(
                            item["model_code"], republished_by_model[item["model_code"].upper()], source
                        )
                    else:
                        rows = source.query(item["model_code"])
                    rows = [row for row in rows if (str(row.get("clxh") or "") == item["model_code"]
                            if args.query_frozen_models else
                            str(row.get("clxh") or "").upper() == item["model_code"].upper())]
                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"
                    run.query_failed(vehicle_id, message)
                    print(f"  查询失败：{message}", file=sys.stderr, flush=True)
                    if args.query_frozen_models:
                        consecutive_frozen_failures += 1
                        if consecutive_frozen_failures >= 3:
                            print("连续 3 个型号查询失败，停止本片；余下型号仍为待查询。", file=sys.stderr,
                                  flush=True)
                            break
                    continue
                consecutive_frozen_failures = 0
                if not rows:
                    if republish_mode:
                        run.count("awaiting_effective")
                        message = (
                            f"记录第{item['republished_batch']}批重新发布，正式接口现在查不到该精确型号"
                        )
                        run.finish_model(vehicle_id, "awaiting_effective", message)
                        print(f"  接口与记录不一致：{message}", flush=True)
                        continue
                    run.finish_model(vehicle_id, "no_match")
                    print("  公告接口未找到精确型号。", flush=True)
                    continue

                if args.query_frozen_models:
                    announcement_count += len(rows)
                    run.finish_model(vehicle_id, "partial", f"查询精确命中 {len(rows)} 条，参数页待下载和解析")
                    print(f"  精确命中 {len(rows)} 条；参数页待下载和解析。", flush=True)
                    continue

                unresolved: list[str] = []
                if republish_mode:
                    rows, unresolved = select_republished_product_rows(
                        rows, republished_by_model[item["model_code"].upper()]
                    )
                    if unresolved:
                        run.count("awaiting_effective")
                        if not rows:
                            message = "; ".join(unresolved)
                            run.finish_model(vehicle_id, "awaiting_effective", message)
                            print(f"  接口与记录不一致：{message}", flush=True)
                            continue

                errors: list[str] = unresolved.copy()
                model_pdf_count = 0
                for row in rows:
                    announcement_count += 1
                    outcome = store_announcement(
                        conn,
                        row=row,
                        vehicle_id=vehicle_id,
                        market_name=item["common_name"] or item["model_code"],
                        download_root=args.download_root,
                        pdf_root=UPSTREAM_ROOT,
                        catalog_db=args.catalog_db,
                        source=source,
                    )
                    run.record(outcome)
                    if outcome.has_pdf:
                        pdf_count += 1
                        model_pdf_count += 1
                    if outcome.image_failed or not outcome[0]:
                        errors.append(outcome.message)
                run.finish_model(vehicle_id, "done" if not errors else "partial", "; ".join(errors))
                print(
                    f"  公告 {len(rows)} 条；PDF {model_pdf_count} 条；"
                    f"异常 {len(errors)} 条",
                    flush=True,
                )
    finally:
        pace_warning = pace.warning
        try:
            interrupted = run.finish()
        finally:
            conn.close()
        if interrupted:
            print(f"本轮有 {interrupted} 个型号因中断未完成，已标记 interrupted。", file=sys.stderr, flush=True)

    counts = run.counts
    print(
        f"完成：选中 {len(selected)} 个{'冻结型号' if args.query_frozen_models else '目录车型'}，"
        f"已尝试 {attempted_models} 个，公告 {announcement_count} 条，PDF {pdf_count} 份，"
        f"接口与记录不一致 {counts['awaiting_effective']}，查询失败 {counts['query_failures']}，"
        f"下载失败 {counts['download_failures']}，解析失败 {counts['parse_failures']}，"
        f"发布失败 {counts['publish_failures']}，"
        f"图片异常产品 {counts['image_failures']}，非 PDF {counts['non_pdf_documents']}。"
        + (f"\n{pace_warning}" if pace_warning else "")
        + f"\n数据库：{args.site_db}\n目录快照：{selection_path}",
        flush=True,
    )

    if not args.no_report:
        # 报告只是产物，生成失败不该让一轮成功的采集变成失败
        try:
            from miit_gonggao.collection_report import write_report

            # 报告跟着它描述的那个库走：用默认库时落 var/reports，指定了别的库（测试、
            # 临时库）就落在该库旁边，免得往项目目录里写与之无关的产物。
            report_dir = args.report_dir or (
                PROJECT_ROOT / "var" / "reports"
                if args.site_db.resolve() == DEFAULT_SITE_DB.resolve()
                else args.site_db.parent / "reports"
            )
            report_path = write_report(args.site_db, run_id, report_dir, args.catalog_db)
            print(f"采集报告：{report_path}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"采集报告生成失败（不影响采集结果）：{type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
    return 2 if any(counts.values()) else 0


def main(argv: list[str] | None = None, *, source: AnnouncementSource = OFFICIAL) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--manifest" in argv or any(arg.startswith("--manifest=") for arg in argv):
        from .collection_manifest import main as manifest_main
        return manifest_main(argv, source=source)
    return catalog_main(argv, source=source)


if __name__ == "__main__":
    raise SystemExit(main())
