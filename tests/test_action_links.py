"""事故车提醒通知与飞书待办直达深链接/按钮测试（全离线 Mock HTTP）。"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import feishu_client as fc
import message_dispatcher as md
import web_console as wc
from mhero_auth.feishu_todo import clear_permission_warning_cache, clear_token_cache


def _card_url_buttons(card: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for elem in card.get("elements") or []:
        if not isinstance(elem, dict):
            continue
        if elem.get("tag") == "action":
            for act in elem.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button" and act.get("url"):
                    label = str((act.get("text") or {}).get("content") or "")
                    found.append((label, str(act["url"])))
        elif elem.get("tag") == "button" and elem.get("url"):
            label = str((elem.get("text") or {}).get("content") or "")
            found.append((label, str(elem["url"])))
    return found


def _card_button_details(card: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for elem in card.get("elements") or []:
        if isinstance(elem, dict) and elem.get("tag") == "action":
            for act in elem.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button":
                    out.append(act)
    return out


def _card_notes(card: dict[str, Any]) -> str:
    parts: list[str] = []
    for elem in card.get("elements") or []:
        if isinstance(elem, dict) and elem.get("tag") == "note":
            for sub in elem.get("elements") or []:
                if isinstance(sub, dict) and sub.get("content"):
                    parts.append(str(sub["content"]))
    return " ".join(parts)


class _FakeResp:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_accident_action_link_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ACCIDENT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    assert fc.accident_action_link() == (
        "https://sso-after-sales.m-hero.com/accident/data",
        "查看在修数据",
    )
    assert fc.accident_action_link("overdue_days", store_code="S01") == (
        "https://sso-after-sales.m-hero.com/accident/stores/S01",
        "查看本店事故车",
    )
    assert fc.accident_action_link("store_daily_summary", store_code="S01") == (
        "https://sso-after-sales.m-hero.com/accident/stores/S01",
        "查看本店事故车",
    )
    assert fc.accident_action_link("report_ready") == (
        "https://sso-after-sales.m-hero.com/accident/reports",
        "报表下载",
    )
    assert fc.accident_action_link("region_national_report") == (
        "https://sso-after-sales.m-hero.com/accident/reports",
        "报表下载",
    )

    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://staging.example.test/")
    assert fc.accident_action_link("overdue_days", store_code="S01") == (
        "https://staging.example.test/accident/stores/S01",
        "查看本店事故车",
    )
    assert fc.accident_action_link("report_ready") == (
        "https://staging.example.test/accident/reports",
        "报表下载",
    )

    monkeypatch.setenv("ACCIDENT_PUBLIC_BASE_URL", "https://custom.example.test/accident")
    assert fc.accident_action_link("overdue_days") == (
        "https://custom.example.test/accident/data",
        "查看在修数据",
    )
    assert fc.accident_action_link("report_ready") == (
        "https://custom.example.test/accident/reports",
        "报表下载",
    )


def test_all_accident_card_builders_embed_precise_action_buttons(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ACCIDENT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    c_alert = fc.build_alert_card(
        {
            "store_code": "S01",
            "store_name": "武汉示例中心",
            "vehicle_model": "猛士917",
            "entry_date": "2026-12-18",
            "days_in_shop": 11,
            "vin": "TESTVIN0000123456",
            "current_stage": "钣金喷漆中",
            "level": {"label": "10天超期", "color": "orange", "icon": "🚨"},
        }
    )
    assert _card_url_buttons(c_alert) == [
        ("查看本店事故车", "https://sso-after-sales.m-hero.com/accident/stores/S01"),
        ("前往仪表盘", "https://sso-after-sales.m-hero.com/accident/"),
    ]
    alert_btns = _card_button_details(c_alert)
    assert [b["type"] for b in alert_btns] == ["primary", "default"]
    assert all("multi_url" in b and b["multi_url"]["pc_url"] == b["url"] for b in alert_btns)
    assert "猛士售后智能管理" in _card_notes(c_alert)

    # 无 store_code 时优雅回退到 /accident/data
    c_alert_no_code = fc.build_alert_card(
        {
            "store_name": "武汉示例中心",
            "vehicle_model": "猛士917",
            "entry_date": "2026-12-18",
            "days_in_shop": 11,
            "vin": "TESTVIN0000123456",
            "current_stage": "钣金喷漆中",
            "level": {"label": "10天超期", "color": "orange", "icon": "🚨"},
        }
    )
    assert _card_url_buttons(c_alert_no_code) == [
        ("查看本店事故车", "https://sso-after-sales.m-hero.com/accident/data"),
        ("前往仪表盘", "https://sso-after-sales.m-hero.com/accident/"),
    ]

    c_store = fc.build_store_report_card(
        "武汉示例中心",
        {"store_code": "S01", "count_7d": 1, "count_10d": 1, "count_14d": 0, "total": 4, "snapshot_date": "2026-12-30"},
    )
    assert _card_url_buttons(c_store) == [
        ("查看本店事故车", "https://sso-after-sales.m-hero.com/accident/stores/S01"),
        ("前往仪表盘", "https://sso-after-sales.m-hero.com/accident/"),
    ]
    assert "猛士售后智能管理" in _card_notes(c_store)

    c_region = fc.build_region_report_card(
        "华中区",
        {"store_count": 3, "total_vehicles": 8, "count_7d": 2, "count_10d": 1, "count_14d": 0, "snapshot_date": "2026-12-30"},
    )
    assert _card_url_buttons(c_region) == [
        ("查看在修数据", "https://sso-after-sales.m-hero.com/accident/data"),
        ("报表下载", "https://sso-after-sales.m-hero.com/accident/reports"),
    ]
    assert [b["type"] for b in _card_button_details(c_region)] == ["primary", "default"]
    assert "猛士售后智能管理" in _card_notes(c_region)

    c_nat = fc.build_national_summary_card(
        {"total_vehicles": 20, "count_7d": 5, "count_10d": 3, "count_14d": 1, "regions": [], "snapshot_date": "2026-12-30"}
    )
    assert _card_url_buttons(c_nat) == [
        ("查看在修数据", "https://sso-after-sales.m-hero.com/accident/data"),
        ("报表下载", "https://sso-after-sales.m-hero.com/accident/reports"),
    ]
    assert "猛士售后智能管理" in _card_notes(c_nat)


def test_accident_heroclaw_dispatches_carry_action_url_and_label(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证告警(Rule 1)、门店日报(Rule 3)、区域日报(Rule 4)、全国日报(Rule 5)及待办均携带精准 action_url/action_label。"""
    clear_token_cache()
    clear_permission_warning_cache()

    monkeypatch.delenv("ACCIDENT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://portal.example.test")
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("ACCIDENT_REPORT_TODO_ENABLED", "1")
    monkeypatch.setenv("APP_ID", "heroclaw-proxy")
    monkeypatch.setenv("APP_SECRET", "heroclaw-proxy")

    monkeypatch.setattr(md, "FOLLOWUP_DIR", tmp_path / "followup")
    monkeypatch.setattr(md, "ALERT_HISTORY_PATH", tmp_path / "followup" / "alert_history.json")
    monkeypatch.setattr(md, "NOTIFY_RULES_PATH", tmp_path / "no_custom_rules.json")
    monkeypatch.setattr(md.time, "sleep", lambda _s: None)

    sent_payloads: list[dict[str, Any]] = []
    seq = {"n": 0}

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):  # noqa: ARG001
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            seq["n"] += 1
            return _FakeResp(
                {
                    "ok": True,
                    "notify_ok": body.get("channel") in ("notify", "both"),
                    "notify_result": {"message_id": f"om_{seq['n']}"},
                    "todo_ok": body.get("channel") in ("todo", "both"),
                    "todo_result": {"ok": True, "task_guid": f"guid_{seq['n']}", "action": "created"},
                }
            )
        return _FakeResp({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # 1) Rule 1 超期预警（IM 卡片 + 门店待办）
    md.dispatch_alerts(
        [
            {
                "vin": "TESTVIN0000111122",
                "store_name": "武汉示例中心",
                "store_code": "S01",
                "region": "华中区",
                "vehicle_model": "M817",
                "entry_date": "2026-12-18",
                "days_in_shop": 12,
                "current_stage": "维修中",
                "level": {"label": "10天超期", "color": "orange", "icon": "🚨"},
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_1", "role": "store"}],
            }
        ],
        snapshot_date="2026-12-30",
        todo_config={"todo_for_supervisor": False, "todo_for_store": True},
    )

    r1_notify = [p for p in sent_payloads if p["channel"] == "notify" and p["sub_type"] == "interactive"]
    r1_todo = [p for p in sent_payloads if p["channel"] == "todo"]
    assert len(r1_notify) == 1
    assert r1_notify[0]["action_url"] == "https://portal.example.test/accident/stores/S01"
    assert r1_notify[0]["action_label"] == "查看本店事故车"
    assert r1_notify[0]["buttons"] == [
        {"label": "查看本店事故车", "url": "https://portal.example.test/accident/stores/S01", "type": "primary"},
        {"label": "前往仪表盘", "url": "https://portal.example.test/accident/", "type": "default"},
    ]
    assert _card_url_buttons(r1_notify[0]["card"]) == [
        ("查看本店事故车", "https://portal.example.test/accident/stores/S01"),
        ("前往仪表盘", "https://portal.example.test/accident/"),
    ]
    assert len(r1_todo) == 1
    assert r1_todo[0]["action_url"] == "https://portal.example.test/accident/stores/S01"
    assert r1_todo[0]["action_label"] == "查看本店事故车"
    assert r1_todo[0]["todo"]["origin_url"] == "https://portal.example.test/accident/stores/S01"
    assert r1_todo[0]["todo"]["origin_title"] == "查看本店事故车"
    assert "查看本店事故车：https://portal.example.test/accident/stores/S01" in r1_todo[0]["todo"]["description"]

    # 2) Rule 3 门店日报 + Rule 4 区域日报 + Rule 5 全国日报
    sent_payloads.clear()
    dummy_xlsx = tmp_path / "dummy.xlsx"
    dummy_xlsx.write_bytes(b"PK\x03\x04fake")

    md.dispatch_store_reports(
        {
            "S01": {
                "store_name": "武汉示例中心",
                "region": "华中区",
                "snapshot_date": "2026-12-30",
                "total": 4,
                "count_7d": 1,
                "count_10d": 0,
                "count_14d": 0,
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_1", "role": "store"}],
            }
        },
        excel_paths={"S01": str(dummy_xlsx)},
        todo_config={"todo_for_supervisor": True, "todo_for_store": True},
    )
    md.dispatch_region_reports(
        {
            "华中区": {
                "region": "华中区",
                "snapshot_date": "2026-12-30",
                "total_vehicles": 8,
                "count_7d": 2,
                "count_10d": 1,
                "count_14d": 0,
                "stores_summary": [],
                "recipient_phones": [{"name": "张督导", "open_id": "ou_sup_1", "role": "supervisor"}],
            }
        },
        excel_paths={"华中区": str(dummy_xlsx)},
        todo_config={"todo_for_supervisor": True, "todo_for_store": True},
    )
    md.dispatch_national_report(
        {
            "snapshot_date": "2026-12-30",
            "total_vehicles": 20,
            "count_7d": 5,
            "count_10d": 3,
            "count_14d": 1,
            "regions": [],
            "recipient_phones": [{"name": "王总", "open_id": "ou_nat_1", "role": "national"}],
        },
        str(dummy_xlsx),
        todo_config={"todo_for_supervisor": True, "todo_for_store": True},
    )

    store_cards = [p for p in sent_payloads if p["sub_type"] == "interactive" and p["open_id"] == "ou_mgr_1"]
    region_cards = [p for p in sent_payloads if p["sub_type"] == "interactive" and p["open_id"] == "ou_sup_1"]
    nat_cards = [p for p in sent_payloads if p["sub_type"] == "interactive" and p["open_id"] == "ou_nat_1"]
    assert len(store_cards) == 1
    assert store_cards[0]["action_url"] == "https://portal.example.test/accident/stores/S01"
    assert store_cards[0]["action_label"] == "查看本店事故车"
    assert store_cards[0]["buttons"] == [
        {"label": "查看本店事故车", "url": "https://portal.example.test/accident/stores/S01", "type": "primary"},
        {"label": "前往仪表盘", "url": "https://portal.example.test/accident/", "type": "default"},
    ]
    assert _card_url_buttons(store_cards[0]["card"]) == [
        ("查看本店事故车", "https://portal.example.test/accident/stores/S01"),
        ("前往仪表盘", "https://portal.example.test/accident/"),
    ]

    assert len(region_cards) == 1
    assert region_cards[0]["action_url"] == "https://portal.example.test/accident/reports"
    assert region_cards[0]["action_label"] == "报表下载"
    assert region_cards[0]["buttons"] == [
        {"label": "查看在修数据", "url": "https://portal.example.test/accident/data", "type": "primary"},
        {"label": "报表下载", "url": "https://portal.example.test/accident/reports", "type": "default"},
    ]
    assert _card_url_buttons(region_cards[0]["card"]) == [
        ("查看在修数据", "https://portal.example.test/accident/data"),
        ("报表下载", "https://portal.example.test/accident/reports"),
    ]

    assert len(nat_cards) == 1
    assert nat_cards[0]["action_url"] == "https://portal.example.test/accident/reports"
    assert nat_cards[0]["action_label"] == "报表下载"
    assert nat_cards[0]["buttons"] == [
        {"label": "查看在修数据", "url": "https://portal.example.test/accident/data", "type": "primary"},
        {"label": "报表下载", "url": "https://portal.example.test/accident/reports", "type": "default"},
    ]
    assert _card_url_buttons(nat_cards[0]["card"]) == [
        ("查看在修数据", "https://portal.example.test/accident/data"),
        ("报表下载", "https://portal.example.test/accident/reports"),
    ]

    report_todos = [p for p in sent_payloads if p["channel"] == "todo"]
    assert len(report_todos) == 3
    store_todo = next(p for p in report_todos if p["open_id"] == "ou_mgr_1")
    reg_todo = next(p for p in report_todos if p["open_id"] == "ou_sup_1")
    nat_todo = next(p for p in report_todos if p["open_id"] == "ou_nat_1")
    assert store_todo["todo"]["origin_url"] == "https://portal.example.test/accident/stores/S01"
    assert store_todo["todo"]["origin_title"] == "查看本店事故车"
    assert reg_todo["todo"]["origin_url"] == "https://portal.example.test/accident/reports"
    assert reg_todo["todo"]["origin_title"] == "报表下载"
    assert nat_todo["todo"]["origin_url"] == "https://portal.example.test/accident/reports"
    assert nat_todo["todo"]["origin_title"] == "报表下载"

    # 3) 通知管理测试发送（/api/notifications/test）亦附精准链接与按钮
    sent_payloads.clear()
    if wc._accident_notify_store is not None:
        monkeypatch.setattr(wc._accident_notify_store, "path", tmp_path / "hc_rules.json")
    client = wc.app.test_client()
    r_test_data = client.post(
        "/api/notifications/test",
        json={"rule_id": "accident_overdue_alert", "dry_run": True, "test_open_id": "ou_tester"},
    )
    assert r_test_data.status_code == 200
    r_test_rep = client.post(
        "/api/notifications/test",
        json={"rule_id": "accident_region_daily", "dry_run": True, "test_open_id": "ou_tester"},
    )
    assert r_test_rep.status_code == 200
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["action_url"] == "https://portal.example.test/accident/data"
    assert sent_payloads[0]["action_label"] == "查看事故车工单"
    assert sent_payloads[1]["action_url"] == "https://portal.example.test/accident/reports"
    assert sent_payloads[1]["action_label"] == "下载事故车报表"


def test_accident_direct_feishu_todo_and_text_rules_embed_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """离线无 HeroClaw（直连飞书 Task v2）及文本模式规则同样附带精准链接与 origin.href。"""
    clear_token_cache()
    clear_permission_warning_cache()

    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.delenv("ACCIDENT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://direct.example.test")
    monkeypatch.setenv("APP_ID", "cli_direct_acc")
    monkeypatch.setenv("APP_SECRET", "sec_direct_acc")
    monkeypatch.setenv("ACCIDENT_REPORT_TODO_ENABLED", "1")

    monkeypatch.setattr(md, "FOLLOWUP_DIR", tmp_path / "followup")
    monkeypatch.setattr(md, "ALERT_HISTORY_PATH", tmp_path / "followup" / "alert_history.json")
    rules_path = tmp_path / "hc_text_rules.json"
    monkeypatch.setattr(md, "NOTIFY_RULES_PATH", rules_path)
    monkeypatch.setattr(md.time, "sleep", lambda _s: None)

    store = md.get_accident_notify_store(rules_path)
    assert store is not None
    store.upsert_rule(
        {
            "id": "accident_overdue_alert",
            "name": "文本模式超期告警",
            "enabled": True,
            "trigger_type": "overdue_days",
            "delivery_mode": "both",
            "msg_format": "text",
            "recipient_roles": ["store"],
            "title_template": "超期预警 · {门店名称}",
            "body_template": "VIN：{车架号}",
            "todo_summary_template": "跟进：{门店名称} {车架号后8位}",
        }
    )

    sent_texts: list[tuple[str, str]] = []
    monkeypatch.setattr(md, "send_text_message", lambda oid, txt, **kw: sent_texts.append((oid, txt)) or {"message_id": "om_txt"})

    task_posts: list[dict[str, Any]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 15.0):  # noqa: ARG001
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeResp({"code": 0, "tenant_access_token": "t-direct", "expire": 7200})
        if "/task/v2/tasks" in req.full_url and req.get_method().upper() == "POST":
            task_posts.append(body)
            return _FakeResp({"code": 0, "data": {"task": {"guid": f"g_{len(task_posts)}", "url": "https://feishu/t"}}})
        raise AssertionError(f"Unexpected call: {req.get_method()} {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    md.dispatch_alerts(
        [
            {
                "vin": "TESTVIN0000555566",
                "store_name": "武汉示例中心",
                "store_code": "S01",
                "region": "华中区",
                "days_in_shop": 10,
                "level": {"label": "10天超期", "color": "orange"},
                "recipient_phones": [{"name": "李经理", "open_id": "ou_mgr_1", "role": "store"}],
            }
        ],
        snapshot_date="2026-12-30",
    )

    assert len(sent_texts) == 1
    assert "查看本店事故车：https://direct.example.test/accident/stores/S01" in sent_texts[0][1]
    assert len(task_posts) == 1
    assert task_posts[0]["origin"]["href"] == {
        "title": "查看本店事故车",
        "url": "https://direct.example.test/accident/stores/S01",
    }
    assert "查看本店事故车：https://direct.example.test/accident/stores/S01" in task_posts[0]["description"]

    # 报表汇总 Todo（直连 Feishu Task v2）指向 /accident/reports
    monkeypatch.setattr(md, "NOTIFY_RULES_PATH", tmp_path / "no_report_rules.json")
    monkeypatch.setattr(md, "send_card_message", lambda oid, card, **kw: {"message_id": "om_card"})
    md.dispatch_national_report(
        {
            "snapshot_date": "2026-12-30",
            "total_vehicles": 12,
            "count_7d": 3,
            "count_10d": 1,
            "count_14d": 0,
            "regions": [],
            "recipient_phones": [{"name": "王总", "open_id": "ou_nat_1", "role": "national"}],
        },
        "",
        todo_config={"todo_for_supervisor": True, "todo_for_store": True},
    )
    assert len(task_posts) == 2
    assert task_posts[1]["origin"]["href"] == {
        "title": "报表下载",
        "url": "https://direct.example.test/accident/reports",
    }
    assert "报表下载：https://direct.example.test/accident/reports" in task_posts[1]["description"]

