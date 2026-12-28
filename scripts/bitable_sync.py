"""从「猛士联络人」同步门店/督导联系人到 list.xlsx（默认禁止静默回退旧多维表格）。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path
from typing import Any

import openpyxl
import requests
from dotenv import load_dotenv

from feishu_client import BASE_URL, _auth_headers
from time_utils import beijing_strftime

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PLUGIN_ROOT / ".env")

LIST_XLSX_PATH = PLUGIN_ROOT / "list.xlsx"
SYNC_STATE_PATH = PLUGIN_ROOT / ".runtime" / "bitable-sync-state.json"

HEADERS = [
    "序号",
    "门店编码",
    "区域",
    "门店名称",
    "督导姓名",
    "督导飞书电话号",
    "督导open_id",
    "售后负责人",
    "售后电话",
    "售后open_id",
    "门店省",
    "门店市",
    "门店区",
    "售后负责人2",
    "售后电话2",
    "售后open_id2",
    "售后负责人3",
    "售后电话3",
    "售后open_id3",
    "售后负责人4",
    "售后电话4",
    "售后open_id4",
]

MANAGER_FIELD_PREFIX = "门店售后业务负责人"
MANAGER_PHONE_FIELD_PREFIX = "售后业务负责人手机号"
MANAGER_SLOT_COUNT = 4


def _bitable_config() -> tuple[str, str, str]:
    app_token = os.getenv("BITABLE_APP_TOKEN", "").strip()
    table_id = os.getenv("BITABLE_TABLE_ID", "").strip()
    view_id = os.getenv("BITABLE_VIEW_ID", "").strip()
    if not app_token or not table_id:
        raise RuntimeError("缺少 BITABLE_APP_TOKEN 或 BITABLE_TABLE_ID，请在 .env 中配置")
    return app_token, table_id, view_id


def _field_text(value: Any) -> str:
    """把多维表格字段值规范成纯文本。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                text = item.get("text")
                if text is None and "name" in item:
                    text = item.get("name")
                if text is not None:
                    parts.append(str(text))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        if "text" in value:
            return str(value.get("text") or "").strip()
        if "name" in value:
            return str(value.get("name") or "").strip()
    return str(value).strip()


def _parse_user(value: Any) -> tuple[str, str]:
    """飞书联系人字段 → (姓名, open_id)。"""
    items = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("en_name") or "").strip()
        open_id = str(item.get("id") or item.get("open_id") or "").strip()
        if name or open_id:
            return name, open_id
    return "", ""


def _normalize_phone(value: Any) -> str:
    phone = _field_text(value)
    phone = phone.replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "")
    if phone.endswith(".0") and phone[:-2].isdigit():
        phone = phone[:-2]
    return phone


def _normalized_fields(fields: dict) -> dict:
    """字段名去掉所有空白，兼容「售后负责人 1」和「售后负责人1」；同名别名取第一个非空值。"""
    out: dict = {}
    for key, value in fields.items():
        nk = "".join(str(key).split())
        if nk not in out or (not out[nk] and value):
            out[nk] = value
    return out


def _manager_slots(fields: dict) -> list[dict | None]:
    """按 1..4 槽位读取门店售后业务负责人，旧的无编号字段视为槽位1。

    槽位1：编号字段（人或手机号任一非空）整体优先，全空时才整体使用旧字段，
    不把两个人的姓名/open_id/手机号拼在一起。
    """
    normalized = _normalized_fields(fields)
    slots: list[dict | None] = []
    for slot in range(1, MANAGER_SLOT_COUNT + 1):
        name, open_id = _parse_user(normalized.get(f"{MANAGER_FIELD_PREFIX}{slot}"))
        phone = _normalize_phone(normalized.get(f"{MANAGER_PHONE_FIELD_PREFIX}{slot}"))
        if slot == 1 and not name and not open_id and not phone:
            name, open_id = _parse_user(normalized.get(MANAGER_FIELD_PREFIX))
            phone = _normalize_phone(normalized.get(MANAGER_PHONE_FIELD_PREFIX) or normalized.get("电话1"))
        if name or open_id or phone:
            slots.append({"name": name, "phone": phone, "open_id": open_id})
        else:
            slots.append(None)
    return slots


def _dedupe_manager_slots(slots: list[dict | None]) -> list[dict | None]:
    """按 open_id（否则姓名）去重，保留首次出现的槽位，并把重复项里的手机号/open_id 补到首次那条。"""
    index: dict[str, dict] = {}
    deduped: list[dict | None] = []
    for person in slots:
        if not person:
            deduped.append(None)
            continue
        key = person.get("open_id") or person.get("name") or ""
        if key and key in index:
            kept = index[key]
            kept["phone"] = kept.get("phone") or person.get("phone", "")
            kept["open_id"] = kept.get("open_id") or person.get("open_id", "")
            deduped.append(None)
            continue
        person = dict(person)
        if key:
            index[key] = person
        deduped.append(person)
    return deduped


def fetch_bitable_records() -> list[dict]:
    """分页拉取多维表格全部记录。"""
    app_token, table_id, view_id = _bitable_config()
    records: list[dict] = []
    page_token = ""

    while True:
        params: dict[str, Any] = {"page_size": 500}
        if view_id:
            params["view_id"] = view_id
        if page_token:
            params["page_token"] = page_token

        resp = requests.get(
            f"{BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            headers=_auth_headers(),
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"拉取多维表格失败: {payload.get('msg') or payload}")

        data = payload.get("data") or {}
        for item in data.get("items") or []:
            records.append(item.get("fields") or {})

        if not data.get("has_more"):
            break
        page_token = data.get("page_token") or ""
        if not page_token:
            break

    return records


def records_to_rows(records: list[dict]) -> tuple[list[list[Any]], list[str]]:
    """将「参与考核特约店清单」记录转为 list.xlsx 行。

    售后业务负责人支持 1~4 号槽位，主列写首个非空负责人，其余槽位追加在末尾。
    返回 (rows, warnings)。所有槽位都没有负责人时记入 warnings。
    """
    rows: list[list[Any]] = []
    warnings: list[str] = []
    for idx, fields in enumerate(records, start=1):
        store_code = _field_text(fields.get("店代码") or fields.get("门店编码"))
        if not store_code:
            continue

        sup_name, sup_open_id = _parse_user(fields.get("督导"))
        if not sup_name:
            sup_name = _field_text(fields.get("督导姓名"))

        slots = _dedupe_manager_slots(_manager_slots(fields))
        managers = [person for person in slots if person]
        primary = managers[0] if managers else {}
        if not managers:
            warnings.append(f"{store_code} {_field_text(fields.get('店名称') or fields.get('门店名称'))}".strip())

        row = [
            _field_text(fields.get("序号")) or str(idx),
            store_code,
            _field_text(fields.get("区域")),
            _field_text(fields.get("店名称") or fields.get("门店名称")),
            sup_name,
            _normalize_phone(fields.get("督导手机号") or fields.get("督导飞书电话号")),
            sup_open_id,
            primary.get("name", ""),
            primary.get("phone", ""),
            primary.get("open_id", ""),
            _field_text(fields.get("门店省")),
            _field_text(fields.get("门店市")),
            _field_text(fields.get("门店区")),
        ]
        for person in slots[1:]:
            person = person or {}
            row.extend([
                person.get("name", ""),
                person.get("phone", ""),
                person.get("open_id", ""),
            ])
        rows.append(row)
    return rows, warnings


def write_list_xlsx(rows: list[list[Any]], backup: bool = True) -> Path | None:
    """写入 list.xlsx，可选备份旧文件。返回备份路径。"""
    backup_path = None
    if backup and LIST_XLSX_PATH.exists():
        backup_path = LIST_XLSX_PATH.parent / f"list_backup_{beijing_strftime('%Y%m%d%H%M%S')}.xlsx"
        shutil.copy2(str(LIST_XLSX_PATH), str(backup_path))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "门店联系人"
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)
    wb.save(str(LIST_XLSX_PATH))
    return backup_path


def _save_sync_state(state: dict) -> None:
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(SYNC_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_sync_state() -> dict:
    if not SYNC_STATE_PATH.exists():
        return {}
    try:
        with open(SYNC_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def _normalize_region(value: Any) -> str:
    raw = _field_text(value)
    if "".join(raw.split()) in _HUAZHONG_ALIASES:
        return "华中区"
    return raw


def _contacts_config() -> tuple[str, str, str]:
    url = os.getenv("MHERO_CONTACTS_URL", "").strip().rstrip("/")
    token = os.getenv("MHERO_CONTACTS_TOKEN", "").strip()
    export_file = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    return url, token, export_file


def _fetch_contacts_payload() -> dict[str, Any]:
    url, token, export_file = _contacts_config()
    http_err: Exception | None = None
    if url:
        headers = {"X-MHero-Token": token} if token else {}
        endpoint = url if url.endswith("/api/v1/directory") else f"{url}/api/v1/directory"
        try:
            resp = requests.get(endpoint, headers=headers, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError("猛士联络人接口返回格式异常")
        except Exception as exc:  # noqa: BLE001
            http_err = exc
    if export_file:
        path = Path(export_file)
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError(f"猛士联络人导出文件格式异常: {path}")
        if http_err is None:
            raise RuntimeError(f"猛士联络人导出文件不存在: {path}")
    if http_err is not None:
        raise RuntimeError(f"从猛士联络人拉取联系人失败: {http_err}") from http_err
    raise RuntimeError("未配置 MHERO_CONTACTS_URL 或 MHERO_CONTACTS_EXPORT_PATH")


def contacts_stores_to_rows(stores: list[dict[str, Any]]) -> tuple[list[list[Any]], list[str]]:
    rows: list[list[Any]] = []
    warnings: list[str] = []
    idx = 0
    for raw in stores:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("status") or "active").strip().lower() == "retired":
            continue
        code = _field_text(raw.get("code"))
        if not code:
            continue
        idx += 1
        name = _field_text(raw.get("name"))
        sup = raw.get("supervisor") if isinstance(raw.get("supervisor"), dict) else {}
        raw_mgrs = raw.get("service_managers")
        if not isinstance(raw_mgrs, list):
            single = raw.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        managers = []
        for m in raw_mgrs[:MANAGER_SLOT_COUNT]:
            if not isinstance(m, dict):
                continue
            person = {
                "name": _field_text(m.get("name")),
                "phone": _normalize_phone(m.get("phone")),
                "open_id": _field_text(m.get("open_id")),
            }
            if person["name"] or person["phone"] or person["open_id"]:
                managers.append(person)
        if not managers:
            warnings.append(f"{code} {name}".strip())
        primary = managers[0] if managers else {}
        row = [
            str(idx),
            code,
            _normalize_region(raw.get("region")),
            name,
            _field_text(sup.get("name")),
            _normalize_phone(sup.get("phone")),
            _field_text(sup.get("open_id")),
            primary.get("name", ""),
            primary.get("phone", ""),
            primary.get("open_id", ""),
            _field_text(raw.get("province")),
            _field_text(raw.get("city")),
            _field_text(raw.get("district")),
        ]
        for slot_idx in range(1, MANAGER_SLOT_COUNT):
            person = managers[slot_idx] if slot_idx < len(managers) else {}
            row.extend([
                person.get("name", ""),
                person.get("phone", ""),
                person.get("open_id", ""),
            ])
        rows.append(row)
    return rows, warnings


SEGMENTS_CACHE_PATH = PLUGIN_ROOT / "data" / "store_segments.json"


def _load_groups_snapshot() -> dict[str, Any]:
    """可选读取「门店与用户分群（m-hero-groups）」快照并缓存分群与旧店编码映射。"""
    export_file = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if export_file:
        path = Path(export_file).expanduser()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("stores"), list):
                    return data
            except Exception:  # noqa: BLE001
                pass
    url = os.getenv("MHERO_GROUPS_URL", "").strip().rstrip("/")
    if url:
        endpoint = url if url.endswith("/api/v1/export") else f"{url}/api/v1/export"
        token = os.getenv("MHERO_GROUPS_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            resp = requests.get(endpoint, headers=headers, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("stores"), list):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {}


def _write_segments_cache(groups_snap: dict[str, Any]) -> None:
    if not groups_snap:
        return
    store_segments: dict[str, list[str]] = {}
    for s in groups_snap.get("stores") or []:
        if isinstance(s, dict) and s.get("code"):
            store_segments[str(s["code"]).strip()] = list(s.get("segments") or [])
    code_aliases: dict[str, str] = {}
    for rec in (groups_snap.get("store_mappings") or {}).values():
        if isinstance(rec, dict) and rec.get("status") == "mapped":
            rc = str(rec.get("raw_code") or "").strip().upper()
            tc = str(rec.get("target_code") or "").strip().upper()
            if rc and tc and rc != tc and rc not in code_aliases:
                code_aliases[rc] = tc
    SEGMENTS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(SEGMENTS_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "synced_at": str(groups_snap.get("synced_at") or beijing_strftime("%Y-%m-%d %H:%M:%S")),
                "segments": groups_snap.get("segments") or [],
                "store_segments": store_segments,
                "store_code_aliases": code_aliases,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )


def sync_contacts_from_bitable(*, backup: bool = True, legacy_bitable: bool = False) -> dict:
    """从「猛士联络人」同步联系人到 list.xlsx。

    默认强制以「猛士联络人」（MHERO_CONTACTS_URL -> MHERO_CONTACTS_EXPORT_PATH）作为唯一主数据源，
    不再静默回退到旧飞书多维表格；仅在显式传入 legacy_bitable=True（CLI --legacy-bitable）时才使用旧表。
    """
    if legacy_bitable:
        records = fetch_bitable_records()
        rows, missing_managers = records_to_rows(records)
        record_count = len(records)
        source = "bitable"
    else:
        url, _, export_file = _contacts_config()
        if not (url or export_file):
            raise RuntimeError(
                "未配置猛士联络人来源（MHERO_CONTACTS_URL 或 MHERO_CONTACTS_EXPORT_PATH），"
                "已禁止静默回退旧多维表格；如需临时使用旧表请显式传入 --legacy-bitable"
            )
        payload = _fetch_contacts_payload()
        raw_stores = payload.get("stores") or []
        rows, missing_managers = contacts_stores_to_rows(raw_stores)
        record_count = len(raw_stores)
        source = "m-hero-contacts"
    if not rows:
        raise RuntimeError("猛士联络人未返回有效门店记录（店代码为空）")

    backup_path = write_list_xlsx(rows, backup=backup)
    _write_segments_cache(_load_groups_snapshot())
    for label in missing_managers:
        print(f"[contacts-sync] 无售后负责人，门店消息将跳过: {label}")
    result = {
        "ok": True,
        "synced_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "record_count": record_count,
        "store_count": len(rows),
        "missing_manager_count": len(missing_managers),
        "backup": str(backup_path.name) if backup_path else "",
        "source": source,
    }
    _save_sync_state(result)
    print(
        f"[contacts-sync] 来源={source} 同步完成: 拉取 {result['record_count']} 条，"
        f"写入门店 {result['store_count']} 家"
        + (f"，备份 {result['backup']}" if result["backup"] else "")
    )
    return result


sync_contacts_from_contacts = sync_contacts_from_bitable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从「猛士联络人」同步事故车提醒门店/督导联系人")
    parser.add_argument(
        "--legacy-bitable",
        action="store_true",
        help="显式使用旧飞书多维表格（默认禁止静默回退）",
    )
    parser.add_argument("--no-backup", action="store_true", help="写入 list.xlsx 前不备份旧文件")
    args = parser.parse_args(argv)
    res = sync_contacts_from_contacts(backup=not args.no_backup, legacy_bitable=args.legacy_bitable)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
