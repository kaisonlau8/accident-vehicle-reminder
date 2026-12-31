"""事故车提醒五级角色权限（admin / readonly_admin / supervisor / store / user）与行级隔离单测（全合成数据）。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import openpyxl
import pytest

import rule_engine
import web_console as wc

VIN_A = "SYNTHRBACACC00001"
VIN_B = "SYNTHRBACACC00002"


def _setup_synthetic_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "stores.json").write_text(
        json.dumps(
            {
                "version": "test",
                "stores": {},
                "regions": {},
                "national_recipients": {"总部张": {"open_id": "ou_nat_1", "phone": ""}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (cfg_dir / "rules.json").write_text(
        (wc.PLUGIN_ROOT / "config" / "rules.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    reports_dir = tmp_path / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    for fname in (
        "national_report_2026-12-30.xlsx",
        "region_华中区_2026-12-30.xlsx",
        "store_S001_2026-12-30.xlsx",
        "store_S002_2026-12-30.xlsx",
    ):
        wb = openpyxl.Workbook()
        wb.active.append(["测试"])
        wb.save(reports_dir / fname)

    policy_file = tmp_path / "permissions-policy.json"
    from mhero_auth import policy as mpolicy

    mpolicy.save_account_binding(str(policy_file), "sup_hz", regions=["华中区"])
    mpolicy.save_account_binding(str(policy_file), "store_s1", store_codes=["S001"])
    mpolicy.save_account_binding(str(policy_file), "store_empty", store_codes=[])

    monkeypatch.setattr(wc, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(rule_engine, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(wc, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(wc, "FOLLOWUP_DIR", tmp_path / "followup")
    monkeypatch.setattr(wc, "REPAIR_ORDERS_DIR", tmp_path / "repair_orders")
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.delenv("ACCIDENT_DEV_ROLE", raising=False)
    monkeypatch.delenv("ACCIDENT_DEV_STORE_CODES", raising=False)
    monkeypatch.delenv("ACCIDENT_DEV_REGIONS", raising=False)

    stores_map = {
        "S001": {
            "code": "S001",
            "name": "武汉光谷示范店",
            "region": "华中区",
            "supervisor": {"name": "张督导", "open_id": "ou_sup_hz", "phone": ""},
            "service_manager": {"name": "李经理", "open_id": "ou_mgr_s1", "phone": ""},
            "service_managers": [{"name": "李经理", "open_id": "ou_mgr_s1", "phone": ""}],
        },
        "S002": {
            "code": "S002",
            "name": "上海浦东示范店",
            "region": "华东区",
            "supervisor": {"name": "王督导", "open_id": "ou_sup_hd", "phone": ""},
            "service_manager": {"name": "赵经理", "open_id": "ou_mgr_s2", "phone": ""},
            "service_managers": [{"name": "赵经理", "open_id": "ou_mgr_s2", "phone": ""}],
        },
    }

    def _mock_stores_config():
        out = {k: dict(v) for k, v in stores_map.items()}
        out = rule_engine._apply_store_contact_overrides(out)
        return {
            "stores": out,
            "regions": {},
            "national_recipients": rule_engine._load_national_recipients(),
        }

    monkeypatch.setattr(wc, "load_stores_config", _mock_stores_config)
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
        "_find_latest_snapshot",
        lambda: {
            "snapshot_date": "2026-12-30",
            "total_records": 2,
            "accident_records": 2,
            "records": [
                {
                    "store_code": "S001",
                    "store_name": "武汉光谷示范店",
                    "region": "华中区",
                    "vin": VIN_A,
                    "vehicle_model": "全新M817",
                    "entry_date": "2026-12-18",
                    "days_in_shop": 12,
                    "current_stage": "钣金喷漆",
                    "is_qc_completed": False,
                    "sender_name": "合成车主甲",
                },
                {
                    "store_code": "S002",
                    "store_name": "上海浦东示范店",
                    "region": "华东区",
                    "vin": VIN_B,
                    "vehicle_model": "猛士917",
                    "entry_date": "2026-12-15",
                    "days_in_shop": 15,
                    "current_stage": "等待配件",
                    "is_qc_completed": False,
                    "sender_name": "合成车主乙",
                },
            ],
        },
    )
    monkeypatch.setattr(
        wc,
        "_load_recent_logs",
        lambda n=20: [
            {
                "ts": "2026-12-30 10:00:00",
                "rule": 1,
                "vin": VIN_A,
                "store_code": "S001",
                "open_id": "ou_mgr_s1",
                "recipient_name": "李经理",
                "status": "sent",
            },
            {
                "ts": "2026-12-30 10:05:00",
                "rule": 1,
                "vin": VIN_B,
                "store_code": "S002",
                "open_id": "ou_mgr_s2",
                "recipient_name": "赵经理",
                "status": "sent",
            },
        ],
    )
    monkeypatch.setattr(
        wc,
        "_load_alert_history",
        lambda: {
            VIN_A: {"alert_count": 2, "first_alert_date": "2026-12-28"},
            VIN_B: {"alert_count": 4, "first_alert_date": "2026-12-26"},
        },
    )

    auth = wc.app.extensions["mhero_auth"]
    monkeypatch.setattr(auth.cfg, "mode", "on")
    monkeypatch.setattr(auth.cfg, "session_secret", "a" * 48)
    monkeypatch.setattr(auth.cfg, "base_url", "https://sso-after-sales.m-hero.com/accident")
    monkeypatch.setattr(auth.cfg, "issuer", "https://sso.example.invalid")
    monkeypatch.setattr(auth.cfg, "client_id", "cid")
    monkeypatch.setattr(auth.cfg, "client_secret", "csec")
    monkeypatch.setattr(auth.cfg, "policy_file", str(policy_file))
    monkeypatch.setattr(auth.cfg, "require_app", True)
    return auth


def _cookie(auth, name: str, role: str, *, ga: bool = False) -> str:
    return auth._sign(
        {
            "app": "accident",
            "sub": name,
            "name": name,
            "dn": name,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["accident"],
            "ga": ga,
            "gr": role == "readonly_admin",
            "iat": auth.cfg.clock(),
        }
    )


def test_accident_five_role_rbac_and_store_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    auth = _setup_synthetic_env(tmp_path, monkeypatch)
    client = wc.app.test_client()

    # ── 1) admin: 全部业务页面与写接口均畅通，手动触发/清理缓存 UI 已下线 ──
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "adm1", "admin", ga=True))
    dash_adm = client.get("/").get_data(as_text=True)
    assert VIN_A in dash_adm and VIN_B in dash_adm
    assert 'href="/notifications"' in dash_adm and 'href="/contacts"' in dash_adm
    assert 'href="/clear-cache"' not in dash_adm
    assert 'href="/mode"' not in dash_adm and 'href="/trigger"' not in dash_adm
    assert client.get("/data").status_code == 200
    assert client.get("/reports").status_code == 200
    assert client.get("/contacts").status_code == 200
    contacts_adm = client.get("/contacts").get_data(as_text=True)
    assert "前往猛士联络人维护" in contacts_adm
    assert 'href="https://sso-after-sales.m-hero.com/contacts/"' in contacts_adm
    assert "data-store-edit=" not in contacts_adm and "全国收件人" not in contacts_adm and 'id="btn-nat-add"' not in contacts_adm
    assert client.get("/notifications").status_code == 200
    notif_adm = client.get("/notifications").get_data(as_text=True)
    assert 'id="acc-national-card"' in notif_adm and 'id="btn-nat-add"' in notif_adm
    assert client.get("/clear-cache").status_code == 404
    assert client.get("/mode").status_code == 404
    assert client.get("/trigger").status_code == 404
    assert client.post("/api/clear-cache", json={"targets": ["alert_history"]}).status_code == 404
    assert client.post("/api/run-morning", json={"skip_crawl": True}).status_code == 404
    # 门店联系人写接口全角色（含 admin）严格 403，引导前往「猛士联络人」中台维护
    for method in ("post", "put", "patch", "delete"):
        r_store = getattr(client, method)("/api/contacts/store", json={"code": "S002", "manager_name": "超管新经理", "open_id": "ou_new"})
        assert r_store.status_code == 403
        assert "猛士联络人" in r_store.get_json()["error"]
    assert client.post("/api/contacts/national", json={"name": "总部新增", "open_id": "ou_nat_2"}).status_code == 200

    # ── 2) readonly_admin: 全量只读 + 零写入 ──────────────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "ro1", "readonly_admin"))
    dash_ro = client.get("/").get_data(as_text=True)
    assert VIN_A in dash_ro and VIN_B in dash_ro
    assert 'href="/notifications"' in dash_ro
    assert 'href="/mode"' not in dash_ro and 'href="/trigger"' not in dash_ro and 'href="/clear-cache"' not in dash_ro
    notif_ro = client.get("/notifications").get_data(as_text=True)
    assert 'id="acc-national-card"' in notif_ro and 'id="btn-nat-add"' not in notif_ro and "data-nat-edit=" not in notif_ro
    assert client.get("/clear-cache").status_code == 404
    contacts_ro = client.get("/contacts").get_data(as_text=True)
    assert 'id="btn-nat-add"' not in contacts_ro and "data-store-edit=" not in contacts_ro and "全国收件人" not in contacts_ro
    for ep, body in (
        ("/api/contacts/store", {"code": "S001", "manager_name": "x", "open_id": "ou_1"}),
        ("/api/contacts/national", {"name": "x", "open_id": "ou_1"}),
        ("/api/todo-settings", {"todo_for_store": False}),
        ("/api/accident/thresholds", {"thresholds": [5, 10, 15]}),
    ):
        assert client.post(ep, json=body).status_code == 403

    # ── 3) supervisor(华中区): 全国可读 + 门店联系人全只读 + 隐藏配置页 ──
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "sup_hz", "supervisor"))
    dash_sup = client.get("/").get_data(as_text=True)
    assert VIN_A in dash_sup and VIN_B in dash_sup
    assert 'href="/notifications"' not in dash_sup and 'href="/clear-cache"' not in dash_sup
    assert 'href="/contacts"' in dash_sup and 'href="/data"' in dash_sup and 'href="/reports"' in dash_sup
    assert client.get("/data").status_code == 200
    assert client.get("/reports").status_code == 200
    assert client.get("/stores/S002").status_code == 200

    # 配置页全部 403，已下线的手动触发/清理页返回 404
    for blocked in ("/rules", "/notifications", "/api/todo-settings", "/api/accident/thresholds"):
        assert client.get(blocked).status_code == 403
    for gone in ("/clear-cache", "/mode", "/trigger"):
        assert client.get(gone).status_code == 404
    assert client.post("/api/contacts/national", json={"name": "越权全国", "open_id": "ou_x"}).status_code == 403
    assert client.post("/api/contacts/national/delete", json={"key": "总部张"}).status_code == 403

    # /contacts: 严格只读，零编辑按钮，提供「前往猛士联络人维护」引导，门店联系人写接口 403
    contacts_sup = client.get("/contacts").get_data(as_text=True)
    assert "前往猛士联络人维护" in contacts_sup
    assert "data-store-edit=" not in contacts_sup
    assert 'id="btn-nat-add"' not in contacts_sup
    assert "全国收件人" not in contacts_sup

    r_own_reg = client.post("/api/contacts/store", json={"code": "S001", "manager_name": "华中督导改经理", "open_id": "ou_hz_new"})
    assert r_own_reg.status_code == 403
    assert "猛士联络人" in r_own_reg.get_json()["error"]
    r_other_reg = client.post("/api/contacts/store", json={"code": "S002", "manager_name": "越权改华东", "open_id": "ou_bad"})
    assert r_other_reg.status_code == 403

    # ── 4) store(S001): 严格行级隔离 + 仅本店报表导出 + 零写入 ──────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "store_s1", "store"))
    dash_st = client.get("/").get_data(as_text=True)
    assert VIN_A in dash_st
    assert VIN_B not in dash_st
    assert "上海浦东示范店" not in dash_st
    assert 'href="/contacts"' not in dash_st and 'href="/notifications"' not in dash_st and 'href="/clear-cache"' not in dash_st
    assert 'href="/data"' in dash_st and 'href="/reports"' in dash_st

    data_st = client.get("/data").get_data(as_text=True)
    assert VIN_A in data_st
    assert VIN_B not in data_st
    assert "上海浦东示范店" not in data_st

    assert client.get("/stores/S001").status_code == 200
    assert client.get("/stores/S002").status_code == 403

    # 报表：仅可见/下载 S001 本店报表与动态本店导出，跨店/全量/区域报表一律 403
    rep_html = client.get("/reports").get_data(as_text=True)
    assert "store_S001_2026-12-30.xlsx" in rep_html
    assert "store_S002_2026-12-30.xlsx" not in rep_html
    assert "national_report_2026-12-30.xlsx" not in rep_html
    assert "region_华中区_2026-12-30.xlsx" not in rep_html
    assert client.get("/reports/download/store_S001_2026-12-30.xlsx").status_code == 200
    assert client.get("/reports/download/store_S002_2026-12-30.xlsx").status_code == 403
    assert client.get("/reports/download/national_report_2026-12-30.xlsx").status_code == 403
    assert client.get("/reports/download/region_华中区_2026-12-30.xlsx").status_code == 403

    exp = client.get("/reports/export-my-stores")
    assert exp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(exp.data), data_only=True)
    cells = "\n".join(str(v) for row in wb.active.iter_rows(values_only=True) for v in row if v is not None)
    assert VIN_A in cells and VIN_B not in cells

    for blocked in ("/contacts", "/rules", "/notifications"):
        assert client.get(blocked).status_code == 403
    assert client.post("/api/contacts/store", json={"code": "S001", "manager_name": "x", "open_id": "ou_1"}).status_code == 403

    # ── 4b) store(空绑定): 友好空态，绝不回退全量 ─────────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "store_empty", "store"))
    empty_dash = client.get("/").get_data(as_text=True)
    assert "暂未绑定所属门店" in empty_dash
    assert VIN_A not in empty_dash and VIN_B not in empty_dash
    empty_data = client.get("/data").get_data(as_text=True)
    assert "暂未绑定所属门店" in empty_data
    assert VIN_A not in empty_data and VIN_B not in empty_data
    assert client.get("/stores/S001").status_code == 403
    assert client.get("/reports/export-my-stores").status_code == 403

    # ── 5) user: 仅全国/区域/门店汇总仪表盘，零单车明细，其余全 403 ──
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "usr1", "user"))
    dash_u = client.get("/").get_data(as_text=True)
    assert "区域汇总统计" in dash_u and "门店汇总统计" in dash_u
    assert "华中区" in dash_u and "华东区" in dash_u
    assert VIN_A not in dash_u and VIN_B not in dash_u
    assert 'href="/data"' not in dash_u and 'href="/reports"' not in dash_u and 'href="/contacts"' not in dash_u
    assert 'href="/notifications"' not in dash_u and 'href="/clear-cache"' not in dash_u
    for blocked in ("/data", "/reports", "/reports/export-my-stores", "/reports/download/national_report_2026-12-30.xlsx", "/stores/S001", "/contacts", "/rules", "/notifications"):
        assert client.get(blocked).status_code == 403
    assert client.post("/api/contacts/national", json={"name": "x", "open_id": "ou_1"}).status_code == 403
