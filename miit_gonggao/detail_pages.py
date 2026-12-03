"""公告参数页取不到时，经用户确认改取官方详情页，补充改装车的底盘引用。

少数产品的参数页由官方生成时出错（返回「获取参数页发生错误」网页，``documents.is_pdf=0``），
站内没有 PDF 可解析，改装车的底盘栏也就无从得知。官方详情页 ``queryCpData`` 仍能打开：整车参数
与参数页大体相同，燃料、发动机等底盘栏为空，但列出所引用底盘的产品 ID（多个时换行分隔；
「底盘型号及企业」只写企业名，没有型号）。

详情页不是公告原文，哪些产品改从详情页取须用户逐个确认：默认只列出候选、不发请求，用户确认后
以 ``--apply <产品ID> ...`` 点名取回，不点名的一律不取。身份核对通过的记录直接供底盘动力判定
（chassis_energy、收录统计和站点构库）使用；参数页自己的底盘引用始终优先。只为「参数页缺失、
自身资料判不出动力且没有底盘引用」的汽车整车取详情页；底盘须已在 ``chassis_products`` 中有记录
（详情页不给底盘型号，无法据此查询底盘），否则取回后仍判不出。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from miit_gonggao import chassis_energy, core
from miit_gonggao.vehicle_categories import normalize_energy
from miit_gonggao.vehicle_classification import classify_vehicle

UPSTREAM_ROOT = chassis_energy.UPSTREAM_ROOT
TABLE = "announcement_detail_pages"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
 product_id TEXT PRIMARY KEY, model_code TEXT NOT NULL, batch INTEGER,
 data_tag TEXT NOT NULL DEFAULT '', fields_json TEXT NOT NULL DEFAULT '{{}}',
 status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
 checked_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
"""
STATUS_OK = chassis_energy.STATUS_OK               # 详情页身份核对通过
STATUS_NOT_FOUND = chassis_energy.STATUS_NOT_FOUND  # 按型号查询未返回这个产品 ID
STATUS_MISMATCH = chassis_energy.STATUS_MISMATCH    # 详情页的产品 ID、批次或型号与公告不符
STATUS_FAILED = chassis_energy.STATUS_FAILED        # 网络或接口异常，可再次点名重试
_ID_SEPARATORS = re.compile(r"[\s,，;；、/]+")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _has_table(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def load_records(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """业务库里请求过的详情页（含失败与身份不符的）；没有这张表时返回空。"""
    if not _has_table(conn):
        return {}
    cursor = conn.execute(f"SELECT * FROM {TABLE}")
    columns = [item[0] for item in cursor.description]
    return {str(row[0]): dict(zip(columns, row, strict=True)) for row in cursor}


def load_details(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """身份核对通过的详情页字段：产品 ID -> {标签: 值}。只有这些参与判定。"""
    return {pid: json.loads(record["fields_json"] or "{}") for pid, record in load_records(conn).items()
            if record["status"] == STATUS_OK}


def chassis_ids(detail: dict[str, str]) -> list[str]:
    return list(dict.fromkeys(item for item in _ID_SEPARATORS.split(detail.get("底盘ID") or "") if item))


def supplement_chassis(fields: dict[str, Any], detail: dict[str, str] | None) -> dict[str, Any]:
    """参数页没有底盘引用时，用详情页的底盘 ID 补上；参数页自己的引用始终优先。"""
    if not detail or chassis_energy.chassis_refs(fields):
        return fields
    refs = [{"product_id": pid, "model_code": "", "category": "", "product_name": ""} for pid in chassis_ids(detail)]
    if not refs:
        return fields
    return {**fields, "chassis_references": json.dumps(refs, ensure_ascii=False)}


# ---------------------------------------------------------------- 待取清单

def pending_products(conn: sqlite3.Connection, catalog_db: Path) -> list[dict[str, str]]:
    """参数页不是 PDF、自身资料判不出动力且没有底盘引用的汽车整车（与 chassis_energy 同一判定顺序）。"""
    catalog = chassis_energy._catalog_energy(catalog_db)
    result = []
    for pid, row_model, row_name, company, raw_json, fields_json in conn.execute(
        "SELECT a.source_product_id, a.model_code, a.product_name, a.company, a.raw_json, f.fields_json "
        "FROM announcements a JOIN documents d ON d.announcement_id = a.id "
        "LEFT JOIN announcement_fields f ON f.announcement_id = a.id WHERE d.is_pdf = 0"
    ):
        fields = json.loads(fields_json or "{}")
        if chassis_energy.chassis_refs(fields):
            continue
        raw = json.loads(raw_json or "{}")
        model = (row_model or fields.get("model_code") or "").strip()
        product_name = (row_name or fields.get("product_name") or "").strip()
        if classify_vehicle(model, product_name, raw)["inclusion_gate"] != "accepted":
            continue
        energy, _source = normalize_energy(fields.get("fuel_type", ""), product_name,
                                           fields.get("model_full", ""), catalog.get(model.upper(), ("", ""))[0])
        if energy != chassis_energy.UNKNOWN:
            continue
        result.append({"product_id": str(pid), "model_code": model, "product_name": product_name,
                       "company": company or ""})
    return result


# ---------------------------------------------------------------- 取回与核对

def parse_detail(content: bytes) -> dict[str, str]:
    """详情页参数表：每行按「标签、值」成对排列。"""
    soup = BeautifulSoup(content, "html.parser")
    fields: dict[str, str] = {}
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        for left, right in zip(cells[::2], cells[1::2]):
            label = left.get_text(strip=True)
            if label and label not in fields:
                # 多个底盘 ID 换行列出；分属不同文本节点时也要留下分隔，不能拼成一个长 ID
                fields[label] = right.get_text("\n", strip=True)
    return fields


def fetch_detail(row: dict[str, Any], product_id: str, model_code: str) -> dict[str, str]:
    content, _headers = core.post_form(core.DETAIL_URL, core.product_payload(row))
    fields = parse_detail(content)
    batch = str(row.get("gppc") or row.get("pc") or "")
    if not fields.get("产品ID") and not fields.get("批次"):
        raise RuntimeError("详情页未返回参数表（可能是访问验证页）")
    if (fields.get("产品ID") != product_id or fields.get("批次") != batch
            or not chassis_energy.same_model(fields.get("车辆型号", ""), model_code)):
        raise chassis_energy.DetailMismatch(
            f"详情页身份不符：产品ID {fields.get('产品ID') or '—'}，批次 {fields.get('批次') or '—'}，"
            f"型号 {fields.get('车辆型号') or '—'}")
    return fields


def store(conn: sqlite3.Connection, product_id: str, model_code: str, *, status: str,
          row: dict[str, Any] | None = None, fields: dict[str, str] | None = None, error: str = "") -> None:
    row = row or {}
    batch = str(row.get("gppc") or row.get("pc") or "")
    conn.execute(
        f"INSERT INTO {TABLE} (product_id, model_code, batch, data_tag, fields_json, status, error, checked_at, "
        "attempts) VALUES (?,?,?,?,?,?,?,?,1) "
        "ON CONFLICT(product_id) DO UPDATE SET model_code=excluded.model_code, "
        f"batch=COALESCE(excluded.batch, {TABLE}.batch), data_tag=excluded.data_tag, "
        "fields_json=excluded.fields_json, status=excluded.status, error=excluded.error, "
        f"checked_at=excluded.checked_at, attempts={TABLE}.attempts+1",
        (product_id, model_code, int(batch) if batch.isdigit() else None, str(row.get("dataTag") or ""),
         json.dumps(fields or {}, ensure_ascii=False, sort_keys=True), status, error, chassis_energy.utc_now()))


def check_one(conn: sqlite3.Connection, product_id: str, model_code: str) -> str:
    try:
        row = chassis_energy.locate(product_id, model_code, {})
        if row is None:
            store(conn, product_id, model_code, status=STATUS_NOT_FOUND, error="按车辆型号查询未返回该产品 ID")
            return STATUS_NOT_FOUND
        fields = fetch_detail(row, product_id, model_code)
        store(conn, product_id, model_code, status=STATUS_OK, row=row, fields=fields)
        return STATUS_OK
    except chassis_energy.DetailMismatch as exc:
        store(conn, product_id, model_code, status=STATUS_MISMATCH, error=str(exc))
        return STATUS_MISMATCH
    except Exception as exc:  # 网络/接口异常记为失败，下次重试
        store(conn, product_id, model_code, status=STATUS_FAILED, error=f"{type(exc).__name__}: {exc}")
        return STATUS_FAILED


# ---------------------------------------------------------------- 命令

def describe(record: dict[str, Any], chassis: dict[str, dict[str, Any]]) -> str:
    """一行说明：详情页身份、列出的底盘，以及据此的判定结果。"""
    detail = json.loads(record["fields_json"] or "{}")
    parts = []
    for pid in chassis_ids(detail):
        known = chassis.get(pid)
        if known and known.get("status") == STATUS_OK:
            parts.append(f"{pid}（{known.get('model_code') or '型号未知'}，{known.get('fuel_type') or '燃料未写'}）")
        else:
            parts.append(f"{pid}（底盘补查表里没有）")
    outcome = chassis_energy.vehicle_energy_from_chassis(supplement_chassis({}, detail), chassis)
    result = f"判为{outcome.energy}" if outcome.energy else f"仍判不出（{outcome.method}）"
    return (f"{record['product_id']} {detail.get('车辆型号') or record['model_code']} {detail.get('车辆名称', '')} "
            f"{detail.get('企业名称', '')} 第{record['batch']}批；底盘 {'、'.join(parts) or '未列出'}；{result}")


def _refresh(site_db: Path, args: argparse.Namespace) -> None:
    from miit_gonggao import collection

    collection.refresh_collection_status(
        site_db, catalog_db=args.catalog_db.expanduser().resolve(), pdf_root=UPSTREAM_ROOT,
        cache_dir=args.cache_dir.expanduser().resolve(), reason="detail_pages")


def _print_status(conn: sqlite3.Connection, products: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
    records = load_records(conn)
    chassis = chassis_energy.load_chassis_products(conn)
    states = Counter(records[p["product_id"]]["status"] if p["product_id"] in records else "not_fetched"
                     for p in products)
    print(f"参数页缺失、动力判不出且没有底盘引用的整车：{len(products)} 条；"
          + "，".join(f"{key} {value}" for key, value in sorted(states.items())))
    for product in products:
        record = records.get(product["product_id"])
        if record and record["status"] == STATUS_OK:
            print("  已取详情页 " + describe(record, chassis))
        else:
            state = f"{record['status']}：{record['error']}" if record else "未取"
            print(f"  候选 {product['product_id']} {product['model_code']} {product['product_name']} "
                  f"{product['company']}（{state}）")
    return records


def run(args: argparse.Namespace) -> int:
    site_db = args.site_db.expanduser().resolve()
    if not site_db.is_file():
        print(f"业务库不存在：{site_db}", file=sys.stderr)
        return 1
    with closing(sqlite3.connect(site_db.as_uri() + "?mode=ro", uri=True)) as conn:
        products = pending_products(conn, args.catalog_db.expanduser().resolve())
        records = _print_status(conn, products)
    waiting = [p["product_id"] for p in products
               if records.get(p["product_id"], {}).get("status") != STATUS_OK]
    if args.apply is None:
        # 建议命令只含未取或失败的；查无、身份不符的再取多半一样，上面已列出状态，确需重试可另行点名
        suggested = [pid for pid in waiting
                     if pid not in records or records[pid]["status"] in chassis_energy.RETRY_BY_DEFAULT]
        if suggested:
            print("预览未发请求。改从详情页取须用户逐个确认，确认后点名执行：\n"
                  f"  main.py gonggao detail-pages --apply {' '.join(suggested)}")
        return 0

    named = list(dict.fromkeys(args.apply))
    by_id = {p["product_id"]: p for p in products}
    unknown = [pid for pid in named if pid not in by_id]
    if unknown:
        print(f"不在候选里（已有 PDF、能判出动力、参数页已有底盘或不是整车）：{', '.join(unknown)}", file=sys.stderr)
        return 2
    items = [by_id[pid] for pid in named if pid in waiting]
    skipped = [pid for pid in named if pid not in waiting]
    if skipped:
        print(f"已取回过，跳过：{', '.join(skipped)}")
    if not items:
        return 0

    from miit_gonggao import collection

    results: Counter[str] = Counter()
    with collection.database_lock(site_db), collection.request_pace(args) as pace, \
            closing(sqlite3.connect(site_db)) as conn:
        ensure_schema(conn)
        conn.commit()
        streak = 0
        for item in items:
            status = check_one(conn, item["product_id"], item["model_code"])
            results[status] += 1
            conn.commit()
            streak = streak + 1 if status == STATUS_FAILED else 0
            if streak == chassis_energy.SLOW_DOWN_AFTER:
                pace.slow_down(f"连续 {streak} 个详情页请求失败")
            if streak >= chassis_energy.STOP_AFTER:
                print(f"连续 {streak} 个详情页请求失败，停止本次执行", file=sys.stderr, flush=True)
                break
        _print_status(conn, products)
    _refresh(site_db, args)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = args.runs_dir.expanduser().resolve() / f"{stamp}-detail-pages"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(
        {"started": stamp, "site_db": site_db.as_posix(), "requested": [i["product_id"] for i in items],
         "results": dict(results), "pace_warning": pace.warning}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("取回结果：" + "，".join(f"{key} {value}" for key, value in sorted(results.items()))
          + f"；记录 {run_dir / 'result.json'}。网站需重新构库后生效。")
    problems = results.get(STATUS_FAILED, 0) + (len(items) - sum(results.values()))
    return core.download_exit_code(ok_pdf_count=sum(results.values()) - results.get(STATUS_FAILED, 0),
                                   problem_count=problems)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py gonggao detail-pages",
        description="参数页取不到的改装整车，经用户确认后取官方详情页补充底盘引用。默认只列出候选，不发请求。")
    parser.add_argument("--apply", nargs="+", metavar="产品ID",
                        help="请求这些产品的官方详情页；只点名用户已确认改从详情页取的产品")
    parser.add_argument("--min-interval", type=float, help="请求最短间隔秒数，须与 --max-interval 同时给出")
    parser.add_argument("--max-interval", type=float, help="请求最长间隔秒数")
    parser.add_argument("--site-db", type=Path, default=chassis_energy.DEFAULT_SITE_DB)
    parser.add_argument("--catalog-db", type=Path, default=chassis_energy.DEFAULT_CATALOG_DB)
    parser.add_argument("--cache-dir", type=Path, default=chassis_energy.DEFAULT_CACHE_DIR)
    parser.add_argument("--runs-dir", type=Path, default=chassis_energy.DEFAULT_RUNS_DIR)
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
