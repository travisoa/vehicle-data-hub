"""改装整车按引用底盘公告判定动力：判定规则、底盘定位与详情核对、命令的预览与写入；请求全部离线替身。"""

import json
import sqlite3
from contextlib import closing

import pytest

from miit_gonggao import chassis_energy as C
from miit_gonggao import collection, core


def ref(pid="3316095", code="CA1180P62K1L4A1E6", name="载货汽车底盘"):
    return {"product_id": pid, "model_code": code, "category": "二类", "product_name": name}


def fields(*refs):
    return {"chassis_references": json.dumps(list(refs), ensure_ascii=False)}


def stored(pid="3316095", code="CA1180P62K1L4A1E6", fuel="柴油", status=C.STATUS_OK):
    return {pid: {"product_id": pid, "model_code": code, "fuel_type": fuel, "status": status,
                  "product_name": "平头载货汽车底盘"}}


def test_detail_fuel_type_decides_fossil_vehicles():
    result = C.vehicle_energy_from_chassis(fields(ref()), stored())
    assert result == C.ChassisEnergy("燃油", "柴油", "chassis_detail")


def test_chassis_name_is_used_when_no_detail_is_stored():
    result = C.vehicle_energy_from_chassis(fields(ref(name="平头天然气载货汽车底")), {})
    assert result == C.ChassisEnergy("燃油", "天然气", "chassis_name")
    assert C.vehicle_energy_from_chassis(fields(ref()), {}).method == "unresolved"
    assert C.vehicle_energy_from_chassis({}, {}).method == "no_reference"


@pytest.mark.parametrize("record", [
    stored(status=C.STATUS_NOT_FOUND), stored(fuel=""), stored(code="OTHER1"),
])
def test_unusable_detail_falls_back_to_the_name(record):
    assert C.vehicle_energy_from_chassis(fields(ref(name="平头柴油载货汽车底盘")), record).method == "chassis_name"
    assert C.vehicle_energy_from_chassis(fields(ref()), record).method == "unresolved"


def test_every_referenced_chassis_must_be_fossil():
    two = fields(ref(), ref(pid="2", code="EQ1180", name="载货汽车底盘"))
    assert C.vehicle_energy_from_chassis(two, stored()).method == "unresolved"
    both = {**stored(), **stored(pid="2", code="EQ1180", fuel="天然气")}
    assert C.vehicle_energy_from_chassis(two, both) == C.ChassisEnergy("燃油", "柴油/天然气", "chassis_detail")
    # 新能源或混合动力整车须在名称里写明；名称没写而底盘是新能源，引用有矛盾，不归类
    assert C.vehicle_energy_from_chassis(fields(ref()), stored(fuel="电")).method == "conflict"
    assert C.vehicle_energy_from_chassis(fields(ref(name="纯电动载货汽车底盘")), {}).method == "conflict"
    mixed = {**stored(), **stored(pid="2", code="EQ1180", fuel="柴油/电混合动力")}
    assert C.vehicle_energy_from_chassis(two, mixed).method == "conflict"
    # 不含「电」的双燃料/两用燃料在详情与名称路径都归为燃油；含「电」的双燃料按混动判矛盾
    assert C.vehicle_energy_from_chassis(fields(ref()), stored(fuel="柴油/LNG双燃料")) == C.ChassisEnergy(
        "燃油", "柴油/LNG双燃料", "chassis_detail")
    assert C.vehicle_energy_from_chassis(fields(ref(name="平头柴油/LNG双燃料载货汽车底盘")), {}) == C.ChassisEnergy(
        "燃油", "柴油", "chassis_name")
    assert C.vehicle_energy_from_chassis(fields(ref(name="平头双燃料载货汽车底盘")), {}) == C.ChassisEnergy(
        "燃油", "双燃料", "chassis_name")
    assert C.vehicle_energy_from_chassis(fields(ref()), stored(fuel="汽油/电双燃料")).method == "conflict"
    assert C.vehicle_energy_from_chassis(fields(ref(name="平头汽油/电双燃料载货汽车底盘")), {}).method == "conflict"


def test_empty_or_placeholder_detail_fuel_checks_official_name_before_reference_name():
    # 详情页燃料栏为空或填占位符时，不把占位符误判为燃油，且优先使用官方详情页的产品名称
    ev_detail = {"3316095": {"product_id": "3316095", "model_code": "CA1180P62K1L4A1E6", "fuel_type": "",
                             "status": C.STATUS_OK, "product_name": "纯电动载货汽车底盘"}}
    assert C.vehicle_energy_from_chassis(fields(ref()), ev_detail).method == "conflict"
    placeholder_detail = {"3316095": {"product_id": "3316095", "model_code": "CA1180P62K1L4A1E6", "fuel_type": "—",
                                      "status": C.STATUS_OK, "product_name": "平头载货汽车底盘"}}
    assert C.vehicle_energy_from_chassis(fields(ref()), placeholder_detail).method == "unresolved"
    diesel_name_detail = {"3316095": {"product_id": "3316095", "model_code": "CA1180P62K1L4A1E6", "fuel_type": "无",
                                      "status": C.STATUS_OK, "product_name": "平头柴油载货汽车底盘"}}
    assert C.vehicle_energy_from_chassis(fields(ref()), diesel_name_detail) == C.ChassisEnergy(
        "燃油", "柴油", "chassis_name")


def detail_page(pid="3316095", batch="409", code="CA1180P62K1L4A1E6", fuel="柴油"):
    return (f"<table><tr><td>底盘ID</td><td>{pid}</td><td>批次</td><td>{batch}</td></tr>"
            f"<tr><td>底盘型号</td><td>{code}</td><td>产品名称</td><td>平头柴油载货汽车底盘</td></tr>"
            f"<tr><td>底盘类别</td><td>二类</td><td>燃料种类</td><td>{fuel}</td></tr>"
            f"<tr><td>排放依据标准</td><td>GB17691-2018国Ⅵ</td></tr></table>").encode()


def memory_db():
    conn = sqlite3.connect(":memory:")
    C.ensure_schema(conn)
    return conn


def test_locate_prefers_the_complete_batch_cache(monkeypatch):
    monkeypatch.setattr(core, "query_all_pages", lambda **k: pytest.fail("缓存命中不应再查询"))
    cache = {"3316095": {"cpid": "3316095", "clxh": "CA1180P62K1L4A1E6", "gppc": "409", "dataTag": "D"}}
    assert C.locate("3316095", "CA1180P62K1L4A1E6", cache)["gppc"] == "409"


def test_locate_queries_the_latest_release_and_matches_id_and_model(monkeypatch):
    rows = [{"cpid": "X1", "clxh": "NJ1066EFC", "gppc": "412", "dataTag": "Z"},
            {"cpid": "3338084", "clxh": "NJ1066EFC", "gppc": "412", "dataTag": "D"},
            {"cpid": "3338084", "clxh": "NJ1066EFC8", "gppc": "412", "dataTag": "D"}]
    monkeypatch.setattr(core, "query_all_pages", lambda **k: rows)
    assert C.locate("3338084", "NJ1066EFC", {})["clxh"] == "NJ1066EFC"
    assert C.locate("9999", "NJ1066EFC", {}) is None


def test_truncated_reference_matches_the_official_model_by_product_id(monkeypatch):
    """改装车参数页的底盘型号栏会截断：引用 CA1180P28K2L4BE6A8，官方是 CA1180P28K2L4BE6A81。"""
    official = "CA1180P28K2L4BE6A81"
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [
        {"cpid": "3521066", "clxh": official, "gppc": "412", "dataTag": "D"}])
    assert C.locate("3521066", "CA1180P28K2L4BE6A8", {})["clxh"] == official
    assert C.locate("3521066", "CA1180P28", {}) is None  # 前缀过短不作数
    assert C.locate("9999", "CA1180P28K2L4BE6A8", {}) is None  # 产品 ID 仍须一致
    conn = memory_db()
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_page("3521066", "412", official), {}))
    assert C.check_one(conn, "3521066", "CA1180P28K2L4BE6A8", {}) == C.STATUS_OK
    stored_rows = C.load_chassis_products(conn)
    assert stored_rows["3521066"]["model_code"] == official
    truncated = fields(ref(pid="3521066", code="CA1180P28K2L4BE6A8"))
    assert C.vehicle_energy_from_chassis(truncated, stored_rows) == C.ChassisEnergy("燃油", "柴油", "chassis_detail")
    # 详情页型号与引用对不上（不是前缀）仍判身份不符
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_page("3521066", "412", "CA1180P28K2L4BE6B1"), {}))
    assert C.check_one(conn, "3521066", "CA1180P28K2L4BE6A8", {}) == C.STATUS_MISMATCH


def test_check_one_records_each_outcome(monkeypatch):
    conn = memory_db()
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [
        {"cpid": "3316095", "clxh": "CA1180P62K1L4A1E6", "gppc": "409", "dataTag": "D"}])
    payloads = []
    monkeypatch.setattr(core, "post_form", lambda url, data, **k: payloads.append(data) or (detail_page(), {}))
    assert C.check_one(conn, "3316095", "CA1180P62K1L4A1E6", {}) == C.STATUS_OK
    assert (payloads[0]["gid"], payloads[0]["pc"], payloads[0]["dataTag"]) == ("3316095", "409", "D")
    record = C.load_chassis_products(conn)["3316095"]
    assert (record["fuel_type"], record["batch"], record["category"], record["attempts"]) == ("柴油", 409, "二类", 1)

    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_page(batch="408"), {}))
    assert C.check_one(conn, "3316095", "CA1180P62K1L4A1E6", {}) == C.STATUS_MISMATCH
    monkeypatch.setattr(core, "post_form", lambda *a, **k: ("<title>访问行为验证</title>".encode(), {}))
    assert C.check_one(conn, "3316095", "CA1180P62K1L4A1E6", {}) == C.STATUS_FAILED
    assert C.load_chassis_products(conn)["3316095"]["attempts"] == 3
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [])
    assert C.check_one(conn, "3316095", "CA1180P62K1L4A1E6", {}) == C.STATUS_NOT_FOUND


def business_db(path, refs, *, name="厢式运输车", fuel_type=""):
    with closing(sqlite3.connect(path)) as conn:
        collection.ensure_schema(conn)
        conn.execute("INSERT INTO vehicles VALUES (1, 'x', 'ZZ5187XXY', 'x', '1', '专用车', '', '')")
        conn.execute("INSERT INTO announcements (id, source_product_id, vehicle_id, model_code, product_name, raw_json,"
                     " first_seen_at) VALUES (1, 'Y1', 1, 'ZZ5187XXY', ?, ?, 'now')",
                     (name, json.dumps({"clxh": "ZZ5187XXY", "clmc": name, "dataTag": "Z"})))
        conn.execute("INSERT INTO announcement_fields VALUES (1, ?, NULL)",
                     (json.dumps({**fields(*refs), "fuel_type": fuel_type}, ensure_ascii=False),))
        conn.commit()


def test_only_vehicles_without_their_own_energy_are_pending(tmp_path):
    path = tmp_path / "site.sqlite"
    business_db(path, [ref()])
    with closing(sqlite3.connect(path)) as conn:
        assert [v["product_id"] for v in C.pending_vehicles(conn, tmp_path / "none.sqlite")] == ["Y1"]
    for kwargs in ({"name": "纯电动厢式运输车"}, {"fuel_type": "柴油"}):
        other = tmp_path / f"{kwargs}.sqlite"
        business_db(other, [ref()], **kwargs)
        with closing(sqlite3.connect(other)) as conn:
            assert C.pending_vehicles(conn, tmp_path / "none.sqlite") == []
    # 与站点构库步骤 6 同一取值顺序：主表产品名优先（防坐标解析截断丢掉「车」字），主表为空时回退解析字段
    fallback_db = tmp_path / "fallback_name.sqlite"
    with closing(sqlite3.connect(fallback_db)) as conn:
        collection.ensure_schema(conn)
        conn.execute("INSERT INTO vehicles VALUES (1, 'x', 'ZZ5187XXY', 'x', '1', '专用车', '', '')")
        conn.execute("INSERT INTO announcements (id, source_product_id, vehicle_id, model_code, product_name, raw_json,"
                     " first_seen_at) VALUES (1, 'Y2', 1, 'ZZ5187XXY', '', '{}', 'now'),"
                     " (2, 'Y3', 1, 'ZZ5187XXY', '低入口城市客车', '{}', 'now')")
        conn.execute("INSERT INTO announcement_fields VALUES (1, ?, NULL), (2, ?, NULL)",
                     (json.dumps({**fields(ref()), "product_name": "厢式运输车"}, ensure_ascii=False),
                      json.dumps({**fields(ref()), "product_name": "低入口城市"}, ensure_ascii=False)))
        conn.commit()
        assert [v["product_id"] for v in C.pending_vehicles(conn, tmp_path / "none.sqlite")] == ["Y2", "Y3"]


def test_pending_chassis_skips_named_fuel_and_stored_results():
    vehicles = [{"refs": [ref(), ref(pid="2", code="EQ1", name="平头柴油载货汽车底盘"), ref(pid="")]},
                {"refs": [ref()]}]
    needed, stats = C.pending_chassis(vehicles, {})
    assert needed == {"3316095": "CA1180P62K1L4A1E6"}
    assert (stats["distinct_chassis"], stats["resolved_by_name"], stats["ref_without_product_id"]) == (2, 1, 1)
    assert C.pending_chassis(vehicles, stored())[0] == {}
    assert C.pending_chassis(vehicles, stored(status=C.STATUS_FAILED))[0] == needed
    assert C.pending_chassis(vehicles, stored(status=C.STATUS_NOT_FOUND))[0] == {}
    # 同一底盘被多台整车引用：只要有一条引用未在名称写明燃料就须查询，且采用最长非空型号
    mixed_vehicles = [
        {"refs": [ref(pid="10", code="", name="平头柴油载货汽车底盘")]},
        {"refs": [ref(pid="10", code="CA1180P28K2L", name="载货汽车底盘")]},
        {"refs": [ref(pid="10", code="CA1180P28K2L4BE6A8", name="载货汽车底盘")]},
    ]
    mixed_needed, mixed_stats = C.pending_chassis(mixed_vehicles, {})
    assert mixed_needed == {"10": "CA1180P28K2L4BE6A8"}
    assert mixed_stats["resolved_by_name"] == 0 and mixed_stats["to_fetch"] == 1


def test_command_previews_without_requests_then_stores_results(tmp_path, monkeypatch, capsys):
    path = tmp_path / "site.sqlite"
    business_db(path, [ref()])
    refreshes = []
    monkeypatch.setattr(collection, "refresh_collection_status",
                        lambda db_path, **kwargs: refreshes.append((db_path, kwargs)))
    monkeypatch.setattr(core, "post_form", lambda *a, **k: pytest.fail("预览不能请求"))
    common = ["--site-db", str(path), "--catalog-db", str(tmp_path / "none.sqlite"),
              "--cache-dir", str(tmp_path / "cache"), "--runs-dir", str(tmp_path / "runs")]
    assert C.main(common) == 0
    assert "需请求官方详情 1" in capsys.readouterr().out
    assert refreshes == []
    with closing(sqlite3.connect(path)) as conn:
        assert C.load_chassis_products(conn) == {}
    monkeypatch.setattr(core, "query_all_pages", lambda **k: [
        {"cpid": "3316095", "clxh": "CA1180P62K1L4A1E6", "gppc": "409", "dataTag": "D"}])
    monkeypatch.setattr(core, "post_form", lambda *a, **k: (detail_page(), {}))
    assert C.main([*common, "--apply"]) == 0
    [(refreshed_db, refresh)] = refreshes
    assert (refreshed_db, refresh["reason"], refresh["pdf_root"]) == (path, "chassis_energy", C.UPSTREAM_ROOT)
    with closing(sqlite3.connect(path)) as conn:
        assert C.load_chassis_products(conn)["3316095"]["fuel_type"] == "柴油"
    [result] = (tmp_path / "runs").glob("*-chassis-energy/result.json")
    report = json.loads(result.read_text())
    assert report["results"] == {"ok": 1} and report["coverage_after"] == {"chassis_detail": 1}


def test_repeated_failures_stop_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(collection, "refresh_collection_status", lambda *_a, **_k: None)
    path = tmp_path / "site.sqlite"
    refs = [ref(pid=str(n), code=f"EQ{n}") for n in range(C.STOP_AFTER + 5)]
    business_db(path, refs)
    monkeypatch.setattr(core, "query_all_pages", lambda **k: (_ for _ in ()).throw(RuntimeError("接口异常")))
    code = C.main(["--site-db", str(path), "--catalog-db", str(tmp_path / "none.sqlite"),
                   "--cache-dir", str(tmp_path / "cache"), "--runs-dir", str(tmp_path / "runs"), "--apply"])
    assert code == core.EXIT_DOWNLOAD_FAILED
    with closing(sqlite3.connect(path)) as conn:
        assert len(C.load_chassis_products(conn)) == C.STOP_AFTER
