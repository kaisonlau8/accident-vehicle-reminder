"""事故车提醒单店详情页 /stores/<store_code>、7 系统切换栏与全站门店直链测试（全合成数据）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import web_console as wc

SYNTH_PHONE = "13800135678"
SYNTH_ID = "42010119900101123X"
SYNTH_VIN_1 = "SYNTHSTVIN0000001"
SYNTH_VIN_2 = "SYNTHSTVIN0000002"


def _build_store_groups_fixtures(tmp_path: Path) -> tuple[Path, Path]:
    export_path = tmp_path / "store_groups.json"
    export_path.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉光谷示例用户中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "status": "active",
                        "store_type": "直营店",
                        "store_func": "用户中心",
                        "legacy_code": "OLD_S001",
                        "legacy_name": "武汉光谷老店",
                        "supervisor_name": "张督导",
                        "service_manager_names": ["李经理", "王主管"],
                        "aliases": ["武汉光谷老店"],
                    },
                    {
                        "code": "S002",
                        "name": "成都空态示例中心",
                        "region": "西南区",
                        "province": "四川省",
                        "city": "成都市",
                        "status": "active",
                        "store_type": "代理店",
                        "store_func": "交付服务中心",
                        "supervisor_name": "赵督导",
                        "service_manager_names": ["周经理"],
                        "aliases": [],
                    },
                ],
                "store_mappings": {
                    "武汉光谷老店": {
                        "raw_name": "武汉光谷老店",
                        "raw_code": "OLD_S001",
                        "status": "mapped",
                        "target_code": "S001",
                        "target_name": "武汉光谷示例用户中心",
                        "region": "华中区",
                    }
                },
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "store_groups.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT '',
            province TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            store_type TEXT NOT NULL DEFAULT '',
            store_func TEXT NOT NULL DEFAULT '',
            legacy_code TEXT NOT NULL DEFAULT '',
            supervisor_name TEXT NOT NULL DEFAULT '',
            service_managers_json TEXT NOT NULL DEFAULT '[]'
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
        """
        INSERT INTO canonical_stores
        (code, name, region, province, city, status, store_type, store_func, legacy_code, supervisor_name, service_managers_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "S001",
            "武汉光谷示例用户中心",
            "华中区",
            "湖北省",
            "武汉市",
            "active",
            "直营店",
            "用户中心",
            "OLD_S001",
            "张督导",
            json.dumps(["李经理", "王主管"], ensure_ascii=False),
        ),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles
        (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_ST_001", "合成车主甲", "合**", SYNTH_PHONE, "S001", "武汉光谷示例用户中心", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            SYNTH_VIN_1,
            "鄂A66111",
            "CUST_ST_001",
            "合成车主甲",
            "全新M817",
            "M817",
            "全新M817 增程版",
            "S001",
            "S001",
            "武汉光谷示例用户中心",
        ),
    )
    conn.commit()
    conn.close()
    return export_path, db_path


def test_accident_store_detail_cross_links_and_sitewide_store_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    export_path, db_path = _build_store_groups_fixtures(tmp_path)
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(export_path))
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")
    try:
        from mhero_auth import store_groups as _sg

        _sg.reset_cache()
    except ImportError:
        pass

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
        "load_stores_config",
        lambda: {
            "stores": {
                "S001": {
                    "code": "S001",
                    "name": "武汉光谷示例用户中心",
                    "region": "华中区",
                    "province": "湖北省",
                    "city": "武汉市",
                    "supervisor": {"name": "张督导", "phone": SYNTH_PHONE, "open_id": "ou_sup_1"},
                    "service_manager": {"name": "李经理", "phone": SYNTH_PHONE, "open_id": "ou_mgr_1"},
                    "service_managers": [
                        {"name": "李经理", "phone": SYNTH_PHONE, "open_id": "ou_mgr_1"},
                        {"name": "王主管", "phone": "13900008888", "open_id": "ou_mgr_2"},
                    ],
                },
                "S002": {
                    "code": "S002",
                    "name": "成都空态示例中心",
                    "region": "西南区",
                    "province": "四川省",
                    "city": "成都市",
                    "supervisor": {"name": "赵督导", "open_id": "ou_sup_2"},
                    "service_manager": {"name": "周经理", "open_id": "ou_mgr_3"},
                },
            },
            "regions": {},
            "national_recipients": {},
        },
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
                    "store_name": "武汉光谷示例用户中心",
                    "region": "华中区",
                    "vin": SYNTH_VIN_1,
                    "vehicle_model": "全新M817",
                    "entry_date": "2026-12-18",
                    "days_in_shop": 12,
                    "current_stage": f"配件在途 {SYNTH_PHONE} {SYNTH_ID}",
                    "is_qc_completed": False,
                    "sender_name": "合成送修人",
                    "sender_phone": SYNTH_PHONE,
                },
                {
                    "store_code": "S001",
                    "store_name": "武汉光谷示例用户中心",
                    "region": "华中区",
                    "vin": SYNTH_VIN_2,
                    "vehicle_model": "猛士917",
                    "entry_date": "2026-12-27",
                    "days_in_shop": 3,
                    "current_stage": "拆检定损",
                    "is_qc_completed": False,
                    "sender_name": "在修车主乙",
                },
            ],
        },
    )
    monkeypatch.setattr(
        wc,
        "_load_alert_history",
        lambda: {SYNTH_VIN_1: {"alert_count": 3, "first_alert_date": "2026-12-25"}},
    )
    monkeypatch.setattr(
        wc,
        "_load_recent_logs",
        lambda n=20: [
            {
                "ts": "2026-12-30 10:00:00",
                "rule": 1,
                "vin": SYNTH_VIN_1,
                "store_code": "S001",
                "open_id": "ou_mgr_1",
                "phone": SYNTH_PHONE,
                "recipient_name": "李经理",
                "status": "sent",
            },
            {
                "ts": "2026-12-30 17:00:00",
                "rule": 3,
                "store_code": "S001",
                "open_id": "ou_mgr_1",
                "recipient_name": "李经理",
                "status": "sent",
            },
        ],
    )

    client = wc.app.test_client()
    pub_hdrs = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}

    # 1) /stores/s001（小写自动归一）与 /stores/OLD_S001（旧编码兼容解析）
    r_detail = client.get("/stores/s001", headers=pub_hdrs)
    assert r_detail.status_code == 200
    detail_html = r_detail.get_data(as_text=True)

    # 7 系统单店切换栏全部就位，事故车提醒高亮 active
    for expected_url in (
        "https://sso-after-sales.m-hero.com/segments/stores/S001",
        "https://sso-after-sales.m-hero.com/contacts/stores/S001",
        "https://sso-after-sales.m-hero.com/timeout/stores/S001",
        "https://sso-after-sales.m-hero.com/report/stores/S001",
        "https://sso-after-sales.m-hero.com/nss/stores/S001",
        "https://sso-after-sales.m-hero.com/accident/stores/S001",
        "https://sso-after-sales.m-hero.com/vip/stores/S001",
    ):
        assert f'href="{expected_url}"' in detail_html
    assert 'class="store-cross-link is-active"' in detail_html

    # 门店元数据 + 工单明细 + 人车直链 + 告警记录 + 脱敏红线
    assert "武汉光谷示例用户中心" in detail_html
    assert "直营店" in detail_html and "用户中心" in detail_html
    assert "张督导" in detail_html and "李经理、王主管" in detail_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/vehicles/{SYNTH_VIN_1}"' in detail_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_ST_001"' in detail_html
    assert SYNTH_VIN_2 in detail_html
    assert "第3次" in detail_html
    assert "138****5678" in detail_html
    assert "420101********123X" in detail_html
    assert SYNTH_PHONE not in detail_html
    assert SYNTH_ID not in detail_html
    assert "13900008888" not in detail_html

    # 旧编码自动解析到标准店 S001
    r_legacy = client.get("/stores/OLD_S001", headers=pub_hdrs)
    assert r_legacy.status_code == 200
    assert "武汉光谷示例用户中心" in r_legacy.get_data(as_text=True)

    # 2) 空态在网店 & 未知门店码均返回 HTTP 200 且保留 7 系统切换栏
    r_empty = client.get("/stores/S002", headers=pub_hdrs)
    assert r_empty.status_code == 200
    empty_html = r_empty.get_data(as_text=True)
    assert "成都空态示例中心" in empty_html
    assert "当前暂无在修事故车工单" in empty_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/S002" in empty_html

    r_unknown = client.get("/stores/UNKNOWN_999", headers=pub_hdrs)
    assert r_unknown.status_code == 200
    unk_html = r_unknown.get_data(as_text=True)
    assert "未收录门店" in unk_html
    assert "UNKNOWN_999" in unk_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/UNKNOWN_999" in unk_html

    # 3) 全站 /、/data、/contacts 门店名直链 /stores/<CODE>（Nginx sub_filter 重写为 /accident/stores/<CODE> 无双前缀）
    for route in ("/", "/data", "/contacts"):
        page_html = client.get(route, headers=pub_hdrs).get_data(as_text=True)
        assert 'href="/stores/S001"' in page_html
        rewritten = page_html.replace('href="/', 'href="/accident/')
        assert 'href="/accident/stores/S001"' in rewritten
        assert "/accident/accident/" not in rewritten

    # 4) AGENTS.md 视觉与四不写合规检查
    for html in (detail_html, empty_html, unk_html):
        visible = html.split("<body", 1)[1].split("<script", 1)[0]
        for forbidden in ("▼", "▾", "ant-page-header-sub", "SQLite", "JSON", "open_id", "脱敏"):
            assert forbidden not in visible

    # 5) 禁用 store_groups 时优雅降级仍返回 HTTP 200 与 7 系统切换栏
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    r_deg = client.get("/stores/S001", headers=pub_hdrs)
    assert r_deg.status_code == 200
    deg_html = r_deg.get_data(as_text=True)
    assert "武汉光谷示例用户中心" in deg_html
    assert "https://sso-after-sales.m-hero.com/vip/stores/S001" in deg_html
