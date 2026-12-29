"""验证事故车提醒系统从 DMS 数据中台获取工单、重算在店天数并保存本地评估快照。"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import dms_client
import scheduler


def test_accident_fetches_orders_from_dms_hub_and_recomputes_days(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir()
    snap_dir = tmp_path / "repair_orders"
    today = dms_client.beijing_today()
    now_str = dms_client.beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    entry_8d_ago = (today - timedelta(days=8)).strftime("%Y-%m-%d")

    (hub_dir / "accident_repair_orders.json").write_text(
        json.dumps(
            {
                "dataset": "accident_repair_orders",
                "synced_at": now_str,
                "snapshot_date": (today - timedelta(days=1)).strftime("%Y-%m-%d"),
                "snapshot_start": entry_8d_ago,
                "snapshot_end": today.strftime("%Y-%m-%d"),
                "record_count": 1,
                "total_records": 1,
                "accident_records": 1,
                "records": [
                    {
                        "repair_order_no": "RO20261220001",
                        "store_code": "MSCHUB002",
                        "store_name": "武汉光谷店",
                        "region": "华中区",
                        "status": "维修中",
                        "current_stage": "维修中",
                        "entry_date": entry_8d_ago,
                        "vin": "LDP917ACC00000001",
                        "days_in_shop": 7,
                        "is_qc_completed": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    dms_client._CACHE.update({"sig": None, "payload": None})
    monkeypatch.setattr(scheduler, "DATA_DIR", snap_dir)

    snap = scheduler._crawl_and_import()
    assert snap is not None
    assert snap["total_records"] == 1
    assert snap["snapshot_date"] == today.strftime("%Y-%m-%d")
    # 在店天数应按今日重算为 8 天
    assert snap["records"][0]["days_in_shop"] == 8
    saved_files = list(snap_dir.glob("repair_orders_*.json"))
    assert len(saved_files) == 1


def test_accident_requests_remote_hub_sync_when_forced(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir()
    snap_dir = tmp_path / "repair_orders"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    dms_client._CACHE.update({"sig": None, "payload": None})

    calls = []

    def fake_post(path: str, body: dict, *, timeout: float = 600.0):
        calls.append((path, body))
        now_str = dms_client.beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        (hub_dir / "accident_repair_orders.json").write_text(
            json.dumps(
                {
                    "dataset": "accident_repair_orders",
                    "synced_at": now_str,
                    "snapshot_date": now_str[:10],
                    "record_count": 0,
                    "records": [],
                }
            ),
            encoding="utf-8",
        )
        return {"ok": True, "dataset": "accident_repair_orders"}

    monkeypatch.setattr(dms_client, "_http_post_json", fake_post)
    out = dms_client.fetch_and_persist_snapshot(force_refresh=True, data_dir=snap_dir)
    assert len(calls) == 1
    assert calls[0][0] == "/api/v1/sync"
    assert calls[0][1]["dataset"] == "accident_repair_orders"
    assert calls[0][1]["wait"] is True
    assert out["total_records"] == 0


def test_accident_does_not_forge_today_snapshot_when_hub_sync_fails_on_stale_data(tmp_path: Path, monkeypatch):
    import pytest

    hub_dir = tmp_path / "dms_hub_stale"
    hub_dir.mkdir()
    snap_dir = tmp_path / "repair_orders"
    snap_dir.mkdir()

    today = dms_client.beijing_today()
    yesterday_str = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    stale_synced = f"{yesterday_str} 16:50:00"
    entry_date = (today - timedelta(days=8)).strftime("%Y-%m-%d")

    # 中台目录里残留的是昨天 16:50 的旧数据（当时在店 7 天）
    (hub_dir / "accident_repair_orders.json").write_text(
        json.dumps(
            {
                "dataset": "accident_repair_orders",
                "synced_at": stale_synced,
                "snapshot_date": yesterday_str,
                "record_count": 1,
                "total_records": 1,
                "accident_records": 1,
                "records": [
                    {
                        "repair_order_no": "RO_STALE_1",
                        "store_code": "MSCHUB002",
                        "store_name": "武汉光谷店",
                        "region": "华中区",
                        "status": "维修中",
                        "current_stage": "维修中",
                        "entry_date": entry_date,
                        "vin": "LDP917STALE000001",
                        "days_in_shop": 7,
                        "is_qc_completed": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 本地已有昨天的真实历史快照（snapshot_date=昨天, days_in_shop=7）
    (snap_dir / f"repair_orders_{yesterday_str}.json").write_text(
        json.dumps(
            {
                "snapshot_date": yesterday_str,
                "total_records": 1,
                "accident_records": 1,
                "records": [{"repair_order_no": "RO_STALE_1", "days_in_shop": 7}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    dms_client._CACHE.update({"sig": None, "payload": None})
    monkeypatch.setattr(scheduler, "DATA_DIR", snap_dir)

    def failing_post(path: str, body: dict, *, timeout: float = 600.0):
        raise RuntimeError("维修工单数据更新失败（HTTP 502）：登录会话离线")

    monkeypatch.setattr(dms_client, "_http_post_json", failing_post)

    # 1. fetch_and_persist_snapshot 必须抛出异常，且绝不伪造今日 repair_orders_<today>.json
    with pytest.raises(RuntimeError, match="维修工单数据更新失败"):
        dms_client.fetch_and_persist_snapshot(max_age_minutes=120.0, data_dir=snap_dir)
    assert not (snap_dir / f"repair_orders_{today.strftime('%Y-%m-%d')}.json").exists()

    # 2. scheduler._crawl_and_import 捕获异常后安全回退到昨日真实快照，保留昨日 snapshot_date 与 7 天
    fallback = scheduler._crawl_and_import()
    assert fallback is not None
    assert fallback["snapshot_date"] == yesterday_str
    assert fallback["records"][0]["days_in_shop"] == 7
    assert not (snap_dir / f"repair_orders_{today.strftime('%Y-%m-%d')}.json").exists()

