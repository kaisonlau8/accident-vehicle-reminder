"""事故车提醒 / 与 /data 页面「人 / 车」专属档案直链端到端测试（全合成数据）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import web_console as wc


def _build_synthetic_groups_db(db_path: Path) -> Path:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE owner_profiles (
            owner_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL DEFAULT '',
            name_masked TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            primary_store_code TEXT NOT NULL DEFAULT '',
            primary_store_name TEXT NOT NULL DEFAULT '',
            primary_region TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE vehicle_attribution (
            vin TEXT PRIMARY KEY,
            plate TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            owner_name_masked TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            user_name_masked TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            target_code TEXT NOT NULL DEFAULT '',
            own_store_code TEXT NOT NULL DEFAULT '',
            own_store_name TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO canonical_stores (code, name, region) VALUES (?, ?, ?)",
        ("S001", "武汉示例用户中心", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_SYN_001", "合成车主甲", "合**", "13800001111", "S001", "武汉示例用户中心", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, user_id, user_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "SYNTHVIN000011111",
            "鄂A00111",
            "CUST_SYN_001",
            "合成车主甲",
            "CUST_SYN_001",
            "合成车主甲",
            "全新M817",
            "M817",
            "全新M817 增程版",
            "S001",
            "S001",
            "武汉示例用户中心",
        ),
    )
    conn.commit()
    conn.close()
    return db_path


def test_accident_dashboard_and_data_render_vehicle_and_owner_profile_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _build_synthetic_groups_db(tmp_path / "store_groups.sqlite3")
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    monkeypatch.setattr(
        wc,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-30 09:00:00",
            "snapshot_date": "2026-12-30",
            "record_count": 2,
        },
    )
    monkeypatch.setattr(
        wc,
        "_load_recent_logs",
        lambda n=10: [
            {
                "ts": "2026-12-30 10:00:00",
                "rule": 1,
                "vin": "synthvin000011111",
                "open_id": "ou_mgr_1",
                "recipient_name": "李经理",
                "status": "sent",
            },
            {
                "ts": "2026-12-30 10:01:00",
                "rule": 1,
                "vin": "SYNTHVIN000099999",
                "open_id": "ou_mgr_1",
                "recipient_name": "李经理",
                "status": "sent",
            },
            {
                "ts": "2026-12-30 10:05:00",
                "rule": 3,
                "store_code": "S001",
                "open_id": "ou_mgr_1",
                "recipient_name": "李经理",
                "status": "sent",
            },
        ],
    )
    monkeypatch.setattr(
        wc,
        "_find_latest_snapshot",
        lambda: {
            "snapshot_date": "2026-12-30",
            "total_records": 2,
            "accident_records": 2,
            "records": [
                {
                    "store_code": "S001",
                    "store_name": "武汉示例用户中心",
                    "region": "华中区",
                    "vin": "SYNTHVIN000011111",
                    "vehicle_model": "全新M817",
                    "entry_date": "2026-12-18",
                    "days_in_shop": 12,
                    "current_stage": "钣金喷漆中",
                    "is_qc_completed": False,
                    "sender_name": "送修代办人",
                },
                {
                    "store_code": "S001",
                    "store_name": "武汉示例用户中心",
                    "region": "华中区",
                    "vin": "SYNTHVIN000099999",
                    "vehicle_model": "猛士917",
                    "entry_date": "2026-12-20",
                    "days_in_shop": 10,
                    "current_stage": "维修中",
                    "is_qc_completed": False,
                    "sender_name": "临时送修人乙",
                },
            ],
        },
    )
    monkeypatch.setattr(
        wc,
        "load_stores_config",
        lambda: {
            "stores": {
                "S001": {
                    "name": "武汉示例用户中心",
                    "region": "华中区",
                    "service_manager": {"name": "李经理", "open_id": "ou_mgr_1"},
                    "supervisor": {"name": "张督导", "open_id": "ou_sup_1"},
                }
            },
            "regions": {},
            "national_recipients": {},
        },
    )

    client = wc.app.test_client()

    # 1) /accident/ 仪表盘：已归档 VIN 与车主双向直链；未归档 VIN 仍可跳转车辆档案且无死车主链；门店日报无死链
    dash_html = client.get("/", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"}).get_data(as_text=True)
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIN000011111"' in dash_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_SYN_001"' in dash_html
    assert ">合成车主甲</a>" in dash_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIN000099999"' in dash_html
    assert 'data-ds-link="off"' in dash_html
    assert 'target="_blank" rel="noopener"' in dash_html
    assert "/segments/vehicles/S001" not in dash_html

    # 2) /accident/data：超期明细含「车主」列，命中直链车主档案，未命中显示纯文本送修人且无死链
    data_html = client.get("/data", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"}).get_data(as_text=True)
    assert "<th>车主</th>" in data_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIN000011111"' in data_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_SYN_001"' in data_html
    assert ">合成车主甲</a>" in data_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIN000099999"' in data_html
    assert "临时送修人乙" in data_html
    assert "临时送修人乙</a>" not in data_html

    # 3) AGENTS.md 视觉与四不写合规检查（不含倒三角、副标题、手机号或内部工程词）
    for html in (dash_html, data_html):
        visible = html.split("<body", 1)[1].split("<script", 1)[0]
        for forbidden in ("▼", "▾", "ant-page-header-sub", "SQLite", "JSON", "open_id", "13800001111"):
            assert forbidden not in visible

    # 4) 禁用 store_groups 时优雅降级不报错，VIN 仍可跳车辆专属页且不生成死车主链
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    degraded = client.get("/data").get_data(as_text=True)
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIN000011111"' in degraded
    assert "/segments/owners/CUST_SYN_001" not in degraded
    assert "送修代办人" in degraded
