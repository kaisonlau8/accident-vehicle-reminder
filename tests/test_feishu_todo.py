"""accident-vehicle-reminder 飞书 Todo 集成测试（离线 Mock HTTP）。"""

from __future__ import annotations

import io
import json
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# 离线单测 venv 未安装 playwright 时提供轻量类型占位，避免导入 web_console -> dfmc_browser_utils 报错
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

import bitable_sync
import message_dispatcher
import reminder_pipeline
import rule_engine
import scheduler
import web_console
from mhero_auth.feishu_todo import (
    FeishuTodoClient,
    clear_permission_warning_cache,
    clear_token_cache,
    make_client_token,
    parse_due_ms,
)


FAKE_RULES = [
    {
        "id": 1,
        "name": "事故车超期告警",
        "msg_type": "card",
        "levels": [
            {"threshold": 7, "label": "7天超期", "color": "yellow", "icon": "⚠️"},
            {"threshold": 10, "label": "10天超期", "color": "orange", "icon": "🚨"},
            {"threshold": 14, "label": "14天超期", "color": "red", "icon": "🔴"},
        ],
    }
]


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeFeishuTaskServer:
    """模拟飞书认证 + Task v2 HTTP 端点的内存服务器。"""

    def __init__(self, *, permission_denied: bool = False):
        self.permission_denied = permission_denied
        self.deleted_guids: set[str] = set()
        self.calls: list[dict] = []
        self.tasks: dict[str, dict] = {}
        self._seq = 0

    def urlopen(self, req: urllib.request.Request, timeout: float = 15.0):
        method = req.get_method().upper()
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append({"method": method, "url": url, "body": body})

        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse(
                200,
                {"code": 0, "tenant_access_token": "t-fake-token", "expire": 7200},
            )

        if self.permission_denied:
            payload = {
                "code": 99991672,
                "msg": "Access denied. One of the following scopes is required: [task:task:write, task:task:read]",
                "error": {
                    "permission_violations": [
                        {"type": "action_scope_required", "subject": "task:task:write"}
                    ]
                },
            }
            raise urllib.error.HTTPError(
                url,
                400,
                "Bad Request",
                {},
                io.BytesIO(json.dumps(payload).encode("utf-8")),
            )

        if method == "POST" and "/task/v2/tasks" in url:
            self._seq += 1
            guid = f"task-guid-{self._seq}"
            task = {
                "guid": guid,
                "url": f"https://applink.feishu.cn/client/todo/detail?guid={guid}",
                **(body or {}),
            }
            self.tasks[guid] = task
            return _FakeHTTPResponse(200, {"code": 0, "data": {"task": task}})

        if method == "PATCH" and "/task/v2/tasks/" in url:
            guid = url.split("/task/v2/tasks/", 1)[1].split("?", 1)[0]
            if guid in self.deleted_guids or guid not in self.tasks:
                payload = {"code": 1470404, "msg": "task not found"}
                raise urllib.error.HTTPError(
                    url,
                    404,
                    "Not Found",
                    {},
                    io.BytesIO(json.dumps(payload).encode("utf-8")),
                )
            patch_task = (body or {}).get("task") or {}
            self.tasks[guid].update(patch_task)
            return _FakeHTTPResponse(200, {"code": 0, "data": {"task": self.tasks[guid]}})

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    def task_api_calls(self) -> list[dict]:
        return [c for c in self.calls if "/task/v2/tasks" in c["url"]]


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch):
    """隔离本地状态、禁用 sleep、设置测试凭据与 mock IM 发送。"""
    clear_token_cache()
    clear_permission_warning_cache()

    followup_dir = tmp_path / "followup"
    history_path = followup_dir / "alert_history.json"
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "rules.json").write_text(
        json.dumps(
            {
                "todo_config": {"todo_for_supervisor": False, "todo_for_store": True},
                "rules": FAKE_RULES,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(rule_engine, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(rule_engine, "FOLLOWUP_DIR", followup_dir)
    monkeypatch.setattr(rule_engine, "ALERT_HISTORY_PATH", history_path)
    monkeypatch.setattr(rule_engine, "load_rules_config", lambda: FAKE_RULES)
    monkeypatch.setattr(rule_engine, "_missing_manager_logged", set())

    monkeypatch.setattr(message_dispatcher, "FOLLOWUP_DIR", followup_dir)
    monkeypatch.setattr(message_dispatcher, "ALERT_HISTORY_PATH", history_path)
    monkeypatch.setattr(message_dispatcher, "NOTIFY_RULES_PATH", tmp_path / "heroclaw_notify_rules.json")
    if web_console._accident_notify_store is not None:
        monkeypatch.setattr(web_console._accident_notify_store, "path", tmp_path / "heroclaw_notify_rules.json")
    monkeypatch.setattr(message_dispatcher.time, "sleep", lambda _s: None)
    monkeypatch.setattr(scheduler, "_refresh_contacts_before_run", lambda: None)

    monkeypatch.setenv("APP_ID", "cli_test_app_1234")
    monkeypatch.setenv("APP_SECRET", "test_secret_5678")
    monkeypatch.delenv("FEISHU_TODO_ENABLED", raising=False)
    monkeypatch.delenv("ACCIDENT_REPORT_TODO_ENABLED", raising=False)
    monkeypatch.delenv("ACCIDENT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    im_cards: list[tuple[str, dict]] = []
    im_files: list[tuple[str, str]] = []
    monkeypatch.setattr(
        message_dispatcher,
        "send_card_message",
        lambda open_id, card: (im_cards.append((open_id, card)) or {"message_id": f"om_{len(im_cards)}"}),
    )
    monkeypatch.setattr(
        message_dispatcher,
        "send_file_message",
        lambda open_id, path: (im_files.append((open_id, path)) or {"message_id": f"of_{len(im_files)}"}),
    )
    monkeypatch.setattr(
        message_dispatcher,
        "resolve_phone_to_open_id",
        lambda phone: f"ou_phone_{phone[-4:]}",
    )

    return {
        "tmp_path": tmp_path,
        "config_dir": config_dir,
        "followup_dir": followup_dir,
        "history_path": history_path,
        "im_cards": im_cards,
        "im_files": im_files,
    }


def _stores_config(managers: list[dict] | None = None) -> dict:
    mgrs = managers if managers is not None else [
        {"name": "经理甲", "phone": "13800000001", "open_id": "ou_mgr_1"},
        {"name": "经理乙", "phone": "13800000002", "open_id": "ou_mgr_2"},
    ]
    return {
        "stores": {
            "D001": {
                "name": "武汉测试店",
                "region": "华中区",
                "service_manager": mgrs[0] if mgrs else {},
                "service_managers": mgrs,
                "supervisor": {"name": "督导甲", "phone": "13800000009", "open_id": "ou_sup_1"},
            }
        },
        "regions": {
            "华中": {
                "name": "华中区",
                "supervisor": {"name": "督导甲", "phone": "13800000009", "open_id": "ou_sup_1"},
            }
        },
        "national_recipients": {"全国甲": {"phone": "13900000001", "open_id": "ou_nat_1"}},
    }


def _repair_orders(snapshot_date: str, records: list[dict]) -> dict:
    return {
        "snapshot_date": snapshot_date,
        "snapshot_start": "2026-11-28",
        "total_records": len(records),
        "records": records,
    }


def _record(vin: str, days: int, *, completed: bool = False, stage: str = "钣金维修中") -> dict:
    return {
        "store_code": "D001",
        "store_name": "武汉测试店",
        "vin": vin,
        "vehicle_model": "猛士917",
        "entry_date": "2026-12-15",
        "days_in_shop": days,
        "region": "华中区",
        "current_stage": "质检完工" if completed else stage,
        "is_qc_completed": completed,
    }


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_rule1_lifecycle_create_escalate_update_and_resolve_autocomplete(env_setup, monkeypatch):
    """覆盖完整闭环：Day1 创建 -> Day2 升级(7d->10d->14d)原地更新无重复 -> 完工出厂自动完成 -> 次日幂等不重复完成。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    cfg = _stores_config()
    vin = "LDP91700012345678"

    # ── Day 1: 8 天超期（7天超期），2 名售后经理各创建 1 条 Todo ──
    res1 = rule_engine.evaluate_rules(_repair_orders("2026-12-23", [_record(vin, 8)]), cfg)
    assert len(res1["alerts"]) == 1
    assert res1["alerts"][0]["snapshot_date"] == "2026-12-23"

    d1 = message_dispatcher.dispatch_alerts(res1["alerts"], snapshot_date=res1["snapshot_date"])
    assert d1["total_sent"] == 2
    assert d1["todo_created"] == 2
    assert d1["todo_updated"] == 0
    assert d1["todo_completed"] == 0

    task_calls_d1 = server.task_api_calls()
    assert len(task_calls_d1) == 2
    assert all(c["method"] == "POST" for c in task_calls_d1)

    first_body = task_calls_d1[0]["body"]
    assert first_body["summary"] == "7天超期事故车：武汉测试店 12345678（已进店8天）"
    assert "首次提醒日：2026-12-23" in first_body["description"]
    assert "累计提醒次数：第1次" in first_body["description"]
    assert first_body["due"] == {"timestamp": parse_due_ms("2026-12-23"), "is_all_day": False}
    assert first_body["origin"]["platform_i18n_name"]["zh_cn"] == "事故车提醒"
    assert first_body["members"] == [{"id": "ou_mgr_1", "type": "user", "role": "assignee"}]
    assert first_body["client_token"] == make_client_token(
        "accident-vehicle-reminder", f"rule1:{vin}:ou_mgr_1", ["ou_mgr_1"]
    )

    hist1 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist1[vin]["alert_count"] == 1
    assert hist1[vin]["first_alert_date"] == "2026-12-23"
    assert hist1[vin]["task_guids"] == {"ou_mgr_1": "task-guid-1", "ou_mgr_2": "task-guid-2"}

    logs1 = _read_jsonl(env_setup["followup_dir"] / "followup_log.jsonl")
    assert [row["task_guid"] for row in logs1] == ["task-guid-1", "task-guid-2"]

    # ── Day 2: 升级为 11 天（10天超期），evaluate_rules 保留 task_guids，dispatch 原地 PATCH ──
    res2 = rule_engine.evaluate_rules(_repair_orders("2026-12-26", [_record(vin, 11)]), cfg)
    hist_mid = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist_mid[vin]["alert_count"] == 2
    assert hist_mid[vin]["task_guids"] == {"ou_mgr_1": "task-guid-1", "ou_mgr_2": "task-guid-2"}

    d2 = message_dispatcher.dispatch_alerts(res2["alerts"], snapshot_date=res2["snapshot_date"])
    assert d2["total_sent"] == 2
    assert d2["todo_created"] == 0
    assert d2["todo_updated"] == 2
    assert d2["todo_completed"] == 0

    task_calls_d2 = server.task_api_calls()[2:]
    assert len(task_calls_d2) == 2
    assert all(c["method"] == "PATCH" for c in task_calls_d2)
    assert "task-guid-1" in task_calls_d2[0]["url"]
    assert task_calls_d2[0]["body"]["task"]["summary"] == "10天超期事故车：武汉测试店 12345678（已进店11天）"
    assert "累计提醒次数：第2次" in task_calls_d2[0]["body"]["task"]["description"]
    assert "首次提醒日：2026-12-23" in task_calls_d2[0]["body"]["task"]["description"]

    # ── Day 3: 升级为 15 天（14天超期），若其中 1 条在飞书侧被删(404)，自动重建并更新 guid ──
    server.deleted_guids.add("task-guid-2")
    res3 = rule_engine.evaluate_rules(_repair_orders("2026-12-30", [_record(vin, 15)]), cfg)
    d3 = message_dispatcher.dispatch_alerts(res3["alerts"], snapshot_date=res3["snapshot_date"])
    assert d3["todo_updated"] == 1
    assert d3["todo_created"] == 1
    hist3 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist3[vin]["task_guids"]["ou_mgr_1"] == "task-guid-1"
    assert hist3[vin]["task_guids"]["ou_mgr_2"] == "task-guid-3"
    assert server.tasks["task-guid-1"]["summary"] == "14天超期事故车：武汉测试店 12345678（已进店15天）"

    # ── Day 4: 车辆完工质检，不再超期（alerts 为空），自动完成两条未闭环 Todo ──
    calls_before_d4 = len(server.task_api_calls())
    res4 = rule_engine.evaluate_rules(
        _repair_orders("2026-12-31", [_record(vin, 16, completed=True)]),
        cfg,
    )
    assert res4["alerts"] == []

    d4 = message_dispatcher.dispatch_alerts(res4["alerts"], snapshot_date=res4["snapshot_date"])
    assert d4["total_sent"] == 0
    assert d4["todo_completed"] == 2

    comp_calls = server.task_api_calls()[calls_before_d4:]
    assert len(comp_calls) == 2
    assert all(c["method"] == "PATCH" and c["body"]["update_fields"] == ["completed_at"] for c in comp_calls)

    hist4 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist4[vin]["task_guids"] == {}
    assert hist4[vin]["completed_task_guids"]["ou_mgr_1"]["task_guid"] == "task-guid-1"
    assert hist4[vin]["completed_task_guids"]["ou_mgr_2"]["task_guid"] == "task-guid-3"

    all_logs = _read_jsonl(env_setup["followup_dir"] / "followup_log.jsonl")
    completed_logs = [row for row in all_logs if row.get("action") == "todo_completed"]
    assert {row["task_guid"] for row in completed_logs} == {"task-guid-1", "task-guid-3"}

    # ── Day 5: 再次运行空告警，不重复调用 complete_todo ──
    calls_before_d5 = len(server.task_api_calls())
    d5 = message_dispatcher.dispatch_alerts([], snapshot_date="2027-01-01")
    assert d5["todo_completed"] == 0
    assert len(server.task_api_calls()) == calls_before_d5


def test_rule1_recipient_reassignment_completes_old_manager_todo(env_setup, monkeypatch):
    """仍在超期的 VIN 更换门店售后负责人后，为新负责人建 Todo 并关闭旧负责人的历史 Todo。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    vin = "LDP91700099887766"
    cfg_old = _stores_config([{"name": "旧经理", "phone": "13800000001", "open_id": "ou_old"}])
    res1 = rule_engine.evaluate_rules(_repair_orders("2026-12-23", [_record(vin, 8)]), cfg_old)
    d1 = message_dispatcher.dispatch_alerts(res1["alerts"])
    assert d1["todo_created"] == 1

    cfg_new = _stores_config([{"name": "新经理", "phone": "13800000002", "open_id": "ou_new"}])
    res2 = rule_engine.evaluate_rules(_repair_orders("2026-12-24", [_record(vin, 9)]), cfg_new)
    d2 = message_dispatcher.dispatch_alerts(res2["alerts"])
    assert d2["todo_created"] == 1
    assert d2["todo_completed"] == 1

    hist = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist[vin]["task_guids"] == {"ou_new": "task-guid-2"}
    assert hist[vin]["completed_task_guids"]["ou_old"]["task_guid"] == "task-guid-1"
    assert hist[vin]["completed_task_guids"]["ou_old"]["reason"] == "recipient_changed"


def test_rule1_permission_denied_99991672_graceful_nonblocking(env_setup, monkeypatch):
    """缺少 task:task:write (99991672) 时绝不抛异常、IM 卡片正常发完、短路后续重复 HTTP 调用。"""
    server = _FakeFeishuTaskServer(permission_denied=True)
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    cfg = _stores_config()
    # 预先写入一条已完工的历史 VIN，验证 99991672 时不会丢失待闭环 guid
    env_setup["followup_dir"].mkdir(parents=True, exist_ok=True)
    env_setup["history_path"].write_text(
        json.dumps(
            {
                "LDP917000OLD00001": {
                    "first_alert_date": "2026-12-10",
                    "alert_count": 3,
                    "task_guids": {"ou_mgr_1": "task-guid-old"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    res = rule_engine.evaluate_rules(
        _repair_orders("2026-12-28", [_record("LDP917000NEW00002", 9)]),
        cfg,
    )
    out = message_dispatcher.dispatch_alerts(res["alerts"])

    # 两名经理的 IM 卡片均正常发出
    assert out["total_sent"] == 2
    assert out["total_failed"] == 0
    assert len(env_setup["im_cards"]) == 2
    # Todo 降级为 permission_denied，且同轮内短路不再重复请求 Task API
    assert out["todo_permission_denied"] == 2
    assert out["todo_created"] == 0
    assert len(server.task_api_calls()) == 1

    # 历史未完成 guid 保留待权限开通后重试
    hist = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist["LDP917000OLD00001"]["task_guids"] == {"ou_mgr_1": "task-guid-old"}


def test_missing_mhero_auth_graceful_fallback(env_setup, monkeypatch):
    """即使运行环境未安装 mhero_auth，IM 卡片发送仍完全正常。"""
    monkeypatch.setattr(message_dispatcher, "_todo_client_from_env", None)
    cfg = _stores_config([{"name": "经理甲", "phone": "13800000001", "open_id": "ou_mgr_1"}])
    res = rule_engine.evaluate_rules(_repair_orders("2026-12-28", [_record("LDP917000NOAUTH1", 8)]), cfg)
    out = message_dispatcher.dispatch_alerts(res["alerts"])
    assert out["total_sent"] == 1
    assert out["todo_skipped"] == 1
    assert len(env_setup["im_cards"]) == 1


def test_dry_run_isolation_zero_calls_and_no_history_mutation(env_setup, monkeypatch):
    """--dry-run 下 0 次 IM/Todo 调用、不修改 alert_history.json。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    seed_history = {
        "LDP917000EXIST001": {
            "first_alert_date": "2026-12-20",
            "alert_count": 2,
            "task_guids": {"ou_mgr_1": "task-guid-keep"},
        }
    }
    env_setup["followup_dir"].mkdir(parents=True, exist_ok=True)
    env_setup["history_path"].write_text(json.dumps(seed_history, ensure_ascii=False), encoding="utf-8")

    # 1) 直接调用 dispatch_alerts(dry_run=True)
    cfg = _stores_config()
    res = rule_engine.evaluate_rules(
        _repair_orders("2026-12-28", [_record("LDP917000NEWDRY1", 10)]),
        cfg,
        persist_history=False,
    )
    out = message_dispatcher.dispatch_alerts(res["alerts"], dry_run=True)
    assert out["dry_run"] is True
    assert out["total_sent"] == 0
    assert out["todo_created"] == 0
    assert out["todo_completed"] == 0
    assert env_setup["im_cards"] == []
    assert server.calls == []
    assert json.loads(env_setup["history_path"].read_text(encoding="utf-8")) == seed_history

    # 2) 通过 reminder_pipeline.run_pipeline(..., dry_run=True)
    monkeypatch.setattr(reminder_pipeline, "MANIFEST_PATH", env_setup["tmp_path"] / "run_manifest.json")
    monkeypatch.setattr(reminder_pipeline, "load_stores_config", lambda: cfg)
    monkeypatch.setattr(
        reminder_pipeline,
        "_find_latest_snapshot",
        lambda: _repair_orders("2026-12-28", [_record("LDP917000NEWDRY2", 12)]),
    )
    reminder_pipeline.run_pipeline(skip_crawl=True, dry_run=True)

    assert env_setup["im_cards"] == []
    assert server.calls == []
    assert json.loads(env_setup["history_path"].read_text(encoding="utf-8")) == seed_history


def test_test_mode_isolation_preserves_prod_history_and_skips_todos(env_setup, monkeypatch):
    """--test / --test-phone 模式只给测试手机号发 IM，绝不改写生产 alert_history.json，也不自动完成生产 Todo。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    seed_history = {
        "LDP917000PROD0001": {
            "first_alert_date": "2026-12-20",
            "alert_count": 3,
            "task_guids": {"ou_mgr_1": "task-guid-prod-1"},
        }
    }
    env_setup["followup_dir"].mkdir(parents=True, exist_ok=True)
    env_setup["history_path"].write_text(json.dumps(seed_history, ensure_ascii=False), encoding="utf-8")

    cfg = _stores_config()
    snap = _repair_orders("2026-12-28", [_record("LDP917000NEW00009", 9)])

    monkeypatch.setattr(scheduler, "load_stores_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "_find_latest_snapshot", lambda: snap)
    monkeypatch.setattr(scheduler, "generate_all_store_reports", lambda _r: {})
    monkeypatch.setattr(scheduler, "generate_all_region_reports", lambda _r: {})
    monkeypatch.setattr(scheduler, "generate_national_report", lambda _r: "")

    scheduler.run_morning_alerts(skip_crawl=True, test_phone="13800009999")
    scheduler.run_evening_reports(skip_crawl=True, test_phone="13800009999")

    # 测试手机号收到了 IM 卡片，但 0 次 Task API 请求，且生产 alert_history 丝毫未动
    assert len(env_setup["im_cards"]) > 0
    assert all(oid == "ou_phone_9999" for oid, _ in env_setup["im_cards"])
    assert server.task_api_calls() == []
    assert json.loads(env_setup["history_path"].read_text(encoding="utf-8")) == seed_history


def test_rules_3_4_5_im_only_by_default_and_opt_in_via_env(env_setup, monkeypatch):
    """Rules 3/4/5 默认仅发 IM（不建 Todo）；即使开启 ACCIDENT_REPORT_TODO_ENABLED=1 也严格遵循 todo_config。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    cfg = _stores_config([{"name": "经理甲", "phone": "13800000001", "open_id": "ou_mgr_1"}])
    res = rule_engine.evaluate_rules(_repair_orders("2026-12-28", [_record("LDP917000RPT0001", 9)]), cfg)

    # 默认：0 次 Task API 调用
    message_dispatcher.dispatch_store_reports(res["store_reports"])
    message_dispatcher.dispatch_region_reports(res["region_reports"])
    message_dispatcher.dispatch_national_report(res["national_report"], "")
    assert server.task_api_calls() == []
    assert len(env_setup["im_cards"]) >= 3

    # 开启 ACCIDENT_REPORT_TODO_ENABLED=1 + 默认配置(督导关、门店开)：仅 Rule 3 门店建 Todo，Rule 4/5 督导不建 Todo
    monkeypatch.setenv("ACCIDENT_REPORT_TODO_ENABLED", "1")
    message_dispatcher.dispatch_store_reports(res["store_reports"])
    message_dispatcher.dispatch_region_reports(res["region_reports"])
    message_dispatcher.dispatch_national_report(res["national_report"], "")
    assert len(server.task_api_calls()) == 1
    assert server.task_api_calls()[0]["body"]["members"] == [{"id": "ou_mgr_1", "type": "user", "role": "assignee"}]

    # 显式开启 todo_for_supervisor=True 后，Rule 4/5 才为督导建日报 Todo
    calls_before_sup = len(server.task_api_calls())
    both_on = {"todo_for_supervisor": True, "todo_for_store": True}
    message_dispatcher.dispatch_region_reports(res["region_reports"], todo_config=both_on)
    message_dispatcher.dispatch_national_report(res["national_report"], "", todo_config=both_on)
    assert len(server.task_api_calls()) > calls_before_sup

    # test_mode=True 下即使开了 env 与 both_on 也不建 Todo
    calls_before_test = len(server.task_api_calls())
    message_dispatcher.dispatch_store_reports(res["store_reports"], skip_filter=True, test_mode=True, todo_config=both_on)
    message_dispatcher.dispatch_region_reports(res["region_reports"], skip_filter=True, test_mode=True, todo_config=both_on)
    message_dispatcher.dispatch_national_report(res["national_report"], "", test_mode=True, todo_config=both_on)
    assert len(server.task_api_calls()) == calls_before_test


def test_scheduler_morning_empty_alerts_still_autocompletes_resolved_vins(env_setup, monkeypatch):
    """正式 10:00 调度中即使当日已无任何超期告警，仍会自动完成昨日已完工 VIN 的遗留 Todo。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    server.tasks["task-guid-prev"] = {"guid": "task-guid-prev", "summary": "旧超期"}
    env_setup["followup_dir"].mkdir(parents=True, exist_ok=True)
    env_setup["history_path"].write_text(
        json.dumps(
            {
                "LDP917000DONE0001": {
                    "first_alert_date": "2026-12-20",
                    "alert_count": 2,
                    "task_guids": {"ou_mgr_1": "task-guid-prev"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg = _stores_config()
    snap = _repair_orders("2026-12-28", [_record("LDP917000DONE0001", 10, completed=True)])
    monkeypatch.setattr(scheduler, "load_stores_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "_find_latest_snapshot", lambda: snap)
    monkeypatch.setattr(scheduler, "generate_all_store_reports", lambda _r: {})
    monkeypatch.setattr(scheduler, "generate_all_region_reports", lambda _r: {})

    scheduler.run_morning_alerts(skip_crawl=True, test_phone=None)

    comp_calls = [c for c in server.task_api_calls() if c["method"] == "PATCH" and "task-guid-prev" in c["url"]]
    assert len(comp_calls) == 1
    assert comp_calls[0]["body"]["update_fields"] == ["completed_at"]

    hist = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist["LDP917000DONE0001"]["task_guids"] == {}
    assert hist["LDP917000DONE0001"]["completed_task_guids"]["ou_mgr_1"]["task_guid"] == "task-guid-prev"


def test_contacts_cutover_rejects_silent_legacy_bitable_fallback(tmp_path, monkeypatch):
    """未配置猛士联络人时禁止静默回退旧多维表格；显式 legacy_bitable=True 才允许调用旧表。"""
    monkeypatch.delenv("MHERO_CONTACTS_URL", raising=False)
    monkeypatch.delenv("MHERO_CONTACTS_EXPORT_PATH", raising=False)
    monkeypatch.setattr(bitable_sync, "LIST_XLSX_PATH", tmp_path / "list.xlsx")
    monkeypatch.setattr(bitable_sync, "SYNC_STATE_PATH", tmp_path / "sync-state.json")

    called = {"legacy": 0}

    def _fake_legacy():
        called["legacy"] += 1
        return [{
            "序号": 1,
            "店代码": "D001",
            "店名称": "旧表测试店",
            "区域": "华中区",
            "督导": {"name": "督导甲", "id": "ou_sup_legacy"},
            "督导手机号": "13800000000",
            "门店售后业务负责人 1": {"name": "经理甲", "id": "ou_m1"},
            "售后业务负责人手机号 1": "13800000001",
        }]

    monkeypatch.setattr(bitable_sync, "fetch_bitable_records", _fake_legacy)

    with pytest.raises(RuntimeError, match="猛士联络人"):
        bitable_sync.sync_contacts_from_bitable(backup=False)
    assert called["legacy"] == 0

    # 显式传入 legacy_bitable=True 才回退旧多维表格
    res = bitable_sync.sync_contacts_from_bitable(backup=False, legacy_bitable=True)
    assert res["source"] == "bitable"
    assert res["store_count"] == 1
    assert called["legacy"] == 1


def test_scheduler_python_bin_falls_back_to_sys_executable(tmp_path, monkeypatch):
    """在 dfms 等无 .venv 目录下，_resolve_python_bin() 自动回退到 sys.executable。"""
    monkeypatch.setattr(scheduler, "VENV_DIR", tmp_path / "nonexistent-venv")
    assert scheduler._resolve_python_bin() == Path(sys.executable)


def test_rule1_todo_config_default_store_only_and_toggle_reconciliation(env_setup, monkeypatch):
    """验证默认仅门店建 Todo（0 督导 Todo），以及动态开关两个选项时的创建与自动闭环。"""
    server = _FakeFeishuTaskServer()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)

    # rules.json 缺失 todo_config 时也必须默认 supervisor=False, store=True
    (env_setup["config_dir"] / "rules.json").write_text(
        json.dumps({"rules": FAKE_RULES}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert rule_engine.load_todo_config() == {"todo_for_supervisor": False, "todo_for_store": True}

    cfg = _stores_config()
    vin = "LDP917000CFG00001"
    res1 = rule_engine.evaluate_rules(_repair_orders("2026-12-28", [_record(vin, 8)]), cfg)
    assert res1["alerts"][0]["supervisor_targets"][0]["open_id"] == "ou_sup_1"

    # 1) 默认配置：只为 2 名门店经理建 Todo，不为督导 ou_sup_1 建 Todo
    d1 = message_dispatcher.dispatch_alerts(res1["alerts"])
    assert d1["total_sent"] == 2
    assert d1["todo_created"] == 2
    assert d1["todo_config"] == {"todo_for_supervisor": False, "todo_for_store": True}
    hist1 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert set(hist1[vin]["task_guids"].keys()) == {"ou_mgr_1", "ou_mgr_2"}
    assert "ou_sup_1" not in hist1[vin]["task_guids"]

    # 2) 开启 todo_for_supervisor=True：新增督导 Todo，原门店 Todo 原地更新
    rule_engine.save_todo_config({"todo_for_supervisor": True, "todo_for_store": True})
    res2 = rule_engine.evaluate_rules(_repair_orders("2026-12-29", [_record(vin, 9)]), cfg)
    d2 = message_dispatcher.dispatch_alerts(res2["alerts"])
    assert d2["todo_updated"] == 2
    assert d2["todo_created"] == 1
    assert d2["todo_completed"] == 0
    hist2 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert set(hist2[vin]["task_guids"].keys()) == {"ou_mgr_1", "ou_mgr_2", "ou_sup_1"}
    sup_guid = hist2[vin]["task_guids"]["ou_sup_1"]
    assert "督导跟进" in server.tasks[sup_guid]["summary"]

    # 3) 关闭 todo_for_supervisor=False：自动完成督导 Todo，保留门店 Todo
    rule_engine.save_todo_config({"todo_for_supervisor": False, "todo_for_store": True})
    res3 = rule_engine.evaluate_rules(_repair_orders("2026-12-30", [_record(vin, 10)]), cfg)
    d3 = message_dispatcher.dispatch_alerts(res3["alerts"])
    assert d3["todo_updated"] == 2
    assert d3["todo_completed"] == 1
    hist3 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert set(hist3[vin]["task_guids"].keys()) == {"ou_mgr_1", "ou_mgr_2"}
    assert hist3[vin]["completed_task_guids"]["ou_sup_1"]["task_guid"] == sup_guid
    assert hist3[vin]["completed_task_guids"]["ou_sup_1"]["reason"] == "todo_config_disabled"

    # 4) 再关闭 todo_for_store=False：IM 卡片照常发完，2 条门店 Todo 自动完成
    im_before = len(env_setup["im_cards"])
    rule_engine.save_todo_config({"todo_for_supervisor": False, "todo_for_store": False})
    res4 = rule_engine.evaluate_rules(_repair_orders("2026-12-31", [_record(vin, 11)]), cfg)
    d4 = message_dispatcher.dispatch_alerts(res4["alerts"])
    assert d4["total_sent"] == 2
    assert len(env_setup["im_cards"]) == im_before + 2
    assert d4["todo_created"] == 0
    assert d4["todo_updated"] == 0
    assert d4["todo_completed"] == 2
    hist4 = json.loads(env_setup["history_path"].read_text(encoding="utf-8"))
    assert hist4[vin]["task_guids"] == {}


def test_web_todo_settings_healthz_internal_scheduler_and_mhero_auth_rbac(env_setup, monkeypatch):
    """验证 /healthz、/rules 与 /api/todo-settings 读写持久化、单调度开关与真实 mhero_auth RBAC。"""
    monkeypatch.setattr(web_console, "CONFIG_DIR", env_setup["config_dir"])
    monkeypatch.setattr(web_console, "ACCIDENT_SCHEDULER_FLAG", env_setup["tmp_path"] / "sched.json")
    monkeypatch.setattr(web_console, "load_stores_config", lambda: _stores_config())

    # 1) ACCIDENT_DISABLE_INTERNAL_SCHEDULER=1 时写 flag 但不启动后台线程
    monkeypatch.setenv("ACCIDENT_DISABLE_INTERNAL_SCHEDULER", "1")
    web_console.scheduler_state["mode"] = "idle"
    web_console.scheduler_state["scheduler_thread"] = None
    assert web_console._start_accident_scheduler(skip_crawl=True) is True
    assert web_console.scheduler_state["mode"] == "scheduled"
    assert web_console.scheduler_state["scheduler_thread"] is None
    assert web_console._accident_scheduler_flag() == {"enabled": True, "skip_crawl": True}

    # 2) 使用真实 mhero_auth (mode=on) 与 service_tokens 验证 readonly_admin(只读 200 / 写 403) / user(配置与明细 403) / admin(可写) / 匿名(/healthz 200)
    ro_tok = "tok_accident_readonly_admin_123456"
    user_tok = "tok_accident_readonly_user_123456"
    admin_tok = "tok_accident_admin_writer_987654"
    monkeypatch.setenv("MHERO_AUTH_ACCIDENT", "on")
    monkeypatch.setenv("MHERO_AUTH_ISSUER", "https://sso.example.test")
    monkeypatch.setenv("MHERO_AUTH_CLIENT_ID", "cid-test")
    monkeypatch.setenv("MHERO_AUTH_CLIENT_SECRET", "csec-test")
    monkeypatch.setenv("MHERO_AUTH_ACCIDENT_BASE_URL", "https://sso-after-sales.m-hero.com/accident")
    monkeypatch.setenv("MHERO_AUTH_ACCIDENT_SESSION_SECRET", "session-secret-0123456789abcdef0123456789")
    monkeypatch.setenv(
        "MHERO_AUTH_ACCIDENT_SERVICE_TOKENS",
        f"ro-adm:readonly_admin:{ro_tok},ro-user:user:{user_tok},adm-user:admin:{admin_tok}",
    )

    old_auth = web_console.app.extensions.get("mhero_auth")
    # _mhero_auth_gate 闭包捕获了初始 auth；构建独立 Flask 测试壳复用真实 _init_auth
    from flask import Flask

    test_app = Flask(
        __name__,
        template_folder=web_console.app.template_folder,
        static_folder=web_console.app.static_folder,
    )
    test_app.jinja_env.filters.update(web_console.app.jinja_env.filters)
    test_app.jinja_env.globals.update(web_console.app.jinja_env.globals)
    test_app.context_processor(web_console._inject_global_template_vars)
    monkeypatch.setattr(web_console, "app", test_app)
    web_console._init_auth(test_app)
    test_app.before_request(web_console._enforce_role_guards)
    test_app.add_url_rule("/healthz", "healthz", web_console.healthz)
    test_app.add_url_rule("/rules", "rules_page", web_console.rules_page)
    test_app.add_url_rule("/rules/edit/<int:rule_id>", "rules_edit", web_console.rules_edit, methods=["GET", "POST"])
    test_app.add_url_rule("/rules/todo-settings", "rules_todo_settings", web_console.rules_todo_settings, methods=["POST"])
    test_app.add_url_rule("/api/todo-settings", "api_todo_settings", web_console.api_todo_settings, methods=["GET", "POST"])
    test_app.add_url_rule("/api/accident/thresholds", "api_accident_thresholds", web_console.api_accident_thresholds, methods=["GET", "POST"])
    test_app.add_url_rule("/api/contacts/national", "api_contacts_national", web_console.api_contacts_national, methods=["GET", "POST"])
    test_app.add_url_rule("/api/contacts/national/delete", "api_contacts_national_delete", web_console.api_contacts_national_delete, methods=["POST"])
    if web_console._accident_notify_store is not None:
        from flask import render_template as _rt
        from mhero_auth.notify_ui import register_flask_notify_routes as _reg_notify

        _reg_notify(
            test_app,
            web_console._accident_notify_store,
            render_page=lambda panel_html: _rt(
                "notifications.html",
                panel_html=panel_html,
                extra_top_html="",
                extra_top_embedded=True,
            ),
            can_edit_fn=web_console._is_admin_request,
            actor_fn=web_console._current_notify_actor,
            extra_top_html_fn=web_console._render_accident_thresholds_card,
        )

    with test_app.test_client() as client:
        # 未登录：/healthz 公开 200；/api/todo-settings 401；/rules 302
        r_hz = client.get("/healthz")
        assert r_hz.status_code == 200
        hz = r_hz.get_json()
        assert hz["ok"] is True
        assert hz["service"] == "accident-vehicle-reminder"
        assert hz["store_count"] == 1
        assert hz["todo_config"] == {"todo_for_supervisor": False, "todo_for_store": True}
        assert hz["scheduler_enabled"] is True
        assert hz["internal_scheduler_disabled"] is True

        assert client.get("/api/todo-settings").status_code == 401
        assert client.get("/rules").status_code == 302

        # readonly_admin 角色：可读 /notifications、/api/todo-settings、/api/accident/thresholds；/rules 302 跳转至 /notifications；所有写接口 403
        ro_hdr = {"Authorization": f"Bearer {ro_tok}"}
        r_ro_get = client.get("/api/todo-settings", headers=ro_hdr)
        assert r_ro_get.status_code == 200
        assert r_ro_get.get_json() == {"ok": True, "todo_for_supervisor": False, "todo_for_store": True}

        r_ro_rules = client.get("/rules", headers=ro_hdr)
        assert r_ro_rules.status_code == 302
        assert "/notifications" in (r_ro_rules.headers.get("Location") or "")

        r_ro_notif = client.get("/notifications", headers=ro_hdr)
        assert r_ro_notif.status_code == 200
        html_ro = r_ro_notif.get_data(as_text=True)
        assert 'id="acc-th-meta">只读<' in html_ro
        assert 'id="acc-th-save"' not in html_ro

        for hdr in (ro_hdr, {"Authorization": f"Bearer {user_tok}"}):
            assert client.post("/api/todo-settings", json={"todo_for_supervisor": True}, headers=hdr).status_code == 403
            assert client.post("/rules/todo-settings", data={"todo_for_supervisor": "1"}, headers=hdr).status_code == 403
            assert client.post("/rules/edit/1", data={"name": "hack"}, headers=hdr).status_code == 403
            assert client.post("/api/accident/thresholds", json={"thresholds": [5, 9, 13]}, headers=hdr).status_code == 403
            assert client.post("/api/contacts/national", json={"name": "x", "open_id": "ou_1"}, headers=hdr).status_code == 403
            assert client.post("/api/contacts/national/delete", json={"key": "x"}, headers=hdr).status_code == 403
            assert client.post("/api/notifications/rules", json={"id": "accident_overdue_alert", "name": "x"}, headers=hdr).status_code == 403

        # user 角色：禁止访问 /rules、/notifications、/api/todo-settings、/api/accident/thresholds（均 403）
        u_hdr = {"Authorization": f"Bearer {user_tok}"}
        assert client.get("/rules", headers=u_hdr).status_code == 403
        assert client.get("/notifications", headers=u_hdr).status_code == 403
        assert client.get("/api/todo-settings", headers=u_hdr).status_code == 403
        assert client.get("/api/accident/thresholds", headers=u_hdr).status_code == 403

        # admin 角色：可写 /api/todo-settings、/rules/todo-settings 与 /api/accident/thresholds，且双向同步
        a_hdr = {"Authorization": f"Bearer {admin_tok}"}
        r_a_api = client.post(
            "/api/todo-settings",
            json={"todo_for_supervisor": True, "todo_for_store": False},
            headers=a_hdr,
        )
        assert r_a_api.status_code == 200
        assert r_a_api.get_json() == {"ok": True, "todo_for_supervisor": True, "todo_for_store": False}
        assert rule_engine.load_todo_config() == {"todo_for_supervisor": True, "todo_for_store": False}
        if web_console._accident_notify_store is not None:
            assert web_console._accident_notify_store.derive_todo_flags("overdue_days") == {
                "todo_for_supervisor": True,
                "todo_for_store": False,
            }

        # 表单提交（恢复为督导关、门店开），303 跳转至 /notifications
        r_a_form = client.post(
            "/rules/todo-settings",
            data={"todo_for_store": "1"},
            headers=a_hdr,
        )
        assert r_a_form.status_code == 303
        assert "/notifications?todo_saved=1" in (r_a_form.headers.get("Location") or "")
        assert rule_engine.load_todo_config() == {"todo_for_supervisor": False, "todo_for_store": True}

        # admin 修改三级超期阈值 -> config/rules.json 与 NotifyConfigStore 同步更新
        r_th = client.post("/api/accident/thresholds", json={"thresholds": [6, 11, 15]}, headers=a_hdr)
        assert r_th.status_code == 200
        assert r_th.get_json()["thresholds"] == [6, 11, 15]

        # 原有 rules 未被破坏
        saved_raw = json.loads((env_setup["config_dir"] / "rules.json").read_text(encoding="utf-8"))
        assert len(saved_raw["rules"]) == 1
        assert saved_raw["todo_config"] == {"todo_for_supervisor": False, "todo_for_store": True}
        assert [lv["threshold"] for lv in saved_raw["rules"][0]["levels"]] == [6, 11, 15]

    if old_auth is not None:
        web_console.app.extensions["mhero_auth"] = old_auth
