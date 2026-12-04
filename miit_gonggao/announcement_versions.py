#!/usr/bin/env python3
"""登记同一产品在更早批次的公告参数页（历史版本），供网站展示公告的版本演进。

工信部在更高批次重新发布同一产品（产品 ID 不变）时，采集把业务库里这个产品的当前记录
覆盖成新批次，旧批次的 PDF 留在下载目录原处。历史版本登记在业务库 ``announcement_versions``：

- 采集覆盖当前记录前，``store_announcement`` 调 :func:`record_superseded` 把被取代的那一版
  （路径、哈希、解析字段）转存过来，与覆盖在同一个保存点里同进同退；
- 存量旧版用 ``main.py gonggao versions`` 从下载目录补登：默认只预览，``--apply`` 解析并写入。
  登记时记下解析器指纹，解析器更新后再跑一次 ``--apply`` 会按当前解析器刷新这些旧版的字段，
  免得新旧两版因解析器不同而比出假差异。

只登记比当前批次早的版本。与当前同批次、内容不同的文件是同一版的历史快照，归
``collection_revisions`` 处理；比当前批次还晚的文件说明业务库落后，只报告不登记。
本模块不移动、不删除任何 PDF，也不改当前记录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from miit_gonggao import collection as seed

DEFAULT_RUNS_DIR = seed.UPSTREAM_ROOT / "var" / "runs"
# 统一命名 ``<商标>_<型号>_<批次>_<产品ID>.pdf``；同路径不同内容时采集会在前面加内容哈希。
FILENAME = re.compile(r"_(\d{3,4})_([A-Za-z0-9]+)\.pdf$", re.IGNORECASE)
DIGEST_PREFIX = re.compile(r"^[0-9a-f]{64}_")
# 下载根下不属于公告正文的目录：暂存、修订归档和分类硬链接。
SKIP_TOP_LEVEL = {"分类公告"}

Parser = Callable[[Path], dict[str, str]]


def parser_digest() -> str:
    """解析器指纹：解析器文件变了，旧版字段就要按新解析器重算。"""
    from miit_gonggao import review_export

    return hashlib.sha256(Path(review_export.__file__).read_bytes()).hexdigest()


def _batch_number(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def record_superseded(conn: sqlite3.Connection, product_id: str, new_batch: str, registered_at: str) -> bool:
    """当前记录将被更高批次覆盖时，把它作为历史版本留下；已登记过同批次的保持原样。"""
    if "announcement_versions" not in {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}:
        return False
    row = conn.execute(
        "SELECT b.batch, d.relative_path, d.bytes, d.sha256, f.fields_json, f.parse_error "
        "FROM announcements a JOIN batches b ON b.id = a.batch_id "
        "JOIN documents d ON d.announcement_id = a.id "
        "LEFT JOIN announcement_fields f ON f.announcement_id = a.id "
        "WHERE a.source_product_id = ? AND d.is_pdf = 1", (product_id,),
    ).fetchone()
    if not row:
        return False
    old_batch, relative_path, size, digest, fields_json, parse_error = row
    old_number, new_number = _batch_number(old_batch), _batch_number(new_batch)
    if old_number is None or new_number is None or old_number >= new_number:
        return False
    # 解析器指纹留空：字段沿用当时入库的结果，下次 versions --apply 会按当前解析器重算。
    cursor = conn.execute(
        "INSERT OR IGNORE INTO announcement_versions(source_product_id, batch, relative_path, bytes, sha256, "
        "fields_json, parse_error, parser_sha256, origin, registered_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'superseded', ?)",
        (product_id, str(old_batch), relative_path, int(size or 0), digest, fields_json or "{}",
         parse_error, registered_at),
    )
    return cursor.rowcount == 1


@dataclass
class Candidate:
    product_id: str
    batch: str
    relative_path: str
    reason: str  # new：尚未登记；reparse：已登记但解析器指纹不同


@dataclass
class Plan:
    candidates: list[Candidate] = field(default_factory=list)
    stats: Counter[str] = field(default_factory=Counter)
    newer_than_current: list[dict[str, str]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        reasons = Counter(item.reason for item in self.candidates)
        return {
            "candidates": len(self.candidates),
            "new": reasons["new"],
            "reparse": reasons["reparse"],
            "stats": dict(sorted(self.stats.items())),
            "newer_than_current": self.newer_than_current[:50],
            "newer_than_current_total": len(self.newer_than_current),
        }


def _is_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"%PDF"
    except OSError:
        return False


def _choose(paths: list[Path]) -> Path:
    """同一产品同一批次有多份文件时取规范命名的那份，其余计为重复，不另登记。"""
    plain = sorted(path for path in paths if not DIGEST_PREFIX.match(path.name))
    return plain[0] if plain else sorted(paths)[0]


def scan_disk(conn: sqlite3.Connection, download_root: Path, upstream_root: Path, digest: str,
              *, limit: int | None = None) -> Plan:
    """对比下载目录与业务库，列出待登记和待按新解析器刷新的历史版本。"""
    plan = Plan()
    current = {
        product_id: _batch_number(batch)
        for product_id, batch in conn.execute(
            "SELECT a.source_product_id, b.batch FROM announcements a JOIN batches b ON b.id = a.batch_id")
    }
    registered: dict[tuple[str, str], tuple[str, str | None]] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='announcement_versions'").fetchone():
        registered = {
            (product_id, batch): (relative_path, parser_sha)
            for product_id, batch, relative_path, parser_sha in conn.execute(
                "SELECT source_product_id, batch, relative_path, parser_sha256 FROM announcement_versions")
        }
    found: dict[tuple[str, str], list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(download_root):
        here = Path(dirpath)
        if here == download_root:
            dirnames[:] = [name for name in dirnames
                           if not name.startswith("_") and name not in SKIP_TOP_LEVEL]
        dirnames[:] = [name for name in dirnames if name != "images"]
        for name in filenames:
            match = FILENAME.search(name)
            if not match:
                continue
            batch, product_id = str(int(match.group(1))), match.group(2)
            found.setdefault((product_id, batch), []).append(here / name)

    for (product_id, batch), paths in sorted(found.items()):
        current_batch = current.get(product_id)
        if current_batch is None:
            plan.stats["unknown_product"] += 1
            continue
        number = int(batch)
        if number == current_batch:
            continue
        if number > current_batch:
            plan.newer_than_current.append({"product_id": product_id, "batch": batch,
                                            "current_batch": str(current_batch)})
            continue
        plan.stats["older_versions"] += 1
        if len(paths) > 1:
            plan.stats["duplicate_files"] += len(paths) - 1
        existing = registered.get((product_id, batch))
        if existing:
            if existing[1] == digest:
                plan.stats["registered"] += 1
                continue
            path = upstream_root / existing[0]
            reason = "reparse"
        else:
            path = _choose(paths)
            reason = "new"
        if not _is_pdf(path):
            plan.stats["not_pdf"] += 1
            continue
        plan.candidates.append(Candidate(product_id, batch, path.relative_to(upstream_root).as_posix(), reason))
    # 采集转存、但文件已不在下载目录里的旧版（例如被手工移走）只报告，不删除登记。
    on_disk = set(found)
    plan.stats["registered_without_file"] = sum(1 for key in registered if key not in on_disk)
    if limit is not None:
        plan.candidates = plan.candidates[:limit]
    return plan


def _parse(task: tuple[str, str]) -> tuple[str, dict[str, str], str, int, str]:
    relative_path, root = task
    from miit_gonggao.review_export import parse_gonggao_pdf

    path = Path(root) / relative_path
    content = path.read_bytes()
    try:
        fields, error = parse_gonggao_pdf(path), ""
    except Exception as exc:  # 单份版式异常照样登记，网站把它当作无法比较的版本
        fields, error = {}, f"{type(exc).__name__}: {exc}"
    return relative_path, fields, error, len(content), hashlib.sha256(content).hexdigest()


def parse_candidates(plan: Plan, upstream_root: Path, *, workers: int = 1,
                     parser: Parser | None = None) -> dict[str, tuple[dict[str, str], str, int, str]]:
    tasks = [(item.relative_path, str(upstream_root)) for item in plan.candidates]
    if parser is not None:
        results = []
        for relative_path, root in tasks:
            path = Path(root) / relative_path
            content = path.read_bytes()
            results.append((relative_path, parser(path), "", len(content), hashlib.sha256(content).hexdigest()))
    elif workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_parse, tasks, chunksize=32))
    else:
        results = [_parse(task) for task in tasks]
    return {relative_path: (fields, error, size, digest) for relative_path, fields, error, size, digest in results}


def apply_plan(conn: sqlite3.Connection, plan: Plan, parsed: dict[str, tuple[dict[str, str], str, int, str]],
               digest: str, registered_at: str) -> int:
    written = 0
    with conn:
        for item in plan.candidates:
            fields, error, size, sha256 = parsed[item.relative_path]
            conn.execute(
                "INSERT INTO announcement_versions(source_product_id, batch, relative_path, bytes, sha256, "
                "fields_json, parse_error, parser_sha256, origin, registered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'disk_scan', ?) "
                "ON CONFLICT(source_product_id, batch) DO UPDATE SET relative_path=excluded.relative_path, "
                "bytes=excluded.bytes, sha256=excluded.sha256, fields_json=excluded.fields_json, "
                "parse_error=excluded.parse_error, parser_sha256=excluded.parser_sha256",
                (item.product_id, item.batch, item.relative_path, size, sha256,
                 json.dumps(fields, ensure_ascii=False, sort_keys=True), error or None, digest, registered_at),
            )
            written += 1
    return written


def write_summary(run_dir: Path, payload: dict[str, Any]) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    target = run_dir / "summary.json"
    temporary = run_dir / "summary.json.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(target)
    return target


def run(db: Path, *, apply: bool, download_root: Path, upstream_root: Path, runs_dir: Path,
        workers: int = 1, limit: int | None = None, parser: Parser | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> dict[str, Any]:
    started = now()
    digest = parser_digest()
    meta = {"mode": "apply" if apply else "preview", "started_at": started.isoformat(), "db": str(db),
            "download_root": str(download_root), "parser_sha256": digest, "limit": limit}
    if not apply:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            plan = scan_disk(conn, download_root, upstream_root, digest, limit=limit)
        return {"plan": plan, "applied": 0, "summary": None}
    run_dir = runs_dir / f"{started:%Y%m%dT%H%M%SZ}-versions"
    with seed.database_lock(db):
        with closing(sqlite3.connect(db)) as conn:
            seed.ensure_schema(conn)
            if conn.execute("SELECT 1 FROM ingestion_runs WHERE completed_at IS NULL").fetchone():
                raise RuntimeError("存在未完成采集，不能登记历史版本")
            plan = scan_disk(conn, download_root, upstream_root, digest, limit=limit)
            write_summary(run_dir, {**meta, **plan.summary(), "phase": "prepared",
                                    "items": [vars(item) for item in plan.candidates]})
            parsed = parse_candidates(plan, upstream_root, workers=workers, parser=parser)
            applied = apply_plan(conn, plan, parsed, digest, now().replace(microsecond=0).isoformat())
            failures = sum(1 for _, error, _, _ in parsed.values() if error)
    summary = write_summary(run_dir, {**meta, **plan.summary(), "phase": "completed", "applied": applied,
                                      "parse_failures": failures,
                                      "items": [vars(item) for item in plan.candidates]})
    return {"plan": plan, "applied": applied, "summary": summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="登记下载目录里同一产品更早批次的公告参数页（历史版本）；默认只预览")
    parser.add_argument("--apply", action="store_true", help="解析并写入业务库；省略时只列统计")
    parser.add_argument("--limit", type=int, help="最多处理前 N 个候选（按产品 ID、批次排序），用于分段核对")
    parser.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1), help="本地解析进程数")
    parser.add_argument("--db", type=Path, default=seed.DEFAULT_SITE_DB)
    parser.add_argument("--download-root", type=Path, default=seed.DEFAULT_DOWNLOAD_ROOT)
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    db = args.db.expanduser().resolve()
    if not db.is_file():
        parser.error(f"业务库不存在：{db}")
    result = run(db, apply=args.apply, download_root=args.download_root.expanduser().resolve(),
                 upstream_root=seed.UPSTREAM_ROOT.resolve(), runs_dir=args.runs_dir.expanduser().resolve(),
                 workers=max(1, args.workers), limit=args.limit)
    summary = result["plan"].summary()
    stats = summary["stats"]
    print(f"下载目录里比当前批次早的版本 {stats.get('older_versions', 0)} 个："
          f"已登记 {stats.get('registered', 0)}，待登记 {summary['new']}，"
          f"待按当前解析器刷新 {summary['reparse']}。")
    if stats.get("duplicate_files"):
        print(f"同一产品同一批次的重复文件 {stats['duplicate_files']} 份，只登记规范命名的那份。")
    if stats.get("not_pdf"):
        print(f"文件头不是 PDF，跳过 {stats['not_pdf']} 份。")
    if stats.get("unknown_product"):
        print(f"业务库里没有的产品 {stats['unknown_product']} 个，不处理。")
    if summary["newer_than_current_total"]:
        print(f"比业务库当前批次还晚的文件 {summary['newer_than_current_total']} 个，只报告不登记"
              "（业务库可能落后，先核对采集记录）。")
    if stats.get("registered_without_file"):
        print(f"已登记但下载目录里找不到文件的旧版 {stats['registered_without_file']} 个，登记保留。")
    if args.apply:
        print(f"已写入 {result['applied']} 个历史版本；汇总：{result['summary']}")
    else:
        print("仅预览；加 --apply 解析并登记。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
