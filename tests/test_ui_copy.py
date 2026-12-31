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
            {"ts": "2026-12-29 10:00:00", "rule": 1, "vin": "LDP91700001", "phone": "13800000001", "open_id": "ou_mgr_demo", "status": "sent"}
        ],
    )
    monkeypatch.setattr(
        web_console,
        "load_stores_config",
        lambda: {
            "stores": {
                "S001": {
                    "name": "武汉交付中心",
                    "region": "华中",
                    "supervisor": {"name": "张督导", "open_id": "ou_sup_demo"},
                    "service_manager": {"name": "李经理", "phone": "13800000001", "open_id": "ou_mgr_demo"},
                }
            },
            "regions": {},
            "national_recipients": {"王总": {"phone": "13900000001", "open_id": "ou_nat_demo"}},
        },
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
        "<th>手机号</th>",
        "13800000001",
        "猛士服务运营",
        "清理缓存",
        "手动触发任务",
        "切换模式",
        'href="/clear-cache"',
        'href="/trigger"',
        'href="/mode"',
        "▼",
        "▾",
    ):
        assert forbidden not in dash_visible
    assert "scheduler-status-card" not in dash_html
    assert "定时等候模式运行中" not in dash_html
    assert "猛士售后智能管理" in dash_visible
    assert "window.MheroFeedback" in dash_html
    assert "工单数据状态" in dash_visible or "更新于" in dash_visible
    assert "<th>接收人</th>" in dash_visible
    assert "李经理" in dash_visible
    assert "已发送" in dash_visible

    r_rules = client.get("/rules")
    assert r_rules.status_code == 302
    assert "/notifications" in (r_rules.headers.get("Location") or "")

    r_edit = client.get("/rules/edit/1")
    assert r_edit.status_code == 302
    assert "/notifications" in (r_edit.headers.get("Location") or "")

    import re as _re

    notif_html = client.get("/notifications").get_data(as_text=True)
    notif_visible = _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", notif_html.split("<body", 1)[1], flags=_re.S | _re.I)
    for forbidden in ("Rule 1", "card+file", "current_stage", "→", "daily @", "▼", "▾", "SQLite", "JSON", "open_id", "（系统自动同步）", "13900000001", "139****0001"):
        assert forbidden not in notif_visible
    assert "超期分级阈值" in notif_visible
    assert "每日 10:00" in notif_visible
    assert "已作废" in notif_visible
    assert "查看门店联系人" in notif_visible
    assert 'id="acc-national-card"' in notif_html
    assert "全国收件人" in notif_html
    assert "王总" in notif_html
    assert 'id="btn-nat-add"' in notif_html
    assert 'id="nat-modal"' in notif_html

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

    # 全部手动触发 / 模式切换 / 清理缓存 UI 与接口均已下线（后台定时自动调度保持运行）
    for removed_get in ("/clear-cache", "/trigger", "/mode"):
        assert client.get(removed_get).status_code == 404
    for removed_post in (
        "/api/clear-cache",
        "/api/crawl",
        "/api/run-test",
        "/api/run-morning",
        "/api/run-evening",
        "/api/import-xlsx",
        "/api/start-scheduler",
        "/api/stop-scheduler",
    ):
        assert client.post(removed_post, json={}).status_code == 404

    clean = web_console._sanitize_ui_text("Playwright Chromium 爬取 repair_orders_2026.json 数据中台 SQLite CDP")
    for forbidden in ("Playwright", "Chromium", "爬取", ".json", "JSON", "数据中台", "SQLite", "CDP"):
        assert forbidden not in clean


def test_topbar_prevents_title_and_userbar_overlap():
    base_html = (web_console.PLUGIN_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    ds_css = (web_console.PLUGIN_ROOT / "static" / "ds" / "antd-lite.css").read_text(encoding="utf-8")
    rules_html = (web_console.PLUGIN_ROOT / "templates" / "rules.html").read_text(encoding="utf-8")
    assert ".ant-modal-root .ant-modal-mask,\n.ant-modal-root .ant-modal {\n  opacity: 1;\n  transform: none;\n}" in ds_css
    assert ".ant-alert-toast-auto" in ds_css
    assert "ant-alert-toast-auto" in rules_html
    assert "--ds-page-max: 1360px;" in ds_css
    assert "--ds-page-pad: 24px;" in ds_css
    assert "--ant-header-height: 56px;" in ds_css
    assert '<header class="ant-header"><div class="in">' in base_html
    assert '<nav class="ds-nav" aria-label="主导航">' in base_html
    assert "猛士售后智能管理" in base_html
    assert "猛士服务运营" not in base_html
    assert "ds_feedback()" in base_html
    assert "max-width: 960px" not in base_html
    assert "max-width: 1080px" not in base_html
    assert "max-width: 1280px" not in base_html
    assert ".form-group > label:not(.checkbox)" in base_html
    assert "nav-mode" not in base_html
    assert "当前模式:" not in base_html
    nav_block = base_html.split('<nav class="ds-nav"', 1)[1].split("</nav>", 1)[0]
    for removed in ('href="/mode"', 'href="/trigger"', 'href="/rules"', 'href="/clear-cache"', "模式切换", "手动触发", "规则管理", "清理缓存"):
        assert removed not in nav_block
    for kept in ("仪表盘", "通知管理", "数据查看", "报表下载", "门店联系人"):
        assert kept in nav_block
    assert 'href="/notifications"' in nav_block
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
            "national_recipients": {"王总": {"phone": "13900001234", "open_id": "ou_nat1"}},
        },
    )
    client = web_console.app.test_client()
    html = client.get("/contacts").get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    assert "门店列表" in visible
    assert "MSCHUB002" in visible
    assert "武汉光谷" in visible
    assert "前往猛士联络人维护" in visible
    assert 'href="https://sso-after-sales.m-hero.com/contacts/"' in visible
    for forbidden in (
        "立即同步",
        "手动同步",
        "从「猛士联络人」同步",
        "/contacts/sync",
        "/contacts/upload",
        "（系统自动同步）",
        "系统自动同步",
        "接收区域及全国汇总报表",
        "全国收件人",
        "btn-nat-add",
        "nat-modal",
        "store-contact-modal",
        "data-store-edit",
        "<th>操作</th>",
        "<form",
        "<button",
        "<th>手机号</th>",
        "13900001234",
        "onsubmit=\"return confirm",
        "▼",
        "▾",
    ):
        assert forbidden not in visible
    assert client.post("/contacts/sync-bitable").status_code == 404
    assert client.post("/contacts/sync").status_code == 404
    assert client.post("/contacts/upload").status_code == 404
    for method in ("post", "put", "patch", "delete"):
        resp = getattr(client, method)("/api/contacts/store", json={"code": "MSCHUB002", "manager_name": "测试"})
        assert resp.status_code == 403
        assert "猛士联络人" in resp.get_json()["error"]


def test_notifications_management_page_and_heroclaw_delivery_mode(tmp_path: Path, monkeypatch):
    import json as _json
    import urllib.request as _urlreq
    import message_dispatcher as _md
    import rule_engine as _re

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "rules.json").write_text(
        (web_console.PLUGIN_ROOT / "config" / "rules.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(_re, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(web_console, "CONFIG_DIR", cfg_dir)

    rules_file = tmp_path / "heroclaw_notify_rules.json"
    monkeypatch.setattr(_md, "NOTIFY_RULES_PATH", rules_file)
    if web_console._accident_notify_store is not None:
        monkeypatch.setattr(web_console._accident_notify_store, "path", rules_file)

    client = web_console.app.test_client()
    page = client.get("/notifications")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "通知管理" in html
    assert "超期分级阈值" in html
    assert 'id="hc-extra-top-slot"' in html
    assert html.count('id="acc-thresholds-card"') == 1
    assert 'href="/notifications"' in html
    assert "▼" not in html and "▾" not in html

    # 验证共享模板校验与安全测试发送防群发拦截
    bad_var = client.post(
        "/api/notifications/rules",
        json={
            "id": "accident_overdue_alert",
            "name": "非法变量测试",
            "trigger_type": "overdue_days",
            "delivery_mode": "notify",
            "recipient_roles": ["store"],
            "title_template": "提醒 {不存在变量}",
            "body_template": "门店 {门店名称}",
        },
    )
    assert bad_var.status_code == 400
    bad_test = client.post(
        "/api/notifications/test",
        json={"rule_id": "accident_overdue_alert", "dry_run": False, "test_phone": ""},
    )
    assert bad_test.status_code == 400

    # 验证三级超期阈值 API 校验、保存、恢复默认，以及动态评估生效
    assert client.post("/api/accident/thresholds", json={"thresholds": [10, 8, 14]}).status_code == 400
    assert client.post("/api/accident/thresholds", json={"thresholds": [0, 10, 14]}).status_code == 400
    th_ok = client.post("/api/accident/thresholds", json={"thresholds": [5, 9, 13]})
    assert th_ok.status_code == 200
    assert th_ok.get_json()["thresholds"] == [5, 9, 13]
    assert _re.get_overdue_levels()[0]["threshold"] == 5
    # 同步回通知规则的 trigger_params.threshold
    cfg_after_th = client.get("/api/notifications/config").get_json()
    r_ov = next(r for r in cfg_after_th["rules"] if r["id"] == "accident_overdue_alert")
    assert int(r_ov["trigger_params"]["threshold"]) == 5

    # 动态阈值立即作用于 evaluate_rules（5 天在店即触发告警）
    monkeypatch.setattr(_re, "FOLLOWUP_DIR", tmp_path / "fup_eval")
    monkeypatch.setattr(_re, "ALERT_HISTORY_PATH", tmp_path / "fup_eval" / "alert_history.json")
    eval_res = _re.evaluate_rules(
        {
            "snapshot_date": "2026-12-29",
            "records": [
                {
                    "store_code": "S01",
                    "store_name": "武汉光谷店",
                    "vin": "LDP91700005555555",
                    "vehicle_model": "M817",
                    "entry_date": "2026-12-24",
                    "days_in_shop": 5,
                    "region": "华中区",
                    "current_stage": "钣金中",
                    "is_qc_completed": False,
                }
            ],
        },
        {
            "stores": {
                "S01": {
                    "name": "武汉光谷店",
                    "region": "华中区",
                    "service_manager": {"name": "李经理", "open_id": "ou_mgr_01"},
                    "supervisor": {"name": "张督导", "open_id": "ou_sup_01"},
                }
            },
            "regions": {"华中": {"name": "华中区", "supervisor": {"name": "张督导", "open_id": "ou_sup_01"}}},
            "national_recipients": {"全国甲": {"open_id": "ou_nat_01"}},
        },
        persist_history=False,
    )
    assert len(eval_res["alerts"]) == 1
    assert eval_res["alerts"][0]["level"]["label"] == "5天超期"
    assert eval_res["alerts"][0]["national_targets"][0]["open_id"] == "ou_nat_01"

    # 恢复默认阈值 7 / 10 / 14
    th_reset = client.post("/api/accident/thresholds", json={"action": "reset"})
    assert th_reset.status_code == 200
    assert th_reset.get_json()["thresholds"] == [7, 10, 14]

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
        body = _json.loads(req.data.decode("utf-8")) if req.data else {}
        hc_calls.append((req.full_url, body))
        return _Resp({"ok": True, "notify_ok": body.get("channel") in ("notify", "both"), "todo_ok": True, "todo_result": {"ok": True, "task_guid": "guid_acc_1", "action": "created"}})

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
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_01", "role": "store"}],
                "supervisor_targets": [{"name": "张督导", "open_id": "ou_sup_01", "role": "supervisor"}],
                "national_targets": [{"name": "全国甲", "open_id": "ou_nat_01", "role": "national"}],
            }
        ],
        alert_history_path=tmp_path / "hist.json",
    )
    assert res["todo_created"] == 1
    send_bodies = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert len(send_bodies) == 1
    assert send_bodies[0]["channel"] == "todo"
    assert send_bodies[0]["todo"]["summary"] == "专项待办：武汉光谷店 01234567"
    assert send_bodies[0]["store_name"] == "武汉光谷店"

    # 多角色（门店+督导+全国+自定义接收人）双通道发送，且督导待办不重复创建
    client.post(
        "/api/notifications/rules",
        json={
            "id": "accident_overdue_alert",
            "name": "全角色双通道告警",
            "enabled": True,
            "trigger_type": "overdue_days",
            "trigger_params": {"threshold": 7},
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["store", "supervisor", "national"],
            "custom_recipients": [{"name": "特邀跟进", "phone": "13900008888"}],
            "title_template": "超期提醒 {门店名称}",
            "body_template": "车架号 {车架号}",
            "todo_summary_template": "专项待办：{门店名称} {车架号后8位}",
        },
    )
    hc_calls.clear()
    monkeypatch.setattr(_md, "resolve_phone_to_open_id", lambda phone: f"ou_p_{phone[-4:]}")
    monkeypatch.setattr(_md.time, "sleep", lambda *_: None)
    res_multi = _md.dispatch_alerts(
        [
            {
                "vin": "LDP91700009998888",
                "store_name": "武汉光谷店",
                "store_code": "S01",
                "region": "华中区",
                "days_in_shop": 12,
                "level": {"label": "10天超期", "color": "orange"},
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_01", "role": "store"}],
                "supervisor_targets": [{"name": "张督导", "open_id": "ou_sup_01", "role": "supervisor"}],
                "national_targets": [{"name": "全国甲", "open_id": "ou_nat_01", "role": "national"}],
            }
        ],
        alert_history_path=tmp_path / "hist_multi.json",
    )
    assert res_multi["total_sent"] == 4
    assert res_multi["todo_created"] == 4
    multi_todo_oids = [
        b.get("open_id")
        for u, b in hc_calls
        if u.endswith("/api/v1/notify/send") and b.get("channel") == "todo"
    ]
    assert set(multi_todo_oids) == {"ou_mgr_01", "ou_sup_01", "ou_nat_01", "ou_p_8888"}
    assert len(multi_todo_oids) == 4  # 绝不给督导重复创建待办

    # 验证门店日报规则（store_daily_summary）受通知管理控制（文本格式 + 同时创建待办，停用后自动跳过）
    client.post(
        "/api/notifications/rules",
        json={
            "id": "accident_store_daily",
            "name": "门店在修汇总文本与待办",
            "enabled": True,
            "trigger_type": "store_daily_summary",
            "delivery_mode": "both",
            "msg_format": "text",
            "recipient_roles": ["store"],
            "title_template": "本店日报 · {门店名称}",
            "body_template": "在修 {在修台数} 台，超期 {超期台数} 台",
            "todo_summary_template": "核对日报：{门店名称}（超期{超期台数}台）",
        },
    )
    hc_calls.clear()
    sr_res = _md.dispatch_store_reports(
        {
            "S01": {
                "store_name": "武汉光谷店",
                "region": "华中区",
                "snapshot_date": "2026-12-29",
                "total": 5,
                "count_7d": 1,
                "count_10d": 1,
                "count_14d": 0,
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_01", "role": "store"}],
            }
        }
    )
    assert sr_res["total_sent"] == 1
    sr_sends = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert any(b.get("channel") == "notify" and b.get("sub_type") == "text" and "超期 2 台" in b.get("text", "") for b in sr_sends)
    assert any(b.get("channel") == "todo" and b["todo"]["summary"] == "核对日报：武汉光谷店（超期2台）" for b in sr_sends)

    client.post("/api/notifications/rules/accident_store_daily/toggle", json={"enabled": False})
    sr_off = _md.dispatch_store_reports({"S01": {"store_name": "武汉光谷店", "count_7d": 1, "recipient_phones": [{"open_id": "ou_mgr_01"}]}})
    assert sr_off.get("disabled_by_notify_rule") is True

    # 验证区域与全国日报规则按 recipient_roles 过滤督导/全国收件人，并追加 custom_recipients
    client.post(
        "/api/notifications/rules",
        json={
            "id": "accident_region_daily",
            "name": "区域日报仅发督导加特邀",
            "enabled": True,
            "trigger_type": "region_national_report",
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["supervisor"],
            "custom_recipients": [{"name": "特邀经理", "phone": "13900007777"}],
            "title_template": "区域日报 · {区域}",
            "body_template": "在修 {在修台数} 台，超期 {超期台数} 台",
        },
    )
    hc_calls.clear()
    monkeypatch.setattr(_md, "send_file_message", lambda oid, fp: {"message_id": "of_1"})
    reg_res = _md.dispatch_region_reports(
        {
            "华中区": {
                "region": "华中区",
                "snapshot_date": "2026-12-29",
                "total": 8,
                "count_7d": 2,
                "count_10d": 1,
                "count_14d": 0,
                "recipient_phones": [
                    {"name": "张督导", "open_id": "ou_sup_01", "role": "supervisor"},
                    {"name": "全国甲", "open_id": "ou_nat_01", "role": "national"},
                ],
            }
        }
    )
    assert reg_res["total_sent"] == 2
    reg_oids = [b.get("open_id") for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert set(reg_oids) == {"ou_sup_01", "ou_p_7777"}
    assert "ou_nat_01" not in reg_oids

    # 验证 /data 页面遵循动态调整后的首级超期阈值（5 天）
    client.post("/api/accident/thresholds", json={"thresholds": [5, 9, 13]})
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
                    "days_in_shop": 5,
                    "store_code": "S01",
                    "store_name": "武汉光谷店",
                    "region": "华中区",
                    "vin": "LDP91700005DAY001",
                    "vehicle_model": "M817",
                    "entry_date": "2026-12-24",
                    "current_stage": "钣金中",
                }
            ],
        },
    )
    data_5d = client.get("/data").get_data(as_text=True)
    assert "LDP91700005DAY001" in data_5d
    assert "5天超期" in data_5d


def test_national_recipients_crud_and_heroclaw_recipient_name_resolution(tmp_path: Path, monkeypatch):
    """验证全国收件人 CRUD（含目录姓名直选、编辑改名、删除、前端无手机号）与 HeroClaw 真实姓名透传。"""
    import json as _json
    import urllib.request as _urlreq
    import feishu_client as _fc
    import message_dispatcher as _md
    import rule_engine as _re

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "stores.json").write_text(
        _json.dumps({"version": "1", "stores": {}, "regions": {}, "national_recipients": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(_re, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(web_console, "CONFIG_DIR", cfg_dir)

    sample_stores_cfg = {
        "stores": {
            "S01": {
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "supervisor": {"name": "张督导", "phone": "13800000009", "open_id": "ou_sup_01"},
                "service_manager": {"name": "李经理", "phone": "13800000001", "open_id": "ou_mgr_01"},
            }
        },
        "regions": {"华中": {"name": "华中区", "supervisor": {"name": "张督导", "phone": "13800000009", "open_id": "ou_sup_01"}}},
    }
    monkeypatch.setattr(
        _re,
        "load_stores_config",
        lambda: {**sample_stores_cfg, "national_recipients": _re._load_national_recipients()},
    )
    monkeypatch.setattr(
        web_console,
        "load_stores_config",
        lambda: {**sample_stores_cfg, "national_recipients": _re._load_national_recipients()},
    )
    monkeypatch.setattr(_fc, "resolve_phone_to_open_id", lambda ph: f"ou_ext_{ph[-4:]}")

    client = web_console.app.test_client()

    # 1) GET /api/contacts/national 返回员工目录且绝不泄露明文手机号
    r0 = client.get("/api/contacts/national")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["ok"] is True
    assert d0["items"] == []
    assert any(s["name"] == "张督导" and s["open_id"] == "ou_sup_01" for s in d0["staff_options"])
    assert all("phone" not in s for s in d0["staff_options"])

    # 2) 从员工目录按姓名 + open_id 直选新增（无需填手机号）
    r_add = client.post("/api/contacts/national", json={"name": "张督导", "open_id": "ou_sup_01"})
    assert r_add.status_code == 200
    items1 = r_add.get_json()["items"]
    assert len(items1) == 1
    assert items1[0]["name"] == "张督导"
    assert items1[0]["resolved"] is True
    assert "phone" not in items1[0]

    # 3) 新增外部人员（姓名 + 手机号）并编辑改名，验证页面主表不显示手机号
    r_ext = client.post("/api/contacts/national", json={"name": "王总", "phone": "13900001234"})
    assert r_ext.status_code == 200
    r_edit = client.post("/api/contacts/national", json={"orig_key": "王总", "name": "王总（运营）"})
    assert r_edit.status_code == 200
    names_after_edit = [x["name"] for x in r_edit.get_json()["items"]]
    assert "王总（运营）" in names_after_edit and "王总" not in names_after_edit

    notif_html = client.get("/notifications").get_data(as_text=True)
    assert "王总（运营）" in notif_html
    assert "13900001234" not in notif_html
    assert "139****1234" not in notif_html
    contacts_html = client.get("/contacts").get_data(as_text=True)
    assert "全国收件人" not in contacts_html
    assert "13900001234" not in contacts_html

    # 4) 删除全国收件人
    r_del = client.post("/api/contacts/national/delete", json={"key": "王总（运营）"})
    assert r_del.status_code == 200
    assert [x["name"] for x in r_del.get_json()["items"]] == ["张督导"]

    # 5) 验证即使目标仅含 open_id（name 为空），HeroClaw 也能自动解析真实 recipient_name（非空且非「指定接收人」）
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
        body = _json.loads(req.data.decode("utf-8")) if req.data else {}
        hc_calls.append((req.full_url, body))
        return _Resp({"ok": True, "notify_ok": True, "notify_result": {"message_id": "om_hc_1"}})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(_urlreq, "urlopen", fake_urlopen)
    monkeypatch.setattr(_md, "NOTIFY_RULES_PATH", tmp_path / "no_custom_rules.json")
    monkeypatch.setattr(_md, "FOLLOWUP_DIR", tmp_path / "fup_name")
    monkeypatch.setattr(_md.time, "sleep", lambda *_: None)

    _md.dispatch_national_report(
        {
            "snapshot_date": "2026-12-29",
            "total_vehicles": 3,
            "count_7d": 1,
            "count_10d": 0,
            "count_14d": 0,
            "regions": [],
            "recipient_phones": [{"open_id": "ou_sup_01", "role": "national"}],
        },
        "",
    )
    send_bodies = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert len(send_bodies) == 1
    assert send_bodies[0]["recipient_name"] == "张督导"
    assert send_bodies[0]["recipient_role"] == "national"


def test_default_stores_json_removes_former_recipient_and_supports_runtime_override(tmp_path: Path, monkeypatch):
    """验证 git 默认 config/stores.json 不再包含「胡进」，且运行时覆写文件不污染 git 模板。"""
    import json as _json
    import rule_engine as _re

    repo_stores_raw = (web_console.PLUGIN_ROOT / "config" / "stores.json").read_text(encoding="utf-8")
    assert "胡进" not in repo_stores_raw
    repo_stores_doc = _json.loads(repo_stores_raw)
    assert "胡进" not in (repo_stores_doc.get("national_recipients") or {})

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    template_path = cfg_dir / "stores.json"
    template_doc = {"version": "template", "stores": {}, "regions": {}, "national_recipients": {"模板甲": {"open_id": "ou_tpl_1", "phone": ""}}}
    template_path.write_text(_json.dumps(template_doc, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(_re, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(web_console, "CONFIG_DIR", cfg_dir)
    monkeypatch.delenv("ACCIDENT_NATIONAL_RECIPIENTS_PATH", raising=False)
    monkeypatch.setattr(
        web_console,
        "load_stores_config",
        lambda: {"stores": {}, "regions": {}, "national_recipients": _re._load_national_recipients()},
    )

    # 1) 未设外部路径时，写入自动落盘到 gitignored 的 config/stores.local.json，不修改 config/stores.json
    client = web_console.app.test_client()
    r1 = client.post("/api/contacts/national", json={"name": "本地覆写乙", "open_id": "ou_loc_2"})
    assert r1.status_code == 200
    assert (cfg_dir / "stores.local.json").exists()
    assert _json.loads(template_path.read_text(encoding="utf-8")) == template_doc
    assert "本地覆写乙" in _re._load_national_recipients()

    # 2) 配置 ACCIDENT_NATIONAL_RECIPIENTS_PATH 时，读写完全指向独立运行目录文件
    ext_path = tmp_path / "runtime" / "national_recipients.json"
    ext_path.parent.mkdir(parents=True, exist_ok=True)
    ext_path.write_text(_json.dumps({"national_recipients": {"外部丙": {"open_id": "ou_ext_3", "phone": ""}}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("ACCIDENT_NATIONAL_RECIPIENTS_PATH", str(ext_path))

    assert list(_re._load_national_recipients().keys()) == ["外部丙"]
    r2 = client.post("/api/contacts/national", json={"name": "外部丁", "open_id": "ou_ext_4"})
    assert r2.status_code == 200
    assert set(_re._load_national_recipients().keys()) == {"外部丙", "外部丁"}
    assert "外部丁" in _json.loads(ext_path.read_text(encoding="utf-8"))["national_recipients"]

