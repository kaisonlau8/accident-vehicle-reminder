"""验证事故车系统在配置 MHERO_CONTACTS_EXPORT_PATH 时按 mtime 实时热读最新门店与联系人。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rule_engine  # noqa: E402


def test_accident_load_stores_config_hot_reads_shared_contacts_export(tmp_path: Path, monkeypatch):
    c_file = tmp_path / "store_directory.json"
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(c_file))
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    rule_engine._LIVE_CONTACTS_CACHE.update({"sig": None, "stores": {}, "regions": {}})

    cfg1 = rule_engine.load_stores_config()
    assert set(cfg1["stores"].keys()) == {"MSCHUB002"}

    time.sleep(0.02)
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:03:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    },
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都新开用户中心",
                        "region": "西南区",
                        "status": "active",
                        "supervisor": {"name": "王督导", "phone": "13800000003", "open_id": "ou_sup2"},
                        "service_managers": [{"name": "赵经理", "phone": "13800000004", "open_id": "ou_mgr2"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg2 = rule_engine.load_stores_config()
    assert set(cfg2["stores"].keys()) == {"MSCHUB002", "MSCSCS099"}
    assert cfg2["stores"]["MSCSCS099"]["supervisor"]["open_id"] == "ou_sup2"


def test_contacts_page_live_reads_and_background_auto_sync_skips_redundant_writes(tmp_path: Path, monkeypatch):
    import bitable_sync
    import web_console

    c_file = tmp_path / "store_directory.json"
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 10:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "武汉光谷用户中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "", "open_id": "ou_mgr1"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(c_file))
    monkeypatch.delenv("MHERO_CONTACTS_URL", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    monkeypatch.setattr(bitable_sync, "LIST_XLSX_PATH", tmp_path / "list.xlsx")
    monkeypatch.setattr(bitable_sync, "SYNC_STATE_PATH", tmp_path / "sync-state.json")
    rule_engine._LIVE_CONTACTS_CACHE.update({"sig": None, "stores": {}, "regions": {}})
    web_console.contacts_sync_state.update({"last_export_sig": None, "last_synced_ts": 0.0, "fired_date": ""})

    client = web_console.app.test_client()
    html1 = client.get("/contacts").get_data(as_text=True)
    assert "MSCHUB002" in html1
    assert "武汉光谷" in html1
    assert "MSCSCS088" not in html1

    assert web_console._auto_sync_contacts_once() is True
    assert (tmp_path / "list.xlsx").exists()
    # 文件未变化时静默跳过重复写入
    assert web_console._auto_sync_contacts_once() is False

    time.sleep(0.02)
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 10:05:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "武汉光谷用户中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "", "open_id": "ou_mgr1"}],
                    },
                    {
                        "code": "MSCSCS088",
                        "name": "成都自动新增店",
                        "region": "西南区",
                        "status": "active",
                        "supervisor": {"name": "王督导", "phone": "", "open_id": "ou_sup2"},
                        "service_managers": [{"name": "赵经理", "phone": "", "open_id": "ou_mgr2"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    html2 = client.get("/contacts").get_data(as_text=True)
    assert "成都自动新增店" in html2
    assert web_console._auto_sync_contacts_once() is True
