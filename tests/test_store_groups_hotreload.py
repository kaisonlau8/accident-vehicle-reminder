"""事故车提醒系统 × mhero_auth.store_groups 实时门店关联热更新测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import rule_engine
import web_console
from mhero_auth import store_groups


FAKE_RULES = [
    {
        "id": 1,
        "name": "事故车超期告警",
        "msg_type": "card",
        "enabled": True,
        "levels": [
            {"threshold": 7, "label": "7天超期", "color": "yellow", "icon": "⚠️"},
            {"threshold": 10, "label": "10天超期", "color": "orange", "icon": "🚨"},
            {"threshold": 14, "label": "14天超期", "color": "red", "icon": "🔴"},
        ],
    }
]


def _write_groups_snapshot(path: Path, *, target_code: str, target_name: str, target_region: str, bump_mtime: float = 0.0) -> None:
    payload = {
        "generated_at": "2026-12-30 09:30:00",
        "stores": [
            {
                "code": "D001",
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "aliases": ["武汉光谷老店"],
                "segments": ["直营门店"],
            },
            {
                "code": "D002",
                "name": "上海浦东用户中心",
                "region": "华东区",
                "aliases": ["上海浦东别名店"],
                "segments": ["直营门店"],
            },
        ],
        "segments": [{"slug": "direct", "name": "直营门店"}],
        "store_mappings": {
            "武汉老销售展厅": {
                "raw_name": "武汉老销售展厅",
                "raw_code": "OLD999",
                "status": "mapped",
                "target_code": target_code,
                "target_name": target_name,
                "target_region": target_region,
            },
            "总部虚拟测试店": {
                "raw_name": "总部虚拟测试店",
                "raw_code": "X000",
                "status": "non_store",
                "target_code": "",
                "target_name": "",
                "target_region": "",
            },
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if bump_mtime:
        st = path.stat()
        os.utime(path, (st.st_atime + bump_mtime, st.st_mtime + bump_mtime))


def _stores_config() -> dict:
    return {
        "stores": {
            "D001": {
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "service_manager": {"name": "李光谷", "phone": "13800000001", "open_id": "ou_mgr_d1"},
                "service_managers": [{"name": "李光谷", "phone": "13800000001", "open_id": "ou_mgr_d1"}],
                "supervisor": {"name": "张华中", "phone": "13800000011", "open_id": "ou_sup_hz"},
            },
            "D002": {
                "name": "上海浦东用户中心",
                "region": "华东区",
                "service_manager": {"name": "陈浦东", "phone": "13800000002", "open_id": "ou_mgr_d2"},
                "service_managers": [{"name": "陈浦东", "phone": "13800000002", "open_id": "ou_mgr_d2"}],
                "supervisor": {"name": "王华东", "phone": "13800000012", "open_id": "ou_sup_hd"},
            },
        },
        "regions": {
            "华中": {"name": "华中区", "supervisor": {"name": "张华中", "phone": "13800000011", "open_id": "ou_sup_hz"}},
            "华东": {"name": "华东区", "supervisor": {"name": "王华东", "phone": "13800000012", "open_id": "ou_sup_hd"}},
        },
        "national_recipients": {},
    }


def test_accident_evaluate_rules_and_web_data_hot_reload_store_groups_mapping(tmp_path: Path, monkeypatch):
    """修改 store_groups.json 后，不重启、不修改 DMS 原始工单，告警、报表与 /data 页面立即切换到新标准门店与区域。"""
    sg_path = tmp_path / "store_groups.json"
    _write_groups_snapshot(
        sg_path,
        target_code="D001",
        target_name="武汉光谷用户中心",
        target_region="华中区",
    )
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    store_groups.reset_cache()

    followup_dir = tmp_path / "followup"
    monkeypatch.setattr(rule_engine, "FOLLOWUP_DIR", followup_dir)
    monkeypatch.setattr(rule_engine, "ALERT_HISTORY_PATH", followup_dir / "alert_history.json")
    monkeypatch.setattr(rule_engine, "load_rules_config", lambda: FAKE_RULES)
    monkeypatch.setattr(rule_engine, "_missing_manager_logged", set())

    raw_snapshot = {
        "snapshot_date": "2026-12-30",
        "snapshot_start": "2026-11-30",
        "records": [
            {
                "store_code": "OLD999",
                "store_name": "武汉老销售展厅（T）",
                "vin": "LDP917HOT00000001",
                "vehicle_model": "猛士917",
                "entry_date": "2026-12-21",
                "days_in_shop": 9,
                "region": "旧华北战区",
                "current_stage": "钣金中",
                "is_qc_completed": False,
            },
            {
                "store_code": "X000",
                "store_name": "总部虚拟测试店",
                "vin": "LDP917NON00000002",
                "vehicle_model": "M817",
                "entry_date": "2026-12-15",
                "days_in_shop": 15,
                "region": "华北区",
                "current_stage": "维修中",
                "is_qc_completed": False,
            },
        ],
    }

    orders_dir = tmp_path / "repair_orders"
    orders_dir.mkdir(parents=True, exist_ok=True)
    (orders_dir / "repair_orders_2026-12-30.json").write_text(
        json.dumps(raw_snapshot, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(web_console, "REPAIR_ORDERS_DIR", orders_dir)
    monkeypatch.setattr(web_console, "FOLLOWUP_DIR", followup_dir)

    cfg = _stores_config()

    # ── 阶段 1：映射到 D001（武汉光谷用户中心 · 华中区），非门店自动排除 ──
    res1 = rule_engine.evaluate_rules(raw_snapshot, cfg, persist_history=False)
    assert res1["ignored_not_in_list"]["records"] == 1
    assert len(res1["alerts"]) == 1
    a1 = res1["alerts"][0]
    assert a1["store_code"] == "D001"
    assert a1["store_name"] == "武汉光谷用户中心"
    assert a1["region"] == "华中"
    assert [t["open_id"] for t in a1["recipient_phones"]] == ["ou_mgr_d1"]
    assert [t["open_id"] for t in a1["supervisor_targets"]] == ["ou_sup_hz"]
    assert set(res1["store_reports"].keys()) == {"D001"}
    assert set(res1["region_reports"].keys()) == {"华中"}

    client = web_console.app.test_client()
    data_html_1 = client.get("/data").get_data(as_text=True)
    assert "D001" in data_html_1
    assert "武汉光谷" in data_html_1
    assert "华中区" in data_html_1
    assert "LDP917NON00000002" not in data_html_1

    # ── 阶段 2：直接修改 store_groups.json 改映射到 D002（上海浦东用户中心 · 华东区），不重启不清缓存 ──
    _write_groups_snapshot(
        sg_path,
        target_code="D002",
        target_name="上海浦东用户中心",
        target_region="华东区",
        bump_mtime=5.0,
    )

    res2 = rule_engine.evaluate_rules(raw_snapshot, cfg, persist_history=False)
    assert len(res2["alerts"]) == 1
    a2 = res2["alerts"][0]
    assert a2["store_code"] == "D002"
    assert a2["store_name"] == "上海浦东用户中心"
    assert a2["region"] == "华东"
    assert [t["open_id"] for t in a2["recipient_phones"]] == ["ou_mgr_d2"]
    assert [t["open_id"] for t in a2["supervisor_targets"]] == ["ou_sup_hd"]
    assert set(res2["store_reports"].keys()) == {"D002"}
    assert set(res2["region_reports"].keys()) == {"华东"}

    data_html_2 = client.get("/data").get_data(as_text=True)
    assert "D002" in data_html_2
    assert "上海浦东" in data_html_2
    assert "华东区" in data_html_2
    assert "武汉光谷" not in data_html_2

    store_groups.reset_cache()


def test_accident_graceful_fallback_when_store_groups_disabled(tmp_path: Path, monkeypatch):
    """未启用或缺失 store_groups.json 时完全平滑降级。"""
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    store_groups.reset_cache()

    assert store_groups.is_available() is False
    rec = {"store_code": "D001", "store_name": "武汉光谷用户中心", "region": "华中区"}
    assert rule_engine.apply_store_groups_to_record(rec) == rec
    store_groups.reset_cache()
