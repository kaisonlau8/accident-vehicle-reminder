"""消息分发器 — 将规则引擎输出转化为飞书消息并发送。

负责：消息路由、限速、去重、日志记录、以及 Rule 1 事故车超期飞书 Todo 同步与自动完成。
"""

import inspect
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# 同目录导入
sys.path.insert(0, str(Path(__file__).resolve().parent))
from feishu_client import (
    accident_action_link,
    accident_card_buttons,
    ensure_text_action_link,
    heroclaw_context,
    resolve_phone_to_open_id,
    send_card_message,
    send_file_message,
    send_text_message,
    build_alert_card,
    build_store_report_card,
    build_region_report_card,
    build_national_summary_card,
)
from privacy_utils import mask_phone, mask_sensitive_text
from time_utils import beijing_strftime
from rule_engine import load_todo_config, normalize_todo_config

try:
    from mhero_auth.heroclaw import (
        NotifyConfigStore,
        build_simple_feishu_card,
        render_template_text,
    )
except ImportError:  # pragma: no cover
    NotifyConfigStore = None  # type: ignore[assignment]
    build_simple_feishu_card = None  # type: ignore[assignment]
    render_template_text = None  # type: ignore[assignment]

NOTIFY_RULES_PATH = Path(__file__).resolve().parent.parent / "data" / "heroclaw_notify_rules.json"


def get_accident_notify_store(path: Path | None = None):
    if NotifyConfigStore is None:
        return None
    return NotifyConfigStore("accident", path or NOTIFY_RULES_PATH)

try:
    from mhero_auth.feishu_todo import (
        FeishuTodoClient,
        FeishuTodoResult,
        from_env as _todo_client_from_env,
        should_create_todo as _shared_should_create_todo,
    )
except ImportError:  # pragma: no cover - mhero_auth 未安装时优雅降级
    FeishuTodoClient = None  # type: ignore[assignment]
    FeishuTodoResult = None  # type: ignore[assignment]
    _todo_client_from_env = None  # type: ignore[assignment]
    _shared_should_create_todo = None  # type: ignore[assignment]

_DEFAULT_FOLLOWUP_DIR = Path(__file__).resolve().parent.parent / "data" / "followup"
FOLLOWUP_DIR = _DEFAULT_FOLLOWUP_DIR
ALERT_HISTORY_PATH = FOLLOWUP_DIR / "alert_history.json"

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_TODO_SYSTEM_NAME = "accident-vehicle-reminder"
_TODO_ORIGIN_NAME = "事故车提醒"


def _resolve_alert_history_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    if ALERT_HISTORY_PATH == _DEFAULT_FOLLOWUP_DIR / "alert_history.json" and FOLLOWUP_DIR != _DEFAULT_FOLLOWUP_DIR:
        return FOLLOWUP_DIR / "alert_history.json"
    return ALERT_HISTORY_PATH


def _load_alert_history(path: Path | None = None) -> dict:
    """加载告警历史（VIN → {first_alert_date, alert_count, task_guids, ...}）。"""
    target = _resolve_alert_history_path(path)
    if target.exists():
        try:
            with open(target, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    return {}


def _save_alert_history(history: dict, path: Path | None = None) -> None:
    """原子保存告警历史。"""
    target = _resolve_alert_history_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".alert_history-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _log_followup(entry: dict):
    """追加写入审计日志（手机号与自由文本中的 11 位手机号/18 位身份证号自动脱敏）。"""
    FOLLOWUP_DIR.mkdir(parents=True, exist_ok=True)
    log_path = FOLLOWUP_DIR / "followup_log.jsonl"
    safe_entry = dict(entry)
    if safe_entry.get("phone"):
        safe_entry["phone"] = mask_phone(safe_entry["phone"])
    for key in ("error", "todo_error", "recipient_name"):
        if safe_entry.get(key):
            safe_entry[key] = mask_sensitive_text(safe_entry[key])
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(safe_entry, ensure_ascii=False) + "\n")


def _report_todo_enabled() -> bool:
    """Rules 3/4/5 汇总报表默认仅发 IM，显式配置 ACCIDENT_REPORT_TODO_ENABLED=1 时才创建 Todo。"""
    raw = (os.getenv("ACCIDENT_REPORT_TODO_ENABLED") or "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def _origin_url(event_type: str = "overdue_days") -> str:
    return accident_action_link(event_type)[0]


def _todo_extra_link_kwargs(fn, *, action_url: str, action_label: str, event_type: str) -> dict:
    extra: dict = {}
    try:
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_varkw = False
    if has_varkw or "origin_title" in params:
        extra["origin_title"] = action_label
    if has_varkw or "action_url" in params:
        extra["action_url"] = action_url
    if has_varkw or "action_label" in params:
        extra["action_label"] = action_label
    if has_varkw or "event_type" in params:
        extra["event_type"] = event_type
    return extra


def _create_todo_client(*, dry_run: bool = False):
    """优雅构造 FeishuTodoClient；未安装 mhero_auth 或缺少凭据时返回 None，绝不阻断 IM 发送。"""
    if _todo_client_from_env is None:
        return None
    try:
        return _todo_client_from_env(dry_run=dry_run)
    except Exception:  # noqa: BLE001
        return None


def _resolve_todo_config(todo_config: dict | None = None) -> dict[str, bool]:
    if todo_config is not None:
        return normalize_todo_config(todo_config)
    return load_todo_config()


def _should_create_todo_for_role(role: str, todo_cfg: dict[str, bool]) -> bool:
    if _shared_should_create_todo is not None:
        return _shared_should_create_todo(role, todo_cfg)
    norm = str(role or "").strip().lower()
    if norm in ("store", "service_manager", "manager"):
        return bool(todo_cfg.get("todo_for_store", True))
    if norm in ("supervisor", "admin", "national"):
        return bool(todo_cfg.get("todo_for_supervisor", False))
    return bool(todo_cfg.get("todo_for_store") or todo_cfg.get("todo_for_supervisor"))


def _build_rule1_todo_fields(
    alert: dict,
    snapshot_date: str = "",
    *,
    role: str = "store",
) -> tuple[str, str, str]:
    """构造 Rule 1 事故车超期告警对应的飞书 Todo (summary, description, due_at)。"""
    level = alert.get("level") or {}
    level_label = str(level.get("label") or "超期").strip()
    store_name = str(alert.get("store_name") or alert.get("store_code") or "").strip()
    vin = str(alert.get("vin") or "").strip()
    vin_short = vin[-8:] if vin else ""
    days_in_shop = alert.get("days_in_shop", 0)

    if role == "supervisor":
        summary = f"{level_label}事故车（督导跟进）：{store_name} {vin_short}（已进店{days_in_shop}天）"
    else:
        summary = f"{level_label}事故车：{store_name} {vin_short}（已进店{days_in_shop}天）"

    desc_parts: list[str] = []
    msg = str(alert.get("message") or "").strip()
    if msg:
        desc_parts.append(msg)
    first_alert_date = str(alert.get("first_alert_date") or "").strip()
    alert_count = int(alert.get("alert_count") or 1)
    meta_parts: list[str] = []
    if first_alert_date:
        meta_parts.append(f"首次提醒日：{first_alert_date}")
    meta_parts.append(f"累计提醒次数：第{alert_count}次")
    if role == "supervisor":
        meta_parts.append("角色：区域督导跟进")
    desc_parts.append(" | ".join(meta_parts))
    description = mask_sensitive_text("\n".join(desc_parts))

    due_date = str(
        alert.get("snapshot_date")
        or snapshot_date
        or beijing_strftime("%Y-%m-%d")
    ).strip()
    return summary, description, due_date


def _targets(raw) -> list[dict]:
    """收件人可以是手机号字符串，或 {name, phone, open_id[, role]}。"""
    people = []
    for item in raw or []:
        if isinstance(item, str):
            phone = item.strip()
            if phone:
                people.append({"name": "", "phone": phone, "open_id": ""})
            continue
        if not isinstance(item, dict):
            continue
        phone = str(item.get("phone") or "").strip()
        open_id = str(item.get("open_id") or "").strip()
        if phone or open_id:
            rec = {
                "name": str(item.get("name") or "").strip(),
                "phone": phone,
                "open_id": open_id,
            }
            if item.get("role"):
                rec["role"] = str(item.get("role")).strip()
            people.append(rec)
    return people


def _filter_targets_by_roles(
    targets: list[dict],
    allowed_roles: set[str],
    *,
    default_role: str = "",
) -> list[dict]:
    if not allowed_roles:
        return []
    out: list[dict] = []
    for t in targets:
        role = str(t.get("role") or default_role).strip()
        if not role or role in allowed_roles:
            out.append(t)
    return out


def _dedupe_target_dicts(targets: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for t in targets:
        key = str(t.get("open_id") or t.get("phone") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _resolve_target(target: dict) -> str | None:
    open_id = str(target.get("open_id") or "").strip()
    if open_id:
        return open_id
    phone = str(target.get("phone") or "").strip()
    if not phone:
        return None
    return resolve_phone_to_open_id(phone)


def _complete_single_todo(
    client,
    *,
    vin: str,
    open_id: str,
    task_guid: str,
    entry: dict,
    stats: dict,
    reason: str = "resolved",
) -> bool:
    """完成单个已失效/已结案的飞书 Todo，成功时更新 entry 并记录审计日志。"""
    ts = beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00")
    try:
        res = client.complete_todo(task_guid)
    except Exception as exc:  # noqa: BLE001
        stats["failed"] += 1
        _log_followup({
            "ts": ts,
            "rule": 1,
            "action": "todo_complete_failed",
            "reason": reason,
            "vin": vin,
            "open_id": open_id,
            "task_guid": task_guid,
            "status": "failed",
            "todo_action": "error",
            "todo_error": str(exc),
        })
        return False

    if getattr(res, "ok", False):
        task_guids = entry.get("task_guids")
        if isinstance(task_guids, dict):
            task_guids.pop(open_id, None)
        task_roles = entry.get("task_roles")
        if isinstance(task_roles, dict):
            task_roles.pop(open_id, None)
        completed_map = entry.setdefault("completed_task_guids", {})
        if isinstance(completed_map, dict):
            completed_map[open_id] = {
                "task_guid": task_guid,
                "completed_at": ts,
                "reason": reason,
            }
        stats["completed"] += 1
        _log_followup({
            "ts": ts,
            "rule": 1,
            "action": "todo_completed",
            "reason": reason,
            "vin": vin,
            "open_id": open_id,
            "task_guid": task_guid,
            "status": "completed",
            "todo_action": getattr(res, "action", "completed"),
        })
        return True

    if getattr(res, "permission_missing", False):
        stats["permission_denied"] += 1
    else:
        stats["failed"] += 1
    _log_followup({
        "ts": ts,
        "rule": 1,
        "action": "todo_complete_failed",
        "reason": reason,
        "vin": vin,
        "open_id": open_id,
        "task_guid": task_guid,
        "status": "failed",
        "todo_action": getattr(res, "action", "error"),
        "todo_error": getattr(res, "error", ""),
    })
    return False


def complete_resolved_alert_todos(
    active_overdue_vins: set[str],
    *,
    todo_client=None,
    dry_run: bool = False,
    test_mode: bool = False,
    alert_history_path: Path | None = None,
) -> dict:
    """对 alert_history 中已不再处于超期集合的 VIN，自动完成其所有未关闭飞书 Todo。"""
    stats = {"completed": 0, "failed": 0, "permission_denied": 0, "skipped": 0}
    if dry_run or test_mode:
        return stats

    history = _load_alert_history(alert_history_path)
    if not history:
        return stats

    pending: list[tuple[str, dict, list[tuple[str, str]]]] = []
    for vin, entry in history.items():
        if vin in active_overdue_vins or not isinstance(entry, dict):
            continue
        task_guids = entry.get("task_guids")
        if not isinstance(task_guids, dict) or not task_guids:
            continue
        pairs = [
            (str(oid).strip(), str(guid).strip())
            for oid, guid in task_guids.items()
            if str(oid).strip() and str(guid).strip()
        ]
        if pairs:
            pending.append((vin, entry, pairs))

    if not pending:
        return stats

    client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)
    if client is None:
        stats["skipped"] += sum(len(pairs) for _, _, pairs in pending)
        return stats

    dirty = False
    permission_blocked = False
    for vin, entry, pairs in pending:
        for open_id, task_guid in pairs:
            if permission_blocked:
                stats["permission_denied"] += 1
                continue
            prev_denied = stats["permission_denied"]
            if _complete_single_todo(
                client,
                vin=vin,
                open_id=open_id,
                task_guid=task_guid,
                entry=entry,
                stats=stats,
                reason="vin_resolved",
            ):
                dirty = True
            elif stats["permission_denied"] > prev_denied:
                permission_blocked = True

    if dirty:
        _save_alert_history(history, alert_history_path)
    return stats


def dispatch_alerts(
    alerts: list[dict],
    *,
    dry_run: bool = False,
    test_mode: bool = False,
    snapshot_date: str | None = None,
    todo_client=None,
    complete_resolved: bool = True,
    alert_history_path: Path | None = None,
    todo_config: dict | None = None,
) -> dict:
    """发送 Rule 1 的分级告警消息（卡片格式）并按待办配置同步收件人飞书 Todo（含自动闭环）。

    默认配置：todo_for_supervisor=False, todo_for_store=True（仅为门店联络人创建 Todo，不为督导创建 Todo）。
    """
    todo_cfg = _resolve_todo_config(todo_config)
    create_store_todo = _should_create_todo_for_role("store", todo_cfg)
    create_supervisor_todo = _should_create_todo_for_role("supervisor", todo_cfg)

    custom_rule = None
    send_im_notify = True
    n_store = get_accident_notify_store()
    if n_store is not None and n_store.path.exists():
        custom_rule = n_store.primary_rule_for_trigger("overdue_days")
        if custom_rule is None:
            # 管理员在通知管理中显式停用了超期提醒规则
            return {
                "total_sent": 0,
                "total_failed": 0,
                "todo_created": 0,
                "todo_updated": 0,
                "todo_completed": 0,
                "todo_failed": 0,
                "todo_permission_denied": 0,
                "todo_skipped": len(alerts),
                "todo_config": todo_cfg,
                "disabled_by_notify_rule": True,
            }
        d_mode = str(custom_rule.get("delivery_mode") or "both")
        send_im_notify = d_mode in ("notify", "both")
        if todo_config is None:
            roles_set = set(custom_rule.get("recipient_roles") or [])
            create_store_todo = (d_mode in ("todo", "both")) and ("store" in roles_set)
            create_supervisor_todo = (d_mode in ("todo", "both")) and bool(roles_set & {"supervisor", "national", "admin"})

    if dry_run:
        return {
            "total_sent": 0,
            "total_failed": 0,
            "todo_created": 0,
            "todo_updated": 0,
            "todo_completed": 0,
            "todo_failed": 0,
            "todo_permission_denied": 0,
            "todo_skipped": 0,
            "todo_config": todo_cfg,
            "dry_run": True,
        }

    total_sent = 0
    total_failed = 0
    todo_created = 0
    todo_updated = 0
    todo_completed = 0
    todo_failed = 0
    todo_permission_denied = 0
    todo_skipped = 0

    allow_todo = not test_mode
    client = None
    history: dict = {}
    history_dirty = False
    if allow_todo:
        client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)
        history = _load_alert_history(alert_history_path)

    active_vins: set[str] = set()
    desired_open_ids_by_vin: dict[str, set[str]] = {}
    failed_resolution_vins: set[str] = set()
    action_url, action_label = accident_action_link("overdue_days")
    permission_blocked = False

    def _upsert_for_recipient(
        *,
        vin: str,
        alert: dict,
        open_id: str,
        role: str,
        summary: str,
        description: str,
        due_date: str,
        link_url: str = "",
        link_label: str = "",
    ) -> tuple[str, str, str]:
        nonlocal history_dirty, todo_created, todo_updated, todo_skipped, todo_failed, todo_permission_denied, permission_blocked
        if client is None:
            todo_skipped += 1
            return "", "skipped", ""
        if permission_blocked:
            todo_permission_denied += 1
            return "", "permission_denied", ""

        eff_link_url = str(link_url or action_url).strip() or action_url
        eff_link_label = str(link_label or action_label).strip() or action_label

        entry = history.get(vin)
        if not isinstance(entry, dict):
            entry = {
                "first_alert_date": str(alert.get("first_alert_date") or due_date),
                "alert_count": int(alert.get("alert_count") or 1),
            }
            history[vin] = entry
            history_dirty = True
        task_guids = entry.get("task_guids")
        if not isinstance(task_guids, dict):
            task_guids = {}
            entry["task_guids"] = task_guids
        task_roles = entry.get("task_roles")
        if not isinstance(task_roles, dict):
            task_roles = {}
            entry["task_roles"] = task_roles
        existing_guid = str(task_guids.get(open_id) or "").strip()
        dedup_key = f"rule1:{vin}:{open_id}" if role == "store" else f"rule1:supervisor:{vin}:{open_id}"

        try:
            todo_desc = ensure_text_action_link(description, eff_link_url, eff_link_label)
            todo_res = client.upsert_todo(
                existing_task_guid=existing_guid,
                summary=summary,
                assignee_open_ids=[open_id],
                description=todo_desc,
                due_at=due_date,
                origin_name=_TODO_ORIGIN_NAME,
                origin_url=eff_link_url,
                system=_TODO_SYSTEM_NAME,
                dedup_key=dedup_key,
                **_todo_extra_link_kwargs(
                    client.upsert_todo,
                    action_url=eff_link_url,
                    action_label=eff_link_label,
                    event_type="overdue_days",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            todo_failed += 1
            return "", "error", str(exc)

        todo_action = getattr(todo_res, "action", "") or ""
        if getattr(todo_res, "ok", False):
            saved_guid = str(getattr(todo_res, "task_guid", "") or existing_guid).strip()
            if saved_guid:
                if task_guids.get(open_id) != saved_guid or task_roles.get(open_id) != role:
                    task_guids[open_id] = saved_guid
                    task_roles[open_id] = role
                    history_dirty = True
            if todo_action == "created":
                todo_created += 1
            elif todo_action == "updated":
                todo_updated += 1
            else:
                todo_skipped += 1
            return saved_guid, todo_action, ""

        todo_error = str(getattr(todo_res, "error", "") or "")
        if getattr(todo_res, "permission_missing", False):
            todo_permission_denied += 1
            permission_blocked = True
        elif todo_action in ("disabled", "skipped"):
            todo_skipped += 1
        else:
            todo_failed += 1
        return "", todo_action, todo_error

    for alert in alerts:
        vin = str(alert.get("vin") or "").strip()
        if vin:
            active_vins.add(vin)
            desired_open_ids_by_vin.setdefault(vin, set())
        targets = _targets(alert.get("recipient_phones", []))
        alert_store_code = str(alert.get("store_code") or "").strip().upper()
        alert_buttons = accident_card_buttons("overdue_days", store_code=alert_store_code)
        alert_url = alert_buttons[0]["url"] if alert_buttons else action_url
        alert_label = alert_buttons[0]["label"] if alert_buttons else action_label
        card = build_alert_card(alert, buttons=alert_buttons)
        text_msg = ""
        use_text_msg = False
        summary_store, desc_store, due_date = _build_rule1_todo_fields(alert, snapshot_date or "", role="store")
        if custom_rule is not None and render_template_text is not None:
            roles_set = set(custom_rule.get("recipient_roles") or [])
            if not test_mode:
                routed_targets: list[dict] = []
                if "store" in roles_set:
                    for t in targets:
                        routed_targets.append({**t, "role": "store"})
                if "supervisor" in roles_set:
                    for s in _targets(alert.get("supervisor_targets", [])):
                        routed_targets.append({**s, "role": "supervisor"})
                if "national" in roles_set:
                    nat_raw = alert.get("national_targets")
                    if nat_raw is None:
                        from rule_engine import _national_targets, load_stores_config
                        nat_raw = _national_targets(load_stores_config())
                    for n in _targets(nat_raw):
                        routed_targets.append({**n, "role": "national"})
                if custom_rule.get("custom_recipients"):
                    for cr in _targets(custom_rule["custom_recipients"]):
                        routed_targets.append({**cr, "role": "custom"})
                targets = _dedupe_target_dicts(routed_targets)
            ctx = {
                "门店名称": alert.get("store_name", ""),
                "门店编码": alert.get("store_code", ""),
                "区域": alert.get("region", ""),
                "车架号": vin,
                "车架号后8位": vin[-8:] if vin else "",
                "车型": alert.get("vehicle_model", ""),
                "进店日期": alert.get("entry_date", ""),
                "在店天数": alert.get("days_in_shop", 0),
                "当前节点": alert.get("current_stage", ""),
                "超期级别": (alert.get("level") or {}).get("label", "超期"),
                "快照日期": snapshot_date or "",
            }
            r_title = render_template_text(custom_rule.get("title_template", ""), ctx, system_id="accident")
            r_body = render_template_text(custom_rule.get("body_template", ""), ctx, system_id="accident")
            if custom_rule.get("msg_format") == "text":
                use_text_msg = True
                raw_text = f"{r_title}\n{r_body}".strip() if r_title else r_body
                text_msg = ensure_text_action_link(raw_text, alert_url, alert_label)
            elif r_title and r_body and build_simple_feishu_card is not None:
                card = build_simple_feishu_card(
                    r_title,
                    r_body,
                    template="orange",
                    footer="猛士售后智能管理 · HeroClaw",
                    buttons=alert_buttons,
                )
            r_todo = render_template_text(custom_rule.get("todo_summary_template", ""), ctx, system_id="accident")
            if r_todo:
                summary_store = r_todo
            if custom_rule.get("todo_due_time") and len(str(due_date or "")) == 10:
                due_date = f"{due_date} {custom_rule['todo_due_time']}:00"

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                if vin and (create_store_todo or create_supervisor_todo):
                    failed_resolution_vins.add(vin)
                _log_followup({
                    "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                    "rule": 1, "vin": vin, "phone": phone,
                    "status": "failed", "error": "open_id_not_found",
                })
                total_failed += 1
                continue

            raw_role = str(target.get("role") or "store").strip()
            t_role = "national" if raw_role == "custom" else raw_role
            from rule_engine import resolve_person_name

            r_name = resolve_person_name(open_id=open_id, phone=phone, name=target.get("name") or "") or ("测试接收人" if test_mode else "")
            with heroclaw_context(
                system_id="accident",
                scene=(custom_rule["name"] if custom_rule else "事故车进店超期跟进提醒"),
                rule_id=(custom_rule["id"] if custom_rule else "accident_overdue_alert"),
                event_type="overdue_days",
                action_url=alert_url,
                action_label=alert_label,
                buttons=alert_buttons,
                recipient_name=r_name,
                recipient_role=t_role,
                region=alert.get("region") or "",
                store_code=alert_store_code,
                store_name=alert.get("store_name") or "",
                biz_key=vin,
            ):
                if send_im_notify:
                    result = (
                        send_text_message(open_id, text_msg)
                        if use_text_msg
                        else send_card_message(open_id, card)
                    )
                    success = result is not None
                else:
                    success = True

                task_guid = ""
                todo_action = ""
                todo_error = ""

                if allow_todo and vin:
                    if custom_rule is not None:
                        d_mode_eff = str(custom_rule.get("delivery_mode") or "both")
                        should_todo_target = d_mode_eff in ("todo", "both")
                    else:
                        should_todo_target = create_store_todo
                    if should_todo_target and open_id not in desired_open_ids_by_vin[vin]:
                        desired_open_ids_by_vin[vin].add(open_id)
                        todo_role = "supervisor" if raw_role in ("supervisor", "national") else "store"
                        task_guid, todo_action, todo_error = _upsert_for_recipient(
                            vin=vin,
                            alert=alert,
                            open_id=open_id,
                            role=todo_role,
                            summary=summary_store,
                            description=desc_store,
                            due_date=due_date,
                            link_url=alert_url,
                            link_label=alert_label,
                        )
                    elif not should_todo_target:
                        todo_action = "disabled_by_config"
                        todo_skipped += 1
                elif test_mode:
                    todo_action = "skipped_test_mode"
                    todo_skipped += 1

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 1, "vin": vin, "phone": phone, "open_id": open_id,
                "recipient_name": r_name,
                "level": alert.get("level", {}).get("label", ""),
                "status": "sent" if success else "failed",
            }
            if task_guid:
                log_entry["task_guid"] = task_guid
            if todo_action:
                log_entry["todo_action"] = todo_action
            if todo_error:
                log_entry["todo_error"] = todo_error
            _log_followup(log_entry)

            total_sent += 1 if success else 0
            total_failed += 1 if not success else 0
            time.sleep(0.3)

        # 仅当显式开启 todo_for_supervisor 时，为门店对应区域督导创建/更新 Todo（默认关闭）
        if allow_todo and vin and create_supervisor_todo:
            sup_targets = _targets(alert.get("supervisor_targets", []))
            if sup_targets:
                summary_sup, desc_sup, sup_due_date = _build_rule1_todo_fields(
                    alert, snapshot_date or "", role="supervisor"
                )
                for sup in sup_targets:
                    sup_phone = sup.get("phone") or ""
                    sup_oid = _resolve_target(sup)
                    if not sup_oid:
                        failed_resolution_vins.add(vin)
                        continue
                    # 同一人已作为门店联络人收到 Todo 时避免重复
                    if sup_oid in desired_open_ids_by_vin[vin]:
                        continue
                    desired_open_ids_by_vin[vin].add(sup_oid)
                    from rule_engine import resolve_person_name

                    sup_name = resolve_person_name(open_id=sup_oid, phone=sup_phone, name=sup.get("name") or "")
                    with heroclaw_context(
                        system_id="accident",
                        scene=(custom_rule["name"] if custom_rule else "事故车进店超期跟进提醒"),
                        rule_id=(custom_rule["id"] if custom_rule else "accident_overdue_alert"),
                        event_type="overdue_days",
                        action_url=alert_url,
                        action_label=alert_label,
                        buttons=alert_buttons,
                        recipient_name=sup_name,
                        recipient_role="supervisor",
                        region=alert.get("region") or "",
                        store_code=alert_store_code,
                        store_name=alert.get("store_name") or "",
                        biz_key=vin,
                    ):
                        sup_guid, sup_action, sup_err = _upsert_for_recipient(
                            vin=vin,
                            alert=alert,
                            open_id=sup_oid,
                            role="supervisor",
                            summary=summary_sup,
                            description=desc_sup,
                            due_date=sup_due_date,
                            link_url=alert_url,
                            link_label=alert_label,
                        )
                    sup_log = {
                        "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                        "rule": 1,
                        "action": "supervisor_todo",
                        "vin": vin,
                        "phone": sup_phone,
                        "open_id": sup_oid,
                        "recipient_name": sup_name,
                        "level": alert.get("level", {}).get("label", ""),
                        "status": "ok" if sup_guid else "skipped",
                    }
                    if sup_guid:
                        sup_log["task_guid"] = sup_guid
                    if sup_action:
                        sup_log["todo_action"] = sup_action
                    if sup_err:
                        sup_log["todo_error"] = sup_err
                    _log_followup(sup_log)

    # 若仍在超期列表中的 VIN 更换了门店售后负责人或关闭了某类对象待办，自动关闭多余的历史 Todo
    if allow_todo and client is not None and complete_resolved and not permission_blocked:
        reassign_stats = {"completed": 0, "failed": 0, "permission_denied": 0, "skipped": 0}
        for vin in active_vins:
            if vin in failed_resolution_vins or permission_blocked:
                continue
            entry = history.get(vin)
            if not isinstance(entry, dict) or not isinstance(entry.get("task_guids"), dict):
                continue
            current_oids = desired_open_ids_by_vin.get(vin, set())
            task_roles = entry.get("task_roles") if isinstance(entry.get("task_roles"), dict) else {}
            stale_pairs = [
                (str(oid).strip(), str(guid).strip())
                for oid, guid in list(entry["task_guids"].items())
                if str(oid).strip() and str(guid).strip() and str(oid).strip() not in current_oids
            ]
            for old_oid, old_guid in stale_pairs:
                if permission_blocked:
                    reassign_stats["permission_denied"] += 1
                    continue
                old_role = str(task_roles.get(old_oid) or "store")
                if old_role == "supervisor" and not create_supervisor_todo:
                    close_reason = "todo_config_disabled"
                elif old_role == "store" and not create_store_todo:
                    close_reason = "todo_config_disabled"
                else:
                    close_reason = "recipient_changed"
                prev_denied = reassign_stats["permission_denied"]
                if _complete_single_todo(
                    client,
                    vin=vin,
                    open_id=old_oid,
                    task_guid=old_guid,
                    entry=entry,
                    stats=reassign_stats,
                    reason=close_reason,
                ):
                    history_dirty = True
                elif reassign_stats["permission_denied"] > prev_denied:
                    permission_blocked = True
        todo_completed += reassign_stats["completed"]
        todo_failed += reassign_stats["failed"]
        todo_permission_denied += reassign_stats["permission_denied"]

    if allow_todo and history_dirty:
        _save_alert_history(history, alert_history_path)

    # 自动完成已退出超期集合（完工/作废/出厂）的 VIN 飞书 Todo
    if allow_todo and complete_resolved and not permission_blocked:
        comp = complete_resolved_alert_todos(
            active_vins,
            todo_client=client,
            dry_run=dry_run,
            test_mode=test_mode,
            alert_history_path=alert_history_path,
        )
        todo_completed += comp["completed"]
        todo_failed += comp["failed"]
        todo_permission_denied += comp["permission_denied"]

    return {
        "total_sent": total_sent,
        "total_failed": total_failed,
        "todo_created": todo_created,
        "todo_updated": todo_updated,
        "todo_completed": todo_completed,
        "todo_failed": todo_failed,
        "todo_permission_denied": todo_permission_denied,
        "todo_skipped": todo_skipped,
        "todo_config": todo_cfg,
    }


def _maybe_create_report_todo(
    client,
    *,
    rule_id: int,
    scope: str,
    summary: str,
    description: str,
    snapshot_date: str,
    open_id: str,
    event_type: str = "",
    action_url: str = "",
    action_label: str = "",
) -> tuple[str, str]:
    """仅当 ACCIDENT_REPORT_TODO_ENABLED=1 时为 Rules 3/4/5 创建每日汇总 Todo（非阻塞）。"""
    if client is None or not open_id:
        return "", ""
    due_date = str(snapshot_date or beijing_strftime("%Y-%m-%d")).strip()
    eff_event = event_type or ("store_daily_summary" if rule_id == 3 else "region_national_report")
    eff_url, eff_label = accident_action_link(
        eff_event,
        action_url=action_url,
        action_label=action_label,
    )
    eff_desc = ensure_text_action_link(description, eff_url, eff_label)
    try:
        res = client.create_todo(
            summary=summary,
            assignee_open_ids=[open_id],
            description=eff_desc,
            due_at=due_date,
            origin_name=_TODO_ORIGIN_NAME,
            origin_url=eff_url,
            system=_TODO_SYSTEM_NAME,
            dedup_key=f"rule{rule_id}:{scope}:{due_date}:{open_id}",
            **_todo_extra_link_kwargs(
                client.create_todo,
                action_url=eff_url,
                action_label=eff_label,
                event_type=eff_event,
            ),
        )
        return str(getattr(res, "task_guid", "") or ""), str(getattr(res, "action", "") or "")
    except Exception:  # noqa: BLE001
        return "", "error"


def dispatch_store_reports(
    store_reports: dict,
    excel_paths: dict[str, str] | None = None,
    skip_filter: bool = False,
    *,
    dry_run: bool = False,
    test_mode: bool = False,
    todo_client=None,
    todo_config: dict | None = None,
) -> dict:
    """发送 Rule 3 门店每日报表（支持通知管理开关、模板与待办配置）。"""
    s_rule = None
    do_notify = True
    do_todo = False
    n_store = get_accident_notify_store()
    if n_store is not None and n_store.path.exists():
        s_rule = n_store.primary_rule_for_trigger("store_daily_summary")
        if s_rule is None:
            return {"total_sent": 0, "total_failed": 0, "disabled_by_notify_rule": True}
        d_mode = str(s_rule.get("delivery_mode") or "notify")
        do_notify = d_mode in ("notify", "both")
        do_todo = d_mode in ("todo", "both")

    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    total_sent = 0
    total_failed = 0
    report_todo_client = None
    todo_cfg = _resolve_todo_config(todo_config)
    if not test_mode and (do_todo or (_report_todo_enabled() and _should_create_todo_for_role("store", todo_cfg))):
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    for store_code, report in store_reports.items():
        targets = _targets(report.get("recipient_phones", []))
        if s_rule is not None and not test_mode:
            roles_set = set(s_rule.get("recipient_roles") or [])
            if roles_set and "store" not in roles_set:
                targets = []
            if s_rule.get("custom_recipients"):
                targets.extend(_targets(s_rule["custom_recipients"]))
            targets = _dedupe_target_dicts(targets)
        if not skip_filter and not report.get("count_7d", 0) and not report.get("count_10d", 0) and not report.get("count_14d", 0):
            continue

        overdue_cnt = int(report.get("count_7d", 0)) + int(report.get("count_10d", 0)) + int(report.get("count_14d", 0))
        ctx = {
            "门店名称": report.get("store_name", store_code),
            "门店编码": store_code,
            "区域": report.get("region", ""),
            "快照日期": report.get("snapshot_date", ""),
            "在修台数": report.get("total", 0),
            "超期台数": overdue_cnt,
        }
        store_buttons = accident_card_buttons("store_daily_summary", store_code=store_code)
        action_url = store_buttons[0]["url"]
        action_label = store_buttons[0]["label"]
        card = build_store_report_card(
            report["store_name"],
            report,
            store_code=store_code,
            buttons=store_buttons,
        )
        use_text = False
        text_msg = ""
        todo_sum = f"事故车门店日报：{report.get('store_name', store_code)}（7天{report.get('count_7d', 0)}/10天{report.get('count_10d', 0)}/14天{report.get('count_14d', 0)}）"
        if s_rule is not None and render_template_text is not None:
            r_title = render_template_text(s_rule.get("title_template", ""), ctx, system_id="accident")
            r_body = render_template_text(s_rule.get("body_template", ""), ctx, system_id="accident")
            if s_rule.get("msg_format") == "text":
                use_text = True
                raw_text = f"{r_title}\n{r_body}".strip() if r_title else r_body
                text_msg = ensure_text_action_link(raw_text, action_url, action_label)
            todo_sum = render_template_text(s_rule.get("todo_summary_template", ""), ctx, system_id="accident") or todo_sum
        excel_path = (excel_paths or {}).get(store_code)

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                total_failed += 1
                continue

            from rule_engine import resolve_person_name

            r_name = resolve_person_name(open_id=open_id, phone=phone, name=target.get("name") or "") or ("测试接收人" if test_mode else "")
            t_role = str(target.get("role") or "store").strip() or "store"
            with heroclaw_context(
                system_id="accident",
                scene=(s_rule["name"] if s_rule else "门店每日在修事故车汇总"),
                rule_id=(s_rule["id"] if s_rule else "accident_store_daily"),
                event_type="store_daily_summary",
                action_url=action_url,
                action_label=action_label,
                buttons=store_buttons,
                recipient_name=r_name,
                recipient_role=("national" if t_role == "custom" else t_role),
                region=report.get("region") or "",
                store_code=store_code,
                store_name=report.get("store_name") or "",
                biz_key=f"store-daily:{store_code}:{report.get('snapshot_date', '')}",
            ):
                if do_notify:
                    result1 = (
                        send_text_message(open_id, text_msg)
                        if use_text
                        else send_card_message(open_id, card)
                    )
                    result2 = send_file_message(open_id, excel_path) if excel_path else None
                    sent = result1 is not None
                else:
                    result2 = None
                    sent = True

                task_guid = ""
                todo_action = ""
                if report_todo_client is not None:
                    task_guid, todo_action = _maybe_create_report_todo(
                        report_todo_client,
                        rule_id=3,
                        scope=store_code,
                        summary=todo_sum,
                        description=f"统计周期：{report.get('date_range', '')}，在修 {report.get('total', 0)} 台",
                        snapshot_date=report.get("snapshot_date", ""),
                        open_id=open_id,
                        event_type="store_daily_summary",
                        action_url=action_url,
                        action_label=action_label,
                    )

            total_sent += 1 if sent else 0
            total_failed += 1 if not sent else 0

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 3, "store_code": store_code, "phone": phone, "open_id": open_id,
                "recipient_name": r_name,
                "status": "sent" if sent else "failed",
                "excel_sent": result2 is not None,
            }
            if task_guid:
                log_entry["task_guid"] = task_guid
            if todo_action:
                log_entry["todo_action"] = todo_action
            _log_followup(log_entry)
            time.sleep(0.5)

    return {"total_sent": total_sent, "total_failed": total_failed}


def dispatch_region_reports(
    region_reports: dict,
    excel_paths: dict[str, str] | None = None,
    skip_filter: bool = False,
    *,
    dry_run: bool = False,
    test_mode: bool = False,
    todo_client=None,
    todo_config: dict | None = None,
) -> dict:
    """发送 Rule 4 区域每日报表（支持通知管理开关、角色过滤与待办配置）。"""
    rn_rule = None
    do_notify = True
    do_todo = False
    n_store = get_accident_notify_store()
    if n_store is not None and n_store.path.exists():
        rn_rule = n_store.primary_rule_for_trigger("region_national_report")
        if rn_rule is None:
            return {"total_sent": 0, "total_failed": 0, "disabled_by_notify_rule": True}
        d_mode = str(rn_rule.get("delivery_mode") or "notify")
        do_notify = d_mode in ("notify", "both")
        do_todo = d_mode in ("todo", "both")

    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    total_sent = 0
    total_failed = 0
    report_todo_client = None
    todo_cfg = _resolve_todo_config(todo_config)
    if not test_mode and (do_todo or (_report_todo_enabled() and _should_create_todo_for_role("supervisor", todo_cfg))):
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    for region_name, report in region_reports.items():
        targets = _targets(report.get("recipient_phones", []))
        if rn_rule is not None and not test_mode:
            roles_set = set(rn_rule.get("recipient_roles") or [])
            targets = _filter_targets_by_roles(targets, roles_set)
            if rn_rule.get("custom_recipients"):
                targets.extend(_targets(rn_rule["custom_recipients"]))
            targets = _dedupe_target_dicts(targets)
        if not skip_filter and not report.get("count_7d", 0) and not report.get("count_10d", 0) and not report.get("count_14d", 0):
            continue

        overdue_cnt = int(report.get("count_7d", 0)) + int(report.get("count_10d", 0)) + int(report.get("count_14d", 0))
        ctx = {
            "区域": region_name,
            "快照日期": report.get("snapshot_date", ""),
            "在修台数": report.get("total_vehicles", 0),
            "超期台数": overdue_cnt,
        }
        region_buttons = accident_card_buttons("region_national_report")
        action_url, action_label = accident_action_link("region_national_report")
        card = build_region_report_card(
            region_name,
            report,
            buttons=region_buttons,
        )
        use_text = False
        text_msg = ""
        todo_sum = f"事故车区域日报：{region_name}（7天{report.get('count_7d', 0)}/10天{report.get('count_10d', 0)}/14天{report.get('count_14d', 0)}）"
        if rn_rule is not None and render_template_text is not None:
            r_title = render_template_text(rn_rule.get("title_template", ""), ctx, system_id="accident")
            r_body = render_template_text(rn_rule.get("body_template", ""), ctx, system_id="accident")
            if rn_rule.get("msg_format") == "text":
                use_text = True
                raw_text = f"{r_title}\n{r_body}".strip() if r_title else r_body
                text_msg = ensure_text_action_link(raw_text, action_url, action_label)
            todo_sum = render_template_text(rn_rule.get("todo_summary_template", ""), ctx, system_id="accident") or todo_sum
        excel_path = (excel_paths or {}).get(region_name)

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                total_failed += 1
                continue

            from rule_engine import resolve_person_name

            r_name = resolve_person_name(open_id=open_id, phone=phone, name=target.get("name") or "") or ("测试接收人" if test_mode else "")
            t_role = str(target.get("role") or "supervisor").strip() or "supervisor"
            with heroclaw_context(
                system_id="accident",
                scene=(rn_rule["name"] if rn_rule else "区域事故车日报"),
                rule_id=(rn_rule["id"] if rn_rule else "accident_region_daily"),
                event_type="region_national_report",
                action_url=action_url,
                action_label=action_label,
                buttons=region_buttons,
                recipient_name=r_name,
                recipient_role=("national" if t_role == "custom" else t_role),
                region=region_name,
                biz_key=f"region-daily:{region_name}:{report.get('snapshot_date', '')}",
            ):
                if do_notify:
                    result1 = (
                        send_text_message(open_id, text_msg)
                        if use_text
                        else send_card_message(open_id, card)
                    )
                    result2 = send_file_message(open_id, excel_path) if excel_path else None
                    sent = result1 is not None
                else:
                    result2 = None
                    sent = True

                task_guid = ""
                todo_action = ""
                if report_todo_client is not None:
                    task_guid, todo_action = _maybe_create_report_todo(
                        report_todo_client,
                        rule_id=4,
                        scope=region_name,
                        summary=todo_sum,
                        description=f"统计周期：{report.get('date_range', '')}，在修 {report.get('total_vehicles', 0)} 台",
                        snapshot_date=report.get("snapshot_date", ""),
                        open_id=open_id,
                        event_type="region_national_report",
                        action_url=action_url,
                        action_label=action_label,
                    )

            total_sent += 1 if sent else 0
            total_failed += 1 if not sent else 0

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 4, "region": region_name, "phone": phone, "open_id": open_id,
                "recipient_name": r_name,
                "status": "sent" if sent else "failed",
                "excel_sent": result2 is not None,
            }
            if task_guid:
                log_entry["task_guid"] = task_guid
            if todo_action:
                log_entry["todo_action"] = todo_action
            _log_followup(log_entry)
            time.sleep(0.5)

    return {"total_sent": total_sent, "total_failed": total_failed}


def dispatch_national_report(
    national_data: dict,
    excel_path: str,
    *,
    dry_run: bool = False,
    test_mode: bool = False,
    todo_client=None,
    todo_config: dict | None = None,
) -> dict:
    """发送 Rule 5 全国每日报表（支持通知管理开关、角色过滤、额外接收人与待办配置）。"""
    rn_rule = None
    do_notify = True
    do_todo = False
    n_store = get_accident_notify_store()
    if n_store is not None and n_store.path.exists():
        rn_rule = n_store.primary_rule_for_trigger("region_national_report")
        if rn_rule is None:
            return {"total_sent": 0, "total_failed": 0, "disabled_by_notify_rule": True}
        d_mode = str(rn_rule.get("delivery_mode") or "notify")
        do_notify = d_mode in ("notify", "both")
        do_todo = d_mode in ("todo", "both")

    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    targets = _targets(national_data.get("recipient_phones", []))
    if rn_rule is not None and not test_mode:
        roles_set = set(rn_rule.get("recipient_roles") or [])
        targets = _filter_targets_by_roles(targets, roles_set)
        if rn_rule.get("custom_recipients"):
            targets.extend(_targets(rn_rule["custom_recipients"]))
        targets = _dedupe_target_dicts(targets)
    total_sent = 0
    total_failed = 0
    report_todo_client = None
    todo_cfg = _resolve_todo_config(todo_config)
    if not test_mode and (do_todo or (_report_todo_enabled() and _should_create_todo_for_role("supervisor", todo_cfg))):
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    overdue_cnt = int(national_data.get("count_7d", 0)) + int(national_data.get("count_10d", 0)) + int(national_data.get("count_14d", 0))
    ctx = {
        "区域": "全国",
        "快照日期": national_data.get("snapshot_date", ""),
        "在修台数": national_data.get("total_vehicles", 0),
        "超期台数": overdue_cnt,
    }
    nat_buttons = accident_card_buttons("report_ready")
    action_url, action_label = accident_action_link("report_ready")
    card = build_national_summary_card(
        national_data,
        buttons=nat_buttons,
    )
    use_text = False
    text_msg = ""
    todo_sum = f"事故车全国日报（7天{national_data.get('count_7d', 0)}/10天{national_data.get('count_10d', 0)}/14天{national_data.get('count_14d', 0)}）"
    if rn_rule is not None and render_template_text is not None:
        r_title = render_template_text(rn_rule.get("title_template", ""), ctx, system_id="accident")
        r_body = render_template_text(rn_rule.get("body_template", ""), ctx, system_id="accident")
        if rn_rule.get("msg_format") == "text":
            use_text = True
            raw_text = f"{r_title}\n{r_body}".strip() if r_title else r_body
            text_msg = ensure_text_action_link(raw_text, action_url, action_label)
        todo_sum = render_template_text(rn_rule.get("todo_summary_template", ""), ctx, system_id="accident") or todo_sum

    for target in targets:
        phone = target.get("phone") or ""
        open_id = _resolve_target(target)
        if not open_id:
            total_failed += 1
            continue

        from rule_engine import resolve_person_name

        r_name = resolve_person_name(open_id=open_id, phone=phone, name=target.get("name") or "") or ("测试接收人" if test_mode else "")
        t_role = str(target.get("role") or "national").strip() or "national"
        with heroclaw_context(
            system_id="accident",
            scene=(rn_rule["name"] if rn_rule else "全国事故车日报"),
            rule_id=(rn_rule["id"] if rn_rule else "accident_region_daily"),
            event_type="report_ready",
            action_url=action_url,
            action_label=action_label,
            buttons=nat_buttons,
            recipient_name=r_name,
            recipient_role=("national" if t_role == "custom" else t_role),
            region="全国",
            biz_key=f"national-daily:{national_data.get('snapshot_date', '')}",
        ):
            if do_notify:
                result1 = (
                    send_text_message(open_id, text_msg)
                    if use_text
                    else send_card_message(open_id, card)
                )
                result2 = send_file_message(open_id, excel_path) if excel_path else None
                sent = result1 is not None
            else:
                result2 = None
                sent = True

            task_guid = ""
            todo_action = ""
            if report_todo_client is not None:
                task_guid, todo_action = _maybe_create_report_todo(
                    report_todo_client,
                    rule_id=5,
                    scope="national",
                    summary=todo_sum,
                    description=f"统计周期：{national_data.get('date_range', '')}，在修 {national_data.get('total_vehicles', 0)} 台",
                    snapshot_date=national_data.get("snapshot_date", ""),
                    open_id=open_id,
                    event_type="report_ready",
                    action_url=action_url,
                    action_label=action_label,
                )

        total_sent += 1 if sent else 0
        total_failed += 1 if not sent else 0

        log_entry = {
            "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            "rule": 5, "phone": phone, "open_id": open_id,
            "recipient_name": r_name,
            "status": "sent" if sent else "failed",
            "excel_sent": result2 is not None,
        }
        if task_guid:
            log_entry["task_guid"] = task_guid
        if todo_action:
            log_entry["todo_action"] = todo_action
        _log_followup(log_entry)
        time.sleep(0.5)

    return {"total_sent": total_sent, "total_failed": total_failed}


if __name__ == "__main__":
    print("message_dispatcher 模块 — 请通过 reminder_pipeline.py 调用")
