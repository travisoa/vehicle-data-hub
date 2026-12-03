"""参数页取不到的改装车按官方详情页补底盘引用：解析、候选清单、点名取回、身份核对与判定接入；请求全部离线替身。"""

import json
import sqlite3
from contextlib import closing

import pytest

from miit_gonggao import chassis_energy as C
from miit_gonggao import collection, core
from miit_gonggao import detail_pages as D


def detail_html(pid="AB459255", batch="410", model="CL5045TQZ6APZ", chassis="3671298"):
    return (f"<table><tr><td>产品ID</td><td>{pid}</td><td>批次</td><td>{batch}</td></tr>"
            f"<tr><td>车辆型号</td><td>{model}</td><td>车辆名称</td><td>清障车</td></tr>"
            f"<tr><td>企业名称</td><td>程力汽车集团股份有限公司</td><td>底盘ID</td><td>{chassis}</td></tr>"
            f"<tr><td>底盘型号及企业</td><td></td><td>燃料种类</td><td></td></tr></table>").encode()


def official_row(pid="AB459255", model="CL5045TQZ6APZ", batch="410"):
    return {"cpid": pid, "clxh": model, "gppc": batch, "clmc": "清障车", "dataTag": "Z"}


def business_db(path, *, is_pdf=0, name="清障车", fields=None, chassis_fuel="柴油", fields_row=True):
    with closing(sqlite3.connect(path)) as conn:
        collection.ensure_schema(conn)
        C.ensure_schema(conn)
        conn.execute("INSERT INTO vehicles VALUES (1, 'x', 'CL5045TQZ6APZ', 'x', '1', '专用车', '', '')")
        conn.execute("INSERT INTO announcements (id, source_product_id, vehicle_id, model_code, product_name, company,"
                     " raw_json, first_seen_at) VALUES (1, 'AB459255', 1, 'CL5045TQZ6APZ', ?, '程力', ?, 'now')",
                     (name, json.dumps({"clxh": "CL5045TQZ6APZ", "clmc": name})))
        conn.execute("INSERT INTO documents (announcement_id, relative_path, is_pdf, bytes, downloaded_at) "
                     "VALUES (1, 'x/AB459255.html', ?, 331, 'now')", (is_pdf,))
        if fields_row:  # 常规采集遇到参数页出错时不写解析字段行；离线恢复的才有
            conn.execute("INSERT INTO announcement_fields VALUES (1, ?, NULL)",
                         (json.dumps(fields or {"model_code": "CL5045TQZ6APZ", "product_name": name},
                                     ensure_ascii=False),))
        if chassis_fuel:
            conn.execute("INSERT INTO chassis_products (product_id, model_code, batch, fuel_type, status, checked_at) "
                         "VALUES ('3671298', 'YTQ1041KK332', 411, ?, 'ok', 'now')", (chassis_fuel,))
        conn.commit()


def test_detail_page_lists_every_chassis_id():
    fields = D.parse_detail(detail_html(chassis="3995604<br/>4015851"))
    assert D.chassis_ids(fields) == ["3995604", "4015851"]
    assert D.chassis_ids(D.parse_detail(detail_html(chassis="3995604\r\n4015851"))) == ["3995604", "4015851"]
    assert D.chassis_ids({"底盘ID": ""}) == []


def test_parameter_page_references_win_over_the_detail_page():
    detail = {"底盘ID": "3671298"}
    own = {"chassis_references": json.dumps([{"product_id": "1", "model_code": "EQ1"}])}
    assert D.supplement_chassis(own, detail) is own
    assert D.supplement_chassis({}, None) == {}
    assert D.supplement_chassis({}, {"底盘ID": ""}) == {}
    supplemented = D.supplement_chassis({"product_name": "清障车"}, detail)
    assert C.chassis_refs(supplemented) == [{"product_id": "3671298", "model_code": "", "category": "",
                                             "product_name": ""}]
    # 详情页只给底盘 ID：按已存底盘公告的燃料判定，与参数页引用同一规则
    known = {"3671298": {"product_id": "3671298", "model_code": "YTQ1041KK332", "fuel_type": "柴油",
                         "status": C.STATUS_OK, "product_name": "载货汽车底盘"}}
    assert C.vehicle_energy_from_chassis(supplemented, known) == C.ChassisEnergy("燃油", "柴油", "chassis_detail")
    assert C.vehicle_energy_from_chassis(supplemented, {}).method == "unresolved"


def test_only_non_pdf_vehicles_without_energy_or_chassis_are_pending(tmp_path):
    cases = {
        "missing": ({}, ["AB459255"]),
        "no_fields_row": ({"fields_row": False}, ["AB459255"]),
        "pdf": ({"is_pdf": 1}, []),
        "named_energy": ({"name": "纯电动清障车"}, []),
        "own_refs": ({"fields": {"chassis_references": json.dumps([{"product_id": "1", "model_code": "EQ1"}])}}, []),
        "not_vehicle": ({"name": "载货汽车底盘"}, []),
    }
    for label, (kwargs, expected) in cases.items():
        path = tmp_path / f"{label}.sqlite"
        business_db(path, **kwargs)
        with closing(sqlite3.connect(path)) as conn:
            assert [p["product_id"] for p in D.pending_products(conn, tmp_path / "none")] == expected, label


def test_check_one_verifies_identity_before_the_detail_page_is_used(monkeypatch):
    conn = sqlite3.connect(":memory:")
    D.ensure_schema(conn)
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [official_row(), official_row(pid="OTHER")])
    payloads = []
    monkeypatch.setattr(core, "post_form", lambda url, data, **k: payloads.append((url, data)) or (detail_html(), {}))
    assert D.check_one(conn, "AB459255", "CL5045TQZ6APZ") == D.STATUS_OK
    assert payloads[0][0] == core.DETAIL_URL and payloads[0][1]["gid"] == "AB459255"
    record = D.load_records(conn)["AB459255"]
    assert (record["status"], record["batch"]) == (D.STATUS_OK, 410)
    assert D.load_details(conn) == {"AB459255": D.parse_detail(detail_html())}
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_html(batch="408"), {}))
    assert D.check_one(conn, "AB459255", "CL5045TQZ6APZ") == D.STATUS_MISMATCH
    assert D.load_details(conn) == {}  # 身份不符的不参与判定
    monkeypatch.setattr(core, "post_form", lambda *a, **k: ("<title>访问行为验证</title>".encode(), {}))
    assert D.check_one(conn, "AB459255", "CL5045TQZ6APZ") == D.STATUS_FAILED
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [])
    assert D.check_one(conn, "AB459255", "CL5045TQZ6APZ") == D.STATUS_NOT_FOUND
    assert D.load_records(conn)["AB459255"]["attempts"] == 4


def test_command_fetches_only_products_the_user_named(tmp_path, monkeypatch, capsys):
    path = tmp_path / "site.sqlite"
    business_db(path, fields_row=False)
    refreshes = []
    monkeypatch.setattr(collection, "refresh_collection_status",
                        lambda db_path, **kwargs: refreshes.append(kwargs["reason"]))
    monkeypatch.setattr(core, "post_form", lambda *a, **k: pytest.fail("预览和未点名的产品不能请求"))
    common = ["--site-db", str(path), "--catalog-db", str(tmp_path / "none"),
              "--cache-dir", str(tmp_path / "cache"), "--runs-dir", str(tmp_path / "runs")]
    assert D.main(common) == 0
    out = capsys.readouterr().out
    assert "候选 AB459255 CL5045TQZ6APZ 清障车 程力（未取）" in out
    assert "detail-pages --apply AB459255" in out
    # 不点名不取；点名不在候选里的直接拒绝，不发请求
    with pytest.raises(SystemExit):
        D.main([*common, "--apply"])
    assert D.main([*common, "--apply", "OTHER"]) == 2
    assert refreshes == []
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [official_row()])
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_html(), {}))
    assert D.main([*common, "--apply", "AB459255"]) == 0
    out = capsys.readouterr().out
    assert "已取详情页 AB459255 CL5045TQZ6APZ 清障车" in out and "3671298（YTQ1041KK332，柴油）" in out
    assert "判为燃油" in out
    assert refreshes == ["detail_pages"]
    with closing(sqlite3.connect(path)) as conn:
        [vehicle] = C.pending_vehicles(conn, tmp_path / "none")
        assert vehicle["refs"][0]["product_id"] == "3671298"
    # 已取回的不再重复请求
    monkeypatch.setattr(core, "post_form", lambda *a, **k: pytest.fail("已取回的不应再请求"))
    assert D.main([*common, "--apply", "AB459255"]) == 0
    assert "已取回过，跳过：AB459255" in capsys.readouterr().out


def test_preview_only_suggests_products_worth_requesting(tmp_path, capsys):
    path = tmp_path / "site.sqlite"
    business_db(path)
    common = ["--site-db", str(path), "--catalog-db", str(tmp_path / "none")]
    with closing(sqlite3.connect(path)) as conn:
        D.ensure_schema(conn)
        for status in (D.STATUS_MISMATCH, D.STATUS_FAILED):
            D.store(conn, "AB459255", "CL5045TQZ6APZ", status=status, error="x")
            conn.commit()
            capsys.readouterr()
            assert D.main(common) == 0
            out = capsys.readouterr().out
            assert f"候选 AB459255 CL5045TQZ6APZ 清障车 程力（{status}：x）" in out
            # 身份不符的再取多半一样，不进建议命令；失败的照常建议重试
            assert ("--apply AB459255" in out) == (status == D.STATUS_FAILED), status
