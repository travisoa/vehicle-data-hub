import sqlite3
from pathlib import Path

from miit_gonggao import collection_revisions as revisions


def write(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_only_same_batch_snapshots_are_archived(monkeypatch, tmp_path):
    root = tmp_path / "downloads" / "announcement_site"
    folder = root / "brand" / "ABC6500EV"
    current = write(folder / "410" / "brand_ABC6500EV_410_P100.pdf", b"%PDF-1.4 current")
    snapshot = write(folder / "410" / f"{'a' * 64}_brand_ABC6500EV_410_P100.pdf", b"%PDF-1.4 earlier download")
    # 更早批次是重新发布前的历史版本，更晚批次说明业务库落后：都不能被当成修订快照搬走。
    write(folder / "405" / "brand_ABC6500EV_405_P100.pdf", b"%PDF-1.4 batch 405")
    write(folder / "412" / "brand_ABC6500EV_412_P100.pdf", b"%PDF-1.4 batch 412")
    monkeypatch.setattr(revisions, "parse_pdf_fields", lambda path: {"model_code": "ABC6500EV"})
    monkeypatch.setattr(revisions, "pdf_metadata", lambda path: {})

    candidates, skipped = revisions.collect_candidates(root, {"P100": (current.resolve(), "410")})

    assert [item["source"] for item in candidates] == [snapshot]
    assert skipped["other_batch"] == 2


def test_unknown_batches_are_left_alone(monkeypatch, tmp_path):
    root = tmp_path / "downloads" / "announcement_site"
    current = write(root / "brand" / "410" / "brand_ABC6500EV_410_P100.pdf", b"%PDF-1.4 current")
    write(root / "brand" / "old" / "P100.pdf", b"%PDF-1.4 unnamed")
    monkeypatch.setattr(revisions, "parse_pdf_fields", lambda path: {})
    monkeypatch.setattr(revisions, "pdf_metadata", lambda path: {})

    candidates, skipped = revisions.collect_candidates(root, {"P100": (current.resolve(), "410")})

    assert candidates == []
    assert skipped["other_batch"] == 1


def test_current_documents_carry_the_current_batch(monkeypatch, tmp_path):
    db = tmp_path / "source.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE batches (id INTEGER PRIMARY KEY, batch TEXT NOT NULL);"
            "CREATE TABLE announcements (id INTEGER PRIMARY KEY, source_product_id TEXT, batch_id INTEGER);"
            "CREATE TABLE documents (announcement_id INTEGER, relative_path TEXT, is_pdf INTEGER);"
            "INSERT INTO batches VALUES (1, '0410');"
            "INSERT INTO announcements VALUES (1, 'P100', 1);"
            "INSERT INTO documents VALUES (1, 'downloads/a_410_P100.pdf', 1);"
        )
    conn.close()
    monkeypatch.setattr(revisions, "UPSTREAM_ROOT", tmp_path)

    assert revisions.load_current_documents(db) == {
        "P100": ((tmp_path / "downloads" / "a_410_P100.pdf").resolve(), "410")}


def test_batch_from_filename():
    assert revisions.batch_from_filename(Path("brand_ABC_0405_P100.pdf")) == "405"
    assert revisions.batch_from_filename(Path("brand_ABC_405_P100_历史快照_20260101.pdf")) == "405"
    assert revisions.batch_from_filename(Path("P100.pdf")) is None
