"""重新发布后的图库更新：候选判定、旧图复用、失败与已一致的处理；网络请求全部离线替身。"""

import io
import json
import sqlite3
from contextlib import closing

import pytest
from PIL import Image

from miit_gonggao import collection, core, images, photo_refresh

PID, MODEL = "AB123", "ABC6500EV"


def jpeg(color):
    stream = io.BytesIO()
    Image.new("RGB", (24, 16), color).save(stream, format="JPEG")
    return stream.getvalue()


def row(batch):
    return {"cpid": PID, "gppc": batch, "pc": batch, "clxh": MODEL, "cpsb": "示例牌", "dataTag": "Z"}


def detail(batch, *names):
    tags = "".join(f'<img src="getPic?gid={PID}&amp;pc={batch}&amp;zpname={name}">' for name in names)
    return (f'<table><tr><td>{tags}</td></tr><tr><td>产品ID</td><td>{PID}</td><td>批次</td><td>{batch}</td></tr>'
            f'<tr><td>车辆型号</td><td>{MODEL}</td></tr></table>').encode()


def serve(monkeypatch, batch, photos):
    """官方详情页按 photos（名称 -> 颜色）列出图片。"""
    calls = []
    monkeypatch.setattr(core, "post_form", lambda *a, **k: calls.append("detail") or (detail(batch, *photos), {}))

    def get(url, **_kwargs):
        calls.append(url)
        return jpeg(photos[url.rsplit("=", 1)[1]]), {}

    monkeypatch.setattr(core, "http_request", get)
    return calls


def document_dir(root, batch):
    return root / "downloads" / "announcement_site" / "示例牌" / "示例车" / f"第{batch}批"


def gallery(monkeypatch, root, batch, photos):
    """在 batch 的 PDF 目录里放一份已核验图库（与采集时 download_param_page 的落盘一致）。"""
    serve(monkeypatch, batch, photos)
    directory = document_dir(root, batch)
    result = images.download_product_images(row(batch), directory)
    assert result["status"] == "ok"
    return directory


def business_db(root, batch):
    path = root / "data" / "announcement_site.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = document_dir(root, batch) / f"示例牌_{MODEL}_{batch}_{PID}.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4 test")
    with closing(sqlite3.connect(path)) as conn:
        collection.ensure_schema(conn)
        conn.execute("INSERT INTO vehicles VALUES (1, '示例车', ?, '示例车', '1', '乘用车', '', '')", (MODEL,))
        conn.execute("INSERT INTO batches VALUES (1, ?)", (batch,))
        conn.execute("INSERT INTO announcements (id, source_product_id, vehicle_id, batch_id, model_code, product_name,"
                     " raw_json, first_seen_at) VALUES (1, ?, 1, 1, ?, '纯电动多用途乘用车', ?, 'now')",
                     (PID, MODEL, json.dumps(row(batch))))
        conn.execute("INSERT INTO documents (announcement_id, relative_path, is_pdf, bytes, downloaded_at) "
                     "VALUES (1, ?, 1, 13, 'now')", (pdf.relative_to(root).as_posix(),))
        conn.commit()
    return path


def candidates(root, **kwargs):
    galleries = photo_refresh.archived_galleries(root / "downloads" / "announcement_site")
    with closing(sqlite3.connect(root / "data" / "announcement_site.sqlite")) as conn:
        return photo_refresh.find_candidates(conn, root, galleries, **kwargs)


def test_republished_product_with_an_earlier_gallery_is_a_candidate(tmp_path, monkeypatch):
    gallery(monkeypatch, tmp_path, "408", {"a0": "red", "a1": "blue"})
    business_db(tmp_path, "409")
    found, stats = candidates(tmp_path)
    assert [(item.product_id, item.batch, item.baseline.batch) for item in found] == [(PID, 409, 408)]
    assert found[0].current is None and not stats


def test_snapshots_and_foreign_folders_are_not_galleries(tmp_path, monkeypatch):
    for skip_dir in (core.ANNOUNCEMENT_SNAPSHOT_DIRNAME, "_revisions", "分类公告"):
        directory = gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
        excluded = tmp_path / "downloads" / "announcement_site" / skip_dir / "x" / "images"
        excluded.mkdir(parents=True, exist_ok=True)
        (directory / "images" / f"{MODEL}_{PID}").rename(excluded / f"{MODEL}_{PID}")
        assert photo_refresh.archived_galleries(tmp_path / "downloads" / "announcement_site") == {}
    # 目录名与索引身份不符时同样不算
    directory = gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    (directory / "images" / f"{MODEL}_{PID}").rename(directory / "images" / "OTHER_X1")
    assert photo_refresh.archived_galleries(tmp_path / "downloads" / "announcement_site") == {}


def test_current_gallery_or_no_history_is_skipped(tmp_path, monkeypatch):
    business_db(tmp_path, "409")
    assert candidates(tmp_path) == ([], {})  # 没有任何图库：不扩大取图范围
    gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    gallery(monkeypatch, tmp_path, "409", {"a0": "red"})
    found, stats = candidates(tmp_path)
    assert found == [] and stats["current_gallery"] == 1
    requested, req_stats = candidates(tmp_path, product_ids={PID})
    assert [(item.reason, item.current["status"]) for item in requested] == [("requested", "ok")]
    assert "requested_not_found" not in req_stats
    # 业务库存在但缺 dataTag 的指定产品只计 skipped_without_data_tag，不重复计 requested_not_found
    with closing(sqlite3.connect(tmp_path / "data" / "announcement_site.sqlite")) as conn:
        no_tag = {key: value for key, value in row("409").items() if key != "dataTag"}
        conn.execute("UPDATE announcements SET raw_json = ? WHERE source_product_id = ?",
                     (json.dumps(no_tag), PID))
        conn.commit()
    skipped_candidates, skipped_stats = candidates(tmp_path, product_ids={PID, "MISSING_PID"})
    assert skipped_candidates == []
    assert dict(skipped_stats) == {"skipped_without_data_tag": 1, "requested_not_found": 1}


def test_duplicate_identical_slots_in_official_detail_reuse_and_publish(tmp_path, monkeypatch):
    """同一产品不同槽位上传了同内容图片（相同 SHA-256）时不报错，全部硬链接复用旧图。"""
    old_dir = gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    business_db(tmp_path, "409")
    [candidate], _ = candidates(tmp_path)
    serve(monkeypatch, "409", {"a0": "red", "a1": "red"})
    outcome = photo_refresh.refresh_one(candidate, tmp_path / "staging")
    assert (outcome["action"], outcome["official"], outcome["reused"], outcome["new"]) == ("published", 2, 2, 0)
    new_folder = images.image_folder(row("409"), document_dir(tmp_path, "409"))
    old_folder = images.image_folder(row("408"), old_dir)
    current = images.read_image_result(row("409"), document_dir(tmp_path, "409"))
    old_file = old_folder / images.read_image_result(row("408"), old_dir)["images"][0]["file"]
    assert len(current["images"]) == 2
    assert all((new_folder / item["file"]).samefile(old_file) for item in current["images"])


def test_refresh_reuses_unchanged_photos_and_keeps_the_old_gallery(tmp_path, monkeypatch):
    old_dir = gallery(monkeypatch, tmp_path, "408", {"a0": "red", "a1": "blue"})
    old_manifest = (old_dir / "images" / f"{MODEL}_{PID}" / "manifest.json").read_bytes()
    business_db(tmp_path, "409")
    [candidate], _ = candidates(tmp_path)
    serve(monkeypatch, "409", {"a0": "red", "a2": "green"})
    outcome = photo_refresh.refresh_one(candidate, tmp_path / "staging")
    assert (outcome["action"], outcome["official"], outcome["reused"], outcome["new"], outcome["removed"]) == (
        "published", 2, 1, 1, 1)
    current = images.read_image_result(row("409"), document_dir(tmp_path, "409"))
    assert current["batch"] == "409" and [item["name"] for item in current["images"]] == ["a0", "a2"]
    new_folder = images.image_folder(row("409"), document_dir(tmp_path, "409"))
    old_folder = images.image_folder(row("408"), old_dir)
    shared = current["images"][0]["file"]
    assert (new_folder / shared).samefile(old_folder / shared)  # 未变的原图共用一份文件
    assert (old_folder / "manifest.json").read_bytes() == old_manifest  # 旧图库原样保留
    assert candidates(tmp_path)[0] == []


def test_refresh_leaves_a_gallery_that_already_matches(tmp_path, monkeypatch):
    gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    gallery(monkeypatch, tmp_path, "409", {"a0": "red"})
    business_db(tmp_path, "409")
    [candidate], _ = candidates(tmp_path, product_ids={PID})
    folder = images.image_folder(row("409"), document_dir(tmp_path, "409"))
    before = sorted(path.name for path in folder.iterdir())
    serve(monkeypatch, "409", {"a0": "red"})
    assert photo_refresh.refresh_one(candidate, tmp_path / "staging")["action"] == "unchanged"
    assert sorted(path.name for path in folder.iterdir()) == before


@pytest.mark.parametrize("has_current", [False, True])
def test_failed_lookup_keeps_a_conclusive_current_manifest(tmp_path, monkeypatch, has_current):
    gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    if has_current:
        gallery(monkeypatch, tmp_path, "409", {"a0": "red"})
    business_db(tmp_path, "409")
    [candidate], _ = candidates(tmp_path, product_ids={PID})
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (b"<title>captcha</title>", {}))
    assert photo_refresh.refresh_one(candidate, tmp_path / "staging")["action"] == "failure_recorded"
    current = images.read_image_result(row("409"), document_dir(tmp_path, "409"))
    assert current["status"] == ("ok" if has_current else "failed")


def test_recovered_manifest_is_kept_as_history_before_replacement(tmp_path, monkeypatch):
    gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    business_db(tmp_path, "409")
    folder = images.image_folder(row("409"), document_dir(tmp_path, "409"))
    folder.mkdir(parents=True)
    recovered = {"product_id": PID, "model_code": MODEL, "batch": "409", "status": "failed", "failed": 1,
                 "images": [], "recovered_from_site": "x"}
    (folder / "manifest.json").write_text(json.dumps(recovered))
    [candidate], _ = candidates(tmp_path)
    serve(monkeypatch, "409", {"a0": "red"})
    photo_refresh.refresh_one(candidate, tmp_path / "staging")
    history = [json.loads(path.read_text()) for path in sorted(folder.glob("manifest_*.json"))]
    assert history[0] == recovered and history[-1]["status"] == "ok"


def test_unchanged_recovered_gallery_writes_no_history_file(tmp_path, monkeypatch):
    """快照恢复写入的结论性 manifest.json 与官方一致时，不向正式目录写入任何新文件。"""
    business_db(tmp_path, "409")
    gallery(monkeypatch, tmp_path, "409", {"a0": "red"})
    folder = images.image_folder(row("409"), document_dir(tmp_path, "409"))
    for history_file in folder.glob("manifest_*.json"):
        history_file.unlink()
    before = sorted(path.name for path in folder.iterdir())
    [candidate], _ = candidates(tmp_path, product_ids={PID})
    serve(monkeypatch, "409", {"a0": "red"})
    assert photo_refresh.refresh_one(candidate, tmp_path / "staging")["action"] == "unchanged"
    assert sorted(path.name for path in folder.iterdir()) == before


def test_preview_sends_no_request_and_apply_publishes(tmp_path, monkeypatch, capsys):
    gallery(monkeypatch, tmp_path, "408", {"a0": "red"})
    site_db = business_db(tmp_path, "409")
    monkeypatch.setattr(core, "post_form", lambda *a, **k: pytest.fail("预览不能请求"))
    common = ["refresh", "--site-db", str(site_db), "--pdf-root", str(tmp_path), "--runs-dir", str(tmp_path / "runs")]
    assert photo_refresh.main(common) == 0
    assert "需要更新图库的公告：1 条" in capsys.readouterr().out
    assert images.read_image_result(row("409"), document_dir(tmp_path, "409")) is None
    serve(monkeypatch, "409", {"a0": "red", "a1": "blue"})
    assert photo_refresh.main([*common, "--apply"]) == 0
    assert images.read_image_result(row("409"), document_dir(tmp_path, "409"))["downloaded"] == 2
    [result] = (tmp_path / "runs").glob("*-photo-refresh/result.json")
    assert json.loads(result.read_text())["actions"] == {"published": 1}
    assert not list((tmp_path / "runs").glob("*/staging"))
