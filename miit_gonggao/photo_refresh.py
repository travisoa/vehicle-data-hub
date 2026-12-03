"""已有图库的公告重新发布后，把当前批次的官方原图更新到当前版本目录。

图库按 PDF 同批次目录 ``images/<型号>_<产品ID>/`` 存放（``images.image_folder``）。同一产品 ID
重新发布后，业务库的当前版本换到新批次目录，旧批次图库原样留着；站点只读当前目录，图库就此下线。

本命令按产品 ID 找出「较早批次有已核验图库、当前批次还没有明确结论」的公告：

- 默认只列清单，不发请求，不写文件；
- ``--apply`` 逐条取当前批次的官方详情页原图（``images.download_product_images`` 核对产品 ID、
  型号和批次），与旧图库按 SHA-256 比对：内容相同的复用旧文件（硬链接，不重复占空间），
  新增或更新的保存新文件，再经 ``images.publish_images`` 发布到当前批次目录；
- 旧批次图库和索引全部保留；当前目录已有与官方一致的图库时不改写；
- 获取失败只写失败索引（已有明确结论的当前索引不替换），之后的采集按既有规则只重取图片。

这是单独取图，须用户明确指令才 ``--apply``（README「公告原图」）。``--product-id`` 指定的产品
即使没有旧图库、或当前目录已有图库，也会核对官方原图，与当前不一致时才更新。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from miit_gonggao import core, images
# 下载根目录顶层的快照、修订归档和分类公告都不是图库来源，与修订归档用同一份清单。
from miit_gonggao.collection_revisions import SKIP_TOP_LEVEL as NON_GALLERY_TOP_LEVEL

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_ROOT = Path(os.environ.get("VEHICLE_DATA_HUB_ROOT", str(PROJECT_ROOT))).expanduser().resolve()
DEFAULT_SITE_DB = UPSTREAM_ROOT / "data" / "announcement_site.sqlite"
DEFAULT_RUNS_DIR = UPSTREAM_ROOT / "var" / "runs"
# 与站点构库一致：只有 ok / no_images 是明确结论，failed / partial 表示那次获取异常。
CONCLUSIVE = frozenset({"ok", "no_images"})


@dataclass(frozen=True)
class Gallery:
    """某一批次目录里已核验的图库（明确结论的索引）。"""

    product_id: str
    model_code: str
    batch: int
    folder: Path
    manifest: dict[str, Any]

    def entries(self) -> list[dict[str, Any]]:
        return [item for item in self.manifest.get("images") or []
                if isinstance(item, dict) and item.get("status") == "ok"]


@dataclass
class Candidate:
    product_id: str
    model_code: str
    batch: int
    row: dict[str, Any]
    directory: Path
    current: dict[str, Any] | None
    previous: list[Gallery] = field(default_factory=list)
    reason: str = "republished"

    @property
    def baseline(self) -> Gallery | None:
        return max(self.previous, key=lambda item: item.batch) if self.previous else None


def _read(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _identity(manifest: dict[str, Any] | None) -> tuple[str, str, str]:
    manifest = manifest or {}
    return (str(manifest.get("product_id") or ""), str(manifest.get("model_code") or ""),
            str(manifest.get("batch") or ""))


def conclusive_manifest(folder: Path, identity: tuple[str, str, str]) -> dict[str, Any] | None:
    """当前索引有明确结论时用它；否则用最近一次有明确结论的历史索引（与站点构库口径一致）。"""
    current = _read(folder / "manifest.json")
    if current is not None and _identity(current) != identity:
        return None
    if current is not None and current.get("status") in CONCLUSIVE:
        return current
    for history in sorted(folder.glob("manifest_*.json"), reverse=True):
        previous = _read(history)
        if previous is not None and _identity(previous) == identity and previous.get("status") in CONCLUSIVE:
            return previous
    return None


def archived_galleries(download_root: Path) -> dict[str, list[Gallery]]:
    """下载目录中所有带照片的已核验图库，按产品 ID 归组；快照、修订与分类目录不是图库来源。"""
    result: dict[str, list[Gallery]] = defaultdict(list)
    if not download_root.is_dir():
        return result
    top = os.fspath(download_root)
    for dirpath, dirnames, filenames in os.walk(top):
        excluded = NON_GALLERY_TOP_LEVEL if dirpath == top else {core.ANNOUNCEMENT_SNAPSHOT_DIRNAME}
        dirnames[:] = [name for name in dirnames if name not in excluded and not name.startswith(".")]
        folder = Path(dirpath)
        if folder.parent.name != "images" or not any(name.startswith("manifest") for name in filenames):
            continue
        head = _read(folder / "manifest.json") or next(
            (item for item in (_read(path) for path in sorted(folder.glob("manifest_*.json"), reverse=True))
             if item), None)
        pid, model, batch = _identity(head)
        if not pid or not batch.isdigit():
            continue
        # 目录名必须就是这个身份的 image_folder，防止把别的产品目录里的索引算进来。
        if folder.name != images.image_folder({"clxh": model, "cpid": pid}, Path()).name:
            continue
        manifest = conclusive_manifest(folder, (pid, model, batch))
        if manifest is None or manifest.get("status") != "ok":
            continue
        gallery = Gallery(pid, model, int(batch), folder, manifest)
        if gallery.entries():
            result[pid].append(gallery)
    return result


def find_candidates(conn: sqlite3.Connection, pdf_root: Path, galleries: dict[str, list[Gallery]], *,
                    product_ids: set[str] | None = None) -> tuple[list[Candidate], Counter[str]]:
    """业务库当前版本中需要更新图库的公告；stats 记录跳过的原因。"""
    stats: Counter[str] = Counter()
    candidates: list[Candidate] = []
    seen_requested: set[str] = set()
    root = pdf_root.resolve()
    rows = conn.execute(
        "SELECT a.source_product_id, a.model_code, a.raw_json, b.batch, d.relative_path, d.is_pdf "
        "FROM announcements a JOIN batches b ON b.id = a.batch_id "
        "JOIN documents d ON d.announcement_id = a.id ORDER BY b.batch, a.model_code, a.source_product_id")
    for pid, model, raw_json, batch, relative_path, is_pdf in rows:
        pid = str(pid)
        if product_ids is not None:
            if pid not in product_ids:
                continue
            seen_requested.add(pid)
        elif pid not in galleries:
            continue
        if is_pdf != 1 or not relative_path or not str(batch).isdigit():
            stats["skipped_no_valid_pdf"] += 1
            continue
        try:
            row = json.loads(raw_json or "{}")
        except ValueError:
            row = {}
        identity = (str(row.get("cpid") or row.get("gid") or ""), str(row.get("clxh") or ""),
                    str(row.get("gppc") or row.get("pc") or ""))
        if identity != (pid, model, str(batch)):
            # 业务库主表就是官方记录；身份对不上时不拿它去请求详情页。
            stats["skipped_identity_mismatch"] += 1
            continue
        directory = (root / relative_path).parent
        if root not in directory.resolve().parents:
            stats["skipped_path_outside_root"] += 1
            continue
        current = conclusive_manifest(images.image_folder(row, directory), identity)
        previous = [item for item in galleries.get(pid, []) if item.batch < int(batch)]
        if product_ids is None:
            if current is not None:
                stats["current_gallery"] += 1
                continue
            if not previous:
                stats["no_earlier_gallery"] += 1
                continue
        if not row.get("dataTag"):
            # 快照恢复的记录没有官方 dataTag，详情页请求缺参数；先按型号重新采集再更新图库。
            stats["skipped_without_data_tag"] += 1
            continue
        candidates.append(Candidate(pid, model, int(batch), row, directory, current, previous,
                                    "requested" if product_ids is not None else "republished"))
    if product_ids is not None:
        missing = len(product_ids - seen_requested)
        if missing:
            stats["requested_not_found"] = missing
    return candidates, stats


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def verified_entries(manifest: dict[str, Any], folder: Path) -> list[tuple[str, Path]]:
    """索引里状态 ok、文件存在且大小与哈希都对得上的图片：[(SHA-256, 文件)]。"""
    result: list[tuple[str, Path]] = []
    for item in manifest.get("images") or []:
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        name, digest = item.get("file"), item.get("sha256")
        if not isinstance(name, str) or Path(name).name != name or not isinstance(digest, str):
            continue
        path = folder / name
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size != item.get("bytes"):
                continue
            if _sha256(path) == digest:
                result.append((digest, path))
        except OSError:
            continue
    return result


def verified_files(manifest: dict[str, Any], folder: Path) -> dict[str, Path]:
    """SHA-256 -> 文件，供旧图库硬链接复用。"""
    return dict(verified_entries(manifest, folder))


def signature(manifest: dict[str, Any] | None) -> list[tuple[str, Any, Any]]:
    return [(item.get("sha256"), item.get("width"), item.get("height"))
            for item in (manifest or {}).get("images") or [] if isinstance(item, dict) and item.get("status") == "ok"]


def _link_over(original: Path, staged: Path) -> None:
    """用旧图的硬链接原子替换暂存文件，发布后新旧批次共用同一份原图。"""
    temporary = staged.with_name(".reuse-" + staged.name)
    temporary.unlink(missing_ok=True)
    try:
        os.link(original, temporary)
        temporary.replace(staged)
    finally:
        temporary.unlink(missing_ok=True)


def _capture_unarchived_current(destination: Path) -> tuple[str, bytes] | None:
    """当前索引没有对应的历史副本（如快照恢复写入的索引）时先记下原文，真正发布前才落盘归档。"""
    current = destination / "manifest.json"
    if not current.is_file():
        return None
    content = current.read_bytes()
    if any(path.read_bytes() == content for path in destination.glob("manifest_*.json")):
        return None
    # 早于随后 download_product_images 生成的时间戳 1 微秒，保证排序在前且单测同微秒不重名。
    stamp = (datetime.now(timezone.utc) - timedelta(microseconds=1)).strftime("%Y%m%dT%H%M%S%fZ")
    return stamp, content


def _archive_captured(destination: Path, captured: tuple[str, bytes] | None) -> None:
    """改动正式目录前，把 _capture_unarchived_current 记下的原索引落盘为历史副本。"""
    if captured is not None:
        stamp, content = captured
        images.atomic_write(destination / f"manifest_{stamp}.json", content)


def refresh_one(candidate: Candidate, staging_root: Path) -> dict[str, Any]:
    """取当前批次官方原图，复用相同旧图后发布；返回本产品的结果记录。"""
    destination = images.image_folder(candidate.row, candidate.directory)
    baseline = candidate.baseline
    outcome: dict[str, Any] = {
        "product_id": candidate.product_id, "model_code": candidate.model_code,
        "batch": candidate.batch, "reason": candidate.reason,
        "previous_batch": baseline.batch if baseline else None,
        "destination": destination.as_posix(),
    }
    pending_history = _capture_unarchived_current(destination) if destination.is_dir() else None
    staging = staging_root / core.safe_part(candidate.product_id)
    result = images.download_product_images(candidate.row, staging)
    staged_folder = images.image_folder(candidate.row, staging)
    outcome.update(status=result["status"], official=result["downloaded"], failed=result["failed"],
                   error=result.get("error") or "")
    if result["status"] == "ok":
        staged = verified_entries(result, staged_folder)
        if len(staged) != result["downloaded"]:
            raise RuntimeError(f"暂存图片与索引不符：{candidate.model_code}")
        pool: dict[str, Path] = {}
        for gallery in sorted(candidate.previous, key=lambda item: item.batch):
            pool.update(verified_files(gallery.manifest, gallery.folder))
        if candidate.current is not None:
            pool.update(verified_files(candidate.current, destination))
        reused = 0
        for digest, staged_path in staged:
            original = pool.get(digest)
            if original is not None:
                if not original.samefile(staged_path):
                    _link_over(original, staged_path)
                reused += 1
        compare = (baseline.manifest if baseline else None) if candidate.current is None else candidate.current
        before = {item[0] for item in signature(compare)}
        after = [item[0] for item in signature(result)]
        outcome.update(reused=reused, same=sum(digest in before for digest in after),
                       new=sum(digest not in before for digest in after),
                       removed=len(before - set(after)) if compare is not None else 0)
        if candidate.current is not None and signature(candidate.current) == signature(result):
            outcome["action"] = "unchanged"
            return outcome
        _archive_captured(destination, pending_history)
        images.publish_images(candidate.row, staging, candidate.directory, replace_current=True)
        outcome["action"] = "published"
    elif result["status"] == "no_images":
        if candidate.current is not None and candidate.current.get("status") == "no_images":
            outcome["action"] = "unchanged"
            return outcome
        _archive_captured(destination, pending_history)
        images.publish_images(candidate.row, staging, candidate.directory, replace_current=True)
        outcome["action"] = "published"
    else:
        # 失败只追加历史；当前目录已有明确结论时保持不变，否则写失败索引供采集重试。
        _archive_captured(destination, pending_history)
        images.publish_images(candidate.row, staging, candidate.directory,
                              replace_current=candidate.current is None)
        outcome["action"] = "failure_recorded"
    return outcome


def _connect_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _preview_lines(candidates: list[Candidate], stats: Counter[str]) -> list[str]:
    lines = [f"需要更新图库的公告：{len(candidates)} 条"]
    for item in candidates:
        baseline = item.baseline
        previous = (f"第{baseline.batch}批旧图库 {len(baseline.entries())} 张" if baseline else "无旧图库")
        current = ("当前目录已有图库" if item.current is not None else "当前目录无图库")
        lines.append(f"  {item.product_id}  {item.model_code}  第{item.batch}批  {previous}；{current}")
    skipped = {key: value for key, value in stats.items() if value}
    if skipped:
        lines.append("跳过：" + "，".join(f"{key} {value}" for key, value in sorted(skipped.items())))
    return lines


def run(args: argparse.Namespace) -> int:
    site_db = args.site_db.expanduser().resolve()
    pdf_root = args.pdf_root.expanduser().resolve()
    download_root = (args.download_root or pdf_root / "downloads" / "announcement_site").expanduser().resolve()
    if not site_db.is_file():
        print(f"业务库不存在：{site_db}", file=sys.stderr)
        return 1
    product_ids = set(args.product_id) if args.product_id else None
    galleries = archived_galleries(download_root)
    with closing(_connect_readonly(site_db)) as conn:
        candidates, stats = find_candidates(conn, pdf_root, galleries, product_ids=product_ids)
    if args.limit is not None:
        candidates = candidates[:args.limit]
    if not args.apply:
        if args.json:
            print(json.dumps({"mode": "preview", "candidates": [
                {"product_id": item.product_id, "model_code": item.model_code, "batch": item.batch,
                 "reason": item.reason, "previous_batch": item.baseline.batch if item.baseline else None,
                 "previous_photos": len(item.baseline.entries()) if item.baseline else 0,
                 "has_current_gallery": item.current is not None} for item in candidates],
                "skipped": dict(stats)}, ensure_ascii=False, indent=2))
        else:
            print("\n".join(_preview_lines(candidates, stats)))
            if candidates:
                print("预览未发请求、未写文件；确认取图后加 --apply。")
        return 0
    if not candidates:
        print("没有需要更新图库的公告。")
        return 0

    from miit_gonggao import collection

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = args.runs_dir.expanduser().resolve() / f"{stamp}-photo-refresh"
    staging_root = run_dir / "staging"
    outcomes: list[dict[str, Any]] = []
    with collection.database_lock(site_db), collection.request_pace(args) as pace, core.image_downloads(True):
        for index, candidate in enumerate(candidates, 1):
            try:
                outcome = refresh_one(candidate, staging_root)
            except Exception as exc:  # 单条异常不影响其他产品，记录后继续
                outcome = {"product_id": candidate.product_id, "model_code": candidate.model_code,
                           "batch": candidate.batch, "action": "error",
                           "error": f"{type(exc).__name__}: {exc}"}
            outcomes.append(outcome)
            print(f"[{index}/{len(candidates)}] {candidate.model_code} 第{candidate.batch}批："
                  f"{_describe(outcome)}", flush=True)
    actions = Counter(item.get("action") for item in outcomes)
    report = {"mode": "apply", "started": stamp, "site_db": site_db.as_posix(),
              "pace_warning": pace.warning, "actions": dict(actions), "products": outcomes,
              "skipped": dict(stats)}
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if actions.get("error"):
        print(f"有处理异常，暂存目录保留：{staging_root}", file=sys.stderr)
    else:
        shutil.rmtree(staging_root, ignore_errors=True)
    summary = "，".join(f"{ACTION_LABELS.get(key, key)} {value}" for key, value in sorted(actions.items()))
    print(f"图库更新：{summary}；结果：{run_dir / 'result.json'}")
    if pace.warning:
        print(pace.warning)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    problems = actions.get("failure_recorded", 0) + actions.get("error", 0)
    return core.download_exit_code(ok_pdf_count=len(outcomes) - problems, problem_count=problems)


ACTION_LABELS = {"published": "已更新", "unchanged": "已与官方一致", "failure_recorded": "获取失败",
                 "error": "处理异常"}


def _describe(outcome: dict[str, Any]) -> str:
    action = ACTION_LABELS.get(outcome.get("action"), outcome.get("action"))
    if outcome.get("status") == "ok":
        return (f"{action}；官方 {outcome['official']} 张，复用 {outcome['reused']} 张，"
                f"新增或更新 {outcome['new']} 张，旧图中官方已撤下 {outcome['removed']} 张")
    if outcome.get("status") == "no_images":
        return f"{action}；官方详情页无图"
    return f"{action}；{outcome.get('error') or '详见图片索引'}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py gonggao photos refresh",
        description="已有图库的公告重新发布后，按当前批次官方原图更新图库；默认只预览。")
    parser.add_argument("--apply", action="store_true", help="实际取图并发布到当前批次目录（单独取图，须明确授权）")
    parser.add_argument("--product-id", action="append",
                        help="只处理指定产品 ID（可重复）；无旧图库或当前已有图库的也核对官方原图")
    parser.add_argument("--limit", type=core.positive_int, help="最多处理多少条")
    parser.add_argument("--min-interval", type=float, help="请求最短间隔秒数，须与 --max-interval 同时给出")
    parser.add_argument("--max-interval", type=float, help="请求最长间隔秒数")
    parser.add_argument("--site-db", type=Path, default=DEFAULT_SITE_DB)
    parser.add_argument("--pdf-root", type=Path, default=UPSTREAM_ROOT,
                        help="documents.relative_path 的根目录，默认上游项目根")
    parser.add_argument("--download-root", type=Path, help="扫描旧图库的下载根目录，默认 <pdf-root>/downloads/announcement_site")
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument("--json", action="store_true", help="输出机器可读结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help"}:
        print("用法：main.py gonggao photos refresh [--apply] [--product-id ID] …\n"
              "  refresh  已有图库的公告重新发布后更新到当前批次（默认预览）")
        return 0
    if argv[0] != "refresh":
        print(f"未知子命令：{argv[0]}（可用：refresh）", file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv[1:])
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
