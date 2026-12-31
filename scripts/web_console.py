"""Web 控制台 — 事故车提醒系统管理界面（端口 9000）。

从 DMS 数据同步控制台读取事故维修工单数据，提供仪表盘、通知管理、数据/报表/联系人查看。
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from html import escape
import inspect
from pathlib import Path
from urllib.parse import quote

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
    send_file,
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
from privacy_utils import mask_phone, mask_sensitive_text  # noqa: E402
from rule_engine import (  # noqa: E402
    DEFAULT_OVERDUE_THRESHOLDS,
    apply_store_groups_to_records,
    build_staff_directory,
    evaluate_rules,
    get_overdue_levels,
    load_overdue_thresholds_meta,
    load_rules_config,
    load_stores_config,
    load_todo_config,
    resolve_person_name,
    save_overdue_thresholds,
    save_todo_config,
    sync_rules_json_from_notify_rules,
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
    """接入 mhero_auth SSO（五级角色）；当 MHERO_AUTH_ACCIDENT=on|audit 且无法导入时强制拒绝启动。"""
    mode = (
        os.environ.get("MHERO_AUTH_ACCIDENT")
        or os.environ.get("MHERO_AUTH")
        or "off"
    ).strip().lower()
    if mode not in ("on", "audit", "off"):
        raise RuntimeError(f"MHERO_AUTH_ACCIDENT 模式非法：{mode!r}（仅支持 on|audit|off）")

    overrides = {
        "default_mode": "off",
        "read_role": "supervisor",
        "write_role": "admin",
        "user_get_paths": ["/", "/api/status"],
        "admin_paths": [
            "/rules",
            "/rules/*",
            "/notifications",
            "/notifications/*",
            "/api/notifications/*",
            "/api/todo-settings",
            "/api/accident/thresholds",
            "/api/contacts/national",
            "/api/contacts/national/*",
            "/contacts/national/*",
        ],
        "supervisor_write_paths": [
            "/api/contacts/store",
            "/api/contacts/store/*",
        ],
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


_VALID_ROLES = frozenset({"admin", "readonly_admin", "supervisor", "store", "user"})


def _current_session():
    return getattr(g, "mhero_session", None)


def _effective_role() -> str:
    sess = _current_session()
    if sess is None:
        auth = app.extensions.get("mhero_auth")
        if auth is not None and auth.effective_mode() == "on":
            return "user"
        dev_role = (os.getenv("ACCIDENT_DEV_ROLE") or "admin").strip().lower()
        return dev_role if dev_role in _VALID_ROLES else "admin"
    if getattr(sess, "via", "") == "auth-off":
        dev_role = (os.getenv("ACCIDENT_DEV_ROLE") or "admin").strip().lower()
        return dev_role if dev_role in _VALID_ROLES else "admin"
    role = str(getattr(sess, "role", "") or "user").strip().lower()
    return role if role in _VALID_ROLES else "user"


def _session_store_codes() -> tuple[str, ...]:
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        raw = getattr(sess, "store_codes", ()) or ()
        return tuple(dict.fromkeys(str(c).strip().upper() for c in raw if str(c).strip()))
    env_raw = (os.getenv("ACCIDENT_DEV_STORE_CODES") or "").strip()
    if not env_raw:
        return ()
    return tuple(dict.fromkeys(x.strip().upper() for x in env_raw.split(",") if x.strip()))


def _session_regions() -> tuple[str, ...]:
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        raw = getattr(sess, "regions", ()) or ()
        return tuple(dict.fromkeys(str(r).strip() for r in raw if str(r).strip()))
    env_raw = (os.getenv("ACCIDENT_DEV_REGIONS") or "").strip()
    if not env_raw:
        return ()
    return tuple(dict.fromkeys(x.strip() for x in env_raw.split(",") if x.strip()))


def _normalize_region_key(region: str | None) -> str:
    txt = str(region or "").strip()
    if not txt:
        return ""
    try:
        from mhero_auth.policy import normalize_region as _nr

        return str(_nr(txt) or txt)
    except Exception:  # noqa: BLE001
        return txt


def _is_admin_request() -> bool:
    return _effective_role() == "admin"


def _can_view_config() -> bool:
    return _effective_role() in ("admin", "readonly_admin")


def _can_write_region(region: str | None) -> bool:
    role = _effective_role()
    if role == "admin":
        return True
    if role != "supervisor":
        return False
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off" and hasattr(sess, "can_write_region"):
        return bool(sess.can_write_region(region))
    norm = _normalize_region_key(region)
    if not norm:
        return False
    return norm in {_normalize_region_key(r) for r in _session_regions()}


def _can_read_store(
    store_code: str | None,
    store_name: str | None = "",
    *,
    local_by_code: dict[str, dict] | None = None,
    local_by_name: dict[str, dict] | None = None,
) -> bool:
    role = _effective_role()
    if role in ("admin", "readonly_admin", "supervisor"):
        return True
    if role != "store":
        return False
    allowed = set(_session_store_codes())
    if not allowed:
        return False
    raw_c = str(store_code or "").strip().upper()
    if raw_c and raw_c in allowed:
        return True
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off" and hasattr(sess, "can_read_store"):
        if raw_c and sess.can_read_store(raw_c):
            return True
        if store_name and sess.can_read_store(store_name):
            return True
    canon_c, _ = _resolve_store_ref(
        store_code,
        store_name,
        local_by_code=local_by_code,
        local_by_name=local_by_name,
    )
    return bool(canon_c and canon_c in allowed)


def _record_in_store_scope(
    record: dict,
    allowed: set[str],
    *,
    local_by_code: dict[str, dict] | None = None,
    local_by_name: dict[str, dict] | None = None,
) -> bool:
    if not allowed:
        return False
    raw_c = str(record.get("store_code") or "").strip().upper()
    if raw_c and raw_c in allowed:
        return True
    canon_c, _ = _resolve_store_ref(
        record.get("store_code"),
        record.get("store_name"),
        local_by_code=local_by_code,
        local_by_name=local_by_name,
    )
    return bool(canon_c and canon_c in allowed)


def _deny_forbidden(*, as_json: bool = False, message: str = "权限不足"):
    if as_json:
        return jsonify({"ok": False, "error": "forbidden", "message": message}), 403
    abort(403, description=message)


def _require_admin_guard(*, as_json: bool = False):
    if _is_admin_request():
        return None
    return _deny_forbidden(as_json=as_json, message="仅管理员可修改配置")


def _require_roles(allowed_roles: tuple[str, ...], *, as_json: bool = False, message: str = "权限不足"):
    if _effective_role() in allowed_roles:
        return None
    return _deny_forbidden(as_json=as_json, message=message)


def _nav_permissions() -> dict[str, bool]:
    role = _effective_role()
    return {
        "is_admin": role == "admin",
        "is_readonly_admin": role == "readonly_admin",
        "is_supervisor": role == "supervisor",
        "is_store": role == "store",
        "is_user": role == "user",
        "can_write_global": role == "admin",
        "can_view_config": role in ("admin", "readonly_admin"),
        "show_data": role in ("admin", "readonly_admin", "supervisor", "store"),
        "show_reports": role in ("admin", "readonly_admin", "supervisor", "store"),
        "show_contacts": role in ("admin", "readonly_admin", "supervisor"),
        "show_notifications": role in ("admin", "readonly_admin"),
        "show_clear_cache": False,
    }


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


@app.before_request
def _enforce_role_guards():
    path = request.path
    if path in ("/healthz", "/favicon.ico") or path.startswith(("/static/", "/ds/", "/_auth/")):
        return None
    role = _effective_role()
    safe = request.method in ("GET", "HEAD", "OPTIONS")
    wants_json = path.startswith("/api/")
    if path == "/notifications" or path.startswith("/notifications/") or path.startswith("/api/notifications/"):
        if role not in ("admin", "readonly_admin"):
            return _deny_forbidden(as_json=wants_json, message="仅管理员可访问通知管理")
        if not safe and role != "admin":
            return _deny_forbidden(as_json=wants_json, message="仅管理员可修改通知配置")
    return None


_DS_DIR = PLUGIN_ROOT / "static" / "ds"
_ds_cache: dict[str, str] = {}


def _ds_asset(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (_DS_DIR / name).read_text(encoding="utf-8")
    return _ds_cache[name]


for _key, _file in (
    ("ds_css", "antd-lite.css"),
    ("ds_cards", "cards.js"),
    ("ds_feedback", "feedback.js"),
    ("ds_sprite", "sprite.svg"),
):
    app.jinja_env.globals[_key] = lambda name=_file: _ds_asset(name)


@app.context_processor
def _inject_global_template_vars():
    return {
        "mode": scheduler_state.get("mode", "idle"),
        "user_role": _effective_role(),
        "nav_perms": _nav_permissions(),
    }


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
    text = mask_sensitive_text(str(raw))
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
    if isinstance(data.get("records"), list):
        data["records"] = apply_store_groups_to_records(data["records"])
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


def _national_stores_write_path() -> Path:
    env_path = (os.getenv("ACCIDENT_NATIONAL_RECIPIENTS_PATH") or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return CONFIG_DIR / "stores.local.json"


def _load_stores_json() -> dict:
    candidates: list[Path] = []
    env_path = (os.getenv("ACCIDENT_NATIONAL_RECIPIENTS_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.append(CONFIG_DIR / "stores.local.json")
    candidates.append(CONFIG_DIR / "stores.json")
    for path in candidates:
        if not path.exists():
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            if "national_recipients" in data:
                return data
            if not ({"stores", "regions", "version"} & set(data.keys())):
                return {"version": "runtime", "stores": {}, "regions": {}, "national_recipients": dict(data)}
            return data
    return {"version": "template", "stores": {}, "regions": {}, "national_recipients": {}}


def _save_stores_json(data: dict) -> None:
    path = _national_stores_write_path()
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


def _entity_host_header() -> str:
    try:
        return str(request.headers.get("X-Forwarded-Host") or request.host or "").strip()
    except RuntimeError:
        return ""


def _fallback_segments_base(host_header: str = "") -> str:
    host = str(host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
    groups_disabled = (os.getenv("MHERO_GROUPS_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on")
    groups_url = (os.getenv("MHERO_GROUPS_URL") or "").strip().rstrip("/")
    if host in ("127.0.0.1", "localhost", "testserver") and groups_url and not groups_disabled:
        return groups_url
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base or 'https://sso-after-sales.m-hero.com'}/segments"


def _vehicle_profile_url(vin: str | None, *, host_header: str = "") -> str:
    val = str(vin or "").strip().upper()
    if not val:
        return ""
    try:
        from mhero_auth.store_groups import vehicle_profile_url as _shared_vurl

        return str(_shared_vurl(val, host_header=host_header) or "")
    except Exception:  # noqa: BLE001
        return f"{_fallback_segments_base(host_header)}/vehicles/{quote(val, safe='')}"


def _owner_profile_url(owner_id: str | None, *, host_header: str = "") -> str:
    val = str(owner_id or "").strip()
    if not val:
        return ""
    try:
        from mhero_auth.store_groups import owner_profile_url as _shared_ourl

        return str(_shared_ourl(val, host_header=host_header) or "")
    except Exception:  # noqa: BLE001
        return f"{_fallback_segments_base(host_header)}/owners/{quote(val, safe='')}"


def _lookup_vehicles_owners(
    vins=(),
    owner_ids=(),
    *,
    host_header: str = "",
) -> dict[str, dict]:
    try:
        from mhero_auth.store_groups import lookup_vehicles_owners as _shared_lookup

        res = _shared_lookup(vins=vins, owner_ids=owner_ids, host_header=host_header)
        if isinstance(res, dict):
            return {
                "by_vin": res.get("by_vin") if isinstance(res.get("by_vin"), dict) else {},
                "by_owner": res.get("by_owner") if isinstance(res.get("by_owner"), dict) else {},
            }
    except Exception:  # noqa: BLE001
        pass
    return {"by_vin": {}, "by_owner": {}}


_STORE_SYSTEM_ROUTES = (
    ("groups", "门店总档案", "总档案", "/segments/stores/{code}", 9016),
    ("contacts", "猛士联络人", "联络人", "/contacts/stores/{code}", 9015),
    ("cleaner", "企业微信管理", "企业微信", "/timeout/stores/{code}", 5001),
    ("report", "区域报表", "区域报表", "/report/stores/{code}", 9013),
    ("nss", "NSS 问卷提醒", "NSS 回访", "/nss/stores/{code}", 9005),
    ("accident", "事故车提醒", "事故车", "/accident/stores/{code}", 9000),
    ("vip", "VIP 保养提醒", "VIP 保养", "/vip/stores/{code}", 9002),
)


def _fallback_store_profile_url(
    store_code: str | None,
    *,
    system: str = "groups",
    host_header: str = "",
) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    quoted = quote(code, safe="")
    route = next((r for r in _STORE_SYSTEM_ROUTES if r[0] == system), _STORE_SYSTEM_ROUTES[0])
    _, _, _, path_tpl, port = route
    host = str(host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
    if host in ("127.0.0.1", "localhost", "testserver", "::1"):
        env_key = f"MHERO_{system.upper()}_URL"
        env_url = (os.getenv(env_key) or "").strip().rstrip("/")
        if env_url and env_url.lower() not in ("0", "false", "off", "no", "none"):
            if env_url.endswith("/api/v1/export"):
                env_url = env_url[: -len("/api/v1/export")].rstrip("/")
            return f"{env_url}/stores/{quoted}"
        return f"http://127.0.0.1:{port}/stores/{quoted}"
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base or 'https://sso-after-sales.m-hero.com'}{path_tpl.format(code=quoted)}"


def _store_profile_url(
    store_code: str | None,
    *,
    system: str = "groups",
    host_header: str = "",
) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    try:
        from mhero_auth.store_groups import store_profile_url as _shared_surl

        val = str(_shared_surl(code, system=system, host_header=host_header) or "")
        if val:
            return val
    except Exception:  # noqa: BLE001
        pass
    return _fallback_store_profile_url(code, system=system, host_header=host_header)


def _build_store_cross_links(
    store_code: str | None,
    *,
    current_system: str = "accident",
    host_header: str = "",
) -> list[dict]:
    code = str(store_code or "").strip().upper()
    if not code:
        return []
    try:
        from mhero_auth.store_groups import build_store_cross_links as _shared_links

        links = _shared_links(code, current_system=current_system, host_header=host_header)
        if isinstance(links, list) and links:
            return links
    except Exception:  # noqa: BLE001
        pass
    return [
        {
            "id": sys_id,
            "label": label,
            "short_label": short_label,
            "url": _fallback_store_profile_url(code, system=sys_id, host_header=host_header),
            "active": sys_id == current_system,
        }
        for sys_id, label, short_label, _, _ in _STORE_SYSTEM_ROUTES
    ]


def _lookup_store_detail(store_code: str | None, *, host_header: str = "") -> dict:
    code = str(store_code or "").strip().upper()
    if not code:
        return {}
    try:
        from mhero_auth.store_groups import lookup_store_detail as _shared_detail

        detail = _shared_detail(code, host_header=host_header)
        if isinstance(detail, dict) and detail.get("found"):
            return detail
    except Exception:  # noqa: BLE001
        pass
    try:
        from mhero_auth.store_groups import resolve_store as _shared_resolve

        res = _shared_resolve(code)
        if isinstance(res, dict) and res.get("status") == "mapped" and res.get("code"):
            out = dict(res)
            out["found"] = True
            return out
    except Exception:  # noqa: BLE001
        pass
    return {}


def _build_local_store_indexes(stores_config: dict | None) -> tuple[dict[str, dict], dict[str, dict]]:
    by_code: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    stores = (stores_config or {}).get("stores") if isinstance(stores_config, dict) else {}
    if not isinstance(stores, dict):
        return by_code, by_name
    for raw_code, info in stores.items():
        if not isinstance(info, dict):
            continue
        code = str(info.get("code") or raw_code or "").strip().upper()
        if not code:
            continue
        rec = {**info, "code": code}
        by_code[code] = rec
        name = str(info.get("name") or "").strip()
        if name:
            by_name[name] = rec
            by_name["".join(name.split())] = rec
    return by_code, by_name


def _resolve_store_ref(
    store_code: str | None = "",
    store_name: str | None = "",
    *,
    local_by_code: dict[str, dict] | None = None,
    local_by_name: dict[str, dict] | None = None,
) -> tuple[str, str]:
    """解析任意门店编码/名称，返回 `(标准大写门店编码, 标准门店名称)`；非门店或未匹配编码时编码返回空串。"""
    raw_code = str(store_code or "").strip()
    raw_name = str(store_name or "").strip()
    if not raw_code and not raw_name:
        return "", ""

    try:
        from mhero_auth import store_groups as _sg

        if _sg.is_available():
            res = None
            if raw_code:
                res = _sg.resolve_store(raw_code)
            if (res is None or res.get("status") != "mapped") and raw_name:
                name_res = _sg.resolve_store(raw_name)
                if name_res is not None and (name_res.get("status") == "mapped" or res is None):
                    res = name_res
            if isinstance(res, dict):
                status = str(res.get("status") or "").strip()
                if status == "non_store":
                    return "", raw_name
                if status == "mapped" and res.get("code"):
                    return str(res["code"]).strip().upper(), str(res.get("name") or raw_name).strip()
    except Exception:  # noqa: BLE001
        pass

    c_upper = raw_code.upper()
    if local_by_code and c_upper and c_upper in local_by_code:
        st = local_by_code[c_upper]
        return c_upper, str(st.get("name") or raw_name).strip()
    if local_by_name and raw_name:
        st = local_by_name.get(raw_name) or local_by_name.get("".join(raw_name.split()))
        if st and st.get("code"):
            return str(st["code"]).strip().upper(), str(st.get("name") or raw_name).strip()
    if c_upper:
        return c_upper, raw_name
    return "", raw_name


def _local_store_href(store_code: str | None) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    return f"/stores/{quote(code, safe='')}"


def _extract_manager_names(local_store: dict | None, detail: dict | None = None) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    if isinstance(local_store, dict):
        mgrs = list(local_store.get("service_managers") or [])
        if isinstance(local_store.get("service_manager"), dict):
            mgrs.append(local_store["service_manager"])
        for m in mgrs:
            if not isinstance(m, dict):
                continue
            nm = mask_sensitive_text(str(m.get("name") or "").strip())
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)
    if not names and isinstance(detail, dict):
        raw_list = detail.get("service_manager_names") or detail.get("service_managers") or []
        if isinstance(raw_list, list):
            for item in raw_list:
                nm_raw = item.get("name") if isinstance(item, dict) else item
                nm = mask_sensitive_text(str(nm_raw or "").strip())
                if nm and nm not in seen:
                    seen.add(nm)
                    names.append(nm)
    return names


def _resolve_vin_owner_fields(
    vin: str | None,
    by_vin: dict,
    *,
    host_header: str = "",
    fallback_owner_name: str = "",
) -> dict[str, str]:
    clean_vin = str(vin or "").strip().upper()
    if not clean_vin:
        return {
            "vin_display": "",
            "vehicle_url": "",
            "owner_id": "",
            "owner_name": str(fallback_owner_name or "").strip(),
            "owner_url": "",
        }
    vinfo = by_vin.get(clean_vin) if isinstance(by_vin, dict) else None
    vinfo = vinfo if isinstance(vinfo, dict) else {}
    vehicle_url = str(vinfo.get("vehicle_url") or "").strip() or _vehicle_profile_url(
        clean_vin, host_header=host_header
    )
    owner_id = str(
        vinfo.get("primary_person_id")
        or vinfo.get("owner_id")
        or vinfo.get("user_id")
        or ""
    ).strip()
    archive_name = str(
        vinfo.get("primary_person_name")
        or vinfo.get("owner_name")
        or vinfo.get("user_name")
        or ""
    ).strip()
    owner_url = ""
    if owner_id:
        owner_url = str(vinfo.get("owner_url") or "").strip() or _owner_profile_url(
            owner_id, host_header=host_header
        )
    owner_name = archive_name or str(fallback_owner_name or "").strip()
    return {
        "vin_display": clean_vin,
        "vehicle_url": vehicle_url,
        "owner_id": owner_id,
        "owner_name": owner_name,
        "owner_url": owner_url,
    }


# ── 页面路由 ──────────────────────────────────────────────
@app.route("/")
def dashboard():
    role = _effective_role()
    snapshot = _find_latest_snapshot()
    alert_history = _load_alert_history()
    hub_info = get_hub_status()
    stores_config = load_stores_config()
    local_by_code, local_by_name = _build_local_store_indexes(stores_config)
    host_hdr = _entity_host_header()

    is_store_role = role == "store"
    is_user_role = role == "user"
    allowed_stores = set(_session_store_codes()) if is_store_role else set()
    store_scope_empty = is_store_role and not allowed_stores

    records: list[dict] = []
    if snapshot:
        raw_records = [
            r for r in apply_store_groups_to_records(snapshot.get("records", []))
            if r.get("_store_group_status") != "non_store"
        ]
        if is_store_role:
            records = (
                [
                    r
                    for r in raw_records
                    if _record_in_store_scope(
                        r, allowed_stores, local_by_code=local_by_code, local_by_name=local_by_name
                    )
                ]
                if allowed_stores
                else []
            )
        else:
            records = raw_records

    accident = [r for r in records if not r.get("is_qc_completed") and r.get("current_stage") != "已作废"]
    alert_levels = get_overdue_levels()
    min_threshold = min((lv["threshold"] for lv in alert_levels), default=7)
    overdue_records = [r for r in accident if int(r.get("days_in_shop") or 0) >= min_threshold]

    snap_info: dict = {}
    if snapshot and not store_scope_empty:
        snap_info = {
            "date": snapshot.get("snapshot_date", ""),
            "total_records": len(records) if is_store_role else snapshot.get("total_records", len(records)),
            "accident_records": len(accident) if is_store_role else snapshot.get("accident_records", len(accident)),
            "overdue_records": len(overdue_records),
            "regions": len(set(r.get("region", "") for r in records if r.get("region"))),
            "stores": len(set(r.get("store_code", "") for r in records if r.get("store_code"))),
        }

    # 普通用户角色（user）仅展示全国/区域/门店汇总统计，严禁展示单车 VIN、车主与发送明细
    summary_regions: list[dict] = []
    summary_stores: list[dict] = []
    if is_user_role and snapshot:
        reg_agg: dict[str, dict] = {}
        st_agg: dict[str, dict] = {}
        for r in accident:
            reg_name = mask_sensitive_text(str(r.get("region") or "未分区").strip() or "未分区")
            r_ent = reg_agg.setdefault(reg_name, {"region": reg_name, "active": 0, "overdue": 0})
            r_ent["active"] += 1
            if int(r.get("days_in_shop") or 0) >= min_threshold:
                r_ent["overdue"] += 1

            sc = str(r.get("store_code") or "").strip().upper()
            sn = mask_sensitive_text(str(r.get("store_name") or sc or "未命名门店").strip())
            sk = sc or sn
            s_ent = st_agg.setdefault(sk, {"store_name": sn, "region": reg_name, "active": 0, "overdue": 0})
            s_ent["active"] += 1
            if int(r.get("days_in_shop") or 0) >= min_threshold:
                s_ent["overdue"] += 1
        summary_regions = sorted(reg_agg.values(), key=lambda x: (-x["overdue"], -x["active"], x["region"]))
        summary_stores = sorted(st_agg.values(), key=lambda x: (-x["overdue"], -x["active"], x["store_name"]))

    recent_logs: list[dict] = []
    scoped_vins = {str(r.get("vin") or "").strip().upper() for r in records if str(r.get("vin") or "").strip()}
    if not is_user_role and not store_scope_empty:
        raw_logs = _load_recent_logs(60 if is_store_role else 10)
        log_vins = [
            str(log.get("vin") or "").strip().upper()
            for log in raw_logs
            if str(log.get("vin") or "").strip()
        ]
        entity_lookup = (
            _lookup_vehicles_owners(vins=log_vins, host_header=host_hdr)
            if log_vins
            else {"by_vin": {}, "by_owner": {}}
        )
        by_vin = entity_lookup.get("by_vin") or {}

        snap_store_by_vin: dict[str, tuple[str, str]] = {}
        for rec in records:
            rvin = str(rec.get("vin") or "").strip().upper()
            if rvin:
                snap_store_by_vin[rvin] = (
                    str(rec.get("store_code") or "").strip(),
                    str(rec.get("store_name") or "").strip(),
                )

        for log in raw_logs:
            item = dict(log)
            entity_fields = _resolve_vin_owner_fields(
                item.get("vin"),
                by_vin,
                host_header=host_hdr,
            )
            vin_u = entity_fields.get("vin_display") or ""
            vinfo = by_vin.get(vin_u) if vin_u and isinstance(by_vin.get(vin_u), dict) else {}
            snap_sc, snap_sn = snap_store_by_vin.get(vin_u, ("", ""))
            raw_sc = str(item.get("store_code") or snap_sc or vinfo.get("store_code") or "").strip()
            raw_sn = str(item.get("store_name") or snap_sn or vinfo.get("store_name") or "").strip()
            canon_code, canon_name = _resolve_store_ref(
                raw_sc,
                raw_sn,
                local_by_code=local_by_code,
                local_by_name=local_by_name,
            )
            if is_store_role:
                if (
                    canon_code not in allowed_stores
                    and raw_sc.upper() not in allowed_stores
                    and (not vin_u or vin_u not in scoped_vins)
                ):
                    continue
            item["recipient_name"] = mask_sensitive_text(
                resolve_person_name(
                    open_id=str(item.get("open_id") or ""),
                    phone=str(item.get("phone") or ""),
                    name=str(item.get("recipient_name") or ""),
                    stores_config=stores_config,
                )
                or "外部接收人"
            )
            if item.get("phone"):
                item["phone"] = mask_phone(item.get("phone"))
            if item.get("error"):
                item["error"] = mask_sensitive_text(item.get("error"))
            if item.get("todo_error"):
                item["todo_error"] = mask_sensitive_text(item.get("todo_error"))
            entity_fields["owner_name"] = mask_sensitive_text(entity_fields.get("owner_name") or "")
            item.update(entity_fields)
            item["store_code_canon"] = canon_code
            item["store_name_display"] = mask_sensitive_text(canon_name or raw_sn or canon_code)
            item["store_href"] = _local_store_href(canon_code)
            recent_logs.append(item)
        if is_store_role:
            recent_logs = recent_logs[-10:]

    if is_store_role:
        scoped_hist = {v: h for v, h in alert_history.items() if str(v).strip().upper() in scoped_vins} if allowed_stores else {}
        history_info = {
            "vin_count": len(scoped_hist),
            "total_alerts": sum(v.get("alert_count", 0) for v in scoped_hist.values()),
        }
    else:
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
        summary_regions=summary_regions,
        summary_stores=summary_stores,
        min_threshold=min_threshold,
        store_scope_empty=store_scope_empty,
        mode=mode,
        skip_crawl=skip_crawl,
        task_status=task_status,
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
    """旧规则管理入口已合并至统一「通知管理」，保留 302 跳转兼容历史书签。"""
    denied = _require_roles(("admin", "readonly_admin"), as_json=False, message="仅管理员可访问规则与通知管理")
    if denied is not None:
        return denied
    return redirect("/notifications", code=302)


@app.route("/rules/todo-settings", methods=["POST"])
def rules_todo_settings():
    denied = _require_admin_guard(as_json=False)
    if denied is not None:
        return denied
    saved = save_todo_config(
        {
            "todo_for_supervisor": "todo_for_supervisor" in request.form,
            "todo_for_store": "todo_for_store" in request.form,
        }
    )
    _sync_notify_store_from_todo_flags(saved)
    return redirect("/notifications?todo_saved=1", code=303)


@app.route("/api/todo-settings", methods=["GET", "POST"])
def api_todo_settings():
    if request.method == "GET":
        denied = _require_roles(("admin", "readonly_admin"), as_json=True, message="仅管理员可查看通知配置")
        if denied is not None:
            return denied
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
    _sync_notify_store_from_todo_flags(saved)
    return jsonify({"ok": True, **saved})


@app.route("/api/accident/thresholds", methods=["GET", "POST"])
def api_accident_thresholds():
    if request.method == "GET":
        denied = _require_roles(("admin", "readonly_admin"), as_json=True, message="仅管理员可查看阈值配置")
        if denied is not None:
            return denied
        meta = load_overdue_thresholds_meta()
        return jsonify(
            {
                "ok": True,
                "can_edit": _is_admin_request(),
                "defaults": list(DEFAULT_OVERDUE_THRESHOLDS),
                **meta,
            }
        )
    denied = _require_admin_guard(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "请求参数格式不正确"}), 400
    actor = _current_notify_actor()
    if str(payload.get("action") or "").strip().lower() == "reset":
        target_thresholds = list(DEFAULT_OVERDUE_THRESHOLDS)
    else:
        target_thresholds = payload.get("thresholds")
    try:
        saved = save_overdue_thresholds(target_thresholds, actor=actor)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _sync_notify_store_from_threshold(saved["thresholds"][0], actor=actor)
    return jsonify({"ok": True, "defaults": list(DEFAULT_OVERDUE_THRESHOLDS), **saved})


@app.route("/rules/edit/<int:rule_id>", methods=["GET", "POST"])
def rules_edit(rule_id):
    if request.method == "GET":
        denied = _require_roles(("admin", "readonly_admin"), as_json=False, message="仅管理员可查看规则配置")
        if denied is not None:
            return denied
        return redirect("/notifications", code=302)

    denied = _require_admin_guard(as_json=False)
    if denied is not None:
        return denied

    rules_path = CONFIG_DIR / "rules.json"
    with open(rules_path, "r", encoding="utf-8") as f:
        all_data = json.load(f)

    rules = all_data["rules"]
    rule = next((r for r in rules if r["id"] == rule_id), None)
    if not rule:
        return redirect("/notifications", code=302)

    rule["name"] = request.form.get("name", rule["name"])
    rule["description"] = request.form.get("description", rule["description"])
    rule["enabled"] = request.form.get("enabled", "true") == "true"

    if rule_id == 1:
        for i, lv in enumerate(rule.get("levels", [])):
            th = int(request.form.get(f"level_{i}_threshold", lv["threshold"]))
            lv["threshold"] = th
            lv["label"] = f"{th}天超期"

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

    if rule_id == 1 and rule.get("levels"):
        _sync_notify_store_from_threshold(
            int(rule["levels"][0]["threshold"]),
            enabled=bool(rule["enabled"]),
            actor=_current_notify_actor(),
        )

    return redirect("/notifications", code=303)


@app.route("/data")
def data_page():
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权查看单车工单明细",
    )
    if denied is not None:
        return denied

    role = _effective_role()
    is_store_role = role == "store"
    allowed_stores = set(_session_store_codes()) if is_store_role else set()
    if is_store_role and not allowed_stores:
        return render_template(
            "data.html",
            snap_info=None,
            overdue=[],
            alert_history={},
            store_scope_empty=True,
        )

    snapshot = _find_latest_snapshot()
    if not snapshot:
        return render_template(
            "data.html",
            snap_info=None,
            overdue=[],
            alert_history={},
            store_scope_empty=False,
        )

    stores_config = load_stores_config()
    local_by_code, local_by_name = _build_local_store_indexes(stores_config)

    raw_records = [
        r for r in apply_store_groups_to_records(snapshot.get("records", []))
        if r.get("_store_group_status") != "non_store"
    ]
    if is_store_role:
        records = [
            r
            for r in raw_records
            if _record_in_store_scope(
                r, allowed_stores, local_by_code=local_by_code, local_by_name=local_by_name
            )
        ]
    else:
        records = raw_records

    active = [r for r in records if not r.get("is_qc_completed") and r.get("current_stage") != "已作废"]
    alert_levels = get_overdue_levels()
    min_threshold = min((lv["threshold"] for lv in alert_levels), default=7)
    overdue = [r for r in active if r.get("days_in_shop", 0) >= min_threshold]
    overdue.sort(key=lambda r: r.get("days_in_shop", 0), reverse=True)

    host_hdr = _entity_host_header()
    overdue_vins = [
        str(v.get("vin") or "").strip().upper()
        for v in overdue
        if str(v.get("vin") or "").strip()
    ]
    entity_lookup = (
        _lookup_vehicles_owners(vins=overdue_vins, host_header=host_hdr)
        if overdue_vins
        else {"by_vin": {}, "by_owner": {}}
    )
    by_vin = entity_lookup.get("by_vin") or {}

    for v in overdue:
        days = v.get("days_in_shop", 0)
        for lv in reversed(alert_levels):
            if days >= lv["threshold"]:
                v["level_icon"] = lv["icon"]
                v["level_label"] = lv["label"]
                v["level_color"] = lv.get("color", "yellow")
                break
        fallback_owner = str(
            v.get("owner_name") or v.get("customer_name") or v.get("sender_name") or ""
        ).strip()
        entity_fields = _resolve_vin_owner_fields(
            v.get("vin"),
            by_vin,
            host_header=host_hdr,
            fallback_owner_name=fallback_owner,
        )
        entity_fields["owner_name"] = mask_sensitive_text(entity_fields.get("owner_name") or "")
        v.update(entity_fields)
        canon_code, canon_name = _resolve_store_ref(
            v.get("store_code"),
            v.get("store_name"),
            local_by_code=local_by_code,
            local_by_name=local_by_name,
        )
        v["store_code_canon"] = canon_code
        v["store_href"] = _local_store_href(canon_code)
        if canon_name and not v.get("store_name"):
            v["store_name"] = canon_name
        if v.get("sender_phone"):
            v["sender_phone"] = mask_phone(v.get("sender_phone"))
        for text_key in ("store_name", "region", "vehicle_model", "current_stage", "sender_name"):
            if v.get(text_key):
                v[text_key] = mask_sensitive_text(v.get(text_key))

    snap_info = {
        "date": snapshot.get("snapshot_date", ""),
        "total": len(records),
        "active": len(active),
        "overdue": len(overdue),
        "regions": len(set(r.get("region", "") for r in active)),
        "stores": len(set(r.get("store_code", "") for r in active)),
    }

    alert_history = _load_alert_history()
    return render_template(
        "data.html",
        snap_info=snap_info,
        overdue=overdue,
        alert_history=alert_history,
        min_threshold=min_threshold,
        store_scope_empty=False,
    )


_STORE_REPORT_NAME_RE = re.compile(r"^store_([^_]+)_.*\.xlsx$", re.IGNORECASE)


def _store_report_allowed(filename: str, allowed_codes: set[str]) -> bool:
    if not allowed_codes:
        return False
    m = _STORE_REPORT_NAME_RE.match(str(filename or "").strip())
    if not m:
        return False
    file_code = m.group(1).strip().upper()
    if file_code in allowed_codes:
        return True
    canon, _ = _resolve_store_ref(file_code, "")
    return bool(canon and canon in allowed_codes)


@app.route("/reports")
def reports_page():
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权查看报表下载",
    )
    if denied is not None:
        return denied
    role = _effective_role()
    all_reports = _list_reports()
    if role == "store":
        allowed = set(_session_store_codes())
        reports = [r for r in all_reports if _store_report_allowed(r["name"], allowed)]
        return render_template(
            "reports.html",
            reports=reports,
            store_scope_empty=not allowed,
            can_export_own_store=bool(allowed),
        )
    return render_template(
        "reports.html",
        reports=all_reports,
        store_scope_empty=False,
        can_export_own_store=False,
    )


@app.route("/reports/export-my-stores")
def reports_export_my_stores():
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权导出报表",
    )
    if denied is not None:
        return denied
    role = _effective_role()
    allowed = set(_session_store_codes()) if role == "store" else set()
    if role == "store" and not allowed:
        abort(403, description="当前账号未绑定门店，无法导出本店报表")

    import openpyxl

    snapshot = _find_latest_snapshot()
    stores_config = load_stores_config()
    local_by_code, local_by_name = _build_local_store_indexes(stores_config)
    snap_date = str((snapshot or {}).get("snapshot_date") or beijing_strftime("%Y-%m-%d"))
    raw_records = (
        [
            r for r in apply_store_groups_to_records(snapshot.get("records", []))
            if r.get("_store_group_status") != "non_store"
        ]
        if snapshot
        else []
    )
    if role == "store":
        records = [
            r
            for r in raw_records
            if _record_in_store_scope(
                r, allowed, local_by_code=local_by_code, local_by_name=local_by_name
            )
        ]
    else:
        records = raw_records
    active = [r for r in records if not r.get("is_qc_completed") and r.get("current_stage") != "已作废"]
    active.sort(key=lambda r: int(r.get("days_in_shop") or 0), reverse=True)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "本店在修事故车明细"
    ws.append(["门店编码", "门店名称", "区域", "VIN", "车型", "进店时间", "在店天数", "当前节点"])
    for r in active:
        ws.append([
            str(r.get("store_code") or "").strip(),
            mask_sensitive_text(str(r.get("store_name") or "").strip()),
            mask_sensitive_text(str(r.get("region") or "").strip()),
            str(r.get("vin") or "").strip().upper(),
            mask_sensitive_text(str(r.get("vehicle_model") or "").strip()),
            str(r.get("entry_date") or "").strip(),
            int(r.get("days_in_shop") or 0),
            mask_sensitive_text(str(r.get("current_stage") or "").strip()),
        ])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"store_accident_orders_{snap_date}.xlsx",
    )


@app.route("/reports/download/<filename>")
def reports_download(filename):
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权下载报表",
    )
    if denied is not None:
        return denied
    if _effective_role() == "store":
        if not _store_report_allowed(filename, set(_session_store_codes())):
            abort(403, description="门店角色仅可下载本店报表文件")
    return send_from_directory(str(REPORTS_DIR), filename)


def _national_items_for_ui(stores_config: dict | None = None) -> list[dict]:
    from feishu_client import cached_open_id

    cfg = stores_config if isinstance(stores_config, dict) else load_stores_config()
    national = cfg.get("national_recipients", {})
    items: list[dict] = []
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
            items.append({"key": str(key), "name": str(key), "open_id": open_id, "resolved": bool(open_id)})
    return items


def _upsert_national_recipient(
    *,
    name: str,
    orig_key: str = "",
    open_id: str = "",
    phone: str = "",
) -> tuple[bool, str]:
    clean_name = str(name or "").strip()
    clean_orig = str(orig_key or "").strip()
    clean_oid = str(open_id or "").strip()
    clean_phone = str(phone or "").replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "").strip()
    if not clean_name:
        return False, "请填写姓名"

    stores_data = _load_stores_json()
    national = stores_data.get("national_recipients", {})
    if not isinstance(national, dict):
        national = {}

    prev_val = national.get(clean_orig) if clean_orig else national.get(clean_name)
    prev_phone = ""
    prev_oid = ""
    if isinstance(prev_val, dict):
        prev_phone = str(prev_val.get("phone") or "").strip()
        prev_oid = str(prev_val.get("open_id") or "").strip()
    elif isinstance(prev_val, str):
        prev_phone = prev_val.strip()

    eff_phone = clean_phone or prev_phone
    eff_oid = clean_oid or prev_oid
    if not eff_oid and eff_phone:
        from feishu_client import resolve_phone_to_open_id

        try:
            eff_oid = resolve_phone_to_open_id(eff_phone) or ""
        except Exception:  # noqa: BLE001
            eff_oid = ""
    elif clean_phone and clean_phone != prev_phone and not clean_oid:
        from feishu_client import resolve_phone_to_open_id

        try:
            resolved_new = resolve_phone_to_open_id(clean_phone) or ""
            if resolved_new:
                eff_oid = resolved_new
        except Exception:  # noqa: BLE001
            pass

    if not eff_oid and not eff_phone:
        return False, "请从员工目录选择人员，或填写 11 位手机号"

    if clean_orig and clean_orig != clean_name:
        national.pop(clean_orig, None)
    national[clean_name] = {"phone": eff_phone, "open_id": eff_oid}
    stores_data["national_recipients"] = national
    _save_stores_json(stores_data)
    return True, ""


def _delete_national_recipient(key: str) -> bool:
    clean_key = str(key or "").strip()
    if not clean_key:
        return False
    stores_data = _load_stores_json()
    national = stores_data.get("national_recipients", {})
    if isinstance(national, dict) and clean_key in national:
        national.pop(clean_key, None)
        stores_data["national_recipients"] = national
        _save_stores_json(stores_data)
        return True
    return False


def _upsert_store_contact_override(
    *,
    store_code: str,
    manager_name: str = "",
    open_id: str = "",
    phone: str = "",
    action: str = "save",
) -> tuple[bool, str, dict]:
    clean_code = str(store_code or "").strip().upper()
    if not clean_code:
        return False, "缺少门店编码", {}

    stores_data = _load_stores_json()
    overrides = stores_data.get("store_contact_overrides")
    if not isinstance(overrides, dict):
        overrides = {}

    if action == "clear":
        overrides[clean_code] = {"service_manager": {"name": "", "phone": "", "open_id": ""}, "service_managers": []}
        stores_data["store_contact_overrides"] = overrides
        _save_stores_json(stores_data)
        return True, "", {"code": clean_code, "manager": "", "manager_ok": False}

    clean_name = str(manager_name or "").strip()
    clean_oid = str(open_id or "").strip()
    clean_phone = str(phone or "").replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "").strip()
    if not clean_name:
        return False, "请输入售后负责人姓名", {}
    if not clean_oid and clean_phone:
        from feishu_client import resolve_phone_to_open_id

        try:
            clean_oid = resolve_phone_to_open_id(clean_phone) or ""
        except Exception:  # noqa: BLE001
            clean_oid = ""
    if not clean_oid and not clean_phone:
        return False, "请从员工目录选择人员，或填写 11 位手机号", {}

    person = {"name": clean_name, "phone": clean_phone, "open_id": clean_oid}
    overrides[clean_code] = {"service_manager": person, "service_managers": [person]}
    stores_data["store_contact_overrides"] = overrides
    _save_stores_json(stores_data)
    return True, "", {
        "code": clean_code,
        "manager": mask_sensitive_text(clean_name),
        "open_id": clean_oid,
        "manager_ok": bool(clean_oid or clean_phone),
    }


@app.route("/contacts")
def contacts_page():
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor"),
        as_json=False,
        message="当前账号无权查看门店联系人",
    )
    if denied is not None:
        return denied

    stores_config = load_stores_config()
    stores = stores_config.get("stores", {})
    local_by_code, local_by_name = _build_local_store_indexes(stores_config)

    store_list = []
    for code, info in stores.items():
        manager = info.get("service_manager") or {}
        supervisor = info.get("supervisor") or {}
        canon_code, canon_name = _resolve_store_ref(
            code,
            info.get("name", ""),
            local_by_code=local_by_code,
            local_by_name=local_by_name,
        )
        eff_code = canon_code or str(code or "").strip().upper()
        region_val = str(info.get("region", "") or "").strip()
        store_list.append(
            {
                "code": eff_code or code,
                "store_href": _local_store_href(eff_code),
                "name": mask_sensitive_text(info.get("name", "") or canon_name),
                "region": mask_sensitive_text(region_val),
                "supervisor": mask_sensitive_text(supervisor.get("name", "")),
                "manager": mask_sensitive_text(manager.get("name", "")),
                "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
            }
        )
    store_list.sort(key=lambda s: (s["region"], s["code"]))

    return render_template(
        "contacts.html",
        store_list=store_list,
    )


_STORE_CONTACTS_READONLY_MSG = "门店联系人仅支持只读查看，请前往「猛士联络人」中台维护"


@app.route("/api/contacts/store", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@app.route("/api/contacts/store/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_contacts_store_update(subpath: str = ""):
    del subpath
    return jsonify(
        {
            "ok": False,
            "error": _STORE_CONTACTS_READONLY_MSG,
            "message": _STORE_CONTACTS_READONLY_MSG,
        }
    ), 403


@app.route("/stores/<store_code>")
def store_detail_page(store_code: str):
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权查看单店工单明细",
    )
    if denied is not None:
        return denied

    raw_code = str(store_code or "").strip().upper()
    host_hdr = _entity_host_header()
    stores_config = load_stores_config()
    local_by_code, local_by_name = _build_local_store_indexes(stores_config)

    detail = _lookup_store_detail(raw_code, host_header=host_hdr)
    detail_code = str(detail.get("code") or "").strip().upper()
    canon_code = detail_code or raw_code
    local_store = local_by_code.get(canon_code) or local_by_code.get(raw_code)
    if local_store is None and detail.get("name"):
        local_store = local_by_name.get(str(detail.get("name") or "").strip())

    if _effective_role() == "store":
        store_name_probe = str(detail.get("name") or (local_store or {}).get("name") or "").strip()
        if not (
            _can_read_store(canon_code, store_name_probe, local_by_code=local_by_code, local_by_name=local_by_name)
            or _can_read_store(raw_code, store_name_probe, local_by_code=local_by_code, local_by_name=local_by_name)
        ):
            abort(403, description="门店角色仅可查看所属门店数据")

    match_codes = {c for c in (raw_code, canon_code, str((local_store or {}).get("code") or "").strip().upper()) if c}
    legacy_code = str(detail.get("legacy_code") or "").strip().upper()
    if legacy_code:
        match_codes.add(legacy_code)

    store_name = mask_sensitive_text(
        str(detail.get("name") or (local_store or {}).get("name") or "").strip()
    )
    store_region = mask_sensitive_text(
        str(detail.get("region") or (local_store or {}).get("region") or "").strip()
    )
    supervisor_name = mask_sensitive_text(
        str(((local_store or {}).get("supervisor") or {}).get("name") or detail.get("supervisor_name") or "").strip()
    )
    service_manager_names = _extract_manager_names(local_store, detail)

    # 1) 本店当前在修与超期事故车工单
    snapshot = _find_latest_snapshot()
    alert_levels = get_overdue_levels()
    min_threshold = min((lv["threshold"] for lv in alert_levels), default=7)
    severe_threshold = alert_levels[1]["threshold"] if len(alert_levels) >= 2 else max(min_threshold, 10)
    alert_history = _load_alert_history()

    orders: list[dict] = []
    store_order_vins: set[str] = set()
    snapshot_date = ""
    if snapshot:
        snapshot_date = str(snapshot.get("snapshot_date") or "")
        all_records = [
            r for r in apply_store_groups_to_records(snapshot.get("records", []))
            if r.get("_store_group_status") != "non_store"
        ]
        for rec in all_records:
            if rec.get("is_qc_completed") or rec.get("current_stage") == "已作废":
                continue
            r_code, r_name = _resolve_store_ref(
                rec.get("store_code"),
                rec.get("store_name"),
                local_by_code=local_by_code,
                local_by_name=local_by_name,
            )
            raw_rec_code = str(rec.get("store_code") or "").strip().upper()
            matched = (
                (r_code and r_code in match_codes)
                or (raw_rec_code and raw_rec_code in match_codes)
                or (store_name and r_name and r_name == store_name)
            )
            if not matched:
                continue
            row = dict(rec)
            days = int(row.get("days_in_shop") or 0)
            row["days_in_shop"] = days
            row["is_overdue"] = days >= min_threshold
            row["level_label"] = ""
            row["level_color"] = ""
            for lv in reversed(alert_levels):
                if days >= lv["threshold"]:
                    row["level_label"] = lv["label"]
                    row["level_color"] = lv.get("color", "yellow")
                    break
            vin_u = str(row.get("vin") or "").strip().upper()
            if vin_u:
                store_order_vins.add(vin_u)
            if not store_name and row.get("store_name"):
                store_name = mask_sensitive_text(str(row.get("store_name") or "").strip())
            if not store_region and row.get("region"):
                store_region = mask_sensitive_text(str(row.get("region") or "").strip())
            orders.append(row)

    orders.sort(key=lambda r: (int(r.get("days_in_shop") or 0), str(r.get("vin") or "")), reverse=True)

    # 2) 本店近期告警与通知记录
    raw_logs = _load_recent_logs(200)
    candidate_vins = set(store_order_vins)
    for lg in raw_logs:
        v = str(lg.get("vin") or "").strip().upper()
        if v:
            candidate_vins.add(v)
    entity_lookup = (
        _lookup_vehicles_owners(vins=sorted(candidate_vins), host_header=host_hdr)
        if candidate_vins
        else {"by_vin": {}, "by_owner": {}}
    )
    by_vin = entity_lookup.get("by_vin") or {}

    for row in orders:
        fallback_owner = str(
            row.get("owner_name") or row.get("customer_name") or row.get("sender_name") or ""
        ).strip()
        entity_fields = _resolve_vin_owner_fields(
            row.get("vin"),
            by_vin,
            host_header=host_hdr,
            fallback_owner_name=fallback_owner,
        )
        entity_fields["owner_name"] = mask_sensitive_text(entity_fields.get("owner_name") or "")
        row.update(entity_fields)
        if row.get("sender_phone"):
            row["sender_phone"] = mask_phone(row.get("sender_phone"))
        for text_key in ("store_name", "region", "vehicle_model", "current_stage", "sender_name"):
            if row.get(text_key):
                row[text_key] = mask_sensitive_text(row.get(text_key))

    store_logs: list[dict] = []
    for log in reversed(raw_logs):
        vin_u = str(log.get("vin") or "").strip().upper()
        vinfo = by_vin.get(vin_u) if vin_u and isinstance(by_vin.get(vin_u), dict) else {}
        log_sc_raw = str(log.get("store_code") or "").strip().upper()
        log_sc_canon, _ = _resolve_store_ref(
            log.get("store_code"),
            log.get("store_name"),
            local_by_code=local_by_code,
            local_by_name=local_by_name,
        )
        v_store_code = str(vinfo.get("store_code") or "").strip().upper()
        matched_log = (
            (log_sc_raw and log_sc_raw in match_codes)
            or (log_sc_canon and log_sc_canon in match_codes)
            or (vin_u and vin_u in store_order_vins)
            or (v_store_code and v_store_code in match_codes)
        )
        if not matched_log:
            continue
        item = dict(log)
        item["recipient_name"] = mask_sensitive_text(
            resolve_person_name(
                open_id=str(item.get("open_id") or ""),
                phone=str(item.get("phone") or ""),
                name=str(item.get("recipient_name") or ""),
                stores_config=stores_config,
            )
            or "外部接收人"
        )
        if item.get("phone"):
            item["phone"] = mask_phone(item.get("phone"))
        if item.get("error"):
            item["error"] = mask_sensitive_text(item.get("error"))
        if item.get("todo_error"):
            item["todo_error"] = mask_sensitive_text(item.get("todo_error"))
        entity_fields = _resolve_vin_owner_fields(
            item.get("vin"),
            by_vin,
            host_header=host_hdr,
        )
        entity_fields["owner_name"] = mask_sensitive_text(entity_fields.get("owner_name") or "")
        item.update(entity_fields)
        store_logs.append(item)
        if len(store_logs) >= 30:
            break

    raw_status = str(
        detail.get("store_status") or detail.get("status") or (local_store or {}).get("status") or ""
    ).strip().lower()
    is_known = bool(detail.get("found") or local_store or orders or store_logs)
    if raw_status == "retired":
        store_status = "retired"
    elif is_known:
        store_status = "active"
    else:
        store_status = "unknown"

    store_info = {
        "code": canon_code or raw_code,
        "name": store_name,
        "full_name": mask_sensitive_text(str(detail.get("full_name") or "").strip()),
        "region": store_region,
        "store_type": mask_sensitive_text(str(detail.get("store_type") or "").strip()),
        "store_func": mask_sensitive_text(str(detail.get("store_func") or "").strip()),
        "province": mask_sensitive_text(str(detail.get("province") or (local_store or {}).get("province") or "").strip()),
        "city": mask_sensitive_text(str(detail.get("city") or (local_store or {}).get("city") or "").strip()),
        "supervisor_name": supervisor_name,
        "service_manager_names": service_manager_names,
        "status": store_status,
        "is_known": is_known,
    }
    cross_links = _build_store_cross_links(
        store_info["code"],
        current_system="accident",
        host_header=host_hdr,
    )
    stats = {
        "active_count": len(orders),
        "overdue_count": sum(1 for o in orders if o.get("is_overdue")),
        "severe_count": sum(1 for o in orders if int(o.get("days_in_shop") or 0) >= severe_threshold),
        "log_count": len(store_logs),
        "min_threshold": min_threshold,
        "severe_threshold": severe_threshold,
        "snapshot_date": snapshot_date,
    }

    return render_template(
        "store_detail.html",
        store=store_info,
        cross_links=cross_links,
        stats=stats,
        orders=orders,
        store_logs=store_logs,
        alert_history=alert_history,
    )


@app.route("/api/contacts/national", methods=["GET", "POST"])
def api_contacts_national():
    if request.method == "GET":
        denied = _require_roles(("admin", "readonly_admin"), as_json=True, message="仅管理员可查看全国收件人接口")
        if denied is not None:
            return denied
        stores_config = load_stores_config()
        return jsonify(
            {
                "ok": True,
                "items": _national_items_for_ui(stores_config),
                "staff_options": build_staff_directory(stores_config),
                "can_edit": _is_admin_request(),
            }
        )
    denied = _require_admin_guard(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "请求参数格式不正确"}), 400
    ok, err = _upsert_national_recipient(
        name=str(payload.get("name") or payload.get("key") or ""),
        orig_key=str(payload.get("orig_key") or ""),
        open_id=str(payload.get("open_id") or ""),
        phone=str(payload.get("phone") or ""),
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "items": _national_items_for_ui()})


@app.route("/api/contacts/national/delete", methods=["POST"])
def api_contacts_national_delete():
    denied = _require_admin_guard(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True) or {}
    key = str(payload.get("key") or payload.get("name") or "").strip()
    if not key:
        return jsonify({"ok": False, "error": "未指定要删除的收件人"}), 400
    _delete_national_recipient(key)
    return jsonify({"ok": True, "items": _national_items_for_ui()})


@app.route("/contacts/national/add", methods=["POST"])
def contacts_national_add():
    denied = _require_admin_guard(as_json=False)
    if denied is not None:
        return denied
    _upsert_national_recipient(
        name=str(request.form.get("key") or request.form.get("name") or ""),
        orig_key=str(request.form.get("orig_key") or ""),
        open_id=str(request.form.get("open_id") or ""),
        phone=str(request.form.get("phone") or ""),
    )
    return redirect("/notifications", code=303)


@app.route("/contacts/national/delete", methods=["POST"])
def contacts_national_delete():
    denied = _require_admin_guard(as_json=False)
    if denied is not None:
        return denied
    _delete_national_recipient(str(request.form.get("key") or request.form.get("name") or ""))
    return redirect("/notifications", code=303)


# ── API 路由 ──────────────────────────────────────────────
@app.route("/api/status")
def api_status():
    role = _effective_role()
    snapshot = _find_latest_snapshot()
    alert_history = _load_alert_history()
    hub_info = get_hub_status()
    show_logs = role in ("admin", "readonly_admin", "supervisor")

    return jsonify(
        {
            "mode": scheduler_state["mode"],
            "dms_hub": hub_info,
            "snapshot_date": snapshot.get("snapshot_date", "") if snapshot else (hub_info.get("snapshot_date") or ""),
            "task_running": task_status["running"],
            "task_name": task_status["task"] if show_logs else "",
            "task_started": task_status["started_at"] if show_logs else "",
            "task_log_tail": (
                [_sanitize_ui_text(line) for line in (task_status["log_lines"][-10:] if task_status["log_lines"] else [])]
                if show_logs
                else []
            ),
            "alert_vin_count": len(alert_history) if role != "store" else 0,
            "next_fire": (
                _compute_next_fire_label()
                if (scheduler_state["mode"] == "scheduled" and _internal_scheduler_disabled())
                else scheduler_state.get("next_fire", "")
            ),
            "scheduler_started": scheduler_state.get("started_at", ""),
            "skip_crawl": bool(scheduler_state.get("skip_crawl", False)),
        }
    )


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


# ── 任务执行函数 ──────────────────────────────────────────
def _run_test_mode(test_phone=_DEFAULT_TEST_PHONE, skip_crawl=False):
    from scheduler import run_evening_reports, run_morning_alerts

    print(f"[测试模式] 所有消息发送给 {mask_phone(test_phone)}")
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
_syncing_accident_config = threading.local()


def _in_accident_config_sync() -> bool:
    return bool(getattr(_syncing_accident_config, "active", False))


def _current_notify_actor() -> str:
    sess = getattr(g, "mhero_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        raw = str(getattr(sess, "display", "") or getattr(sess, "name", "") or "").strip()
        if raw:
            resolved = resolve_person_name(phone=raw, name=raw)
            return resolved or mask_sensitive_text(raw)
    return "管理员"


def _sync_accident_todo_from_notify_rules(rules: list[dict]) -> None:
    if _accident_notify_store is None or _in_accident_config_sync():
        return
    _syncing_accident_config.active = True
    try:
        flags = _accident_notify_store.derive_todo_flags("overdue_days")
        sync_rules_json_from_notify_rules(
            rules,
            todo_flags=flags,
            actor=_current_notify_actor(),
        )
    finally:
        _syncing_accident_config.active = False


def _sync_notify_store_from_todo_flags(flags: dict[str, bool]) -> None:
    if _accident_notify_store is None or _in_accident_config_sync():
        return
    rules = _accident_notify_store.list_rules()
    target = next((r for r in rules if r.get("id") == "accident_overdue_alert"), None) or next(
        (r for r in rules if r.get("trigger_type") == "overdue_days"), None
    )
    if target is None:
        return
    updated = dict(target)
    sup = bool(flags.get("todo_for_supervisor"))
    store_flag = bool(flags.get("todo_for_store"))
    roles = [r for r in (updated.get("recipient_roles") or []) if r not in ("supervisor", "national", "admin", "store")]
    if store_flag:
        roles.append("store")
    if sup:
        roles.append("supervisor")
    if sup or store_flag:
        cur_mode = str(updated.get("delivery_mode") or "both")
        updated["delivery_mode"] = "todo" if cur_mode == "todo" else "both"
        updated["recipient_roles"] = roles
    else:
        updated["delivery_mode"] = "notify"
        if not updated.get("recipient_roles"):
            updated["recipient_roles"] = ["store"]
    _syncing_accident_config.active = True
    try:
        _accident_notify_store.upsert_rule(updated, actor=_current_notify_actor())
    finally:
        _syncing_accident_config.active = False


def _sync_notify_store_from_threshold(
    first_threshold: int,
    *,
    enabled: bool | None = None,
    actor: str = "管理员",
) -> None:
    if _accident_notify_store is None or _in_accident_config_sync():
        return
    rules = _accident_notify_store.list_rules()
    target = next((r for r in rules if r.get("id") == "accident_overdue_alert"), None) or next(
        (r for r in rules if r.get("trigger_type") == "overdue_days"), None
    )
    if target is None:
        return
    updated = dict(target)
    t_params = dict(updated.get("trigger_params") or {})
    t_params["threshold"] = int(first_threshold)
    updated["trigger_params"] = t_params
    if enabled is not None:
        updated["enabled"] = bool(enabled)
    _syncing_accident_config.active = True
    try:
        _accident_notify_store.upsert_rule(updated, actor=actor or "管理员")
    finally:
        _syncing_accident_config.active = False


def _safe_inline_json(data: object) -> str:
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("/", "\\/")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def _render_accident_thresholds_card() -> str:
    """在统一「通知管理」页面渲染事故车三级超期阈值与「全国收件人」管理卡片。"""
    try:
        meta = load_overdue_thresholds_meta()
    except Exception:  # noqa: BLE001
        meta = {"thresholds": list(DEFAULT_OVERDUE_THRESHOLDS), "updated_at": "", "updated_by": ""}
    ths = meta["thresholds"]
    t1, t2, t3 = (ths + [7, 10, 14])[:3]
    can_edit = _is_admin_request()
    stores_cfg = load_stores_config()
    national_list = _national_items_for_ui(stores_cfg)
    staff_options = build_staff_directory(stores_cfg) if can_edit else []

    updated_meta = ""
    if meta.get("updated_at"):
        actor_txt = escape(meta.get("updated_by") or "管理员")
        updated_meta = f"最近修改：{actor_txt} · {escape(meta['updated_at'])}"

    if can_edit:
        controls_html = f"""
      <div class="acc-th-grid">
        <div class="hc-field">
          <label for="acc-th-1">黄色预警阈值（天）</label>
          <input class="ant-input" id="acc-th-1" type="number" min="1" max="90" value="{t1}">
        </div>
        <div class="hc-field">
          <label for="acc-th-2">橙色预警阈值（天）</label>
          <input class="ant-input" id="acc-th-2" type="number" min="1" max="90" value="{t2}">
        </div>
        <div class="hc-field">
          <label for="acc-th-3">红色预警阈值（天）</label>
          <input class="ant-input" id="acc-th-3" type="number" min="1" max="90" value="{t3}">
        </div>
      </div>
      <div class="acc-th-actions">
        <button type="button" class="ant-btn ant-btn-primary" id="acc-th-save">
          <svg class="ai" aria-hidden="true"><use href="#i-save"/></svg>保存分级阈值
        </button>
        <button type="button" class="ant-btn" id="acc-th-reset">
          <svg class="ai" aria-hidden="true"><use href="#i-reload"/></svg>恢复默认
        </button>
        <span class="acc-th-msg" id="acc-th-msg" role="status" aria-live="polite"></span>
      </div>
"""
        reset_modal_html = """
<div class="hc-modal-mask" id="acc-th-reset-modal" role="dialog" aria-modal="true" aria-labelledby="acc-th-reset-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="acc-th-reset-title">恢复默认超期分级阈值</h3>
      <button type="button" class="ds-close" id="acc-th-reset-close" aria-label="关闭">
        <svg class="ai" aria-hidden="true"><use href="#i-close"/></svg>
      </button>
    </div>
    <div class="hc-modal-body" style="padding:24px;overflow-y:auto;overscroll-behavior:contain;">
      <p class="hc-confirm-desc">确认将事故车超期分级阈值恢复为默认配置（黄色 7 天、橙色 10 天、红色 14 天）吗？</p>
    </div>
    <div class="hc-modal-foot">
      <button type="button" class="ant-btn" id="acc-th-reset-cancel">取消</button>
      <button type="button" class="ant-btn ant-btn-primary" id="acc-th-reset-confirm">确认恢复默认</button>
    </div>
  </div>
</div>
<script>
(function(){
  var saveBtn = document.getElementById('acc-th-save');
  var resetBtn = document.getElementById('acc-th-reset');
  var msgEl = document.getElementById('acc-th-msg');
  var metaEl = document.getElementById('acc-th-meta');
  var modal = document.getElementById('acc-th-reset-modal');
  function lockScroll(locked) {
    if (window.MheroModalLock && typeof window.MheroModalLock.sync === 'function') {
      window.MheroModalLock.sync();
      return;
    }
    document.body.style.overflow = locked ? 'hidden' : '';
    document.documentElement.style.overflow = locked ? 'hidden' : '';
  }
  function setMsg(text, isErr) {
    if (msgEl) {
      msgEl.textContent = text || '';
      msgEl.style.color = isErr ? '#dc2626' : '#15803d';
    }
    if (text && text !== '正在保存…' && window.MheroFeedback) {
      window.MheroFeedback.toast(text, isErr ? 'error' : 'success');
    }
  }
  async function submitThresholds(body) {
    setMsg('正在保存…', false);
    try {
      var resp = await fetch('/api/accident/thresholds', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '保存失败');
      var arr = data.thresholds || [7, 10, 14];
      var i1 = document.getElementById('acc-th-1');
      var i2 = document.getElementById('acc-th-2');
      var i3 = document.getElementById('acc-th-3');
      if (i1) i1.value = arr[0];
      if (i2) i2.value = arr[1];
      if (i3) i3.value = arr[2];
      if (metaEl && data.updated_at) {
        metaEl.textContent = '最近修改：' + (data.updated_by || '管理员') + ' · ' + data.updated_at;
      }
      setMsg('已保存分级阈值（' + arr.join(' / ') + ' 天）', false);
    } catch (err) {
      setMsg(err.message || '保存失败', true);
    }
  }
  if (saveBtn) {
    saveBtn.addEventListener('click', function(){
      var t1 = Number((document.getElementById('acc-th-1') || {}).value);
      var t2 = Number((document.getElementById('acc-th-2') || {}).value);
      var t3 = Number((document.getElementById('acc-th-3') || {}).value);
      if (!(t1 >= 1 && t1 < t2 && t2 < t3 && t3 <= 90)) {
        setMsg('请填写严格递增的 1 ~ 90 天整数阈值（黄色 < 橙色 < 红色）', true);
        return;
      }
      submitThresholds({ thresholds: [t1, t2, t3] });
    });
  }
  function openModal() {
    if (!modal) return;
    modal.classList.add('is-open');
    lockScroll(true);
  }
  function closeModal() {
    if (!modal) return;
    modal.classList.remove('is-open');
    lockScroll(false);
  }
  if (resetBtn && modal) {
    resetBtn.addEventListener('click', openModal);
    var c1 = document.getElementById('acc-th-reset-close');
    var c2 = document.getElementById('acc-th-reset-cancel');
    var okBtn = document.getElementById('acc-th-reset-confirm');
    if (c1) c1.addEventListener('click', closeModal);
    if (c2) c2.addEventListener('click', closeModal);
    modal.addEventListener('click', function(e){ if (e.target === modal) closeModal(); });
    document.addEventListener('keydown', function(e){
      if (e.key === 'Escape' && modal.classList.contains('is-open')) closeModal();
    });
    if (okBtn) okBtn.addEventListener('click', function(){
      closeModal();
      submitThresholds({ action: 'reset' });
    });
  }
})();
</script>
"""
    else:
        controls_html = f"""
      <div class="acc-th-readonly">
        <span class="hc-tag hc-tag-todo">黄色预警：≥ {t1} 天</span>
        <span class="hc-tag hc-tag-todo">橙色预警：≥ {t2} 天</span>
        <span class="hc-tag hc-tag-off" style="background:#fee2e2;color:#b91c1c;">红色预警：≥ {t3} 天</span>
      </div>
"""
        reset_modal_html = ""

    meta_right = (
        f'<span class="acc-th-meta" id="acc-th-meta">{updated_meta}</span>'
        if updated_meta
        else ('<span class="ant-tag" id="acc-th-meta">只读</span>' if not can_edit else '<span class="acc-th-meta" id="acc-th-meta"></span>')
    )

    # 全国收件人表格行（严格只显示姓名与匹配状态，严禁展示明文或脱敏手机号）
    nat_rows_parts: list[str] = []
    for item in national_list:
        nm_esc = escape(str(item.get("name") or ""), quote=True)
        oid_esc = escape(str(item.get("open_id") or ""), quote=True)
        status_tag = (
            '<span class="hc-tag hc-tag-on">已匹配</span>'
            if item.get("resolved")
            else '<span class="hc-tag hc-tag-off">待匹配</span>'
        )
        ops_td = (
            f'<td><div class="acc-nat-actions">'
            f'<button type="button" class="ant-btn ant-btn-sm" data-nat-edit="{nm_esc}" data-nat-oid="{oid_esc}">编辑</button>'
            f'<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-nat-del="{nm_esc}">删除</button>'
            f"</div></td>"
            if can_edit
            else ""
        )
        nat_rows_parts.append(f"<tr><td>{nm_esc}</td><td>{status_tag}</td>{ops_td}</tr>")
    if nat_rows_parts:
        nat_tbody_html = "".join(nat_rows_parts)
    else:
        colspan = 3 if can_edit else 2
        nat_tbody_html = f'<tr><td colspan="{colspan}" style="color:var(--color-text-secondary,#737373);">暂无全国收件人</td></tr>'

    nat_head_right = (
        '<button type="button" class="ant-btn ant-btn-primary ant-btn-sm" id="btn-nat-add">'
        '<svg class="ai" aria-hidden="true"><use href="#i-plus"/></svg>新增全国收件人</button>'
        if can_edit
        else '<span class="ant-tag">只读</span>'
    )
    nat_ops_th = "<th>操作</th>" if can_edit else ""

    if can_edit:
        staff_json = _safe_inline_json(staff_options)
        nat_modal_and_js = f"""
<div class="hc-modal-mask" id="nat-modal" role="dialog" aria-modal="true" aria-labelledby="nat-modal-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="nat-modal-title">新增全国收件人</h3>
      <button type="button" class="ds-close" id="nat-modal-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <form id="nat-form" data-feedback-off>
      <div class="hc-modal-body">
        <input type="hidden" id="nat-orig-key" value="">
        <input type="hidden" id="nat-open-id" value="">
        <div class="hc-field" id="nat-staff-wrap">
          <label for="nat-staff-search">从员工目录选择</label>
          <input class="ant-input" type="text" id="nat-staff-search" placeholder="输入姓名、区域或门店筛选">
          <div class="acc-nat-staff-list" id="nat-staff-list"></div>
        </div>
        <div class="hc-field">
          <label for="nat-name">姓名</label>
          <input class="ant-input" type="text" id="nat-name" placeholder="请输入姓名" required>
        </div>
        <details class="acc-nat-ext-box" id="nat-ext-details">
          <summary>+ 维护外部人员手机号（选填）</summary>
          <div class="hc-field" style="margin-top:10px;">
            <label for="nat-phone">手机号</label>
            <input class="ant-input" type="text" id="nat-phone" placeholder="11 位手机号（仅用于匹配飞书账号）">
          </div>
        </details>
        <div class="acc-nat-err" id="nat-err" role="alert"></div>
      </div>
      <div class="hc-modal-foot">
        <button type="button" class="ant-btn" id="nat-modal-cancel">取消</button>
        <button type="submit" class="ant-btn ant-btn-primary" id="nat-modal-save">保存</button>
      </div>
    </form>
  </div>
</div>
<script type="application/json" id="nat-staff-boot">{staff_json}</script>
<script>
(function(){{
  var staffBoot = document.getElementById('nat-staff-boot');
  var staffList = [];
  try {{ staffList = JSON.parse(staffBoot ? staffBoot.textContent : '[]') || []; }} catch (_e) {{ staffList = []; }}

  var modal = document.getElementById('nat-modal');
  var form = document.getElementById('nat-form');
  var tbody = document.getElementById('nat-tbody');
  var countEl = document.getElementById('nat-count');
  var titleEl = document.getElementById('nat-modal-title');
  var origEl = document.getElementById('nat-orig-key');
  var oidEl = document.getElementById('nat-open-id');
  var nameEl = document.getElementById('nat-name');
  var phoneEl = document.getElementById('nat-phone');
  var searchEl = document.getElementById('nat-staff-search');
  var listBox = document.getElementById('nat-staff-list');
  var extDetails = document.getElementById('nat-ext-details');
  var errEl = document.getElementById('nat-err');
  if (!modal || !form || !tbody) return;

  function esc(s) {{
    return String(s == null ? '' : s).replace(/[&<>"']/g, function(ch){{
      return ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[ch];
    }});
  }}
  function syncScrollLock() {{
    if (window.MheroModalLock && typeof window.MheroModalLock.sync === 'function') {{
      window.MheroModalLock.sync();
      return;
    }}
    var anyOpen = !!document.querySelector('.hc-modal-mask.is-open');
    document.body.style.overflow = anyOpen ? 'hidden' : '';
    document.documentElement.style.overflow = anyOpen ? 'hidden' : '';
  }}
  function showErr(msg) {{
    if (!errEl) return;
    errEl.textContent = msg || '';
    errEl.style.display = msg ? '' : 'none';
  }}
  function renderStaff(query) {{
    if (!listBox) return;
    var q = String(query || '').trim().toLowerCase();
    var filtered = staffList.filter(function(item){{
      if (!q) return true;
      return (item.name + ' ' + item.role_label + ' ' + item.region + ' ' + item.store_name).toLowerCase().indexOf(q) !== -1;
    }}).slice(0, 60);
    if (!filtered.length) {{
      listBox.innerHTML = '<div style="padding:10px 12px;font-size:13px;color:var(--color-text-secondary,#737373);">未找到匹配人员</div>';
      return;
    }}
    var curOid = oidEl ? oidEl.value : '';
    listBox.innerHTML = filtered.map(function(it){{
      var sub = [it.role_label, it.region, it.store_name].filter(Boolean).join(' · ');
      var sel = curOid && curOid === it.open_id ? ' is-selected' : '';
      return '<button type="button" class="acc-nat-staff-item' + sel + '" data-pick-oid="' + esc(it.open_id) + '" data-pick-name="' + esc(it.name) + '">' +
        '<span>' + esc(it.name) + '</span>' +
        '<span class="acc-nat-staff-sub">' + esc(sub) + '</span>' +
        '</button>';
    }}).join('');
  }}
  function renderRows(items) {{
    if (countEl) countEl.textContent = String((items || []).length);
    if (!items || !items.length) {{
      tbody.innerHTML = '<tr><td colspan="3" style="color:var(--color-text-secondary,#737373);">暂无全国收件人</td></tr>';
      return;
    }}
    tbody.innerHTML = items.map(function(it){{
      var badge = it.resolved ? '<span class="hc-tag hc-tag-on">已匹配</span>' : '<span class="hc-tag hc-tag-off">待匹配</span>';
      return '<tr>' +
        '<td>' + esc(it.name) + '</td>' +
        '<td>' + badge + '</td>' +
        '<td><div class="acc-nat-actions">' +
          '<button type="button" class="ant-btn ant-btn-sm" data-nat-edit="' + esc(it.name) + '" data-nat-oid="' + esc(it.open_id || '') + '">编辑</button>' +
          '<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-nat-del="' + esc(it.name) + '">删除</button>' +
        '</div></td></tr>';
    }}).join('');
  }}
  function openModal(mode, name, openId) {{
    titleEl.textContent = mode === 'edit' ? ('编辑全国收件人：' + name) : '新增全国收件人';
    origEl.value = mode === 'edit' ? (name || '') : '';
    oidEl.value = openId || '';
    nameEl.value = name || '';
    phoneEl.value = '';
    searchEl.value = '';
    if (extDetails) extDetails.open = false;
    showErr('');
    renderStaff('');
    modal.classList.add('is-open');
    syncScrollLock();
  }}
  function closeModal() {{
    modal.classList.remove('is-open');
    syncScrollLock();
  }}
  async function confirmDelete(key) {{
    var ok = false;
    if (window.MheroFeedback && typeof window.MheroFeedback.confirm === 'function') {{
      ok = await window.MheroFeedback.confirm({{
        title: '确认删除全国收件人',
        content: '确认删除全国收件人「' + key + '」吗？',
        type: 'error',
        danger: true,
        okText: '确认删除',
        cancelText: '取消'
      }});
    }}
    if (!ok) return;
    try {{
      var resp = await fetch('/api/contacts/national/delete', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ key: key }})
      }});
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '删除失败');
      renderRows(data.items || []);
      if (window.MheroFeedback) window.MheroFeedback.toast('已删除全国收件人', 'success');
    }} catch (err) {{
      if (window.MheroFeedback) window.MheroFeedback.toast(err.message || '删除失败', 'error');
    }}
  }}

  var addBtn = document.getElementById('btn-nat-add');
  if (addBtn) addBtn.addEventListener('click', function(){{ openModal('add', '', ''); }});
  var closeBtn = document.getElementById('nat-modal-close');
  var cancelBtn = document.getElementById('nat-modal-cancel');
  if (closeBtn) closeBtn.addEventListener('click', closeModal);
  if (cancelBtn) cancelBtn.addEventListener('click', closeModal);
  modal.addEventListener('click', function(e){{ if (e.target === modal) closeModal(); }});
  document.addEventListener('keydown', function(e){{
    if (e.key === 'Escape' && modal.classList.contains('is-open')) closeModal();
  }});

  if (searchEl) searchEl.addEventListener('input', function(){{ renderStaff(searchEl.value); }});
  if (listBox) listBox.addEventListener('click', function(e){{
    var btn = e.target.closest('[data-pick-oid]');
    if (!btn) return;
    oidEl.value = btn.getAttribute('data-pick-oid') || '';
    nameEl.value = btn.getAttribute('data-pick-name') || '';
    renderStaff(searchEl ? searchEl.value : '');
    showErr('');
  }});

  tbody.addEventListener('click', function(e){{
    var editBtn = e.target.closest('[data-nat-edit]');
    if (editBtn) {{
      openModal('edit', editBtn.getAttribute('data-nat-edit'), editBtn.getAttribute('data-nat-oid'));
      return;
    }}
    var delBtn = e.target.closest('[data-nat-del]');
    if (delBtn) confirmDelete(delBtn.getAttribute('data-nat-del') || '');
  }});

  form.addEventListener('submit', async function(e){{
    e.preventDefault();
    showErr('');
    var payload = {{
      orig_key: origEl.value.trim(),
      name: nameEl.value.trim(),
      open_id: oidEl.value.trim(),
      phone: phoneEl.value.trim()
    }};
    if (!payload.name) {{ showErr('请输入姓名'); return; }}
    try {{
      var resp = await fetch('/api/contacts/national', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(payload)
      }});
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '保存失败');
      renderRows(data.items || []);
      closeModal();
      if (window.MheroFeedback) window.MheroFeedback.toast('已保存全国收件人', 'success');
    }} catch (err) {{
      showErr(err.message || '保存失败');
    }}
  }});
}})();
</script>
"""
    else:
        nat_modal_and_js = ""

    return f"""
<style>
.acc-top-stack {{ display: flex; flex-direction: column; gap: 16px; }}
.acc-th-card {{
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 18px 20px;
  display: flex; flex-direction: column; gap: 14px;
}}
.acc-th-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
.acc-th-title {{ margin: 0; font-size: 15.5px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); }}
.acc-th-meta {{ font-size: 12.5px; color: var(--color-text-secondary, #737373); }}
.acc-th-grid {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }}
@media (max-width: 640px) {{ .acc-th-grid {{ grid-template-columns: 1fr; }} }}
.acc-th-actions {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
.acc-th-msg {{ font-size: 13px; font-weight: 500; }}
.acc-th-readonly {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
.acc-th-info {{
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 12px 14px; border-radius: 12px;
  background: var(--color-background-secondary-default, #f8fafc);
  border: 1px solid var(--ant-color-split, #ebebeb);
  font-size: 13px; line-height: 1.55; color: var(--color-text-secondary, #525252);
}}
.acc-th-facts {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.acc-nat-actions {{ display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.acc-nat-staff-list {{
  max-height: 210px; overflow-y: auto; overscroll-behavior: contain;
  border: 1px solid var(--ant-color-split, #e5e5e5); border-radius: 12px;
  background: var(--ant-color-bg-container, #fff);
}}
.acc-nat-staff-item {{
  width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 9px 12px; border: 0; border-bottom: 1px solid var(--ant-color-split, #f0f0f0);
  background: transparent; text-align: left; cursor: pointer; font-family: inherit; font-size: 13.5px;
  color: var(--color-text-primary, #171717);
}}
.acc-nat-staff-item:last-child {{ border-bottom: 0; }}
.acc-nat-staff-item:hover, .acc-nat-staff-item.is-selected {{ background: var(--color-pill-tab-blue-selected-background, #eff6ff); }}
.acc-nat-staff-sub {{ font-size: 12px; color: var(--color-text-secondary, #737373); }}
.acc-nat-err {{ font-size: 13px; color: #dc2626; display: none; }}
.acc-nat-ext-box {{ border: 1px solid var(--ant-color-split, #e5e5e5); border-radius: 12px; padding: 12px 14px; background: var(--color-background-secondary-default, #fafafa); }}
.acc-nat-ext-box summary {{ cursor: pointer; font-size: 13.5px; font-weight: 600; color: var(--color-text-primary, #171717); list-style: none; }}
.acc-nat-ext-box summary::-webkit-details-marker {{ display: none; }}
</style>
<div class="acc-top-stack">
<section class="acc-th-card" id="acc-thresholds-card">
  <div class="acc-th-head">
    <h2 class="acc-th-title">超期分级阈值</h2>
    {meta_right}
  </div>
  {controls_html}
  <div class="acc-th-info">
    <div class="acc-th-facts">
      <span class="hc-tag hc-tag-role">执行时段：每日 10:00 / 17:00</span>
      <span class="hc-tag hc-tag-role">已作废工单不纳入统计</span>
    </div>
    <a class="ant-btn ant-btn-sm" href="/contacts">查看门店联系人</a>
  </div>
</section>
<section class="acc-th-card" id="acc-national-card">
  <div class="acc-th-head">
    <h2 class="acc-th-title">全国收件人 <span class="acc-th-meta"><span id="nat-count">{len(national_list)}</span> 人</span></h2>
    {nat_head_right}
  </div>
  <div class="table-scroll" role="region" aria-label="全国收件人（可横向滚动）" tabindex="0">
    <table>
      <thead><tr><th>姓名</th><th>飞书账号</th>{nat_ops_th}</tr></thead>
      <tbody id="nat-tbody">{nat_tbody_html}</tbody>
    </table>
  </div>
</section>
</div>
{reset_modal_html}
{nat_modal_and_js}
"""


try:
    from mhero_auth.heroclaw import NotifyConfigStore as _HCNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    _accident_notify_store = _HCNotifyStore(
        "accident",
        DATA_DIR / "heroclaw_notify_rules.json",
        on_change=_sync_accident_todo_from_notify_rules,
    )
    _hc_reg_params = inspect.signature(_hc_register_routes).parameters
    if "extra_top_html_fn" in _hc_reg_params:
        _hc_register_routes(
            app,
            _accident_notify_store,
            render_page=lambda panel_html: render_template(
                "notifications.html",
                panel_html=panel_html,
                extra_top_html="",
                extra_top_embedded=True,
            ),
            can_edit_fn=_is_admin_request,
            actor_fn=_current_notify_actor,
            extra_top_html_fn=_render_accident_thresholds_card,
        )
    else:
        _hc_register_routes(
            app,
            _accident_notify_store,
            render_page=lambda panel_html: render_template(
                "notifications.html",
                panel_html=panel_html,
                extra_top_html=_render_accident_thresholds_card(),
                extra_top_embedded=False,
            ),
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
