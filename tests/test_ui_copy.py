"""UI 文案与中台化巡检测试：确保业务页面不含本地 DMS 浏览器/爬虫/PID/原始文件名等技术词。"""

from __future__ import annotations

from pathlib import Path

import web_console


def test_templates_and_clear_cache_use_clean_business_copy(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        web_console,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-29 09:50:00",
            "snapshot_date": "2026-12-29",
            "record_count": 42,
        },
    )
    monkeypatch.setattr(
        web_console,
        "_find_latest_snapshot",
        lambda: {
            "snapshot_date": "2026-12-29",
            "_file": "repair_orders_2026-12-29.json",
            "total_records": 10,
            "accident_records": 3,
            "records": [],
        },
    )
    monkeypatch.setattr(
        web_console,
        "_load_recent_logs",
        lambda n=10: [
            {"ts": "2026-12-29 10:00:00", "rule": 1, "vin": "LDP91700001", "phone": "138****0001", "status": "sent"}
        ],
    )

    client = web_console.app.test_client()

    dash_html = client.get("/").get_data(as_text=True)
    dash_visible = dash_html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in (
        "Playwright",
        "Chromium",
        "Google Chrome for Testing",
        "repair_orders_2026-12-29.json",
        "<td>PID</td>",
        "连接端口",
        "Rule 1",
        "浏览器属性",
        "启动登录",
        "断开连接",
        "DMS 保活",
        "DMS 登录监控",
        "爬虫",
        "爬取",
        "JSON",
        "SQLite",
        "（系统自动同步）",
        "定时等候模式运行中",
        "scheduler-status-card",
        "由系统定时任务统一调度",
        "▼",
        "▾",
    ):
        assert forbidden not in dash_visible
    assert "scheduler-status-card" not in dash_html
    assert "定时等候模式运行中" not in dash_html
    assert "工单数据状态" in dash_visible or "更新于" in dash_visible
    assert "清理缓存" in dash_visible
    assert "已发送" in dash_visible

    rules_html = client.get("/rules").get_data(as_text=True)
    rules_visible = rules_html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in ("Rule 1", "card+file", "current_stage", "→", "daily @", "▼", "▾"):
        assert forbidden not in rules_visible
    assert "规则 1" in rules_visible
    assert "飞书卡片 + 报表附件" in rules_visible

    monkeypatch.setattr(
        web_console,
        "_find_latest_snapshot",
        lambda: {
            "snapshot_date": "2026-12-29",
            "total_records": 1,
            "accident_records": 1,
            "records": [
                {
                    "is_qc_completed": False,
                    "days_in_shop": 15,
                    "store_code": "S001",
                    "store_name": "武汉交付中心",
                    "region": "华中",
                    "vin": "LDP91700001",
                    "vehicle_model": "M817",
                    "entry_date": "2026-12-14",
                    "current_stage": "维修中",
                }
            ],
        },
    )
    data_html = client.get("/data").get_data(as_text=True)
    data_visible = data_html.split("<body", 1)[1].split("<script>", 1)[0]
    for emoji in ("⚠️", "🚨", "🔴", "▼", "▾", "→"):
        assert emoji not in data_visible
    assert 'href="#i-warning"' in data_visible

    monkeypatch.setenv("ACCIDENT_DISABLE_INTERNAL_SCHEDULER", "1")
    monkeypatch.setitem(web_console.scheduler_state, "mode", "scheduled")
    status_json = client.get("/api/status").get_json()
    assert "由系统定时任务统一调度" not in status_json["next_fire"]
    assert "北京时间" in status_json["next_fire"]

    edit_html = client.get("/rules/edit/1").get_data(as_text=True)
    assert "编辑规则 1" in edit_html
    assert "remind_all, supervisor" not in edit_html

    clear_html = client.get("/clear-cache").get_data(as_text=True)
    assert "清理缓存" in clear_html
    assert "DMS 同步会话" not in clear_html
    assert "▼" not in clear_html and "▾" not in clear_html

    followup_dir = tmp_path / "followup"
    followup_dir.mkdir(parents=True)
    alert_hist = followup_dir / "alert_history.json"
    alert_hist.write_text("{}", encoding="utf-8")
    (followup_dir / "followup_log.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(web_console, "ALERT_HISTORY_PATH", alert_hist)
    monkeypatch.setattr(web_console, "FOLLOWUP_DIR", followup_dir)

    resp = client.post("/api/clear-cache", json={"targets": ["alert_history", "followup_log"]})
    assert resp.status_code == 200
    cleared = resp.get_json()["cleared"]
    assert cleared == ["告警提醒历史", "发送记录"]
    assert all(".json" not in item for item in cleared)

    clean = web_console._sanitize_ui_text("Playwright Chromium 爬取 repair_orders_2026.json 数据中台 SQLite CDP")
    for forbidden in ("Playwright", "Chromium", "爬取", ".json", "JSON", "数据中台", "SQLite", "CDP"):
        assert forbidden not in clean


def test_topbar_prevents_title_and_userbar_overlap():
    base_html = (web_console.PLUGIN_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert ".nav h1 { font: var(--type-headline); display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; flex: none; }" in base_html
    assert ".nav { position: sticky; top: 0; z-index: var(--ant-z-topbar); }" in base_html
    assert ".nav-links { flex: 1 1 auto; min-width: 0; overflow-x: auto; scrollbar-width: none; }" in base_html
    assert ".form-group > label:not(.checkbox)" in base_html
    assert "nav-mode" not in base_html
    assert "当前模式:" not in base_html
    nav_block = base_html.split('<div class="nav-links"', 1)[1].split('<button type="button" class="nav-toggle"', 1)[0]
    for removed in ('href="/mode"', 'href="/trigger"', "模式切换", "手动触发"):
        assert removed not in nav_block
    for kept in ("仪表盘", "规则管理", "数据查看", "报表下载", "门店联系人", "清理缓存"):
        assert kept in nav_block
    assert 'href="/contacts"' in nav_block


def test_contacts_page_removes_manual_sync_controls(monkeypatch):
    monkeypatch.setattr(
        web_console,
        "load_stores_config",
        lambda: {
            "stores": {
                "MSCHUB002": {
                    "name": "武汉光谷用户中心",
                    "region": "华中区",
                    "supervisor": {"name": "张督导", "phone": "", "open_id": "ou_sup1"},
                    "service_manager": {"name": "李经理", "phone": "", "open_id": "ou_mgr1"},
                }
            },
            "regions": {},
            "national_recipients": {},
        },
    )
    client = web_console.app.test_client()
    html = client.get("/contacts").get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    assert "门店列表" in visible
    assert "MSCHUB002" in visible
    assert "武汉光谷" in visible
    assert "全国收件人" in visible
    for forbidden in (
        "立即同步",
        "手动同步",
        "从「猛士联络人」同步",
        "/contacts/sync",
        "/contacts/upload",
        "（系统自动同步）",
        "▼",
        "▾",
    ):
        assert forbidden not in visible
    assert client.post("/contacts/sync-bitable").status_code == 404
    assert client.post("/contacts/sync").status_code == 404
    assert client.post("/contacts/upload").status_code == 404


def test_notifications_management_page_and_heroclaw_delivery_mode(tmp_path: Path, monkeypatch):
    import json as _json
    import urllib.request as _urlreq
    import message_dispatcher as _md

    rules_file = tmp_path / "heroclaw_notify_rules.json"
    monkeypatch.setattr(_md, "NOTIFY_RULES_PATH", rules_file)
    if web_console._accident_notify_store is not None:
        monkeypatch.setattr(web_console._accident_notify_store, "path", rules_file)

    client = web_console.app.test_client()
    page = client.get("/notifications")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "通知管理" in html
    assert 'href="/notifications"' in html
    assert "▼" not in html and "▾" not in html

    # 修改规则为「仅发飞书待办」并定制模板，验证 dispatch_alerts 不再发送 IM 卡片，仅通过 HeroClaw 创建待办
    save_resp = client.post(
        "/api/notifications/rules",
        json={
            "id": "accident_overdue_alert",
            "name": "超期仅下发待办",
            "enabled": True,
            "trigger_type": "overdue_days",
            "trigger_params": {"threshold": 7},
            "delivery_mode": "todo",
            "msg_format": "card",
            "recipient_roles": ["store"],
            "title_template": "超期提醒 {门店名称}",
            "body_template": "车架号 {车架号}",
            "todo_summary_template": "专项待办：{门店名称} {车架号后8位}",
        },
    )
    assert save_resp.status_code == 200

    hc_calls = []

    class _Resp:
        status = 200

        def __init__(self, d):
            self._b = _json.dumps(d).encode("utf-8")

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=20.0):
        body = _json.loads(req.data.decode("utf-8"))
        hc_calls.append((req.full_url, body))
        return _Resp({"ok": True, "notify_ok": False, "todo_ok": True, "todo_result": {"ok": True, "task_guid": "guid_acc_1", "action": "created"}})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(_urlreq, "urlopen", fake_urlopen)
    monkeypatch.setattr(_md, "FOLLOWUP_DIR", tmp_path / "fup")

    res = _md.dispatch_alerts(
        [
            {
                "vin": "LDP91700001234567",
                "store_name": "武汉光谷店",
                "store_code": "S01",
                "region": "华中区",
                "days_in_shop": 12,
                "level": {"label": "10天超期", "color": "orange"},
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_01"}],
            }
        ],
        alert_history_path=tmp_path / "hist.json",
    )
    assert res["todo_created"] == 1
    send_bodies = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert len(send_bodies) == 1
    assert send_bodies[0]["channel"] == "todo"
    assert send_bodies[0]["todo"]["summary"] == "专项待办：武汉光谷店 01234567"

