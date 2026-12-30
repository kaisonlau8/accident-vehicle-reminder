"""事故车提醒统一脱敏规范测试：仅手机号与 18 位身份证号脱敏，VIN/姓名/车牌/门店等不做脱敏（全合成数据）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import openpyxl
import pytest

import feishu_client as fc
import import_excel as ie
import message_dispatcher as md
import privacy_utils as pu
import report_generator as rg
import web_console as wc

_RAW_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\+?86[\s-]?)?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?![0-9A-Za-z])")
_RAW_ID_RE = re.compile(r"(?<![0-9A-Za-z])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])")

SYNTH_PHONE = "13812345678"
SYNTH_ID = "42010119900101123X"
SYNTH_VIN = "SYNTH917000123456"


def test_privacy_utils_masks_only_phone_and_id_card():
    assert pu.mask_phone(SYNTH_PHONE) == "138****5678"
    assert pu.mask_phone("+86 138-1234-5678") == "138****5678"
    assert pu.mask_id_card(SYNTH_ID) == "420101********123X"
    mixed = f"车主合成甲 VIN {SYNTH_VIN} 电话 {SYNTH_PHONE} 证件 {SYNTH_ID} 地址 武汉市光谷大道88号"
    out = pu.mask_sensitive_text(mixed)
    assert SYNTH_PHONE not in out
    assert SYNTH_ID not in out
    assert "138****5678" in out
    assert "420101********123X" in out
    assert SYNTH_VIN in out
    assert "车主合成甲" in out
    assert "武汉市光谷大道88号" in out


def test_accident_pages_api_and_excel_exports_mask_phone_and_id_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        wc,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-30 09:00:00",
            "snapshot_date": "2026-12-30",
            "record_count": 1,
        },
    )
    monkeypatch.setattr(
        wc,
        "_load_recent_logs",
        lambda n=10: [
            {
                "ts": "2026-12-30 10:00:00",
                "rule": 1,
                "vin": SYNTH_VIN,
                "phone": SYNTH_PHONE,
                "open_id": "ou_mgr_syn",
                "recipient_name": "李经理",
                "status": "sent",
            }
        ],
    )
    monkeypatch.setattr(
        wc,
        "_find_latest_snapshot",
        lambda: {
            "snapshot_date": "2026-12-30",
            "total_records": 1,
            "accident_records": 1,
            "records": [
                {
                    "store_code": "S001",
                    "store_name": "武汉光谷示例中心",
                    "region": "华中区",
                    "vin": SYNTH_VIN,
                    "vehicle_model": "全新M817",
                    "entry_date": "2026-12-18",
                    "days_in_shop": 12,
                    "current_stage": f"钣金待料 联系{SYNTH_PHONE} 核验{SYNTH_ID}",
                    "is_qc_completed": False,
                    "sender_name": "合成车主甲",
                    "sender_phone": SYNTH_PHONE,
                }
            ],
        },
    )
    monkeypatch.setattr(
        wc,
        "load_stores_config",
        lambda: {
            "stores": {
                "S001": {
                    "name": "武汉光谷示例中心",
                    "region": "华中区",
                    "service_manager": {"name": "李经理", "phone": SYNTH_PHONE, "open_id": "ou_mgr_syn"},
                    "supervisor": {"name": "张督导", "phone": "13987654321", "open_id": "ou_sup_syn"},
                }
            },
            "regions": {},
            "national_recipients": {"王总": {"phone": "13700001111", "open_id": "ou_nat_syn"}},
        },
    )
    monkeypatch.setitem(
        wc.task_status,
        "log_lines",
        [wc._sanitize_ui_text(f"[测试模式] 目标 {SYNTH_PHONE} 证件 {SYNTH_ID} VIN {SYNTH_VIN}")],
    )

    client = wc.app.test_client()

    # 1) HTML 页面：/、/data、/contacts
    for route in ("/", "/data", "/contacts"):
        html = client.get(route).get_data(as_text=True)
        visible = html.split("<body", 1)[1].split("<script", 1)[0]
        assert not _RAW_PHONE_RE.search(visible), f"raw phone leaked on {route}"
        assert not _RAW_ID_RE.search(visible), f"raw id card leaked on {route}"
        assert "已脱敏" not in visible and "页面均已脱敏" not in visible

    data_html = client.get("/data").get_data(as_text=True)
    assert SYNTH_VIN in data_html
    assert "合成车主甲" in data_html
    assert "138****5678" in data_html
    assert "420101********123X" in data_html

    # 2) JSON API：/api/status 与 /api/contacts/national
    status_raw = json.dumps(client.get("/api/status").get_json(), ensure_ascii=False)
    assert SYNTH_PHONE not in status_raw
    assert SYNTH_ID not in status_raw
    assert "138****5678" in status_raw
    assert "420101********123X" in status_raw
    assert SYNTH_VIN in status_raw

    nat_raw = json.dumps(client.get("/api/contacts/national").get_json(), ensure_ascii=False)
    assert not _RAW_PHONE_RE.search(nat_raw)
    assert "王总" in nat_raw

    # 3) Excel 报表导出（全国 / 区域 / 门店）
    monkeypatch.setattr(rg, "REPORTS_DIR", tmp_path / "reports")
    rule_results = {
        "snapshot_date": "2026-12-30",
        "alerts": [
            {
                "store_code": "S001",
                "store_name": "武汉光谷示例中心",
                "region": "华中区",
                "vin": SYNTH_VIN,
                "vehicle_model": "全新M817",
                "entry_date": "2026-12-18",
                "days_in_shop": 12,
                "current_stage": f"配件在途 {SYNTH_PHONE} / {SYNTH_ID}",
                "level": {"label": "10天超期"},
            }
        ],
        "store_reports": {
            "S001": {
                "store_name": "武汉光谷示例中心",
                "region": "华中区",
                "snapshot_date": "2026-12-30",
                "total": 1,
                "count_7d": 0,
                "count_10d": 1,
                "count_14d": 0,
                "overdue_vehicles": [
                    {
                        "vin": SYNTH_VIN,
                        "vehicle_model": "全新M817",
                        "entry_date": "2026-12-18",
                        "days_in_shop": 12,
                        "current_stage": f"配件在途 {SYNTH_PHONE} / {SYNTH_ID}",
                        "level": {"label": "10天超期"},
                    }
                ],
            }
        },
        "region_reports": {
            "华中区": {
                "snapshot_date": "2026-12-30",
                "stores_summary": [
                    {"store_name": "武汉光谷示例中心", "total": 1, "count_7d": 0, "count_10d": 1, "count_14d": 0}
                ],
            }
        },
        "national_report": {
            "total_vehicles": 1,
            "count_7d": 0,
            "count_10d": 1,
            "count_14d": 0,
            "kpi_7d_rate": "90.0%",
            "kpi_10d_rate": "95.0%",
            "regions": [{"region": "华中区", "count_7d": 0, "count_10d": 1, "count_14d": 0}],
        },
    }
    paths = [
        rg.generate_national_report(rule_results),
        rg.generate_region_report_excel("华中区", rule_results["region_reports"]["华中区"], rule_results),
        rg.generate_store_report_excel("S001", rule_results["store_reports"]["S001"], rule_results),
    ]
    for fp in paths:
        wb = openpyxl.load_workbook(fp, data_only=True)
        all_cells = [ws.title for ws in wb.worksheets] + [
            str(val)
            for ws in wb.worksheets
            for row in ws.iter_rows(values_only=True)
            for val in row
            if val is not None
        ]
        joined = "\n".join(all_cells)
        assert not _RAW_PHONE_RE.search(joined), f"raw phone leaked in {fp}"
        assert not _RAW_ID_RE.search(joined), f"raw id leaked in {fp}"
        assert SYNTH_VIN in joined
        assert "武汉光谷示例中心" in joined
        assert "全新M817" in joined
        assert "138****5678" in joined
        assert "420101********123X" in joined

    # 4) 卡片、日志与 Excel 导入均仅脱敏手机/身份证
    card = fc.build_alert_card(
        {
            "store_name": "武汉光谷示例中心",
            "vehicle_model": "全新M817",
            "entry_date": "2026-12-18",
            "days_in_shop": 12,
            "vin": SYNTH_VIN,
            "current_stage": f"维修备注 {SYNTH_PHONE} {SYNTH_ID}",
            "level": {"label": "10天超期", "color": "orange"},
        }
    )
    card_json = json.dumps(card, ensure_ascii=False)
    assert SYNTH_PHONE not in card_json and SYNTH_ID not in card_json
    assert SYNTH_VIN in card_json and "138****5678" in card_json and "420101********123X" in card_json

    monkeypatch.setattr(md, "FOLLOWUP_DIR", tmp_path / "fup")
    md._log_followup({"ts": "2026-12-30", "rule": 1, "vin": SYNTH_VIN, "phone": SYNTH_PHONE, "status": "sent"})
    log_raw = (tmp_path / "fup" / "followup_log.jsonl").read_text(encoding="utf-8")
    assert SYNTH_PHONE not in log_raw
    assert "138****5678" in log_raw
    assert SYNTH_VIN in log_raw

    src_xlsx = tmp_path / "orders.xlsx"
    wb_in = openpyxl.Workbook()
    ws_in = wb_in.active
    ws_in.title = "维修工单"
    ws_in.append(["派工单号", "门店编码", "门店名称", "大区", "维修状态", "到店时间", "车牌号", "VIN码", "车系名称", "送修人", "送修人电话"])
    ws_in.append(["WO001", "S001", "武汉光谷示例中心", "华中区", "维修中", "2026-12-18", "鄂A99888", SYNTH_VIN, "全新M817", "合成车主甲", SYNTH_PHONE])
    wb_in.save(src_xlsx)
    monkeypatch.setattr(ie, "DATA_DIR", tmp_path / "repair_orders")
    imported = ie.import_excel(str(src_xlsx))
    rec = imported["records"][0]
    assert rec["vin"] == SYNTH_VIN
    assert rec["plate_no"] == "鄂A99888"
    assert rec["sender_name"] == "合成车主甲"
    assert rec["sender_phone"] == "138****5678"
