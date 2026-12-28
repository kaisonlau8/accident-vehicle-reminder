"""UI 文案巡检测试：确保业务页面不含内部爬虫/Playwright/Chromium/PID/原始文件名等技术词。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

if "playwright" not in sys.modules:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        _pw = types.ModuleType("playwright")
        _pw_sync = types.ModuleType("playwright.sync_api")
        _pw_sync.Browser = object
        _pw_sync.Error = RuntimeError
        _pw_sync.Playwright = object
        _pw_sync.Page = object
        _pw_sync.sync_playwright = lambda: None
        _pw.sync_api = _pw_sync
        sys.modules["playwright"] = _pw
        sys.modules["playwright.sync_api"] = _pw_sync

import dfmc_browser_utils
import web_console


def test_browser_labels_hide_playwright_chromium():
    label = dfmc_browser_utils.browser_label("chromium")
    assert "Playwright" not in label
    assert "Chromium" not in label
    assert label == "内置浏览器"


def test_templates_and_clear_cache_use_clean_business_copy(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(web_console, "_load_browser_state", lambda: {
        "pid": 12345,
        "port": 9222,
        "browserExecutable": "/tmp/Google Chrome for Testing",
        "startedAt": "2026-12-28T08:00:00",
    })
    monkeypatch.setattr(web_console, "_cdp_port_alive", lambda _p: False)
    monkeypatch.setattr(web_console, "_dms_page_alive", lambda _p: False)
    monkeypatch.setattr(web_console, "_get_keepalive_info", lambda: {
        "running": False,
        "need_login": False,
        "next_refresh_at_epoch": 0,
        "seconds_left": 0,
    })
    monkeypatch.setattr(web_console, "_find_latest_snapshot", lambda: {
        "snapshot_date": "2026-12-28",
        "_file": "repair_orders_2026-12-28.json",
        "total_records": 10,
        "accident_records": 3,
        "records": [],
    })
    monkeypatch.setattr(web_console, "_load_recent_logs", lambda n=10: [
        {"ts": "2026-12-28 10:00:00", "rule": 1, "vin": "LDP91700001", "phone": "138****0001", "status": "sent"}
    ])

    client = web_console.app.test_client()

    dash_html = client.get("/").get_data(as_text=True)
    dash_visible = dash_html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in (
        "Playwright",
        "Chromium",
        "Google Chrome for Testing",
        "repair_orders_2026-12-28.json",
        "<td>PID</td>",
        "连接端口",
        "Rule 1",
        "浏览器属性",
        "▼",
        "▾",
    ):
        assert forbidden not in dash_visible
    assert "同步会话" in dash_visible
    assert "清理缓存" in dash_visible
    assert "已发送" in dash_visible

    rules_html = client.get("/rules").get_data(as_text=True)
    for forbidden in ("Rule 1", "card+file", "current_stage", "→ skip", "daily @", "▼", "▾"):
        assert forbidden not in rules_html
    assert "规则 1" in rules_html
    assert "飞书卡片 + 报表附件" in rules_html

    edit_html = client.get("/rules/edit/1").get_data(as_text=True)
    assert "编辑规则 1" in edit_html
    assert "remind_all, supervisor" not in edit_html

    clear_html = client.get("/clear-cache").get_data(as_text=True)
    assert "清理缓存" in clear_html
    assert "DMS 同步会话" in clear_html
    assert "▼" not in clear_html and "▾" not in clear_html

    # /api/clear-cache 返回业务中文名而非内部 .json / .jsonl 文件名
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
