"""消息分发器 — 将规则引擎输出转化为飞书消息并发送。

负责：消息路由、限速、去重、日志记录、以及 Rule 1 事故车超期飞书 Todo 同步与自动完成。
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

# 同目录导入
sys.path.insert(0, str(Path(__file__).resolve().parent))
from feishu_client import (
    resolve_phone_to_open_id,
    send_card_message,
    send_file_message,
    build_alert_card,
    build_store_report_card,
    build_region_report_card,
    build_national_summary_card,
)
from time_utils import beijing_strftime

try:
    from mhero_auth.feishu_todo import (
        FeishuTodoClient,
        FeishuTodoResult,
        from_env as _todo_client_from_env,
    )
except ImportError:  # pragma: no cover - mhero_auth 未安装时优雅降级
    FeishuTodoClient = None  # type: ignore[assignment]
    FeishuTodoResult = None  # type: ignore[assignment]
    _todo_client_from_env = None  # type: ignore[assignment]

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
    """追加写入审计日志。"""
    FOLLOWUP_DIR.mkdir(parents=True, exist_ok=True)
    log_path = FOLLOWUP_DIR / "followup_log.jsonl"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _report_todo_enabled() -> bool:
    """Rules 3/4/5 汇总报表默认仅发 IM，显式配置 ACCIDENT_REPORT_TODO_ENABLED=1 时才创建 Todo。"""
    raw = (os.getenv("ACCIDENT_REPORT_TODO_ENABLED") or "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def _origin_url() -> str:
    return (
        os.getenv("ACCIDENT_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or ""
    ).strip()


def _create_todo_client(*, dry_run: bool = False):
    """优雅构造 FeishuTodoClient；未安装 mhero_auth 或缺少凭据时返回 None，绝不阻断 IM 发送。"""
    if _todo_client_from_env is None:
        return None
    try:
        return _todo_client_from_env(dry_run=dry_run)
    except Exception:  # noqa: BLE001
        return None


def _build_rule1_todo_fields(alert: dict, snapshot_date: str = "") -> tuple[str, str, str]:
    """构造 Rule 1 事故车超期告警对应的飞书 Todo (summary, description, due_at)。"""
    level = alert.get("level") or {}
    level_label = str(level.get("label") or "超期").strip()
    store_name = str(alert.get("store_name") or alert.get("store_code") or "").strip()
    vin = str(alert.get("vin") or "").strip()
    vin_short = vin[-8:] if vin else ""
    days_in_shop = alert.get("days_in_shop", 0)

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
    desc_parts.append(" | ".join(meta_parts))
    description = "\n".join(desc_parts)

    due_date = str(
        alert.get("snapshot_date")
        or snapshot_date
        or beijing_strftime("%Y-%m-%d")
    ).strip()
    return summary, description, due_date


def _targets(raw) -> list[dict]:
    """收件人可以是手机号字符串，或 {name, phone, open_id}。"""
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
            people.append({
                "name": str(item.get("name") or "").strip(),
                "phone": phone,
                "open_id": open_id,
            })
    return people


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
) -> dict:
    """发送 Rule 1 的分级告警消息（卡片格式）并同步收件人飞书 Todo（含自动闭环）。"""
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
    resolved_open_ids_by_vin: dict[str, set[str]] = {}
    failed_resolution_vins: set[str] = set()
    origin_url = _origin_url()
    permission_blocked = False

    for alert in alerts:
        vin = str(alert.get("vin") or "").strip()
        if vin:
            active_vins.add(vin)
        targets = _targets(alert.get("recipient_phones", []))
        card = build_alert_card(alert)
        summary, description, due_date = _build_rule1_todo_fields(alert, snapshot_date or "")

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                if vin:
                    failed_resolution_vins.add(vin)
                _log_followup({
                    "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                    "rule": 1, "vin": vin, "phone": phone,
                    "status": "failed", "error": "open_id_not_found",
                })
                total_failed += 1
                continue

            if vin:
                resolved_open_ids_by_vin.setdefault(vin, set()).add(open_id)

            result = send_card_message(open_id, card)
            success = result is not None

            task_guid = ""
            todo_action = ""
            todo_error = ""

            if allow_todo and vin:
                if client is None:
                    todo_action = "skipped"
                    todo_skipped += 1
                elif permission_blocked:
                    todo_action = "permission_denied"
                    todo_permission_denied += 1
                else:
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
                    existing_guid = str(task_guids.get(open_id) or "").strip()

                    try:
                        todo_res = client.upsert_todo(
                            existing_task_guid=existing_guid,
                            summary=summary,
                            assignee_open_ids=[open_id],
                            description=description,
                            due_at=due_date,
                            origin_name=_TODO_ORIGIN_NAME,
                            origin_url=origin_url,
                            system=_TODO_SYSTEM_NAME,
                            dedup_key=f"rule1:{vin}:{open_id}",
                        )
                    except Exception as exc:  # noqa: BLE001
                        todo_action = "error"
                        todo_error = str(exc)
                        todo_failed += 1
                    else:
                        todo_action = getattr(todo_res, "action", "") or ""
                        if getattr(todo_res, "ok", False):
                            saved_guid = str(getattr(todo_res, "task_guid", "") or existing_guid).strip()
                            if saved_guid:
                                task_guid = saved_guid
                                if task_guids.get(open_id) != saved_guid:
                                    task_guids[open_id] = saved_guid
                                    history_dirty = True
                            if todo_action == "created":
                                todo_created += 1
                            elif todo_action == "updated":
                                todo_updated += 1
                            else:
                                todo_skipped += 1
                        else:
                            todo_error = str(getattr(todo_res, "error", "") or "")
                            if getattr(todo_res, "permission_missing", False):
                                todo_permission_denied += 1
                                permission_blocked = True
                            elif todo_action in ("disabled", "skipped"):
                                todo_skipped += 1
                            else:
                                todo_failed += 1
            elif test_mode:
                todo_action = "skipped_test_mode"
                todo_skipped += 1

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 1, "vin": vin, "phone": phone, "open_id": open_id,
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

    # 若仍在超期列表中的 VIN 更换了门店售后负责人（且无解析失败），关闭旧负责人的历史 Todo
    if allow_todo and client is not None and complete_resolved and not permission_blocked:
        reassign_stats = {"completed": 0, "failed": 0, "permission_denied": 0, "skipped": 0}
        for vin in active_vins:
            if vin in failed_resolution_vins or permission_blocked:
                continue
            entry = history.get(vin)
            if not isinstance(entry, dict) or not isinstance(entry.get("task_guids"), dict):
                continue
            current_oids = resolved_open_ids_by_vin.get(vin, set())
            stale_pairs = [
                (str(oid).strip(), str(guid).strip())
                for oid, guid in list(entry["task_guids"].items())
                if str(oid).strip() and str(guid).strip() and str(oid).strip() not in current_oids
            ]
            for old_oid, old_guid in stale_pairs:
                if permission_blocked:
                    reassign_stats["permission_denied"] += 1
                    continue
                prev_denied = reassign_stats["permission_denied"]
                if _complete_single_todo(
                    client,
                    vin=vin,
                    open_id=old_oid,
                    task_guid=old_guid,
                    entry=entry,
                    stats=reassign_stats,
                    reason="recipient_changed",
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
) -> tuple[str, str]:
    """仅当 ACCIDENT_REPORT_TODO_ENABLED=1 时为 Rules 3/4/5 创建每日汇总 Todo（非阻塞）。"""
    if client is None or not open_id:
        return "", ""
    due_date = str(snapshot_date or beijing_strftime("%Y-%m-%d")).strip()
    try:
        res = client.create_todo(
            summary=summary,
            assignee_open_ids=[open_id],
            description=description,
            due_at=due_date,
            origin_name=_TODO_ORIGIN_NAME,
            origin_url=_origin_url(),
            system=_TODO_SYSTEM_NAME,
            dedup_key=f"rule{rule_id}:{scope}:{due_date}:{open_id}",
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
) -> dict:
    """发送 Rule 3 门店每日报表（card 摘要 + file Excel；默认仅 IM）。"""
    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    total_sent = 0
    total_failed = 0
    report_todo_client = None
    if _report_todo_enabled() and not test_mode:
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    for store_code, report in store_reports.items():
        targets = _targets(report.get("recipient_phones", []))
        if not skip_filter and not report.get("count_7d", 0) and not report.get("count_10d", 0) and not report.get("count_14d", 0):
            continue

        card = build_store_report_card(report["store_name"], report)
        excel_path = (excel_paths or {}).get(store_code)

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                total_failed += 1
                continue

            # 先发 card 摘要
            result1 = send_card_message(open_id, card)
            # 再发 Excel 文件
            result2 = send_file_message(open_id, excel_path) if excel_path else None

            sent = result1 is not None
            total_sent += 1 if sent else 0
            total_failed += 1 if not sent else 0

            task_guid = ""
            todo_action = ""
            if report_todo_client is not None:
                task_guid, todo_action = _maybe_create_report_todo(
                    report_todo_client,
                    rule_id=3,
                    scope=store_code,
                    summary=f"事故车门店日报：{report.get('store_name', store_code)}（7天{report.get('count_7d', 0)}/10天{report.get('count_10d', 0)}/14天{report.get('count_14d', 0)}）",
                    description=f"统计周期：{report.get('date_range', '')}，在修 {report.get('total', 0)} 台",
                    snapshot_date=report.get("snapshot_date", ""),
                    open_id=open_id,
                )

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 3, "store_code": store_code, "phone": phone, "open_id": open_id,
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
) -> dict:
    """发送 Rule 4 区域每日报表（card 摘要 + file Excel；默认仅 IM）。"""
    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    total_sent = 0
    total_failed = 0
    report_todo_client = None
    if _report_todo_enabled() and not test_mode:
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    for region_name, report in region_reports.items():
        targets = _targets(report.get("recipient_phones", []))
        if not skip_filter and not report.get("count_7d", 0) and not report.get("count_10d", 0) and not report.get("count_14d", 0):
            continue

        card = build_region_report_card(region_name, report)
        excel_path = (excel_paths or {}).get(region_name)

        for target in targets:
            phone = target.get("phone") or ""
            open_id = _resolve_target(target)
            if not open_id:
                total_failed += 1
                continue

            # 先发 card 摘要
            result1 = send_card_message(open_id, card)
            # 再发 Excel 文件
            result2 = send_file_message(open_id, excel_path) if excel_path else None

            sent = result1 is not None
            total_sent += 1 if sent else 0
            total_failed += 1 if not sent else 0

            task_guid = ""
            todo_action = ""
            if report_todo_client is not None:
                task_guid, todo_action = _maybe_create_report_todo(
                    report_todo_client,
                    rule_id=4,
                    scope=region_name,
                    summary=f"事故车区域日报：{region_name}（7天{report.get('count_7d', 0)}/10天{report.get('count_10d', 0)}/14天{report.get('count_14d', 0)}）",
                    description=f"统计周期：{report.get('date_range', '')}，在修 {report.get('total_vehicles', 0)} 台",
                    snapshot_date=report.get("snapshot_date", ""),
                    open_id=open_id,
                )

            log_entry = {
                "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "rule": 4, "region": region_name, "phone": phone, "open_id": open_id,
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
) -> dict:
    """发送 Rule 5 全国每日报表（card 摘要 + file Excel；默认仅 IM）。"""
    if dry_run:
        return {"total_sent": 0, "total_failed": 0, "dry_run": True}

    targets = _targets(national_data.get("recipient_phones", []))
    total_sent = 0
    total_failed = 0
    report_todo_client = None
    if _report_todo_enabled() and not test_mode:
        report_todo_client = todo_client if todo_client is not None else _create_todo_client(dry_run=False)

    card = build_national_summary_card(national_data)

    for target in targets:
        phone = target.get("phone") or ""
        open_id = _resolve_target(target)
        if not open_id:
            total_failed += 1
            continue

        # 先发 card 摘要
        result1 = send_card_message(open_id, card)
        # 再发 Excel 文件
        result2 = send_file_message(open_id, excel_path) if excel_path else None

        sent = result1 is not None
        total_sent += 1 if sent else 0
        total_failed += 1 if not sent else 0

        task_guid = ""
        todo_action = ""
        if report_todo_client is not None:
            task_guid, todo_action = _maybe_create_report_todo(
                report_todo_client,
                rule_id=5,
                scope="national",
                summary=f"事故车全国日报（7天{national_data.get('count_7d', 0)}/10天{national_data.get('count_10d', 0)}/14天{national_data.get('count_14d', 0)}）",
                description=f"统计周期：{national_data.get('date_range', '')}，在修 {national_data.get('total_vehicles', 0)} 台",
                snapshot_date=national_data.get("snapshot_date", ""),
                open_id=open_id,
            )

        log_entry = {
            "ts": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            "rule": 5, "phone": phone, "open_id": open_id,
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
