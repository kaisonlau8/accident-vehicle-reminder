"""Web 控制台 — 事故车提醒系统管理界面（端口 9000）。

从 DMS 数据同步控制台读取事故维修工单数据，提供仪表盘、模式切换、规则管理、手动触发、数据/报表/联系人查看。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dms_client import get_hub_status  # noqa: E402
from import_excel import import_excel  # noqa: E402
from message_dispatcher import (  # noqa: E402
    dispatch_alerts,
    dispatch_national_report,
    dispatch_region_reports,
    dispatch_store_reports,
)
from report_generator import (  # noqa: E402
    generate_all_region_reports,
    generate_all_store_reports,
    generate_national_report,
)
from rule_engine import (  # noqa: E402
    evaluate_rules,
    load_rules_config,
    load_stores_config,
    load_todo_config,
    save_todo_config,
)
from time_utils import beijing_now, beijing_strftime  # noqa: E402

_DEFAULT_TEST_PHONE = os.getenv("ADMIN_MOBILE", "").replace("+86-", "").replace("+86", "")

PLUGIN_ROOT = SCRIPT_DIR.parent
CONFIG_DIR = PLUGIN_ROOT / "config"
DATA_DIR = PLUGIN_ROOT / "data"
FOLLOWUP_DIR = DATA_DIR / "followup"
REPAIR_ORDERS_DIR = DATA_DIR / "repair_orders"
REPORTS_DIR = DATA_DIR / "reports"
OUTPUT_DIR = PLUGIN_ROOT / "output"


def _resolve_runtime_dir() -> Path:
    explicit = (os.getenv("ACCIDENT_RUNTIME_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    shared = (os.getenv("DFMC_DMS_SESSION_HOME") or "").strip()
    if shared:
        return (Path(shared).expanduser() / ".runtime").resolve()
    return (PLUGIN_ROOT / ".runtime").resolve()


RUNTIME_DIR = _resolve_runtime_dir()
LIST_XLSX = PLUGIN_ROOT / "list.xlsx"
ALERT_HISTORY_PATH = FOLLOWUP_DIR / "alert_history.json"

app = Flask(
    __name__,
    template_folder=str(PLUGIN_ROOT / "templates"),
    static_folder=str(PLUGIN_ROOT / "static"),
)


def _internal_scheduler_disabled() -> bool:
    """ACCIDENT_DISABLE_INTERNAL_SCHEDULER=1 时由外部 cron.py 统一调度，避免双发。"""
    return (os.getenv("ACCIDENT_DISABLE_INTERNAL_SCHEDULER") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _init_auth(target_app: Flask, auth_overrides: dict | None = None):
    """接入 mhero_auth SSO；当 MHERO_AUTH_ACCIDENT=on|audit 且无法导入时强制拒绝启动。"""
    mode = (
        os.environ.get("MHERO_AUTH_ACCIDENT")
        or os.environ.get("MHERO_AUTH")
        or "off"
    ).strip().lower()
    if mode not in ("on", "audit", "off"):
        raise RuntimeError(f"MHERO_AUTH_ACCIDENT 模式非法：{mode!r}（仅支持 on|audit|off）")

    overrides = {
        "default_mode": "off",
        "read_role": "user",
        "write_role": "admin",
        "user_get_paths": ["/*"],
        "public_get_paths": ["/healthz", "/static/*", "/ds/*", "/favicon.ico"],
        "userbar": True,
    }
    if auth_overrides:
        overrides.update(auth_overrides)
        if "mode" in auth_overrides:
            mode = str(auth_overrides["mode"]).lower()

    try:
        from mhero_auth.flask_adapter import init_app as mhero_init_app
    except ImportError:
        if mode != "off":
            raise RuntimeError(
                f"MHERO_AUTH_ACCIDENT={mode} 但未能导入 mhero_auth，拒绝在未鉴权状态下启动"
            )
        return None

    return mhero_init_app(target_app, "accident", **overrides)


def _is_admin_request() -> bool:
    sess = getattr(g, "mhero_session", None)
    if sess is None:
        auth = app.extensions.get("mhero_auth")
        if auth is not None and auth.effective_mode() == "on":
            return False
        return True
    return str(getattr(sess, "role", "") or "").strip().lower() == "admin"


def _require_admin_guard(*, as_json: bool = False):
    if _is_admin_request():
        return None
    if as_json:
        return jsonify({"ok": False, "error": "forbidden", "message": "仅管理员可修改配置"}), 403
    abort(403)


_init_auth(app)

sys.path.insert(0, str(PLUGIN_ROOT / "static"))
from ds.linebreak import ds_wbr_filename, nobreak_tail  # noqa: E402

app.jinja_env.filters["nobreak_tail"] = nobreak_tail
app.jinja_env.filters["ds_wbr_filename"] = ds_wbr_filename


@app.before_request
def _block_static_python():
    path = request.path.lower()
    if path.startswith("/static/") and (
        path.endswith(".py") or path.endswith(".pyc") or "/__pycache__/" in path
    ):
        abort(404)


_DS_DIR = PLUGIN_ROOT / "static" / "ds"
_ds_cache: dict[str, str] = {}


def _ds_asset(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (_DS_DIR / name).read_text(encoding="utf-8")
    return _ds_cache[name]


for _key, _file in (("ds_css", "antd-lite.css"), ("ds_cards", "cards.js"), ("ds_sprite", "sprite.svg")):
    app.jinja_env.globals[_key] = lambda name=_file: _ds_asset(name)


@app.context_processor
def _inject_global_template_vars():
    return {"mode": scheduler_state.get("mode", "idle")}


# ── 全局状态 ──────────────────────────────────────────────
task_status = {
    "running": False,
    "task": "",
    "started_at": "",
    "log_lines": [],
    "result": None,
}

scheduler_state = {
    "mode": "idle",
    "started_at": None,
    "scheduler_thread": None,
    "scheduler_stop": False,
    "next_fire": "",
    "skip_crawl": False,
}

contacts_sync_state = {
    "thread": None,
    "stop": False,
    "fired_date": "",
    "last_export_sig": None,
    "last_synced_ts": 0.0,
}


def _sanitize_ui_text(raw: str) -> str:
    if not raw:
        return ""
    text = str(raw)
    for src, dst in (
        ("Playwright", "浏览器"),
        ("playwright", "浏览器"),
        ("Chromium", "内置浏览器"),
        ("chromium", "内置浏览器"),
        ("SQLite", "数据存储"),
        ("sqlite3", "数据存储"),
        ("JSON", "结构化数据"),
        (".json", ""),
        ("爬虫", "同步程序"),
        ("爬取", "同步"),
        ("数据中台", "数据服务"),
        ("CDP", "会话"),
    ):
        text = text.replace(src, dst)
    return text


class _LogCapture:
    def __init__(self, original):
        self.original = original
        self.lines = []

    def write(self, text):
        self.lines.append(_sanitize_ui_text(text))
        task_status["log_lines"] = self.lines[-200:]
        self.original.write(text)

    def flush(self):
        self.original.flush()


def _run_in_thread(target, name, args=(), kwargs=None):
    if task_status["running"]:
        return False

    kwargs = kwargs or {}
    task_status["running"] = True
    task_status["task"] = name
    task_status["started_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
    task_status["log_lines"] = []
    task_status["result"] = None

    def wrapper():
        old_stdout = sys.stdout
        sys.stdout = _LogCapture(old_stdout)
        try:
            result = target(*args, **kwargs)
            task_status["result"] = result
        except Exception as exc:
            clean = _sanitize_ui_text(str(exc))
            task_status["result"] = {"error": clean}
            print(f"[ERROR] {clean}")
        finally:
            sys.stdout = old_stdout
            task_status["running"] = False

    t = threading.Thread(target=wrapper, daemon=True)
    t.start()
    return True


# ── 数据读取工具 ──────────────────────────────────────────
def _find_latest_snapshot() -> dict | None:
    if not REPAIR_ORDERS_DIR.exists():
        return None
    files = sorted(REPAIR_ORDERS_DIR.glob("repair_orders_*.json"), reverse=True)
    if not files:
        return None
    with open(files[0], "r", encoding="utf-8") as f:
        data = json.load(f)
    data["_file"] = files[0].name
    return data


def _load_alert_history() -> dict:
    path = FOLLOWUP_DIR / "alert_history.json"
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _load_recent_logs(n=20) -> list[dict]:
    path = FOLLOWUP_DIR / "followup_log.jsonl"
    if not path.exists():
        return []
    lines = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            lines.append(line.strip())
    recent = lines[-n:] if len(lines) >= n else lines
    return [json.loads(l) for l in recent if l]


def _list_reports() -> list[dict]:
    if not REPORTS_DIR.exists():
        return []
    reports = []
    for f in REPORTS_DIR.iterdir():
        if f.suffix == ".xlsx":
            reports.append(
                {
                    "name": f.name,
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "modified": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
    reports.sort(key=lambda x: x["modified"], reverse=True)
    return reports


def _load_stores_json() -> dict:
    path = CONFIG_DIR / "stores.json"
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    return {"version": "template", "stores": {}, "regions": {}, "national_recipients": {}}


def _save_stores_json(data: dict) -> None:
    path = CONFIG_DIR / "stores.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _contacts_export_sig():
    export_file = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    if not export_file:
        return None
    try:
        fp = Path(export_file).expanduser()
        st = fp.stat()
        if not fp.is_file():
            return None
        return (str(fp), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _contacts_auto_sync_interval() -> int:
    raw = (os.getenv("CONTACTS_AUTO_SYNC_INTERVAL_SECONDS") or "").strip()
    try:
        val = int(raw) if raw else 1800
    except ValueError:
        val = 1800
    return max(60, val)


def _auto_sync_contacts_once(*, force: bool = False) -> bool:
    """后台静默同步门店联系人到 list.xlsx；共享导出文件未变化时跳过冗余写入。"""
    url = os.getenv("MHERO_CONTACTS_URL", "").strip()
    export_file = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    if not (url or export_file):
        return False

    sig = _contacts_export_sig()
    if not force and sig is not None and contacts_sync_state.get("last_export_sig") == sig:
        return False

    from bitable_sync import sync_contacts_from_contacts

    sync_contacts_from_contacts(backup=False)
    contacts_sync_state["last_export_sig"] = sig
    contacts_sync_state["last_synced_ts"] = time.time()
    contacts_sync_state["fired_date"] = beijing_now().strftime("%Y-%m-%d")
    return True


def _contacts_sync_loop() -> None:
    interval = _contacts_auto_sync_interval()
    while not contacts_sync_state["stop"]:
        now_ts = time.time()
        sig = _contacts_export_sig()
        sig_changed = sig is not None and contacts_sync_state.get("last_export_sig") != sig
        due_by_interval = (now_ts - float(contacts_sync_state.get("last_synced_ts") or 0.0)) >= interval
        if sig_changed or due_by_interval:
            try:
                _auto_sync_contacts_once(force=False)
            except Exception as exc:
                print(f"[ERROR] 后台静默同步联系人异常: {exc}")
                contacts_sync_state["last_synced_ts"] = time.time()
        time.sleep(30)


def _start_contacts_sync_watchdog() -> None:
    if not (
        os.getenv("MHERO_CONTACTS_URL", "").strip()
        or os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    ):
        return
    thread = contacts_sync_state.get("thread")
    if thread and thread.is_alive():
        return
    contacts_sync_state["stop"] = False
    thread = threading.Thread(target=_contacts_sync_loop, daemon=True)
    contacts_sync_state["thread"] = thread
    thread.start()


def _format_rule_recipients(rule: dict, stores_config: dict) -> str:
    role_labels = {
        "remind_all": "门店售后负责人",
        "store_service_manager": "门店售后负责人",
        "supervisor": "区域督导",
        "national": "全国收件人",
    }
    national = stores_config.get("national_recipients", {})
    national_names = (
        [str(name).strip() for name in national.keys() if str(name).strip()]
        if isinstance(national, dict)
        else []
    )

    display = []
    include_national = rule.get("scope") in {"region", "national"} or rule.get("id") in {4, 5}
    for role in rule.get("recipients", []):
        if role == "national":
            include_national = True
            continue
        if role in role_labels:
            display.append(role_labels[role])
        else:
            include_national = True

    if include_national and national_names:
        display.append(f"全国收件人（{'、'.join(national_names)}）")
    elif include_national:
        display.append("全国收件人")

    return "，".join(display) if display else "—"


# ── 页面路由 ──────────────────────────────────────────────
@app.route("/")
def dashboard():
    snapshot = _find_latest_snapshot()
    alert_history = _load_alert_history()
    recent_logs = _load_recent_logs(10)
    hub_info = get_hub_status()

    snap_info = {}
    if snapshot:
        records = snapshot.get("records", [])
        accident = [r for r in records if not r.get("is_qc_completed")]
        snap_info = {
            "date": snapshot.get("snapshot_date", ""),
            "total_records": snapshot.get("total_records", len(records)),
            "accident_records": snapshot.get("accident_records", len(accident)),
            "regions": len(snapshot.get("regions", set(r.get("region", "") for r in records))),
            "stores": len(snapshot.get("stores", set(r.get("store_code", "") for r in records))),
        }

    history_info = {
        "vin_count": len(alert_history),
        "total_alerts": sum(v.get("alert_count", 0) for v in alert_history.values()),
    }

    mode = scheduler_state["mode"]
    skip_crawl = bool(scheduler_state.get("skip_crawl", False))

    return render_template(
        "dashboard.html",
        hub_info=hub_info,
        snap_info=snap_info,
        history_info=history_info,
        recent_logs=recent_logs,
        mode=mode,
        skip_crawl=skip_crawl,
        task_status=task_status,
    )


@app.route("/mode", methods=["GET", "POST"])
def mode_page():
    if request.method == "POST":
        action = request.form.get("action")

        if action == "test":
            test_phone = request.form.get("test_phone", _DEFAULT_TEST_PHONE)
            skip_crawl = request.form.get("skip_crawl") == "on"
            success = _run_in_thread(
                _run_test_mode,
                "测试模式",
                kwargs={"test_phone": test_phone, "skip_crawl": skip_crawl},
            )
            if success:
                scheduler_state["mode"] = "test"
            return redirect(url_for("dashboard"))

        if action == "morning":
            skip_crawl = request.form.get("skip_crawl") == "on"
            _run_in_thread(_run_morning, "10:00任务（正式）", kwargs={"skip_crawl": skip_crawl})
            return redirect(url_for("dashboard"))

        if action == "evening":
            skip_crawl = request.form.get("skip_crawl") == "on"
            _run_in_thread(_run_evening, "17:00报表（正式）", kwargs={"skip_crawl": skip_crawl})
            return redirect(url_for("dashboard"))

        if action == "scheduled":
            skip_crawl = request.form.get("skip_crawl") == "on"
            if scheduler_state["mode"] == "scheduled":
                _stop_scheduler()
            _start_accident_scheduler(skip_crawl=skip_crawl)
            return redirect(url_for("dashboard"))

        if action == "stop":
            if scheduler_state["mode"] == "scheduled":
                _stop_scheduler()
            else:
                scheduler_state["mode"] = "idle"
                scheduler_state["skip_crawl"] = False
            _set_accident_scheduler_enabled(False, skip_crawl=False)
            return redirect(url_for("dashboard"))

    return render_template(
        "mode.html",
        mode=scheduler_state["mode"],
        skip_crawl=scheduler_state.get("skip_crawl", False),
    )


@app.route("/healthz")
def healthz():
    stores_config = load_stores_config()
    todo_config = load_todo_config()
    sched_flag = _accident_scheduler_flag()
    return jsonify(
        {
            "ok": True,
            "service": "accident-vehicle-reminder",
            "store_count": len(stores_config.get("stores", {})),
            "region_count": len(stores_config.get("regions", {})),
            "todo_config": todo_config,
            "scheduler_enabled": bool(
                sched_flag.get("enabled") or scheduler_state.get("mode") == "scheduled"
            ),
            "internal_scheduler_disabled": _internal_scheduler_disabled(),
        }
    )


@app.route("/rules")
def rules_page():
    rules = load_rules_config()
    stores_config = load_stores_config()
    trigger_labels = {"daily": "每日"}
    msg_type_labels = {
        "card+file": "飞书卡片 + 报表附件",
        "card": "飞书卡片",
        "file": "报表附件",
    }
    condition_labels = {"current_stage == '已作废'": "当前节点为「已作废」"}
    action_labels = {"skip": "跳过不纳入统计与提醒"}
    display_rules = []
    for rule in rules:
        display_rule = dict(rule)
        display_rule["recipient_display"] = _format_rule_recipients(rule, stores_config)
        raw_trigger = str(rule.get("trigger") or "")
        display_rule["trigger_display"] = trigger_labels.get(raw_trigger, raw_trigger)
        raw_msg_type = str(rule.get("msg_type") or "")
        display_rule["msg_type_display"] = msg_type_labels.get(raw_msg_type, raw_msg_type)
        raw_cond = str(rule.get("condition") or "")
        display_rule["condition_display"] = condition_labels.get(raw_cond, raw_cond)
        raw_action = str(rule.get("action") or "")
        display_rule["action_display"] = action_labels.get(raw_action, raw_action)
        display_rules.append(display_rule)
    return render_template(
        "rules.html",
        rules=display_rules,
        todo_config=load_todo_config(),
        todo_saved=request.args.get("todo_saved") == "1",
        can_edit=_is_admin_request(),
    )


@app.route("/rules/todo-settings", methods=["POST"])
def rules_todo_settings():
    denied = _require_admin_guard(as_json=False)
    if denied is not None:
        return denied
    save_todo_config(
        {
            "todo_for_supervisor": "todo_for_supervisor" in request.form,
            "todo_for_store": "todo_for_store" in request.form,
        }
    )
    return redirect(url_for("rules_page", todo_saved="1"), code=303)


@app.route("/api/todo-settings", methods=["GET", "POST"])
def api_todo_settings():
    if request.method == "GET":
        return jsonify({"ok": True, **load_todo_config()})
    denied = _require_admin_guard(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_json", "message": "请求参数格式不正确"}), 400
    current = load_todo_config()
    merged = {
        "todo_for_supervisor": payload.get("todo_for_supervisor", current["todo_for_supervisor"]),
        "todo_for_store": payload.get("todo_for_store", current["todo_for_store"]),
    }
    saved = save_todo_config(merged)
    return jsonify({"ok": True, **saved})


@app.route("/rules/edit/<int:rule_id>", methods=["GET", "POST"])
def rules_edit(rule_id):
    rules_path = CONFIG_DIR / "rules.json"
    with open(rules_path, "r", encoding="utf-8") as f:
        all_data = json.load(f)

    rules = all_data["rules"]
    rule = next((r for r in rules if r["id"] == rule_id), None)
    if not rule:
        return redirect(url_for("rules_page"))

    if request.method == "POST":
        rule["name"] = request.form.get("name", rule["name"])
        rule["description"] = request.form.get("description", rule["description"])
        rule["enabled"] = request.form.get("enabled", "true") == "true"

        if rule_id == 1:
            for i, lv in enumerate(rule.get("levels", [])):
                lv["threshold"] = int(request.form.get(f"level_{i}_threshold", lv["threshold"]))

        if "trigger_times" in rule:
            times_str = request.form.get("trigger_times", "")
            rule["trigger_times"] = [t.strip() for t in times_str.split(",") if t.strip()]
        elif "trigger_time" in rule:
            rule["trigger_time"] = request.form.get("trigger_time", rule["trigger_time"])

        raw_recipients = request.form.getlist("recipients")
        parsed_recipients = []
        for entry in raw_recipients:
            for item in str(entry).split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in parsed_recipients:
                    parsed_recipients.append(cleaned)
        rule["recipients"] = parsed_recipients

        with open(rules_path, "w", encoding="utf-8") as f:
            json.dump(all_data, f, ensure_ascii=False, indent=2)

        return redirect(url_for("rules_page"))

    return render_template("rules_edit.html", rule=rule, rule_id=rule_id)


@app.route("/trigger")
def trigger_page():
    xlsx_files = []
    if OUTPUT_DIR.exists():
        for f in sorted(OUTPUT_DIR.glob("maintenance_orders_*.xlsx"), reverse=True):
            xlsx_files.append(
                {
                    "name": f.name,
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "modified": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
    return render_template("trigger.html", task_status=task_status, xlsx_files=xlsx_files)


@app.route("/data")
def data_page():
    snapshot = _find_latest_snapshot()
    if not snapshot:
        return render_template("data.html", snap_info=None, overdue=[], alert_history={})

    records = snapshot.get("records", [])
    active = [r for r in records if not r.get("is_qc_completed")]
    overdue = [r for r in active if r.get("days_in_shop", 0) >= 7]
    overdue.sort(key=lambda r: r.get("days_in_shop", 0), reverse=True)

    levels = load_rules_config()
    alert_levels = next((r.get("levels", []) for r in levels if r["id"] == 1), [])
    for v in overdue:
        days = v.get("days_in_shop", 0)
        for lv in reversed(alert_levels):
            if days >= lv["threshold"]:
                v["level_icon"] = lv["icon"]
                v["level_label"] = lv["label"]
                v["level_color"] = lv.get("color", "yellow")
                break

    snap_info = {
        "date": snapshot.get("snapshot_date", ""),
        "total": len(records),
        "active": len(active),
        "overdue": len(overdue),
        "regions": len(set(r.get("region", "") for r in active)),
        "stores": len(set(r.get("store_code", "") for r in active)),
    }

    alert_history = _load_alert_history()
    return render_template("data.html", snap_info=snap_info, overdue=overdue, alert_history=alert_history)


@app.route("/reports")
def reports_page():
    return render_template("reports.html", reports=_list_reports())


@app.route("/reports/download/<filename>")
def reports_download(filename):
    return send_from_directory(str(REPORTS_DIR), filename)


@app.route("/contacts")
def contacts_page():
    stores_config = load_stores_config()
    stores = stores_config.get("stores", {})
    regions = stores_config.get("regions", {})
    national = stores_config.get("national_recipients", {})

    store_list = []
    for code, info in stores.items():
        manager = info.get("service_manager") or {}
        supervisor = info.get("supervisor") or {}
        store_list.append(
            {
                "code": code,
                "name": info.get("name", ""),
                "region": info.get("region", ""),
                "supervisor": supervisor.get("name", ""),
                "manager": manager.get("name", ""),
                "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
            }
        )
    store_list.sort(key=lambda s: (s["region"], s["code"]))

    from feishu_client import cached_open_id

    national_list = []
    if isinstance(national, dict):
        for key, value in sorted(national.items()):
            if isinstance(value, dict):
                phone = str(value.get("phone") or "").strip()
                open_id = str(value.get("open_id") or "").strip()
            else:
                phone = str(value or "").strip()
                open_id = ""
            if not phone and not open_id:
                continue
            if not open_id and phone:
                open_id = cached_open_id(phone)
            national_list.append({"key": key, "phone": phone, "resolved": bool(open_id)})

    return render_template(
        "contacts.html",
        store_list=store_list,
        regions=regions,
        national=national,
        national_list=national_list,
    )


@app.route("/clear-cache")
def clear_cache_page():
    return render_template("clear_cache.html")


@app.route("/contacts/national/add", methods=["POST"])
def contacts_national_add():
    key = str(request.form.get("key", "") or "").strip()
    phone = str(request.form.get("phone", "") or "").strip()
    phone = phone.replace("+86-", "").replace("+86", "").replace(" ", "")
    if not key or not phone:
        return redirect(url_for("contacts_page"))

    from feishu_client import resolve_phone_to_open_id

    resolve_phone_to_open_id(phone)

    stores_data = _load_stores_json()
    national = stores_data.get("national_recipients", {})
    if not isinstance(national, dict):
        national = {}
    national[key] = phone
    stores_data["national_recipients"] = national
    _save_stores_json(stores_data)
    return redirect(url_for("contacts_page"))


@app.route("/contacts/national/delete", methods=["POST"])
def contacts_national_delete():
    key = str(request.form.get("key", "") or "").strip()
    if not key:
        return redirect(url_for("contacts_page"))

    stores_data = _load_stores_json()
    national = stores_data.get("national_recipients", {})
    if isinstance(national, dict) and key in national:
        national.pop(key, None)
        stores_data["national_recipients"] = national
        _save_stores_json(stores_data)
    return redirect(url_for("contacts_page"))


# ── API 路由 ──────────────────────────────────────────────
@app.route("/api/status")
def api_status():
    snapshot = _find_latest_snapshot()
    alert_history = _load_alert_history()
    hub_info = get_hub_status()

    return jsonify(
        {
            "mode": scheduler_state["mode"],
            "dms_hub": hub_info,
            "snapshot_date": snapshot.get("snapshot_date", "") if snapshot else (hub_info.get("snapshot_date") or ""),
            "task_running": task_status["running"],
            "task_name": task_status["task"],
            "task_started": task_status["started_at"],
            "task_log_tail": task_status["log_lines"][-10:] if task_status["log_lines"] else [],
            "alert_vin_count": len(alert_history),
            "next_fire": (
                _compute_next_fire_label()
                if (scheduler_state["mode"] == "scheduled" and _internal_scheduler_disabled())
                else scheduler_state.get("next_fire", "")
            ),
            "scheduler_started": scheduler_state.get("started_at", ""),
            "skip_crawl": bool(scheduler_state.get("skip_crawl", False)),
        }
    )


@app.route("/api/run-test", methods=["POST"])
def api_run_test():
    test_phone = request.json.get("test_phone", _DEFAULT_TEST_PHONE) if request.json else _DEFAULT_TEST_PHONE
    skip_crawl = request.json.get("skip_crawl", False) if request.json else False

    success = _run_in_thread(
        _run_test_mode,
        "测试模式",
        kwargs={"test_phone": test_phone, "skip_crawl": skip_crawl},
    )
    if success:
        scheduler_state["mode"] = "test"
    return jsonify({"started": success})


@app.route("/api/run-morning", methods=["POST"])
def api_run_morning():
    skip_crawl = request.json.get("skip_crawl", False) if request.json else False
    success = _run_in_thread(_run_morning, "10:00任务", kwargs={"skip_crawl": skip_crawl})
    return jsonify({"started": success})


@app.route("/api/run-evening", methods=["POST"])
def api_run_evening():
    skip_crawl = request.json.get("skip_crawl", False) if request.json else False
    success = _run_in_thread(_run_evening, "17:00报表", kwargs={"skip_crawl": skip_crawl})
    return jsonify({"started": success})


@app.route("/api/crawl", methods=["POST"])
def api_crawl():
    """请求数据中台更新最新维修工单并生成本地快照。"""
    success = _run_in_thread(_crawl_only, "更新维修工单数据")
    return jsonify({"started": success})


ACCIDENT_SCHEDULER_FLAG = RUNTIME_DIR / "accident-scheduler-enabled.json"


def _set_accident_scheduler_enabled(enabled: bool, skip_crawl: bool = False) -> None:
    ACCIDENT_SCHEDULER_FLAG.parent.mkdir(parents=True, exist_ok=True)
    ACCIDENT_SCHEDULER_FLAG.write_text(
        json.dumps({"enabled": bool(enabled), "skip_crawl": bool(skip_crawl)}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _accident_scheduler_flag() -> dict:
    if not ACCIDENT_SCHEDULER_FLAG.exists():
        return {"enabled": False, "skip_crawl": False}
    try:
        data = json.loads(ACCIDENT_SCHEDULER_FLAG.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "enabled": bool(data.get("enabled")),
                "skip_crawl": bool(data.get("skip_crawl")),
            }
    except Exception:
        pass
    return {"enabled": False, "skip_crawl": False}


def _compute_next_fire_label() -> str:
    now_str = beijing_now().strftime("%H:%M")
    if now_str < "10:00":
        return f"今天 10:00（北京时间 {now_str}）"
    if now_str < "17:00":
        return f"今天 17:00（北京时间 {now_str}）"
    return f"明天 00:00（北京时间 {now_str}）"


def _start_accident_scheduler(skip_crawl: bool = False) -> bool:
    if scheduler_state["mode"] == "scheduled":
        return False
    scheduler_state["mode"] = "scheduled"
    scheduler_state["skip_crawl"] = bool(skip_crawl)
    if _internal_scheduler_disabled():
        scheduler_state["next_fire"] = _compute_next_fire_label()
    else:
        t = threading.Thread(target=_run_scheduler_loop, kwargs={"skip_crawl": skip_crawl}, daemon=True)
        scheduler_state["scheduler_thread"] = t
        t.start()
    _set_accident_scheduler_enabled(True, skip_crawl=skip_crawl)
    return True


@app.route("/api/start-scheduler", methods=["POST"])
def api_start_scheduler():
    if scheduler_state["mode"] == "scheduled":
        return jsonify({"error": "定时等候已在运行", "skip_crawl": bool(scheduler_state.get("skip_crawl", False))})
    skip_crawl = bool(request.json.get("skip_crawl", False)) if request.json else False
    _start_accident_scheduler(skip_crawl=skip_crawl)
    return jsonify({"started": True, "skip_crawl": skip_crawl})


@app.route("/api/stop-scheduler", methods=["POST"])
def api_stop_scheduler():
    _stop_scheduler()
    _set_accident_scheduler_enabled(False, skip_crawl=False)
    return jsonify({"stopped": True})


@app.route("/api/import-xlsx", methods=["POST"])
def api_import_xlsx():
    filename = request.json.get("filename", "") if request.json else ""
    if not filename:
        return jsonify({"error": "请选择要导入的文件"}), 400
    xlsx_path = OUTPUT_DIR / filename
    if not xlsx_path.exists():
        return jsonify({"error": "文件不存在"}), 404
    success = _run_in_thread(_import_only, "导入Excel", args=(str(xlsx_path),))
    return jsonify({"started": success})


@app.route("/api/clear-cache", methods=["POST"])
def api_clear_cache():
    targets = request.json.get("targets", []) if request.json else []
    if not targets:
        return jsonify({"error": "未指定清除项"}), 400

    cleared = []
    for t in targets:
        if t == "alert_history":
            if ALERT_HISTORY_PATH.exists():
                ALERT_HISTORY_PATH.unlink()
                cleared.append("告警提醒历史")
        elif t == "followup_log":
            path = FOLLOWUP_DIR / "followup_log.jsonl"
            if path.exists():
                path.unlink()
                cleared.append("发送记录")
        elif t == "repair_orders":
            cnt = 0
            if REPAIR_ORDERS_DIR.exists():
                for f in REPAIR_ORDERS_DIR.glob("repair_orders_*.json"):
                    f.unlink()
                    cnt += 1
            if cnt:
                cleared.append(f"工单数据快照（{cnt} 份）")
        elif t == "reports":
            cnt = 0
            if REPORTS_DIR.exists():
                for f in REPORTS_DIR.glob("*.xlsx"):
                    f.unlink()
                    cnt += 1
            if cnt:
                cleared.append(f"已生成报表（{cnt} 份）")
        elif t == "output":
            cnt = 0
            if OUTPUT_DIR.exists():
                for f in OUTPUT_DIR.glob("maintenance_orders_*.xlsx"):
                    f.unlink()
                    cnt += 1
                crawl_manifest = OUTPUT_DIR / "crawl_manifest.json"
                if crawl_manifest.exists():
                    crawl_manifest.unlink()
            if cnt:
                cleared.append(f"历史工单原表（{cnt} 份）")
        elif t == "recipients_cache":
            path = CONFIG_DIR / "recipients.json"
            if path.exists():
                path.unlink()
                cleared.append("联系人匹配缓存")
        elif t == "run_manifest":
            path = DATA_DIR / "run_manifest.json"
            if path.exists():
                path.unlink()
                cleared.append("任务运行记录")

    return jsonify({"cleared": cleared})


# ── 任务执行函数 ──────────────────────────────────────────
def _run_test_mode(test_phone=_DEFAULT_TEST_PHONE, skip_crawl=False):
    from scheduler import run_evening_reports, run_morning_alerts

    print(f"[测试模式] 所有消息发送给 {test_phone}")
    run_morning_alerts(skip_crawl=skip_crawl, test_phone=test_phone)
    run_evening_reports(skip_crawl=skip_crawl, test_phone=test_phone)


def _run_morning(skip_crawl=False):
    from scheduler import run_morning_alerts

    run_morning_alerts(skip_crawl=skip_crawl)


def _run_evening(skip_crawl=False):
    from scheduler import run_evening_reports

    run_evening_reports(skip_crawl=skip_crawl)


def _run_scheduler_loop(skip_crawl=False):
    scheduler_state["scheduler_stop"] = False
    scheduler_state["started_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
    scheduler_state["skip_crawl"] = bool(skip_crawl)

    from scheduler import run_evening_reports, run_midnight_contacts_sync, run_morning_alerts

    fired = {"00:00": False, "10:00": False, "17:00": False}
    while not scheduler_state["scheduler_stop"]:
        now = beijing_now()
        now_str = now.strftime("%H:%M")

        if now_str < "10:00":
            scheduler_state["next_fire"] = f"今天 10:00（北京时间 {now_str}）"
        elif now_str < "17:00":
            scheduler_state["next_fire"] = f"今天 17:00（北京时间 {now_str}）"
        else:
            scheduler_state["next_fire"] = f"明天 00:00（北京时间 {now_str}）"

        if now_str == "00:00" and not fired["00:00"]:
            try:
                run_midnight_contacts_sync()
            except Exception as exc:
                print(f"[ERROR] 00:00 任务异常: {exc}")
            fired["00:00"] = True
            contacts_sync_state["fired_date"] = now.strftime("%Y-%m-%d")
        elif now_str == "10:00" and not fired["10:00"]:
            try:
                run_morning_alerts(skip_crawl=skip_crawl)
            except Exception as exc:
                print(f"[ERROR] 10:00 任务异常: {exc}")
            fired["10:00"] = True
        elif now_str == "17:00" and not fired["17:00"]:
            try:
                run_evening_reports(skip_crawl=skip_crawl)
            except Exception as exc:
                print(f"[ERROR] 17:00 任务异常: {exc}")
            fired["17:00"] = True
        elif now_str not in ("00:00", "10:00", "17:00"):
            fired = {"00:00": False, "10:00": False, "17:00": False}

        time.sleep(30)

    scheduler_state["next_fire"] = ""
    scheduler_state["skip_crawl"] = False


def _stop_scheduler():
    scheduler_state["scheduler_stop"] = True
    scheduler_state["mode"] = "idle"
    scheduler_state["next_fire"] = ""
    scheduler_state["skip_crawl"] = False


def _crawl_only():
    from scheduler import _crawl_and_import

    data = _crawl_and_import(force_refresh=True)
    if data:
        print(f"更新完成: {data.get('total_records', 0)} 条记录")
    else:
        print("[ERROR] 工单数据更新失败")


def _import_only(xlsx_path: str):
    data = import_excel(xlsx_path)
    print(f"导入完成: {data.get('total_records', 0)} 条记录, {data.get('accident_records', '?')} 条事故车")


# ── HeroClaw 通知管理统一模块 ──────────────────────────────────
def _current_notify_actor() -> str:
    sess = getattr(g, "mhero_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        return str(getattr(sess, "display", "") or getattr(sess, "name", "") or "管理员")
    return "管理员"


def _sync_accident_todo_from_notify_rules(_rules: list[dict]) -> None:
    if _accident_notify_store is not None:
        flags = _accident_notify_store.derive_todo_flags("overdue_days")
        save_todo_config(flags)


try:
    from mhero_auth.heroclaw import NotifyConfigStore as _HCNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    _accident_notify_store = _HCNotifyStore(
        "accident",
        DATA_DIR / "heroclaw_notify_rules.json",
        on_change=_sync_accident_todo_from_notify_rules,
    )
    _hc_register_routes(
        app,
        _accident_notify_store,
        render_page=lambda panel_html: render_template("notifications.html", panel_html=panel_html),
        can_edit_fn=_is_admin_request,
        actor_fn=_current_notify_actor,
    )
except ImportError:  # pragma: no cover
    _accident_notify_store = None


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="事故车提醒系统 Web 控制台")
    parser.add_argument("--port", type=int, default=9000, help="端口（默认 9000）")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    args = parser.parse_args()

    _start_contacts_sync_watchdog()
    saved = _accident_scheduler_flag()
    if _internal_scheduler_disabled():
        if saved.get("enabled"):
            scheduler_state["mode"] = "scheduled"
            scheduler_state["skip_crawl"] = bool(saved.get("skip_crawl"))
            scheduler_state["next_fire"] = _compute_next_fire_label()
        print("Internal scheduler disabled (ACCIDENT_DISABLE_INTERNAL_SCHEDULER=1); cron owns scheduled runs")
    else:
        if saved.get("enabled"):
            _start_accident_scheduler(skip_crawl=bool(saved.get("skip_crawl")))
            print("Accident scheduler restored (10:00 / 17:00)")
    print(f"事故车提醒系统 Web 控制台启动: http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)
