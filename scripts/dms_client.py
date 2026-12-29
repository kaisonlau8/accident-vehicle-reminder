"""DMS 数据中台客户端（事故车提醒系统读取事故维修工单数据）。

优先热读共享中台目录（MHERO_DMS_DATA_DIR），未挂载或需触发实时同步时调用
DMS 数据同步控制台接口（MHERO_DMS_URL，默认 http://127.0.0.1:9003）。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from time_utils import beijing_iso, beijing_now, beijing_today

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
DEFAULT_REPAIR_ORDERS_DIR = PLUGIN_ROOT / "data" / "repair_orders"

_CACHE: dict[str, Any] = {"sig": None, "payload": None}


def _dms_url() -> str:
    return (os.getenv("MHERO_DMS_URL") or "http://127.0.0.1:9003").strip().rstrip("/")


def _dms_token() -> str:
    return (os.getenv("MHERO_DMS_TOKEN") or "").strip()


def _headers(*, json_body: bool = False) -> dict[str, str]:
    h: dict[str, str] = {"Accept": "application/json"}
    tok = _dms_token()
    if tok:
        h["X-MHero-Token"] = tok
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _candidate_data_dirs() -> list[Path]:
    raw = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if raw:
        return [Path(raw).expanduser()]
    return [
        PLUGIN_ROOT.parent / "m-hero-Mid-platform- digitalization" / "报表项目" / "data" / "dms_hub",
        PLUGIN_ROOT.parent / "mhero_district_form" / "data" / "dms_hub",
        Path("/home/ubuntu/m-hero-run/data/dms-hub"),
    ]


def resolve_data_dir() -> Path | None:
    raw = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.exists() else p
    for cand in _candidate_data_dirs():
        if cand.is_dir():
            return cand
    return None


def _read_local_orders() -> dict[str, Any] | None:
    d = resolve_data_dir()
    if d is None:
        return None
    f = d / "accident_repair_orders.json"
    if not f.is_file():
        return None
    try:
        st = f.stat()
    except OSError:
        return None
    sig = (str(f), st.st_mtime_ns, st.st_size)
    if _CACHE["sig"] == sig and isinstance(_CACHE["payload"], dict):
        return _CACHE["payload"]
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            _CACHE["sig"] = sig
            _CACHE["payload"] = data
            return data
    except Exception:
        return None
    return None


def _is_fresh(synced_at: str, max_age_minutes: float) -> bool:
    if not synced_at:
        return False
    if max_age_minutes <= 0:
        return True
    try:
        dt = datetime.strptime(synced_at[:19], "%Y-%m-%d %H:%M:%S")
        age_sec = (beijing_now().replace(tzinfo=None) - dt).total_seconds()
        return 0 <= age_sec <= max_age_minutes * 60.0
    except ValueError:
        return False


def _http_get_json(path: str, *, timeout: float = 10.0) -> dict[str, Any]:
    url = f"{_dms_url()}{path}"
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(path: str, body: dict[str, Any], *, timeout: float = 600.0) -> dict[str, Any]:
    url = f"{_dms_url()}{path}"
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=_headers(json_body=True), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_json = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = str(err_json.get("error") or err_json.get("message") or "")
        except Exception:
            detail = str(exc)
        raise RuntimeError(f"维修工单数据更新失败（HTTP {exc.code}）：{detail or exc.reason}") from exc


def request_hub_sync(*, days: int = 30, if_stale_minutes: float = 0.0, timeout: float = 600.0) -> dict[str, Any]:
    """通知 DMS 数据同步控制台刷新事故维修工单并等待完成。"""
    res = _http_post_json(
        "/api/v1/sync",
        {
            "dataset": "accident_repair_orders",
            "days": int(days),
            "wait": True,
            "if_stale_minutes": if_stale_minutes,
        },
        timeout=timeout,
    )
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or res.get("message") or "事故维修工单数据同步未成功"))
    return res


def get_hub_status() -> dict[str, Any]:
    local = _read_local_orders()
    online = False
    remote_meta: dict[str, Any] = {}
    try:
        health = _http_get_json("/healthz", timeout=1.5)
        online = bool(health.get("ok"))
        ds = (health.get("datasets") or {}).get("accident_repair_orders") or {}
        if isinstance(ds, dict):
            remote_meta = ds
    except Exception:
        online = local is not None

    if local is not None:
        records = local.get("records") or []
        synced_at = str(local.get("synced_at") or "")
        return {
            "online": online,
            "ready": True,
            "synced_at": synced_at,
            "snapshot_date": str(local.get("snapshot_date") or (synced_at[:10] if synced_at else "")),
            "record_count": int(local.get("record_count") if local.get("record_count") is not None else len(records)),
        }

    if remote_meta.get("ready"):
        return {
            "online": online,
            "ready": True,
            "synced_at": str(remote_meta.get("synced_at") or ""),
            "snapshot_date": str(remote_meta.get("snapshot_date") or ""),
            "record_count": int(remote_meta.get("record_count") or 0),
        }

    return {
        "online": online,
        "ready": False,
        "synced_at": "",
        "snapshot_date": "",
        "record_count": 0,
    }


def _recompute_for_today(payload: dict[str, Any], today_str: str) -> dict[str, Any]:
    try:
        today_d = datetime.strptime(today_str[:10], "%Y-%m-%d").date()
    except ValueError:
        today_d = beijing_today()
        today_str = today_d.strftime("%Y-%m-%d")

    records_out: list[dict[str, Any]] = []
    for raw in payload.get("records") or []:
        if not isinstance(raw, dict):
            continue
        rec = dict(raw)
        ed = str(rec.get("entry_date") or "").strip()[:10]
        if ed:
            try:
                rec["days_in_shop"] = (today_d - datetime.strptime(ed, "%Y-%m-%d").date()).days
            except ValueError:
                pass
        records_out.append(rec)

    out = dict(payload)
    out["snapshot_date"] = today_str
    out["generated_at"] = beijing_iso()
    out["total_records"] = len(records_out)
    out["accident_records"] = len(records_out)
    out["record_count"] = len(records_out)
    out["records"] = records_out
    return out


def _read_remote_orders() -> dict[str, Any] | None:
    try:
        remote = _http_get_json("/api/v1/datasets/accident_repair_orders", timeout=20.0)
        if isinstance(remote, dict) and isinstance(remote.get("records"), list):
            return remote
    except Exception:
        return None
    return None


def fetch_and_persist_snapshot(
    *,
    force_refresh: bool = False,
    max_age_minutes: float = 120.0,
    days: int = 30,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """获取最新事故维修工单并保存本地当日评估快照。

    注意：当数据超过新鲜期且 max_age_minutes > 0 时必须同步成功才落盘今日快照，
    同步失败直接抛出异常，绝不把过期的历史快照伪造重算为今日快照。
    """
    if force_refresh:
        request_hub_sync(days=days, if_stale_minutes=0.0)
        _CACHE["sig"] = None
        payload = _read_local_orders() or _read_remote_orders()
    else:
        payload = _read_local_orders()
        if payload is None:
            payload = _read_remote_orders()

        is_usable = payload is not None and (
            max_age_minutes <= 0
            or _is_fresh(str(payload.get("synced_at") or ""), max_age_minutes)
        )
        if not is_usable and max_age_minutes > 0:
            request_hub_sync(days=days, if_stale_minutes=max_age_minutes)
            _CACHE["sig"] = None
            payload = _read_local_orders() or _read_remote_orders()

    if payload is None:
        raise RuntimeError("暂无可用的事故维修工单数据")

    today_str = beijing_today().strftime("%Y-%m-%d")
    normalized = _recompute_for_today(payload, today_str)

    target_dir = Path(data_dir) if data_dir is not None else DEFAULT_REPAIR_ORDERS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    out_file = target_dir / f"repair_orders_{today_str}.json"
    tmp_file = target_dir / f".repair_orders_{today_str}.{os.getpid()}.tmp"
    try:
        tmp_file.write_text(
            json.dumps(normalized, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_file, out_file)
    finally:
        if tmp_file.exists():
            tmp_file.unlink(missing_ok=True)
    return normalized
