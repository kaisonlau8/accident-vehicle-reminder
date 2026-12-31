"""规则引擎 — 评估提醒规则，产出通知列表。

规则 1: 事故车超期分级告警（≥7天黄色/≥10天橙色/≥14天红色，每日持续跟踪）
规则 2: 已作废工单不计入告警和统计
规则 3: 门店每日报表
规则 4: 区域每日报表
规则 5: 全国每日报表+KPI
"""

import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import openpyxl

try:
    from mhero_auth.feishu_todo import normalize_todo_config as _shared_normalize_todo_config
except ImportError:  # pragma: no cover
    _shared_normalize_todo_config = None  # type: ignore[assignment]

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
FOLLOWUP_DIR = Path(__file__).resolve().parent.parent / "data" / "followup"
ALERT_HISTORY_PATH = FOLLOWUP_DIR / "alert_history.json"
LIST_XLSX_PATH = Path(__file__).resolve().parent.parent / "list.xlsx"

# 事故车提醒默认：不为督导创建 Todo，仅为对应门店联络人创建 Todo
DEFAULT_TODO_CONFIG = {
    "todo_for_supervisor": False,
    "todo_for_store": True,
}
DEFAULT_OVERDUE_THRESHOLDS = [7, 10, 14]
_LEVEL_COLORS = ("yellow", "orange", "red")
_LEVEL_ICONS = ("⚠️", "🚨", "🔴")


def _parse_bool_flag(value, default: bool) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off", ""):
        return False
    return bool(default)


def normalize_todo_config(raw=None) -> dict[str, bool]:
    """标准化事故车提醒的飞书待办创建对象配置（默认 supervisor=False, store=True）。"""
    if _shared_normalize_todo_config is not None:
        return _shared_normalize_todo_config(
            raw,
            default_supervisor=DEFAULT_TODO_CONFIG["todo_for_supervisor"],
            default_store=DEFAULT_TODO_CONFIG["todo_for_store"],
        )
    src = raw if isinstance(raw, dict) else {}
    return {
        "todo_for_supervisor": _parse_bool_flag(
            src.get("todo_for_supervisor"),
            DEFAULT_TODO_CONFIG["todo_for_supervisor"],
        ),
        "todo_for_store": _parse_bool_flag(
            src.get("todo_for_store"),
            DEFAULT_TODO_CONFIG["todo_for_store"],
        ),
    }


def load_todo_config(rules_path: Path | None = None) -> dict[str, bool]:
    """从 config/rules.json 读取 todo_config（缺失时返回默认：督导关、门店开）。"""
    path = Path(rules_path) if rules_path is not None else (CONFIG_DIR / "rules.json")
    if not path.exists():
        return normalize_todo_config(None)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_todo_config(data.get("todo_config") if isinstance(data, dict) else None)
    except (OSError, ValueError):
        return normalize_todo_config(None)


def save_todo_config(todo_config: dict | None, rules_path: Path | None = None) -> dict[str, bool]:
    """原子更新 config/rules.json 中的 todo_config，保留全部规则配置。"""
    path = Path(rules_path) if rules_path is not None else (CONFIG_DIR / "rules.json")
    all_data: dict = {"rules": []}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            all_data = loaded

    normalized = normalize_todo_config(todo_config)
    all_data["todo_config"] = normalized
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(all_data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return normalized


def _default_overdue_levels() -> list[dict]:
    return [
        {
            "threshold": t,
            "label": f"{t}天超期",
            "color": _LEVEL_COLORS[i],
            "icon": _LEVEL_ICONS[i],
        }
        for i, t in enumerate(DEFAULT_OVERDUE_THRESHOLDS)
    ]


def get_overdue_levels(rules: list[dict] | None = None) -> list[dict]:
    """返回 Rule 1 排序后的 3 级超期阈值列表（缺省回退 7/10/14 天）。"""
    src = rules if rules is not None else load_rules_config()
    alert_rule = next((r for r in src if isinstance(r, dict) and r.get("id") == 1), None)
    raw_levels = (alert_rule or {}).get("levels") or []
    parsed: list[dict] = []
    for i, lv in enumerate(raw_levels):
        if not isinstance(lv, dict):
            continue
        try:
            th = int(lv.get("threshold"))
        except (TypeError, ValueError):
            continue
        if th <= 0:
            continue
        parsed.append({
            "threshold": th,
            "label": str(lv.get("label") or f"{th}天超期").strip(),
            "color": str(lv.get("color") or _LEVEL_COLORS[min(i, 2)]),
            "icon": str(lv.get("icon") or _LEVEL_ICONS[min(i, 2)]),
        })
    if not parsed:
        return _default_overdue_levels()
    parsed.sort(key=lambda x: x["threshold"])
    return parsed


def load_overdue_thresholds_meta(rules_path: Path | None = None) -> dict:
    """读取当前 3 级超期阈值及最近修改留痕。"""
    path = Path(rules_path) if rules_path is not None else (CONFIG_DIR / "rules.json")
    all_data: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                all_data = loaded
        except (OSError, ValueError):
            all_data = {}
    levels = get_overdue_levels(all_data.get("rules") if isinstance(all_data.get("rules"), list) else None)
    return {
        "levels": levels,
        "thresholds": [lv["threshold"] for lv in levels],
        "updated_at": str(all_data.get("thresholds_updated_at") or ""),
        "updated_by": str(all_data.get("thresholds_updated_by") or ""),
    }


def save_overdue_thresholds(
    thresholds: list[int],
    *,
    actor: str = "管理员",
    rules_path: Path | None = None,
) -> dict:
    """校验并原子保存 3 级超期在店天数阈值到 config/rules.json。"""
    if not isinstance(thresholds, (list, tuple)) or len(thresholds) != 3:
        raise ValueError("请填写完整的 3 级超期天数阈值")
    vals: list[int] = []
    for raw in thresholds:
        try:
            v = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("超期阈值必须为正整数") from exc
        if v < 1 or v > 90:
            raise ValueError("超期阈值范围需在 1 ~ 90 天之间")
        vals.append(v)
    if not (vals[0] < vals[1] < vals[2]):
        raise ValueError("三级超期阈值需严格递增（黄色 < 橙色 < 红色）")

    from time_utils import beijing_strftime

    path = Path(rules_path) if rules_path is not None else (CONFIG_DIR / "rules.json")
    all_data: dict = {"rules": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                all_data = loaded
        except (OSError, ValueError):
            all_data = {"rules": []}
    rules = all_data.get("rules")
    if not isinstance(rules, list):
        rules = []
        all_data["rules"] = rules
    rule1 = next((r for r in rules if isinstance(r, dict) and r.get("id") == 1), None)
    if rule1 is None:
        rule1 = {
            "id": 1,
            "name": "事故车超期告警",
            "description": "事故车进店超期分级跟进提醒",
            "trigger": "daily",
            "trigger_time": "10:00",
            "recipients": ["store_service_manager"],
            "msg_type": "card",
            "enabled": True,
        }
        rules.insert(0, rule1)
    rule1["levels"] = [
        {
            "threshold": vals[i],
            "label": f"{vals[i]}天超期",
            "color": _LEVEL_COLORS[i],
            "icon": _LEVEL_ICONS[i],
        }
        for i in range(3)
    ]
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    all_data["thresholds_updated_at"] = now_str
    all_data["thresholds_updated_by"] = str(actor or "管理员").strip() or "管理员"

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(all_data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return {
        "levels": rule1["levels"],
        "thresholds": vals,
        "updated_at": now_str,
        "updated_by": all_data["thresholds_updated_by"],
    }


def sync_rules_json_from_notify_rules(
    notify_rules: list[dict],
    *,
    todo_flags: dict[str, bool] | None = None,
    actor: str = "管理员",
    rules_path: Path | None = None,
) -> None:
    """将通知管理单一配置同步回 config/rules.json，彻底消除双配置冲突。"""
    from time_utils import beijing_strftime

    path = Path(rules_path) if rules_path is not None else (CONFIG_DIR / "rules.json")
    all_data: dict = {"rules": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                all_data = loaded
        except (OSError, ValueError):
            all_data = {"rules": []}

    if todo_flags is not None:
        all_data["todo_config"] = normalize_todo_config(todo_flags)

    rules = all_data.get("rules")
    if isinstance(rules, list) and isinstance(notify_rules, list):
        by_trigger = {}
        for nr in notify_rules:
            if not isinstance(nr, dict):
                continue
            tt = str(nr.get("trigger_type") or "").strip()
            if tt and (tt not in by_trigger or nr.get("enabled")):
                by_trigger[tt] = nr

        role_map = {
            "store": "store_service_manager",
            "supervisor": "supervisor",
            "national": "national",
        }

        def _map_roles(nr: dict) -> list[str]:
            out = []
            for rk in nr.get("recipient_roles") or []:
                mapped = role_map.get(str(rk).strip())
                if mapped and mapped not in out:
                    out.append(mapped)
            return out

        r1_src = by_trigger.get("overdue_days")
        if r1_src is not None:
            r1 = next((r for r in rules if isinstance(r, dict) and r.get("id") == 1), None)
            if r1 is not None:
                r1["enabled"] = bool(r1_src.get("enabled", True))
                mapped_roles = _map_roles(r1_src)
                if mapped_roles:
                    r1["recipients"] = mapped_roles
                raw_th = (r1_src.get("trigger_params") or {}).get("threshold")
                levels = r1.get("levels")
                if raw_th is not None and isinstance(levels, list) and len(levels) >= 2:
                    try:
                        th1 = int(raw_th)
                        th2 = int(levels[1].get("threshold", 10))
                        if 1 <= th1 < th2:
                            levels[0]["threshold"] = th1
                            levels[0]["label"] = f"{th1}天超期"
                            all_data["thresholds_updated_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
                            all_data["thresholds_updated_by"] = str(actor or "管理员")
                    except (TypeError, ValueError):
                        pass

        r3_src = by_trigger.get("store_daily_summary")
        if r3_src is not None:
            r3 = next((r for r in rules if isinstance(r, dict) and r.get("id") == 3), None)
            if r3 is not None:
                r3["enabled"] = bool(r3_src.get("enabled", True))
                mapped_roles = _map_roles(r3_src)
                if mapped_roles:
                    r3["recipients"] = mapped_roles

        r45_src = by_trigger.get("region_national_report")
        if r45_src is not None:
            for rid in (4, 5):
                rk = next((r for r in rules if isinstance(r, dict) and r.get("id") == rid), None)
                if rk is not None:
                    rk["enabled"] = bool(r45_src.get("enabled", True))
                    mapped_roles = _map_roles(r45_src)
                    if mapped_roles:
                        rk["recipients"] = mapped_roles

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(all_data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _load_alert_history() -> dict:
    """加载告警历史（VIN → {first_alert_date, alert_count}）。"""
    if ALERT_HISTORY_PATH.exists():
        with open(ALERT_HISTORY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_alert_history(history: dict):
    """原子保存告警历史，避免并发读取到半写入 JSON。"""
    FOLLOWUP_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".alert_history-", suffix=".tmp", dir=str(FOLLOWUP_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, ALERT_HISTORY_PATH)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _cell(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def _normalize_region(value) -> str:
    """区域名归一化：去空白，长度大于1时去掉一个末尾「区」。"""
    text = "".join(str(value or "").split())
    if not text:
        return ""
    if len(text) > 1 and text.endswith("区"):
        text = text[:-1]
    return text


def _person(name: str, phone: str, open_id: str = "") -> dict:
    return {"name": name.strip(), "phone": phone.strip(), "open_id": open_id.strip()}


def _person_reachable(person: dict | None) -> bool:
    if not person:
        return False
    return bool(str(person.get("open_id") or "").strip() or str(person.get("phone") or "").strip())


SEGMENTS_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "store_segments.json"


def _get_store_groups_client():
    try:
        from mhero_auth import store_groups as _sg

        return _sg
    except ImportError:
        return None


def resolve_store_via_groups(store_code: str = "", store_name: str = "") -> dict | None:
    """实时查询 mhero_auth.store_groups（门店关联）解析标准门店编码、标准门店名称与售后区域。"""
    sg = _get_store_groups_client()
    if sg is None or not sg.is_available():
        return None
    code = _cell(store_code)
    name = _cell(store_name)
    res = None
    if code:
        res = sg.resolve_store(code)
    if (res is None or res.get("status") != "mapped") and name:
        name_res = sg.resolve_store(name)
        if name_res is not None and (name_res.get("status") == "mapped" or res is None):
            res = name_res
    return res


def apply_store_groups_to_record(rec: dict, stores_config: dict | None = None) -> dict:
    """按最新「门店关联」快照实时映射单条工单记录的门店编码、门店名称与售后区域（不修改原 dict）。"""
    out = dict(rec)
    resolved = resolve_store_via_groups(out.get("store_code", ""), out.get("store_name", ""))
    if resolved is None:
        return out
    status = str(resolved.get("status") or "").strip()
    if status == "mapped":
        canon_code = _cell(resolved.get("code"))
        canon_name = _cell(resolved.get("name"))
        canon_region = _cell(resolved.get("region"))
        if canon_code:
            if _cell(out.get("store_code")) != canon_code:
                out.setdefault("_raw_store_code", _cell(out.get("store_code")))
            out["store_code"] = canon_code
        if not canon_name and canon_code and isinstance(stores_config, dict):
            canon_name = _cell((stores_config.get("stores") or {}).get(canon_code, {}).get("name"))
        if canon_name:
            if _cell(out.get("store_name")) != canon_name:
                out.setdefault("_raw_store_name", _cell(out.get("store_name")))
            out["store_name"] = canon_name
        if canon_region:
            if _cell(out.get("region")) != canon_region:
                out.setdefault("_raw_region", _cell(out.get("region")))
            out["region"] = canon_region
        out["_store_group_status"] = "mapped"
    elif status in ("non_store", "pending"):
        out["_store_group_status"] = status
    return out


def apply_store_groups_to_records(records: list[dict], stores_config: dict | None = None) -> list[dict]:
    """批量实时按「门店关联」快照规范化工单记录列表。"""
    sg = _get_store_groups_client()
    if sg is None or not sg.is_available():
        return [dict(r) if isinstance(r, dict) else r for r in records]
    return [
        apply_store_groups_to_record(r, stores_config) if isinstance(r, dict) else r
        for r in records
    ]


def _extract_overlay_from_snapshot(data: dict) -> dict | None:
    if not isinstance(data, dict) or not isinstance(data.get("stores"), list):
        return None
    store_segments = {
        str(s.get("code") or "").strip(): list(s.get("segments") or [])
        for s in data["stores"]
        if isinstance(s, dict) and s.get("code")
    }
    code_aliases = {}
    for rec in (data.get("store_mappings") or {}).values():
        if isinstance(rec, dict) and rec.get("status") == "mapped":
            rc = str(rec.get("raw_code") or "").strip().upper()
            tc = str(rec.get("target_code") or "").strip().upper()
            if rc and tc and rc != tc and rc not in code_aliases:
                code_aliases[rc] = tc
    return {
        "segments": data.get("segments") or [],
        "store_segments": store_segments,
        "store_code_aliases": code_aliases,
    }


def _load_store_groups_overlay() -> dict:
    """读取 m-hero-groups 门店分群与门店关联映射（优先 mhero_auth.store_groups 实时热读，其次本地缓存）。"""
    sg = _get_store_groups_client()
    if sg is not None and sg.is_available():
        try:
            overlay = _extract_overlay_from_snapshot(sg.load_snapshot())
            if overlay is not None:
                return overlay
        except Exception:  # noqa: BLE001
            pass
    export_file = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if export_file:
        path = Path(export_file).expanduser()
        if path.is_file():
            try:
                overlay = _extract_overlay_from_snapshot(json.loads(path.read_text(encoding="utf-8")))
                if overlay is not None:
                    return overlay
            except (OSError, ValueError):
                pass
    if SEGMENTS_CACHE_PATH.is_file():
        try:
            cached = json.loads(SEGMENTS_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return cached
        except (OSError, ValueError):
            pass
    return {"segments": [], "store_segments": {}, "store_code_aliases": {}}


_LIVE_CONTACTS_CACHE: dict = {"sig": None, "stores": {}, "regions": {}}


def _file_sig(raw_path: str):
    p = str(raw_path or "").strip()
    if not p:
        return None
    try:
        fp = Path(p).expanduser()
        st = fp.stat()
        if not fp.is_file():
            return None
        return (str(fp), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load_stores_from_live_contacts() -> tuple[dict, dict] | None:
    """当 MHERO_CONTACTS_EXPORT_PATH 存在时，按 mtime 实时热读猛士联络人共享快照。"""
    c_sig = _file_sig(os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip())
    if c_sig is None:
        return None
    if _LIVE_CONTACTS_CACHE.get("sig") == c_sig and _LIVE_CONTACTS_CACHE.get("stores"):
        return (
            {k: dict(v) for k, v in _LIVE_CONTACTS_CACHE["stores"].items()},
            {k: dict(v) for k, v in _LIVE_CONTACTS_CACHE["regions"].items()},
        )
    try:
        payload = json.loads(Path(c_sig[0]).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("stores"), list):
            return None
        stores: dict = {}
        regions: dict = {}
        for item in payload.get("stores") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "active").strip().lower() == "retired":
                continue
            store_code = _cell(item.get("code"))
            if not store_code:
                continue
            region_name = _cell(item.get("region"))
            store_name = _cell(item.get("name")) or store_code
            sup_raw = item.get("supervisor") if isinstance(item.get("supervisor"), dict) else {}
            supervisor = _person(
                _cell(sup_raw.get("name")),
                _cell(sup_raw.get("phone")),
                _cell(sup_raw.get("open_id")),
            )
            raw_mgrs = item.get("service_managers")
            if not isinstance(raw_mgrs, list):
                single = item.get("service_manager")
                raw_mgrs = [single] if isinstance(single, dict) else []
            unique_managers = []
            seen_managers: dict = {}
            for m in raw_mgrs:
                if not isinstance(m, dict):
                    continue
                mgr = _person(_cell(m.get("name")), _cell(m.get("phone")), _cell(m.get("open_id")))
                if not (mgr["name"] or mgr["phone"] or mgr["open_id"]):
                    continue
                key = mgr["open_id"] or mgr["name"]
                if key and key in seen_managers:
                    kept = seen_managers[key]
                    kept["phone"] = kept["phone"] or mgr["phone"]
                    kept["open_id"] = kept["open_id"] or mgr["open_id"]
                    continue
                if key:
                    seen_managers[key] = mgr
                unique_managers.append(mgr)
            service_manager = unique_managers[0] if unique_managers else _person("", "")
            stores[store_code] = {
                "name": store_name,
                "region": region_name,
                "province": _cell(item.get("province")),
                "city": _cell(item.get("city")),
                "district": _cell(item.get("district")),
                "service_manager": service_manager,
                "service_managers": unique_managers,
                "supervisor": supervisor,
            }
            region_key = _normalize_region(region_name)
            if region_key and _person_reachable(supervisor):
                regions[region_key] = {"name": region_name, "supervisor": supervisor}
        if not stores:
            return None
        _LIVE_CONTACTS_CACHE["sig"] = c_sig
        _LIVE_CONTACTS_CACHE["stores"] = stores
        _LIVE_CONTACTS_CACHE["regions"] = regions
        return (
            {k: dict(v) for k, v in stores.items()},
            {k: dict(v) for k, v in regions.items()},
        )
    except Exception:  # noqa: BLE001
        return None


def _load_store_contact_overrides() -> dict:
    stores_json_path = CONFIG_DIR / "stores.json"
    if not stores_json_path.exists():
        return {}
    try:
        with open(stores_json_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    ov = raw.get("store_contact_overrides") if isinstance(raw, dict) else None
    return ov if isinstance(ov, dict) else {}


def _apply_store_contact_overrides(stores: dict) -> dict:
    overrides = _load_store_contact_overrides()
    if not overrides or not isinstance(stores, dict):
        return stores
    by_upper = {str(k).strip().upper(): k for k in stores.keys()}
    for raw_code, ov in overrides.items():
        if not isinstance(ov, dict):
            continue
        code_u = str(raw_code or "").strip().upper()
        target_key = by_upper.get(code_u)
        if target_key is None:
            continue
        entry = dict(stores[target_key])
        mgr_list = ov.get("service_managers")
        if isinstance(mgr_list, list):
            clean_mgrs = [
                _person(
                    str(m.get("name") or "").strip(),
                    str(m.get("phone") or "").strip(),
                    str(m.get("open_id") or "").strip(),
                )
                for m in mgr_list
                if isinstance(m, dict) and (m.get("name") or m.get("phone") or m.get("open_id"))
            ]
            entry["service_managers"] = clean_mgrs
            entry["service_manager"] = clean_mgrs[0] if clean_mgrs else _person("", "")
        elif isinstance(ov.get("service_manager"), dict):
            m = ov["service_manager"]
            p = _person(
                str(m.get("name") or "").strip(),
                str(m.get("phone") or "").strip(),
                str(m.get("open_id") or "").strip(),
            )
            entry["service_manager"] = p
            entry["service_managers"] = [p] if (p["name"] or p["phone"] or p["open_id"]) else []
        stores[target_key] = entry
    return stores


def load_stores_config() -> dict:
    """优先实时热读猛士联络人共享快照（MHERO_CONTACTS_EXPORT_PATH），否则回退本地 list.xlsx。

    列：门店编码、区域、门店名称、督导姓名、督导飞书电话号、督导open_id、
    售后负责人、售后电话、售后open_id 及 2~4 号售后负责人列。省市区只缓存。
    全国收件人仍从 config/stores.json 读取。
    """
    live = _load_stores_from_live_contacts()
    if live is not None:
        stores, regions = live
        stores = _apply_store_contact_overrides(dict(stores))
        overlay = _load_store_groups_overlay()
        store_segments = overlay.get("store_segments") or {}
        for code, info in stores.items():
            info["segments"] = list(store_segments.get(code) or [])
        return {
            "stores": stores,
            "regions": regions,
            "segments": list(overlay.get("segments") or []),
            "store_code_aliases": dict(overlay.get("store_code_aliases") or {}),
            "national_recipients": _load_national_recipients(),
        }

    if not LIST_XLSX_PATH.exists():
        return {"stores": {}, "regions": {}, "national_recipients": _load_national_recipients()}

    wb = openpyxl.load_workbook(str(LIST_XLSX_PATH), data_only=True)
    ws = wb[wb.sheetnames[0]]
    header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None) or ()
    headers = [_cell(cell) for cell in header_row]
    index = {name: i for i, name in enumerate(headers) if name}

    def col(row: tuple, *names: str) -> str:
        for name in names:
            pos = index.get(name)
            if pos is None or pos >= len(row):
                continue
            text = _cell(row[pos])
            if text:
                return text
        return ""

    stores = {}
    regions = {}

    for row in ws.iter_rows(min_row=2, values_only=True):
        store_code = col(row, "门店编码", "店代码")
        if not store_code:
            continue

        region_name = col(row, "区域")
        store_name = col(row, "门店名称", "店名称")
        supervisor = _person(
            col(row, "督导姓名", "督导"),
            col(row, "督导飞书电话号", "督导手机号"),
            col(row, "督导open_id"),
        )
        # 旧表没有售后负责人列时，退回提醒人1，避免未同步前完全发不出去。
        service_managers = []
        for slot in range(1, 5):
            if slot == 1:
                manager = _person(
                    col(row, "售后负责人", "提醒人1"),
                    col(row, "售后电话", "电话1"),
                    col(row, "售后open_id"),
                )
            else:
                manager = _person(
                    col(row, f"售后负责人{slot}", f"提醒人{slot}"),
                    col(row, f"售后电话{slot}", f"电话{slot}"),
                    col(row, f"售后open_id{slot}"),
                )
            if manager["name"] or manager["phone"] or manager["open_id"]:
                service_managers.append(manager)

        # 同一人可能因主列 + 编号列重复出现，按 open_id（否则姓名）去重。
        unique_managers = []
        seen_managers: dict = {}
        for manager in service_managers:
            key = manager["open_id"] or manager["name"]
            if key and key in seen_managers:
                kept = seen_managers[key]
                kept["phone"] = kept["phone"] or manager["phone"]
                kept["open_id"] = kept["open_id"] or manager["open_id"]
                continue
            if key:
                seen_managers[key] = manager
            unique_managers.append(manager)
        service_managers = unique_managers
        service_manager = service_managers[0] if service_managers else _person("", "")

        stores[store_code] = {
            "name": store_name,
            "region": region_name,
            "province": col(row, "门店省"),
            "city": col(row, "门店市"),
            "district": col(row, "门店区"),
            "service_manager": service_manager,
            "service_managers": service_managers,
            "supervisor": supervisor,
        }

        region_key = _normalize_region(region_name)
        if region_key and _person_reachable(supervisor):
            regions[region_key] = {"name": region_name, "supervisor": supervisor}

    stores = _apply_store_contact_overrides(stores)
    overlay = _load_store_groups_overlay()
    store_segments = overlay.get("store_segments") or {}
    for code, info in stores.items():
        info["segments"] = list(store_segments.get(code) or [])

    return {
        "stores": stores,
        "regions": regions,
        "segments": list(overlay.get("segments") or []),
        "store_code_aliases": dict(overlay.get("store_code_aliases") or {}),
        "national_recipients": _load_national_recipients(),
    }


def _national_recipients_read_paths() -> list[Path]:
    paths: list[Path] = []
    env_path = (os.getenv("ACCIDENT_NATIONAL_RECIPIENTS_PATH") or "").strip()
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.append(CONFIG_DIR / "stores.local.json")
    paths.append(CONFIG_DIR / "stores.json")
    return paths


def _extract_national_map(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if "national_recipients" in raw:
        nr = raw.get("national_recipients")
        return dict(nr) if isinstance(nr, dict) else {}
    if not ({"stores", "regions", "version"} & set(raw.keys())):
        return dict(raw)
    return {}


def _load_national_recipients() -> dict:
    for path in _national_recipients_read_paths():
        if not path.exists():
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        extracted = _extract_national_map(data)
        if extracted is not None:
            return extracted
    return {}


_GENERIC_RECIPIENT_NAMES = frozenset({
    "",
    "指定接收人",
    "原待办接收人",
    "测试接收人",
    "控制台测试接收人",
    "门店联络人",
    "全国收件人",
    "额外接收人",
    "外部接收人",
    "外部测试账号",
    "TEST",
    "test",
})
_PHONE_LIKE_RE = re.compile(r"^(?:\+?86[- ]?)?1[3-9]\d{9}$")
_MASKED_PHONE_RE = re.compile(r"^1[3-9]\d\*{3,5}\d{3,4}$")


def _clean_mobile(raw) -> str:
    s = re.sub(r"\D+", "", str(raw or ""))
    if len(s) == 13 and s.startswith("86"):
        s = s[2:]
    return s


def _is_generic_or_phone_name(raw) -> bool:
    txt = str(raw or "").strip()
    if not txt or txt in _GENERIC_RECIPIENT_NAMES:
        return True
    if txt.startswith("尾号"):
        return True
    if _PHONE_LIKE_RE.match(txt) or _MASKED_PHONE_RE.match(txt):
        return True
    return False


def _load_recipients_phone_map() -> dict[str, str]:
    path = CONFIG_DIR / "recipients.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        out: dict[str, str] = {}
        for entry in data.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            ph = _clean_mobile(entry.get("phone"))
            oid = str(entry.get("open_id") or "").strip()
            if ph and oid:
                out[ph] = oid
        return out
    except (OSError, ValueError):
        return {}


def _build_person_index(stores_config: dict | None = None) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]], list[dict]]:
    """聚合门店目录、督导与全国收件人，构建 open_id/手机号 -> 真实姓名 映射与员工选择器清单（不含明文手机号）。"""
    cfg = stores_config if isinstance(stores_config, dict) else load_stores_config()
    phone_to_oid = _load_recipients_phone_map()

    oid_to_name: dict[str, str] = {}
    phone_to_name: dict[str, str] = {}
    masked_to_names: dict[str, list[str]] = defaultdict(list)
    staff_by_oid: dict[str, dict] = {}
    role_rank = {"全国收件人": 0, "区域服务督导": 1, "门店售后负责人": 2}

    def _register(name: str, open_id: str, phone: str, *, role_label: str, region: str = "", store_name: str = "") -> None:
        clean_name = str(name or "").strip()
        clean_oid = str(open_id or "").strip()
        clean_ph = _clean_mobile(phone)
        if not clean_oid and clean_ph and clean_ph in phone_to_oid:
            clean_oid = phone_to_oid[clean_ph]
        if _is_generic_or_phone_name(clean_name):
            return
        if clean_oid and clean_oid not in oid_to_name:
            oid_to_name[clean_oid] = clean_name
        if clean_ph:
            if clean_ph not in phone_to_name:
                phone_to_name[clean_ph] = clean_name
            if len(clean_ph) == 11:
                masked = f"{clean_ph[:3]}****{clean_ph[-4:]}"
                if clean_name not in masked_to_names[masked]:
                    masked_to_names[masked].append(clean_name)
        if clean_oid:
            cur = staff_by_oid.get(clean_oid)
            if cur is None or role_rank.get(role_label, 9) < role_rank.get(cur["role_label"], 9):
                staff_by_oid[clean_oid] = {
                    "name": clean_name,
                    "open_id": clean_oid,
                    "role_label": role_label,
                    "region": str(region or "").strip(),
                    "store_name": str(store_name or "").strip(),
                }

    nr = cfg.get("national_recipients") or {}
    if isinstance(nr, dict):
        for n_name, val in nr.items():
            if isinstance(val, dict):
                _register(
                    str(n_name),
                    str(val.get("open_id") or ""),
                    str(val.get("phone") or ""),
                    role_label="全国收件人",
                )
            else:
                _register(str(n_name), "", str(val or ""), role_label="全国收件人")

    regions = cfg.get("regions") or {}
    if isinstance(regions, dict):
        for r_info in regions.values():
            if not isinstance(r_info, dict):
                continue
            sup = r_info.get("supervisor") or {}
            if isinstance(sup, dict):
                _register(
                    str(sup.get("name") or ""),
                    str(sup.get("open_id") or ""),
                    str(sup.get("phone") or ""),
                    role_label="区域服务督导",
                    region=str(r_info.get("name") or ""),
                )

    stores = cfg.get("stores") or {}
    if isinstance(stores, dict):
        for s_info in stores.values():
            if not isinstance(s_info, dict):
                continue
            s_name = str(s_info.get("name") or "").strip()
            s_region = str(s_info.get("region") or "").strip()
            sup = s_info.get("supervisor") or {}
            if isinstance(sup, dict):
                _register(
                    str(sup.get("name") or ""),
                    str(sup.get("open_id") or ""),
                    str(sup.get("phone") or ""),
                    role_label="区域服务督导",
                    region=s_region,
                    store_name=s_name,
                )
            mgrs = list(s_info.get("service_managers") or [])
            if isinstance(s_info.get("service_manager"), dict):
                mgrs.append(s_info["service_manager"])
            for mgr in mgrs:
                if not isinstance(mgr, dict):
                    continue
                _register(
                    str(mgr.get("name") or ""),
                    str(mgr.get("open_id") or ""),
                    str(mgr.get("phone") or ""),
                    role_label="门店售后负责人",
                    region=s_region,
                    store_name=s_name,
                )

    staff_list = sorted(
        staff_by_oid.values(),
        key=lambda x: (role_rank.get(x["role_label"], 9), x["region"], x["name"]),
    )
    return oid_to_name, phone_to_name, masked_to_names, staff_list


def build_staff_directory(stores_config: dict | None = None) -> list[dict]:
    """返回供前端按姓名搜索选择的去重员工目录（不含明文手机号）。"""
    _, _, _, staff_list = _build_person_index(stores_config)
    return staff_list


def resolve_person_name(
    *,
    open_id: str = "",
    phone: str = "",
    name: str = "",
    stores_config: dict | None = None,
) -> str:
    """将 open_id / 手机号 / 脱敏手机号解析为真实用户姓名；严禁返回手机号。"""
    clean_name = str(name or "").strip()
    if not _is_generic_or_phone_name(clean_name):
        return clean_name

    oid_to_name, phone_to_name, masked_to_names, _ = _build_person_index(stores_config)
    clean_oid = str(open_id or "").strip()
    if clean_oid and clean_oid in oid_to_name:
        return oid_to_name[clean_oid]

    raw_phone = str(phone or "").strip()
    if _MASKED_PHONE_RE.match(raw_phone):
        cands = masked_to_names.get(raw_phone) or []
        if len(cands) == 1:
            return cands[0]

    clean_ph = _clean_mobile(raw_phone or (clean_name if _PHONE_LIKE_RE.match(clean_name) else ""))
    if clean_ph:
        if clean_ph in phone_to_name:
            return phone_to_name[clean_ph]
        mapped_oid = _load_recipients_phone_map().get(clean_ph, "")
        if mapped_oid and mapped_oid in oid_to_name:
            return oid_to_name[mapped_oid]
        if len(clean_ph) == 11:
            cands = masked_to_names.get(f"{clean_ph[:3]}****{clean_ph[-4:]}") or []
            if len(cands) == 1:
                return cands[0]

    if _MASKED_PHONE_RE.match(clean_name):
        cands = masked_to_names.get(clean_name) or []
        if len(cands) == 1:
            return cands[0]

    return ""


def load_rules_config() -> list[dict]:
    path = CONFIG_DIR / "rules.json"
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)["rules"]


def _as_target(person: dict | None, *, role: str = "") -> dict | None:
    if not isinstance(person, dict):
        return None
    name = str(person.get("name") or "").strip()
    phone = str(person.get("phone") or "").strip()
    open_id = str(person.get("open_id") or "").strip()
    if not phone and not open_id:
        return None
    out = {"name": name, "phone": phone, "open_id": open_id}
    eff_role = str(role or person.get("role") or "").strip()
    if eff_role:
        out["role"] = eff_role
    return out


def _dedupe_targets(people: list) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for item in people:
        if isinstance(item, str):
            phone = item.strip()
            target = {"name": "", "phone": phone, "open_id": ""} if phone else None
        else:
            target = _as_target(item) if isinstance(item, dict) else None
        if not target:
            continue
        key = target["open_id"] or target["phone"] or target["name"]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(target)
    return out


def _national_targets(store_config: dict) -> list[dict]:
    """控制台配置的全国收件人。值为手机号字符串，或 {phone, open_id}。"""
    nr = store_config.get("national_recipients", {})
    people: list[dict] = []
    if isinstance(nr, dict):
        for name, value in nr.items():
            if isinstance(value, dict):
                people.append({
                    "name": str(name),
                    "phone": str(value.get("phone") or "").strip(),
                    "open_id": str(value.get("open_id") or "").strip(),
                    "role": "national",
                })
            else:
                phone = str(value or "").strip()
                if phone:
                    people.append({"name": str(name), "phone": phone, "open_id": "", "role": "national"})
    return _dedupe_targets(people)


_missing_manager_logged: set[str] = set()


def _store_manager_targets(store_config: dict, store_code: str, store_name: str = "") -> list[dict]:
    """门店告警和门店报表发给全部可达的售后业务负责人（实时接入 mhero_auth.store_groups 门店关联）。"""
    stores_map = store_config.get("stores", {})
    store_info = stores_map.get(store_code)
    if not store_info:
        resolved = resolve_store_via_groups(store_code, store_name)
        if resolved and resolved.get("status") == "mapped" and resolved.get("code"):
            store_info = stores_map.get(str(resolved["code"]).strip())
    if not store_info:
        alias_target = (store_config.get("store_code_aliases") or {}).get(str(store_code or "").strip().upper())
        if alias_target:
            store_info = stores_map.get(alias_target)
    store_info = store_info or {}
    managers = store_info.get("service_managers")
    people = list(managers) if isinstance(managers, list) else []
    # 兼容只有单个 service_manager 的旧配置/旧表。
    people.append(store_info.get("service_manager"))
    targets = _dedupe_targets([
        _as_target(person, role="store")
        for person in people
        if _person_reachable(person)
    ])
    if not targets:
        if store_code not in _missing_manager_logged:
            _missing_manager_logged.add(store_code)
            print(f"[rule] 门店 {store_code} 无售后负责人，跳过门店消息")
        return []
    return targets


def _find_region_info(region_name: str, store_config: dict) -> dict:
    """按归一化区域名查找区域督导，兼容旧配置里的原始区域名。"""
    regions = store_config.get("regions", {})
    if not isinstance(regions, dict):
        return {}
    key = _normalize_region(region_name)
    region_info = regions.get(key) if key else None
    if region_info is None:
        region_info = regions.get(str(region_name or "").strip())
    if region_info is None and key:
        for candidate, info in regions.items():
            if _normalize_region(candidate) == key:
                region_info = info
                break
    return region_info if isinstance(region_info, dict) else {}


def _store_supervisor_targets(
    store_config: dict,
    store_code: str,
    region_name: str = "",
    store_name: str = "",
) -> list[dict]:
    """获取门店所属区域督导（优先取门店行上的督导，实时解析门店关联映射，其次按区域名回退）。"""
    stores_map = store_config.get("stores", {})
    store_info = stores_map.get(store_code)
    resolved_region = region_name
    if not store_info:
        resolved = resolve_store_via_groups(store_code, store_name)
        if resolved and resolved.get("status") == "mapped":
            if resolved.get("code"):
                store_info = stores_map.get(str(resolved["code"]).strip())
            if not resolved_region and resolved.get("region"):
                resolved_region = str(resolved["region"])
    store_info = store_info or {}
    candidates = []
    store_sup = _as_target(store_info.get("supervisor"), role="supervisor")
    if store_sup:
        candidates.append(store_sup)
    else:
        region_info = _find_region_info(resolved_region or store_info.get("region", ""), store_config)
        reg_sup = _as_target(region_info.get("supervisor"), role="supervisor")
        if reg_sup:
            candidates.append(reg_sup)
    return _dedupe_targets(candidates)


def _get_region_recipient_phones(region_name: str, store_config: dict) -> list[dict]:
    """区域报表：该区域督导 + 本系统全国收件人。"""
    region_info = _find_region_info(region_name, store_config)
    people = []
    sup = _as_target(region_info.get("supervisor"), role="supervisor")
    if sup:
        people.append(sup)
    people.extend(_national_targets(store_config))
    return _dedupe_targets(people)


def _get_national_recipient_phones(store_config: dict) -> list[dict]:
    """全国报表：全部区域督导 + 本系统全国收件人。"""
    people = []
    regions = store_config.get("regions", {})
    if not isinstance(regions, dict):
        regions = {}
    for region_info in regions.values():
        if not isinstance(region_info, dict):
            continue
        sup = _as_target(region_info.get("supervisor"), role="supervisor")
        if sup:
            people.append(sup)
    people.extend(_national_targets(store_config))
    return _dedupe_targets(people)


def _directory_region(rec: dict, stores_config: dict) -> str:
    """区域只取 DMS 大区并归一化，飞书区域不覆盖 DMS 归属。"""
    return _normalize_region(rec.get("region")) or "无区域"


def _determine_alert_level(days: int, levels: list[dict]) -> dict | None:
    """根据进店天数确定告警级别，取满足的最高阈值。"""
    for lv in reversed(levels):  # 从14→10→7检查
        if days >= lv["threshold"]:
            return lv
    return None


def _format_level_message(level: dict, rec: dict) -> str:
    """格式化分级告警文本消息。"""
    return (
        f"{level['icon']} {level['label']}\n"
        f"门店：{rec.get('store_name', '')}\n"
        f"VIN：{rec.get('vin', '')}\n"
        f"车型：{rec.get('vehicle_model', '')}\n"
        f"进店时间：{rec.get('entry_date', '')}\n"
        f"已进店 {rec.get('days_in_shop', 0)} 天未完工\n"
        f"当前节点：{rec.get('current_stage', '')}"
    )


def _filter_assessed_records(records: list[dict], stores_config: dict) -> tuple[list[dict], dict]:
    """先实时按「门店关联」规范化原始门店，再按参与考核门店清单过滤（清单为空时仅排除非门店）。"""
    mapped_records = apply_store_groups_to_records(records, stores_config)
    configured_stores = stores_config.get("stores") or {}
    known_codes = {_cell(code) for code in configured_stores if _cell(code)}
    ignored = {"records": 0, "stores": []}
    if not known_codes:
        print("[rule] 警告: 门店清单为空或不可用，跳过参与考核范围过滤")
        kept_no_list: list[dict] = []
        ignored_codes: set[str] = set()
        for rec in mapped_records:
            if rec.get("_store_group_status") == "non_store":
                ignored["records"] += 1
                sc = _cell(rec.get("store_code")) or _cell(rec.get("store_name"))
                if sc and sc not in ignored_codes:
                    ignored_codes.add(sc)
                    ignored["stores"].append(sc)
                continue
            kept_no_list.append(rec)
        return kept_no_list, ignored

    kept: list[dict] = []
    ignored_codes = set()
    for rec in mapped_records:
        if rec.get("_store_group_status") == "non_store":
            ignored["records"] += 1
            sc = _cell(rec.get("store_code")) or _cell(rec.get("store_name"))
            if sc and sc not in ignored_codes:
                ignored_codes.add(sc)
                ignored["stores"].append(sc)
            continue
        store_code = _cell(rec.get("store_code"))
        if store_code in known_codes:
            kept.append(rec)
            continue
        ignored["records"] += 1
        if store_code and store_code not in ignored_codes:
            ignored_codes.add(store_code)
            ignored["stores"].append(store_code)
    return kept, ignored


def evaluate_rules(
    repair_orders: dict,
    stores_config: dict | None = None,
    *,
    persist_history: bool = True,
) -> dict:
    """评估所有规则，返回通知任务。"""
    if stores_config is None:
        stores_config = load_stores_config()

    rules = load_rules_config()
    records, ignored_not_in_list = _filter_assessed_records(repair_orders.get("records", []), stores_config)
    snapshot_date = repair_orders.get("snapshot_date", date.today().strftime("%Y-%m-%d"))
    snapshot_start = repair_orders.get("snapshot_start", (date.today() - timedelta(days=30)).strftime("%Y-%m-%d"))
    date_range = f"{snapshot_start} ~ {snapshot_date}"

    results = {
        "snapshot_date": snapshot_date,
        "date_range": date_range,
        "alerts": [],
        "store_reports": {},
        "region_reports": {},
        "national_report": {},
        "ignored_not_in_list": ignored_not_in_list,
    }

    # ── Rule 1: 分级告警（≥7天未完工，每日跟踪）───────────────
    alert_rule = None
    for rule in rules:
        if rule["id"] == 1:
            alert_rule = rule
            break

    alert_history = _load_alert_history()
    levels: list[dict] = get_overdue_levels(rules)
    t1 = levels[0]["threshold"] if len(levels) >= 1 else 7
    t2 = levels[1]["threshold"] if len(levels) >= 2 else 10
    t3 = levels[2]["threshold"] if len(levels) >= 3 else 14
    national_targets_all = _national_targets(stores_config)

    if alert_rule and alert_rule.get("enabled", True):
        for rec in records:
            days = rec.get("days_in_shop", -1)
            if days < t1 or rec.get("is_qc_completed") or rec.get("current_stage") == "已作废":
                continue

            level = _determine_alert_level(days, levels)
            if level is None:
                continue

            vin = rec.get("vin", "")
            store_code = rec.get("store_code", "")
            store_name = rec.get("store_name", "")
            phones = _store_manager_targets(stores_config, store_code, store_name)
            directory_region = _directory_region(rec, stores_config)
            supervisor_targets = _store_supervisor_targets(stores_config, store_code, directory_region, store_name)

            # 告警历史追踪（保留已有 task_guids / completed_task_guids 等字段）
            hist_entry = alert_history.get(vin)
            updated_entry = dict(hist_entry) if isinstance(hist_entry, dict) else {}
            if isinstance(hist_entry, dict) and "alert_count" in hist_entry and "first_alert_date" in hist_entry:
                alert_count = int(hist_entry["alert_count"]) + 1
                first_alert_date = str(hist_entry["first_alert_date"])
            else:
                alert_count = 1
                first_alert_date = snapshot_date
            updated_entry["first_alert_date"] = first_alert_date
            updated_entry["alert_count"] = alert_count
            alert_history[vin] = updated_entry

            msg = _format_level_message(level, rec)

            results["alerts"].append({
                "rule_id": 1,
                "rule_name": alert_rule["name"],
                "level": level,
                "store_code": store_code,
                "store_name": rec.get("store_name", ""),
                "region": directory_region,
                "vin": vin,
                "vehicle_model": rec.get("vehicle_model", ""),
                "days_in_shop": days,
                "entry_date": rec.get("entry_date", ""),
                "current_stage": rec.get("current_stage", ""),
                "recipient_phones": phones,
                "supervisor_targets": supervisor_targets,
                "national_targets": national_targets_all,
                "msg_type": alert_rule["msg_type"],
                "message": msg,
                "alert_count": alert_count,
                "first_alert_date": first_alert_date,
                "snapshot_date": snapshot_date,
            })

    if persist_history:
        _save_alert_history(alert_history)

    # ── Rule 3, 4, 5: 汇总报表 ────────────────────────────
    # records 已在入口按飞书参与考核门店清单过滤。
    active_records = [r for r in records if not r.get("is_qc_completed") and r.get("current_stage") != "已作废"]

    # 按门店分组
    store_groups = defaultdict(list)
    for rec in active_records:
        store_groups[rec.get("store_code", "UNKNOWN")].append(rec)

    # 门店区域：该店全部（已过滤）工单里最常见的归一化 DMS 大区（含已完工记录）
    store_region_votes: dict = defaultdict(Counter)
    for rec in records:
        store_region_votes[rec.get("store_code", "UNKNOWN")][_directory_region(rec, stores_config)] += 1

    # 按 DMS 大区（归一化）分组，飞书区域只用于找该区域督导
    region_groups = defaultdict(list)
    for rec in active_records:
        region_groups[_directory_region(rec, stores_config)].append(rec)

    # Rule 3: 门店报表
    for store_code, vehicles in store_groups.items():
        store_info = stores_config.get("stores", {}).get(store_code, {})
        count_7d = sum(1 for v in vehicles if t1 <= v.get("days_in_shop", 0) < t2)
        count_10d = sum(1 for v in vehicles if t2 <= v.get("days_in_shop", 0) < t3)
        count_14d = sum(1 for v in vehicles if v.get("days_in_shop", 0) >= t3)
        votes = store_region_votes.get(store_code) or Counter(_directory_region(v, stores_config) for v in vehicles)
        store_region = votes.most_common(1)[0][0]

        overdue_vehicles = [
            {
                "vin": v.get("vin", ""),
                "days_in_shop": v.get("days_in_shop", 0),
                "current_stage": v.get("current_stage", ""),
                "entry_date": v.get("entry_date", ""),
                "vehicle_model": v.get("vehicle_model", ""),
                "level": _determine_alert_level(v.get("days_in_shop", 0), levels) if levels else None,
            }
            for v in vehicles if v.get("days_in_shop", 0) >= t1
        ]

        results["store_reports"][store_code] = {
            "store_name": store_info.get("name", vehicles[0].get("store_name", "")),
            "region": store_region,
            "total": len(vehicles),
            "count_7d": count_7d,
            "count_10d": count_10d,
            "count_14d": count_14d,
            "overdue_vehicles": overdue_vehicles,
            "snapshot_date": snapshot_date,
            "date_range": date_range,
            "recipient_phones": _store_manager_targets(stores_config, store_code),
        }

    # Rule 4: 区域报表
    for region_name, vehicles in region_groups.items():
        stores_summary = []
        by_store: dict = defaultdict(list)
        for v in vehicles:  # 门店行只统计本区域内的记录（一家店的工单可能分属多个 DMS 大区）
            by_store[v.get("store_code", "")].append(v)
        seen_stores = set(by_store)
        for sc, sv in by_store.items():
            sr = results["store_reports"].get(sc, {})
            stores_summary.append({
                "store_name": sr.get("store_name", sv[0].get("store_name", "")),
                "total": len(sv),
                "count_7d": sum(1 for v in sv if t1 <= v.get("days_in_shop", 0) < t2),
                "count_10d": sum(1 for v in sv if t2 <= v.get("days_in_shop", 0) < t3),
                "count_14d": sum(1 for v in sv if v.get("days_in_shop", 0) >= t3),
            })

        results["region_reports"][region_name] = {
            "store_count": len(seen_stores),
            "total_vehicles": len(vehicles),
            "count_7d": sum(1 for v in vehicles if t1 <= v.get("days_in_shop", 0) < t2),
            "count_10d": sum(1 for v in vehicles if t2 <= v.get("days_in_shop", 0) < t3),
            "count_14d": sum(1 for v in vehicles if v.get("days_in_shop", 0) >= t3),
            "stores_summary": stores_summary,
            "snapshot_date": snapshot_date,
            "date_range": date_range,
            "recipient_phones": _get_region_recipient_phones(region_name, stores_config),
        }

    # Rule 5: 全国报表
    count_7d = sum(1 for v in active_records if t1 <= v.get("days_in_shop", 0) < t2)
    count_10d = sum(1 for v in active_records if t2 <= v.get("days_in_shop", 0) < t3)
    count_14d = sum(1 for v in active_records if v.get("days_in_shop", 0) >= t3)
    total = len(active_records)

    total_accident_orders_30d = len(records)
    completed = [r for r in records if r.get("is_qc_completed")]
    completed_7d = sum(1 for r in completed if r.get("days_in_shop", 0) <= 7)
    completed_10d = sum(1 for r in completed if r.get("days_in_shop", 0) <= 10)

    # KPI口径：
    # 30天内事故工单7天完工率 = 7天内完工事故车辆数 / 全部事故工单数 * 100%
    # 30天内事故工单10天完工率 = 10天内完工事故车辆数 / 全部事故工单数 * 100%
    denominator = max(total_accident_orders_30d, 1)
    kpi_7d_rate = f"{completed_7d / denominator * 100:.1f}%"
    kpi_10d_rate = f"{completed_10d / denominator * 100:.1f}%"

    regions_summary = []
    for rn, rv in results["region_reports"].items():
        regions_summary.append({
            "region": rn,
            "count_7d": rv["count_7d"],
            "count_10d": rv["count_10d"],
            "count_14d": rv["count_14d"],
        })

    results["national_report"] = {
        "total_vehicles": total,
        "count_7d": count_7d,
        "count_10d": count_10d,
        "count_14d": count_14d,
        "kpi_7d_rate": kpi_7d_rate,
        "kpi_10d_rate": kpi_10d_rate,
        "total_accident_orders_30d": total_accident_orders_30d,
        "completed_7d": completed_7d,
        "completed_10d": completed_10d,
        "regions": regions_summary,
        "snapshot_date": snapshot_date,
        "date_range": date_range,
        "recipient_phones": _get_national_recipient_phones(stores_config),
    }

    return results


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("用法: python rule_engine.py <repair_orders.json>")
        sys.exit(1)

    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = json.load(f)

    result = evaluate_rules(data)
    print(json.dumps({
        "alert_count": len(result["alerts"]),
        "store_report_count": len(result["store_reports"]),
        "region_report_count": len(result["region_reports"]),
        "national_summary": {
            "total": result["national_report"]["total_vehicles"],
            "7d": result["national_report"]["count_7d"],
            "10d": result["national_report"]["count_10d"],
            "14d": result["national_report"]["count_14d"],
            "kpi_7d": result["national_report"]["kpi_7d_rate"],
            "kpi_10d": result["national_report"]["kpi_10d_rate"],
            "date_range": result["national_report"]["date_range"],
        }
    }, ensure_ascii=False, indent=2))
