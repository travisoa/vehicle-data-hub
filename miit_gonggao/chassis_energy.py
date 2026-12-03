"""动力未写明的改装整车，按参数页引用的底盘公告判定动力类型。

改装车参数页（「改装车产品技术参数」版式）没有燃料种类，只在底盘栏列出底盘的产品 ID、型号、
类别和名称；车辆动力就是底盘的动力。判定依据按优先级：

1. 底盘公告详情：官方详情页 ``queryCpData`` 按（产品 ID, 批次, dataTag）返回底盘的「燃料种类」。
   批次必须是该底盘最近一次发布的批次，填错返回 500。批次先查本地完整批次缓存，查不到再按底盘
   型号查询接口（不带批次时接口返回各产品最近一次发布）。燃料种类改变须按新型号申报，
   同一底盘产品 ID 各次发布的燃料种类一致，所以最近一次发布即可代表整车引用的那一版。
2. 底盘名称：整车参数页底盘栏照录的底盘名称写明燃料（「平头柴油载货汽车底盘」）。

整车自己的名称、燃料栏和目录都判不出动力时才用底盘结论，且只接受「燃油」：新能源和混合动力
整车须在车辆名称中写明动力，名称没写而底盘是新能源，说明引用关系或资料有矛盾，保持「未知」。
引用多个底盘时，每个底盘都须判定为燃油才归类。

参数页由官方生成出错、站内没有 PDF 的改装车，经用户确认后改取官方详情页列出的底盘 ID
（见 ``detail_pages``）；参数页自己的底盘引用始终优先。

``main.py gonggao chassis-energy`` 默认只统计待查底盘，``--apply`` 才请求官方详情并写入业务库
``chassis_products`` 表；网站构库只读这张表。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from bs4 import BeautifulSoup

from miit_gonggao import core
from miit_gonggao.vehicle_categories import _ENERGY_KEYWORDS, normalize_energy
from miit_gonggao.vehicle_classification import classify_vehicle

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_ROOT = Path(os.environ.get("VEHICLE_DATA_HUB_ROOT", str(PROJECT_ROOT))).expanduser().resolve()
DEFAULT_SITE_DB = UPSTREAM_ROOT / "data" / "announcement_site.sqlite"
DEFAULT_CATALOG_DB = UPSTREAM_ROOT / "data" / "jianmian_catalog.sqlite"
DEFAULT_CACHE_DIR = UPSTREAM_ROOT / "downloads" / "announcement_batches"
DEFAULT_RUNS_DIR = UPSTREAM_ROOT / "var" / "runs"

SCHEMA = """
CREATE TABLE IF NOT EXISTS chassis_products (
 product_id TEXT PRIMARY KEY, model_code TEXT NOT NULL, batch INTEGER,
 data_tag TEXT NOT NULL DEFAULT '', product_name TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL DEFAULT '', fuel_type TEXT NOT NULL DEFAULT '',
 emission_standard TEXT NOT NULL DEFAULT '', engine_models TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
 checked_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
"""
STATUS_OK = "ok"                 # 详情页身份核对通过（燃料种类可能为空）
STATUS_NOT_FOUND = "not_found"   # 查询接口按型号查不到这个产品 ID
STATUS_MISMATCH = "mismatch"     # 详情页的产品 ID、批次或型号与引用不符
STATUS_FAILED = "failed"         # 网络或接口异常，下次 --apply 重试
RETRY_BY_DEFAULT = frozenset({STATUS_FAILED})
SLOW_DOWN_AFTER = 3   # 连续失败几次后本次执行恢复默认请求间隔
STOP_AFTER = 20       # 连续失败几次后停止，避免接口异常时继续请求

ENERGY_SOURCE = "chassis_announcement"
FUEL_FIELD = "chassis_fuel_type"
FOSSIL = "燃油"
UNKNOWN = "未知"
# 燃料名称写在底盘名称里时的常见写法；新能源和混合动力关键词沿用 _ENERGY_KEYWORDS，含「电」的双燃料/两用燃料按混动处理。
_FOSSIL_KEYWORDS = ("柴油", "汽油", "天然气", "CNG", "LNG", "液化石油气", "LPG", "甲醇", "乙醇", "二甲醚",
                    "两用燃料", "双燃料")
_EMPTY_FUEL_VALUES = frozenset({"-", "—", "——", "/", "无", "N/A"})
_CODE_KEY = re.compile(r"[^0-9A-Z]")
_DETAIL_LABELS = ("底盘ID", "产品ID", "批次", "底盘型号", "车辆型号", "产品名称", "底盘类别", "燃料种类",
                  "排放依据标准", "发动机型号", "发动机生产企业")


def code_key(value: str) -> str:
    """型号只留字母数字比对，与站点构库的底盘商标识别一致。"""
    return _CODE_KEY.sub("", (value or "").upper())


# 改装车参数页的底盘型号栏会截断长型号（实测 17–18 位）：CA1180P28K2L4BE6A8 实为 CA1180P28K2L4BE6A81。
# 底盘身份以产品 ID 为准，型号只作一致性核对，所以引用型号是官方型号的前缀也算相符；前缀过短不作数。
MIN_MODEL_PREFIX = 12


def same_model(official: str, referenced: str) -> bool:
    """官方底盘型号与整车公告引用的型号是否相符（调用方另须核对产品 ID）。"""
    full, shown = code_key(official), code_key(referenced)
    return bool(shown) and (full == shown or (len(shown) >= MIN_MODEL_PREFIX and full.startswith(shown)))


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def chassis_refs(fields: dict[str, Any]) -> list[dict[str, str]]:
    """改装车参数页的底盘引用表：[{product_id, model_code, category, product_name}]。"""
    refs = fields.get("chassis_references")
    if isinstance(refs, str):
        try:
            refs = json.loads(refs)
        except ValueError:
            return []
    if not isinstance(refs, list):
        return []
    result = []
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        item = {
            key: str(ref.get(key) or "").strip()
            for key in ("product_id", "model_code", "category", "product_name")
        }
        if item["product_id"] or item["model_code"]:
            result.append(item)
    return result


def clean_fuel(fuel_type: str) -> str:
    fuel = (fuel_type or "").strip()
    return "" if fuel.upper() in _EMPTY_FUEL_VALUES else fuel


def name_energy(name: str) -> str:
    """底盘名称写明的动力；没写返回空串。"""
    text = (name or "").upper()
    for keyword, value in _ENERGY_KEYWORDS:
        if keyword in text:
            return value
    if "电" in text and ("双燃料" in text or "两用燃料" in text):
        return "混合动力"
    return FOSSIL if any(keyword in text for keyword in _FOSSIL_KEYWORDS) else ""


def fuel_energy(fuel_type: str, name: str = "") -> str:
    """底盘公告燃料种类归一后的动力；判不出返回空串。"""
    fuel = clean_fuel(fuel_type)
    if not fuel:
        return name_energy(name)
    energy, _source = normalize_energy(fuel, name, "", "")
    return "" if energy == UNKNOWN else energy


@dataclass(frozen=True)
class ChassisEnergy:
    energy: str        # 判定结果；空串表示不归类
    fuel: str          # 各底盘燃料种类（或名称里的燃料），去重后以「/」连接
    method: str        # chassis_detail / chassis_name / unresolved / conflict / no_reference


def vehicle_energy_from_chassis(fields: dict[str, Any], chassis: dict[str, dict[str, Any]]) -> ChassisEnergy:
    """整车按引用底盘判定动力；chassis 为 load_chassis_products 的结果。"""
    refs = chassis_refs(fields)
    if not refs:
        return ChassisEnergy("", "", "no_reference")
    energies: list[str] = []
    fuels: list[str] = []
    methods: set[str] = set()
    for ref in refs:
        record = chassis.get(ref["product_id"]) if ref["product_id"] else None
        matched_record = (
            record if (record and record.get("status") == STATUS_OK
                       and (not ref["model_code"] or same_model(record.get("model_code", ""), ref["model_code"])))
            else None
        )
        detail_fuel = clean_fuel(matched_record.get("fuel_type", "")) if matched_record else ""
        if matched_record and detail_fuel:
            energy = fuel_energy(detail_fuel, matched_record.get("product_name") or ref["product_name"])
            fuel = detail_fuel
            method = "chassis_detail"
        else:
            official_name = matched_record.get("product_name", "") if matched_record else ""
            candidate_name = official_name if name_energy(official_name) else ref["product_name"]
            energy = name_energy(candidate_name)
            fuel = next((keyword for keyword in _FOSSIL_KEYWORDS if keyword in (candidate_name or "").upper()), energy)
            method = "chassis_name"
        if not energy:
            return ChassisEnergy("", "", "unresolved")
        energies.append(energy)
        fuels.append(fuel)
        methods.add(method)
    if set(energies) != {FOSSIL}:
        return ChassisEnergy("", "", "conflict")
    method = "chassis_detail" if methods == {"chassis_detail"} else "chassis_name" if methods == {"chassis_name"} \
        else "chassis_detail+name"
    return ChassisEnergy(FOSSIL, "/".join(dict.fromkeys(fuels)), method)


def load_chassis_products(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """业务库已核验的底盘公告；没有这张表（旧库）时返回空。"""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chassis_products'").fetchone():
        return {}
    cursor = conn.execute("SELECT * FROM chassis_products")
    columns = [item[0] for item in cursor.description]
    return {str(row[0]): dict(zip(columns, row, strict=True)) for row in cursor}


# ---------------------------------------------------------------- 待查清单

def _catalog_energy(catalog_db: Path) -> dict[str, tuple[str, str]]:
    if not catalog_db.is_file():
        return {}
    from miit_gonggao.collection_inventory import load_catalog_energy

    return load_catalog_energy(catalog_db)


def pending_vehicles(conn: sqlite3.Connection, catalog_db: Path) -> list[dict[str, Any]]:
    """整车范围内、自身资料判不出动力且引用了底盘的公告（与站点构库同一判定顺序）。

    参数页取不到的改装车，底盘引用来自经用户确认取回的官方详情页（detail_pages）。"""
    from miit_gonggao import detail_pages

    catalog = _catalog_energy(catalog_db)
    details = detail_pages.load_details(conn)
    result = []
    for pid, row_model, row_name, raw_json, fields_json in conn.execute(
        "SELECT a.source_product_id, a.model_code, a.product_name, a.raw_json, f.fields_json "
        # 参数页出错的常规采集没有 announcement_fields 行，底盘引用只能来自详情页，须左连接
        "FROM announcements a LEFT JOIN announcement_fields f ON f.announcement_id = a.id"
    ):
        fields = detail_pages.supplement_chassis(json.loads(fields_json or "{}"), details.get(str(pid)))
        refs = chassis_refs(fields)
        if not refs:
            continue
        raw = json.loads(raw_json or "{}")
        # 与站点构库步骤 6 同一取值顺序：公告主表（接口 clxh/clmc）完整且权威，解析字段仅在主表为空时兜底
        model = (row_model or fields.get("model_code") or "").strip()
        product_name = (row_name or fields.get("product_name") or "").strip()
        if classify_vehicle(model, product_name, raw)["inclusion_gate"] != "accepted":
            continue
        energy, _source = normalize_energy(fields.get("fuel_type", ""), product_name,
                                           fields.get("model_full", ""), catalog.get(model.upper(), ("", ""))[0])
        if energy != UNKNOWN:
            continue
        result.append({"product_id": str(pid), "model_code": model, "refs": refs})
    return result


def pending_chassis(vehicles: Iterable[dict[str, Any]], stored: dict[str, dict[str, Any]], *,
                    retry: frozenset[str] = RETRY_BY_DEFAULT) -> tuple[dict[str, str], Counter[str]]:
    """需要请求官方详情的底盘：产品 ID -> 型号。所有引用都在名称写明动力时才免查。"""
    needed: dict[str, str] = {}
    stats: Counter[str] = Counter()
    grouped: dict[str, list[dict[str, str]]] = {}
    for vehicle in vehicles:
        for ref in vehicle["refs"]:
            pid = ref["product_id"]
            if not pid:
                stats["ref_without_product_id"] += 1
                continue
            grouped.setdefault(pid, []).append(ref)
    for pid, group in grouped.items():
        record = stored.get(pid)
        if record is not None and record.get("status") not in retry:
            stats[f"stored_{record['status']}"] += 1
            continue
        if all(name_energy(item["product_name"]) for item in group):
            stats["resolved_by_name"] += 1
            continue
        codes = [item["model_code"] for item in group if item["model_code"]]
        if not codes:
            stats["ref_without_model_code"] += 1
            continue
        needed[pid] = max(codes, key=lambda item: len(code_key(item)))
    stats["distinct_chassis"] = len(grouped)
    stats["to_fetch"] = len(needed)
    return needed, stats


def cached_rows(cache_dir: Path, product_ids: set[str]) -> dict[str, dict[str, Any]]:
    """完整批次缓存里的底盘记录，同一产品取最高批次；未完成或缺表的缓存不用。"""
    found: dict[str, dict[str, Any]] = {}
    if not cache_dir.is_dir() or not product_ids:
        return found
    for path in sorted(cache_dir.glob("batch*.json")):
        if not re.fullmatch(r"batch\d+\.json", path.name):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("complete") is not True:
            continue
        for row in payload.get("products") or []:
            pid = str(row.get("cpid") or "") if isinstance(row, dict) else ""
            if pid not in product_ids:
                continue
            batch = str(row.get("gppc") or row.get("pc") or "")
            previous = found.get(pid)
            if batch.isdigit() and (previous is None or int(batch) > int(previous.get("gppc") or 0)):
                found[pid] = {**row, "gppc": batch}
    return found


def locate(product_id: str, model_code: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """底盘最近一次发布的官方记录（含批次和 dataTag）；查不到返回 None。"""
    row = cache.get(product_id)
    if row is not None and same_model(str(row.get("clxh") or ""), model_code):
        return row
    matches = [item for item in core.query_all_pages(model_code=model_code)
               if str(item.get("cpid") or "") == product_id
               and same_model(str(item.get("clxh") or ""), model_code)
               and str(item.get("gppc") or item.get("pc") or "").isdigit()]
    if not matches:
        return None
    # 同一产品 ID 只应有一条最近发布；保险起见取最高批次，同批次优先底盘记录。
    return max(matches, key=lambda item: (int(item.get("gppc") or item.get("pc")), item.get("dataTag") == "D"))


class DetailMismatch(ValueError):
    """详情页身份与引用的底盘不符。"""


def parse_detail(content: bytes) -> dict[str, str]:
    soup = BeautifulSoup(content, "html.parser")
    fields: dict[str, str] = {}
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        for left, right in zip(cells, cells[1:]):
            label = left.get_text(strip=True)
            if label in _DETAIL_LABELS and label not in fields:
                fields[label] = right.get_text(strip=True)
    return fields


def fetch_detail(row: dict[str, Any], product_id: str, model_code: str) -> dict[str, str]:
    content, _headers = core.post_form(core.DETAIL_URL, core.product_payload(row))
    fields = parse_detail(content)
    batch = str(row.get("gppc") or row.get("pc") or "")
    shown_id = fields.get("底盘ID") or fields.get("产品ID") or ""
    shown_code = fields.get("底盘型号") or fields.get("车辆型号") or ""
    if not shown_id and not fields.get("批次"):
        # 访问验证页或错误页没有参数表，属于临时失败，留给下次重试。
        raise RuntimeError("详情页未返回参数表（可能是访问验证页）")
    if shown_id != product_id or fields.get("批次") != batch or not same_model(shown_code, model_code):
        raise DetailMismatch(f"详情页身份不符：产品ID {shown_id or '—'}，批次 {fields.get('批次') or '—'}，"
                             f"型号 {shown_code or '—'}")
    return fields


def store(conn: sqlite3.Connection, product_id: str, model_code: str, *, status: str, row: dict | None = None,
          fields: dict[str, str] | None = None, error: str = "") -> None:
    fields = fields or {}
    row = row or {}
    batch = str(row.get("gppc") or row.get("pc") or "")
    conn.execute(
        "INSERT INTO chassis_products (product_id, model_code, batch, data_tag, product_name, category, fuel_type, "
        "emission_standard, engine_models, status, error, checked_at, attempts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1) ON CONFLICT(product_id) DO UPDATE SET "
        "model_code=excluded.model_code, batch=COALESCE(excluded.batch, chassis_products.batch), "
        "data_tag=excluded.data_tag, product_name=excluded.product_name, category=excluded.category, "
        "fuel_type=excluded.fuel_type, emission_standard=excluded.emission_standard, "
        "engine_models=excluded.engine_models, status=excluded.status, error=excluded.error, "
        "checked_at=excluded.checked_at, attempts=chassis_products.attempts+1",
        (product_id, model_code, int(batch) if batch.isdigit() else None, str(row.get("dataTag") or ""),
         fields.get("产品名称") or str(row.get("clmc") or ""), fields.get("底盘类别", ""),
         fields.get("燃料种类", ""), fields.get("排放依据标准", ""), fields.get("发动机型号", ""),
         status, error, utc_now()))


def check_one(conn: sqlite3.Connection, product_id: str, model_code: str,
              cache: dict[str, dict[str, Any]]) -> str:
    try:
        row = locate(product_id, model_code, cache)
        if row is None:
            store(conn, product_id, model_code, status=STATUS_NOT_FOUND,
                  error="按底盘型号查询未返回该产品 ID")
            return STATUS_NOT_FOUND
        fields = fetch_detail(row, product_id, model_code)
        # 存官方完整型号：引用型号可能被截断，判定时再按前缀核对
        official = fields.get("底盘型号") or fields.get("车辆型号") or str(row.get("clxh") or "") or model_code
        store(conn, product_id, official, status=STATUS_OK, row=row, fields=fields)
        return STATUS_OK
    except DetailMismatch as exc:
        store(conn, product_id, model_code, status=STATUS_MISMATCH, error=str(exc))
        return STATUS_MISMATCH
    except Exception as exc:  # 网络/接口异常记为失败，下次重试
        cause = f"；{type(exc.__cause__).__name__}: {exc.__cause__}" if exc.__cause__ else ""
        store(conn, product_id, model_code, status=STATUS_FAILED, error=f"{type(exc).__name__}: {exc}{cause}")
        return STATUS_FAILED


def coverage(vehicles: list[dict[str, Any]], stored: dict[str, dict[str, Any]]) -> Counter[str]:
    """按当前已存底盘公告，待判定整车能归类多少。"""
    result: Counter[str] = Counter()
    for vehicle in vehicles:
        result[vehicle_energy_from_chassis({"chassis_references": vehicle["refs"]}, stored).method] += 1
    return result


STAT_LABELS = {
    "distinct_chassis": "引用底盘（去重产品 ID）", "to_fetch": "需请求官方详情", "resolved_by_name": "底盘名称已写明燃料",
    "stored_ok": "已存底盘公告", "stored_not_found": "已查无此产品", "stored_mismatch": "已记录身份不符",
    "ref_without_product_id": "引用缺产品 ID", "ref_without_model_code": "引用缺底盘型号",
}
METHOD_LABELS = {"chassis_detail": "据底盘公告燃料种类", "chassis_name": "据底盘名称",
                 "chassis_detail+name": "公告与名称合判", "unresolved": "仍判不出", "conflict": "底盘为新能源/混动，与整车名称矛盾"}


def run(args: argparse.Namespace) -> int:
    site_db = args.site_db.expanduser().resolve()
    if not site_db.is_file():
        print(f"业务库不存在：{site_db}", file=sys.stderr)
        return 1
    retry = RETRY_BY_DEFAULT | ({STATUS_NOT_FOUND, STATUS_MISMATCH} if args.retry_all else frozenset())
    with closing(sqlite3.connect(site_db.as_uri() + "?mode=ro", uri=True)) as conn:
        vehicles = pending_vehicles(conn, args.catalog_db.expanduser().resolve())
        stored = load_chassis_products(conn)
    needed, stats = pending_chassis(vehicles, stored, retry=retry)
    items = list(needed.items())
    if args.limit is not None:
        items = items[:args.limit]
    print(f"动力待判定且引用底盘的整车公告：{len(vehicles)} 条")
    print("；".join(f"{STAT_LABELS.get(key, key)} {value}" for key, value in stats.items() if value))
    before = coverage(vehicles, stored)
    print("按已存资料可判定：" + "；".join(f"{METHOD_LABELS.get(key, key)} {value}" for key, value in before.items()))
    if not args.apply:
        if items:
            print(f"预览未发请求；--apply 将查询 {len(items)} 个底盘（每个至多 2 次请求，批次缓存命中的只需 1 次）。")
        return 0
    if not items:
        print("没有需要查询的底盘。")
        return 0

    from miit_gonggao import collection

    cache = cached_rows(args.cache_dir.expanduser().resolve(), {pid for pid, _code in items})
    results: Counter[str] = Counter()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stopped = ""
    with collection.database_lock(site_db), collection.request_pace(args) as pace, \
            closing(sqlite3.connect(site_db)) as conn:
        ensure_schema(conn)
        conn.commit()
        streak = 0
        for index, (pid, code) in enumerate(items, 1):
            status = check_one(conn, pid, code, cache)
            results[status] += 1
            conn.commit()
            streak = streak + 1 if status == STATUS_FAILED else 0
            if streak == SLOW_DOWN_AFTER:
                pace.slow_down(f"连续 {streak} 个底盘查询失败")
            if streak >= STOP_AFTER:
                stopped = f"连续 {streak} 个底盘查询失败，停止本次执行；已查的结果已保存，稍后重跑会续查"
                print(stopped, file=sys.stderr, flush=True)
                break
            if index % 50 == 0 or index == len(items):
                print(f"[{index}/{len(items)}] " + "，".join(f"{key} {value}" for key, value in sorted(results.items())),
                      flush=True)
        stored = load_chassis_products(conn)
    if results:
        # documents.relative_path 一律相对上游根解析，与其他写库入口一致
        collection.refresh_collection_status(
            site_db, catalog_db=args.catalog_db.expanduser().resolve(), pdf_root=UPSTREAM_ROOT,
            cache_dir=args.cache_dir.expanduser().resolve(), reason="chassis_energy")
    after = coverage(vehicles, stored)
    report = {"started": stamp, "site_db": site_db.as_posix(), "checked": sum(results.values()),
              "results": dict(results), "pace_warning": pace.warning, "stopped": stopped,
              "coverage_before": dict(before), "coverage_after": dict(after)}
    run_dir = args.runs_dir.expanduser().resolve() / f"{stamp}-chassis-energy"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("按已存资料可判定：" + "；".join(f"{METHOD_LABELS.get(key, key)} {value}" for key, value in after.items()))
    print(f"结果：{run_dir / 'result.json'}；网站需重新构库后生效。")
    if pace.warning:
        print(pace.warning)
    problems = results.get(STATUS_FAILED, 0) + (len(items) - sum(results.values()))
    return core.download_exit_code(ok_pdf_count=sum(results.values()) - results.get(STATUS_FAILED, 0),
                                   problem_count=problems)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py gonggao chassis-energy",
        description="动力未写明的改装整车按引用底盘公告判定动力：查询底盘燃料种类并存入业务库；默认只统计。")
    parser.add_argument("--apply", action="store_true", help="请求官方底盘详情并写入业务库 chassis_products")
    parser.add_argument("--limit", type=core.positive_int, help="本次最多查询多少个底盘")
    parser.add_argument("--retry-all", action="store_true", help="查无此产品或身份不符的底盘也重新查询（默认只重试失败的）")
    parser.add_argument("--min-interval", type=float, help="请求最短间隔秒数，须与 --max-interval 同时给出")
    parser.add_argument("--max-interval", type=float, help="请求最长间隔秒数")
    parser.add_argument("--site-db", type=Path, default=DEFAULT_SITE_DB)
    parser.add_argument("--catalog-db", type=Path, default=DEFAULT_CATALOG_DB)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="完整批次缓存目录，用于免查底盘批次")
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
