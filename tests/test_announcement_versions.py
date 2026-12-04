import json
import sqlite3
from pathlib import Path

from miit_gonggao import announcement_versions as versions
from miit_gonggao import collection as seed


class ScriptedSource:
    name = "scripted"

    def __init__(self):
        self.content = b"%PDF-1.4 old"

    def download(self, row, folder):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"brand_ABC6500EV_{row['gppc']}_P100.pdf"
        path.write_bytes(self.content)
        return path, True, len(self.content)


def business_db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "source.sqlite")
    seed.ensure_schema(conn)
    return conn


def store(conn, tmp_path, source, monkeypatch, *, batch: str, fields: dict) -> bool:
    vehicle = seed.upsert_vehicle(conn, dict(common_name="demo", model_code="ABC6500EV", catalog="catalog",
                                             batch="32", category="乘用车", seq="1", company="demo"))
    monkeypatch.setattr(seed, "parse_pdf", lambda *_: (dict(fields), ""))
    outcome = seed.store_announcement(
        conn, row=dict(cpid="P100", clxh="ABC6500EV", clmc="demo", cpsb="brand", gppc=batch),
        vehicle_id=vehicle, market_name="demo", download_root=tmp_path / "downloads", pdf_root=tmp_path,
        catalog_db=tmp_path / "catalog.sqlite", source=source)
    conn.commit()
    return outcome[0]


def test_republication_keeps_the_superseded_version(monkeypatch, tmp_path):
    conn = business_db(tmp_path)
    source = ScriptedSource()
    assert store(conn, tmp_path, source, monkeypatch, batch="408", fields={"batch": "408", "other": "选装:A。"})
    old_path = conn.execute("SELECT relative_path FROM documents").fetchone()[0]
    assert conn.execute("SELECT count(*) FROM announcement_versions").fetchone()[0] == 0

    source.content = b"%PDF-1.4 new"
    assert store(conn, tmp_path, source, monkeypatch, batch="411", fields={"batch": "411", "other": "选装:A、B。"})
    row = conn.execute("SELECT source_product_id, batch, relative_path, fields_json, origin, parser_sha256 "
                       "FROM announcement_versions").fetchall()
    assert row == [("P100", "408", old_path, json.dumps({"batch": "408", "other": "选装:A。"},
                                                            ensure_ascii=False, sort_keys=True),
                    "superseded", None)]
    assert (tmp_path / old_path).read_bytes() == b"%PDF-1.4 old"
    assert conn.execute("SELECT b.batch FROM announcements a JOIN batches b ON b.id=a.batch_id").fetchone() == ("411",)


def test_same_batch_refresh_is_not_a_new_version(monkeypatch, tmp_path):
    conn = business_db(tmp_path)
    source = ScriptedSource()
    assert store(conn, tmp_path, source, monkeypatch, batch="408", fields={"batch": "408"})
    source.content = b"%PDF-1.4 regenerated"
    assert store(conn, tmp_path, source, monkeypatch, batch="408", fields={"batch": "408"})
    assert conn.execute("SELECT count(*) FROM announcement_versions").fetchone()[0] == 0


def test_failed_republication_records_nothing(monkeypatch, tmp_path):
    conn = business_db(tmp_path)
    source = ScriptedSource()
    assert store(conn, tmp_path, source, monkeypatch, batch="408", fields={"batch": "408"})
    monkeypatch.setattr(seed, "parse_pdf", lambda *_: ({}, "invalid layout"))
    vehicle = conn.execute("SELECT id FROM vehicles").fetchone()[0]
    outcome = seed.store_announcement(
        conn, row=dict(cpid="P100", clxh="ABC6500EV", clmc="demo", cpsb="brand", gppc="411"),
        vehicle_id=vehicle, market_name="demo", download_root=tmp_path / "downloads", pdf_root=tmp_path,
        catalog_db=tmp_path / "catalog.sqlite", source=source)
    conn.commit()
    assert not outcome[0]
    assert conn.execute("SELECT count(*) FROM announcement_versions").fetchone()[0] == 0


def seed_current(conn: sqlite3.Connection, tmp_path: Path, product_id: str, batch: str) -> None:
    vehicle = seed.upsert_vehicle(conn, dict(common_name="demo", model_code=f"M{product_id}", catalog="catalog",
                                             batch="32", category="乘用车", seq="1", company="demo"))
    batch_id = seed.get_or_create_id(conn, "batches", batch, "batch")
    conn.execute("INSERT INTO announcements(source_product_id, vehicle_id, batch_id, model_code, raw_json, "
                 "first_seen_at) VALUES (?, ?, ?, ?, '{}', 'now')", (product_id, vehicle, batch_id, f"M{product_id}"))
    announcement_id = conn.execute("SELECT id FROM announcements WHERE source_product_id=?",
                                   (product_id,)).fetchone()[0]
    relative = f"downloads/announcement_site/brand/demo/第{batch}批/brand_M_{batch}_{product_id}.pdf"
    write_pdf(tmp_path / relative, b"current")
    conn.execute("INSERT INTO documents(announcement_id, relative_path, is_pdf, bytes, sha256, downloaded_at) "
                 "VALUES (?, ?, 1, 10, 'x', 'now')", (announcement_id, relative))
    conn.commit()


def write_pdf(path: Path, body: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 " + body)
    return path


def test_disk_scan_registers_older_batches_only(tmp_path, monkeypatch):
    conn = business_db(tmp_path)
    seed_current(conn, tmp_path, "P1", "411")
    root = tmp_path / "downloads" / "announcement_site"
    old = write_pdf(root / "brand" / "demo" / "第408批" / "brand_M_408_P1.pdf", b"old")
    write_pdf(root / "brand" / "demo" / "第408批" / ("a" * 64 + "_brand_M_408_P1.pdf"), b"old copy")
    write_pdf(root / "brand" / "demo" / "第412批" / "brand_M_412_P1.pdf", b"newer")
    write_pdf(root / "brand" / "other" / "第405批" / "brand_N_405_P9.pdf", b"unknown")
    write_pdf(root / "_snapshots" / "x" / "brand_M_407_P1.pdf", b"staging")
    write_pdf(root / "分类公告" / "乘用车" / "brand_M_406_P1.pdf", b"hard link")
    (root / "brand" / "demo" / "第409批").mkdir(parents=True)
    (root / "brand" / "demo" / "第409批" / "brand_M_409_P1.pdf").write_text("<html>")
    conn.close()
    monkeypatch.setattr(versions, "parser_digest", lambda: "parser-1")

    def parse(path: Path) -> dict[str, str]:
        return {"batch": path.name.split("_")[-2], "gross_mass": "2000"}

    kwargs = dict(download_root=root, upstream_root=tmp_path, runs_dir=tmp_path / "runs", parser=parse)
    preview = versions.run(tmp_path / "source.sqlite", apply=False, **kwargs)
    plan = preview["plan"]
    assert [(item.product_id, item.batch, item.reason) for item in plan.candidates] == [("P1", "408", "new")]
    assert plan.candidates[0].relative_path == old.relative_to(tmp_path).as_posix()
    assert plan.stats["duplicate_files"] == 1 and plan.stats["not_pdf"] == 1
    assert plan.stats["unknown_product"] == 1
    assert plan.newer_than_current == [{"product_id": "P1", "batch": "412", "current_batch": "411"}]

    applied = versions.run(tmp_path / "source.sqlite", apply=True, **kwargs)
    assert applied["applied"] == 1
    with sqlite3.connect(tmp_path / "source.sqlite") as check:
        rows = check.execute("SELECT source_product_id, batch, relative_path, fields_json, parser_sha256, origin "
                             "FROM announcement_versions").fetchall()
    assert rows == [("P1", "408", old.relative_to(tmp_path).as_posix(),
                     json.dumps({"batch": "408", "gross_mass": "2000"}), "parser-1", "disk_scan")]
    assert json.loads((applied["summary"]).read_text())["phase"] == "completed"

    again = versions.run(tmp_path / "source.sqlite", apply=False, **kwargs)["plan"]
    assert again.candidates == [] and again.stats["registered"] == 1

    monkeypatch.setattr(versions, "parser_digest", lambda: "parser-2")
    stale = versions.run(tmp_path / "source.sqlite", apply=False, **kwargs)["plan"]
    assert [(item.batch, item.reason) for item in stale.candidates] == [("408", "reparse")]


def test_superseded_rows_are_reparsed_with_the_current_parser(monkeypatch, tmp_path):
    conn = business_db(tmp_path)
    source = ScriptedSource()
    monkeypatch.setattr(seed, "UPSTREAM_ROOT", tmp_path)
    assert store(conn, tmp_path, source, monkeypatch, batch="408", fields={"batch": "408"})
    assert store(conn, tmp_path, source, monkeypatch, batch="411", fields={"batch": "411"})
    conn.close()
    monkeypatch.setattr(versions, "parser_digest", lambda: "parser-1")
    plan = versions.run(tmp_path / "source.sqlite", apply=False, download_root=tmp_path / "downloads",
                        upstream_root=tmp_path, runs_dir=tmp_path / "runs")["plan"]
    assert [(item.batch, item.reason) for item in plan.candidates] == [("408", "reparse")]


def test_cli_routes_versions(monkeypatch):
    import main

    calls = []
    monkeypatch.setattr(versions, "main", lambda argv: calls.append(argv) or 0)
    assert main.main(["gonggao", "versions", "--limit", "3"]) == 0
    assert calls == [["--limit", "3"]]
