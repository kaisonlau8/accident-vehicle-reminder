"""飞书 API 客户端 — 封装认证、消息发送、文件上传。

移植自 lark-sendmessage-bot/code/main.js + send_feishu_file.py，
增加 token 缓存、card 消息、rate limit 处理。
"""

import copy
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from privacy_utils import mask_phone, mask_sensitive_text  # noqa: E402

try:
    from mhero_auth.heroclaw import (
        HeroClawClient,
        current_heroclaw_context as _ctx_meta,
        heroclaw_context,
        is_heroclaw_enabled,
    )
except ImportError:  # pragma: no cover
    HeroClawClient = None  # type: ignore[assignment]
    is_heroclaw_enabled = lambda: False  # type: ignore[assignment]
    _heroclaw_ctx = threading.local()

    @contextmanager
    def heroclaw_context(**meta):
        prev = getattr(_heroclaw_ctx, "meta", {})
        _heroclaw_ctx.meta = {**prev, **{k: v for k, v in meta.items() if v is not None}}
        try:
            yield
        finally:
            _heroclaw_ctx.meta = prev

    def _ctx_meta() -> dict:
        return dict(getattr(_heroclaw_ctx, "meta", {}) or {})

try:
    from mhero_auth.heroclaw import (
        ensure_card_action_button as _shared_ensure_card_button,
        ensure_text_action_link as _shared_ensure_text_link,
        resolve_action_link as _shared_resolve_action_link,
    )
except ImportError:  # pragma: no cover
    _shared_ensure_card_button = None  # type: ignore[assignment]
    _shared_ensure_text_link = None  # type: ignore[assignment]
    _shared_resolve_action_link = None  # type: ignore[assignment]

BASE_URL = "https://open.feishu.cn/open-apis"
DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
ACTION_LABEL_DATA = "查看事故车工单"
ACTION_LABEL_REPORTS = "下载事故车报表"
_REPORT_EVENT_TYPES = frozenset({
    "report_ready",
    "daily_summary_report",
    "region_national_report",
    "accident_region_daily",
    "reports",
    "report",
})


def accident_action_link(
    event_type: str = "",
    *,
    action_url: str = "",
    action_label: str = "",
) -> tuple[str, str]:
    """解析事故车提醒业务页面深链接与按钮文案（兼容 MHERO_PUBLIC_BASE_URL 与 ACCIDENT_PUBLIC_BASE_URL）。"""
    norm_ev = str(event_type or "").strip().lower()
    is_report = norm_ev in _REPORT_EVENT_TYPES
    subpath = "/reports" if is_report else "/data"
    default_label = ACTION_LABEL_REPORTS if is_report else ACTION_LABEL_DATA

    explicit_url = str(action_url or "").strip()
    eff_label = str(action_label or "").strip() or default_label
    if explicit_url:
        if explicit_url.startswith(("http://", "https://")):
            return explicit_url, eff_label
        root = (
            os.getenv("MHERO_PUBLIC_BASE_URL")
            or os.getenv("PUBLIC_BASE_URL")
            or DEFAULT_PUBLIC_BASE_URL
        ).strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
        return f"{root}/{explicit_url.lstrip('/')}", eff_label

    app_override = (os.getenv("ACCIDENT_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if app_override:
        if app_override.endswith(("/data", "/reports")):
            base_app = app_override.rsplit("/", 1)[0]
            return f"{base_app}{subpath}", eff_label
        if app_override.endswith("/accident"):
            return f"{app_override}{subpath}", eff_label
        return f"{app_override}/accident{subpath}", eff_label

    root_override = (
        os.getenv("MHERO_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or DEFAULT_PUBLIC_BASE_URL
    ).strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    if root_override.endswith("/accident"):
        root_override = root_override[: -len("/accident")]
    if _shared_resolve_action_link is not None:
        return _shared_resolve_action_link(
            "accident",
            norm_ev,
            action_label=eff_label,
            base_url=root_override,
        )
    return f"{root_override}/accident{subpath}", eff_label


def ensure_text_action_link(text: str, action_url: str, action_label: str = ACTION_LABEL_DATA) -> str:
    if _shared_ensure_text_link is not None:
        return _shared_ensure_text_link(text, action_url, action_label)
    raw = str(text or "")
    url = str(action_url or "").strip()
    if not url or url in raw:
        return raw
    label = str(action_label or "").strip() or ACTION_LABEL_DATA
    base = raw.rstrip()
    return f"{base}\n{label}：{url}" if base else f"{label}：{url}"


def ensure_card_action_button(card: dict, action_url: str, action_label: str = ACTION_LABEL_DATA) -> dict:
    if _shared_ensure_card_button is not None:
        return _shared_ensure_card_button(card, action_url, action_label)
    out = copy.deepcopy(card) if isinstance(card, dict) else {}
    url = str(action_url or "").strip()
    label = str(action_label or "").strip() or ACTION_LABEL_DATA
    if not url:
        return out
    elems = out.get("elements")
    if not isinstance(elems, list):
        elems = []
        out["elements"] = elems
    if any(isinstance(el, dict) and el.get("tag") in ("action", "button") for el in elems):
        return out
    btn = {
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "type": "primary",
                "text": {"tag": "plain_text", "content": label},
                "url": url,
            }
        ],
    }
    if elems and isinstance(elems[-1], dict) and elems[-1].get("tag") == "note":
        elems.insert(len(elems) - 1, btn)
    else:
        elems.append(btn)
    return out

# ── Token 管理 ──────────────────────────────────────────────

_token_cache: dict = {"token": None, "expires_at": 0}


def _get_app_credentials() -> tuple[str, str]:
    app_id = os.getenv("APP_ID", "")
    app_secret = os.getenv("APP_SECRET", "")
    if not app_id or not app_secret:
        raise RuntimeError("缺少 APP_ID 或 APP_SECRET，请在 .env 中配置")
    return app_id, app_secret


def get_tenant_token() -> str:
    """获取 tenant_access_token，带 2 小时缓存。"""
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]

    app_id, app_secret = _get_app_credentials()
    resp = requests.post(
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败: {data}")

    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expires_at"] = time.time() + data.get("expire", 7200) - 300
    return _token_cache["token"]


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {get_tenant_token()}"}


# ── 用户查询 ────────────────────────────────────────────────

_recipients_cache_path = Path(__file__).resolve().parent.parent / "config" / "recipients.json"
_phone_to_open_id: dict = {}


def _load_recipients_cache():
    global _phone_to_open_id
    if _recipients_cache_path.exists():
        with open(_recipients_cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            _phone_to_open_id = {
                e["phone"]: e["open_id"] for e in data.get("entries", [])
            }


def _save_recipients_cache():
    entries = [
        {"phone": k, "open_id": v, "resolved_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00")}
        for k, v in _phone_to_open_id.items()
    ]
    _recipients_cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(_recipients_cache_path, "w", encoding="utf-8") as f:
        json.dump({"last_updated": time.strftime("%Y-%m-%d"), "entries": entries}, f, ensure_ascii=False, indent=2)


def cached_open_id(phone: str) -> str:
    """只读本地缓存，不请求飞书。"""
    phone = phone.lstrip("+").replace("-", "").replace(" ", "")
    if not phone:
        return ""
    if not _phone_to_open_id:
        _load_recipients_cache()
    return str(_phone_to_open_id.get(phone) or "")


def resolve_phone_to_open_id(phone: str) -> str | None:
    """手机号 → open_id，优先查缓存，未命中则调 HeroClaw 统一接口或飞书 API。"""
    phone = phone.lstrip("+").replace("-", "").replace(" ", "")
    if phone.startswith("86") and len(phone) == 13:
        phone = phone[2:]
    if not _phone_to_open_id:
        _load_recipients_cache()
    if phone in _phone_to_open_id:
        return _phone_to_open_id[phone]

    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            mapping = HeroClawClient("accident").resolve_phones([phone])
            oid = mapping.get(phone)
            if oid:
                _phone_to_open_id[phone] = oid
                _save_recipients_cache()
                return oid
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] HeroClaw 解析手机号 {mask_phone(phone)} 异常，回退直连: {mask_sensitive_text(exc)}")

    resp = requests.post(
        f"{BASE_URL}/contact/v3/users/batch_get_id?user_id_type=open_id",
        headers=_auth_headers(),
        json={"mobiles": [phone], "emails": [], "include_resigned": False},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        print(f"[WARN] 解析手机号 {mask_phone(phone)} 失败: {mask_sensitive_text(data.get('msg'))}")
        return None

    user_list = data.get("data", {}).get("user_list", [])
    if not user_list:
        print(f"[WARN] 手机号 {mask_phone(phone)} 未找到飞书用户")
        return None

    open_id = user_list[0].get("user_id") or user_list[0].get("open_id")
    if open_id:
        _phone_to_open_id[phone] = open_id
        _save_recipients_cache()
    return open_id
# ── 消息发送 ────────────────────────────────────────────────

def _resolved_recipient_name(open_id: str, meta: dict) -> str:
    raw = str(meta.get("recipient_name") or "").strip()
    if raw and raw not in ("指定接收人", "原待办接收人", "测试接收人", "控制台测试接收人", "TEST"):
        return raw
    try:
        from rule_engine import resolve_person_name

        found = resolve_person_name(open_id=open_id, name=raw)
        if found:
            return found
    except Exception:  # noqa: BLE001
        pass
    return raw


def send_text_message(
    open_id: str,
    text: str,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
) -> dict | None:
    """发送文本消息给个人（自动附带事故车业务页面直达链接）。"""
    meta = _ctx_meta()
    eff_event = str(event_type or meta.get("event_type") or "").strip()
    eff_url, eff_label = accident_action_link(
        eff_event,
        action_url=str(action_url or meta.get("action_url") or ""),
        action_label=str(action_label or meta.get("action_label") or ""),
    )
    eff_text = ensure_text_action_link(mask_sensitive_text(text), eff_url, eff_label)
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("accident").send_text(
                open_id,
                eff_text,
                scene=str(meta.get("scene") or "事故车跟进提醒"),
                rule_id=str(meta.get("rule_id") or ""),
                event_type=eff_event,
                action_url=eff_url,
                action_label=eff_label,
                recipient_name=_resolved_recipient_name(open_id, meta),
                recipient_role=str(meta.get("recipient_role") or ""),
                region=str(meta.get("region") or ""),
                store_code=str(meta.get("store_code") or ""),
                store_name=str(meta.get("store_name") or ""),
                biz_key=str(meta.get("biz_key") or ""),
            )
            return (res.get("notify_result") or {"message_id": res.get("message_id", "")}) if res.get("notify_ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 发送文本失败: {exc}")
            return None
    return _send_message(open_id, msg_type="text", content=json.dumps({"text": eff_text}))


def send_card_message(
    open_id: str,
    card: dict,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
) -> dict | None:
    """发送交互式卡片消息给个人。card 为飞书 Card JSON 结构（自动保障底部直达按钮）。"""
    meta = _ctx_meta()
    eff_event = str(event_type or meta.get("event_type") or "").strip()
    eff_url, eff_label = accident_action_link(
        eff_event,
        action_url=str(action_url or meta.get("action_url") or ""),
        action_label=str(action_label or meta.get("action_label") or ""),
    )
    eff_card = ensure_card_action_button(card, eff_url, eff_label)
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("accident").send_card(
                open_id,
                eff_card,
                scene=str(meta.get("scene") or "事故车超期提醒"),
                rule_id=str(meta.get("rule_id") or ""),
                event_type=eff_event,
                action_url=eff_url,
                action_label=eff_label,
                recipient_name=_resolved_recipient_name(open_id, meta),
                recipient_role=str(meta.get("recipient_role") or ""),
                region=str(meta.get("region") or ""),
                store_code=str(meta.get("store_code") or ""),
                store_name=str(meta.get("store_name") or ""),
                biz_key=str(meta.get("biz_key") or ""),
            )
            return (res.get("notify_result") or {"message_id": res.get("message_id", "")}) if res.get("notify_ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 发送卡片失败: {exc}")
            return None
    return _send_message(open_id, msg_type="interactive", content=json.dumps(eff_card))


def send_file_message(
    open_id: str,
    file_path: str,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "report_ready",
) -> dict | None:
    """上传文件并发送文件消息给个人。"""
    if HeroClawClient is not None and is_heroclaw_enabled():
        meta = _ctx_meta()
        eff_event = str(event_type or meta.get("event_type") or "report_ready").strip()
        eff_url, eff_label = accident_action_link(
            eff_event,
            action_url=str(action_url or ("" if event_type == "report_ready" else meta.get("action_url") or "")),
            action_label=str(action_label or ("" if event_type == "report_ready" else meta.get("action_label") or "")),
        )
        try:
            res = HeroClawClient("accident").send_file(
                open_id,
                file_path,
                scene=str(meta.get("scene") or "事故车日报附件"),
                rule_id=str(meta.get("rule_id") or ""),
                event_type=eff_event,
                action_url=eff_url,
                action_label=eff_label,
                recipient_name=_resolved_recipient_name(open_id, meta),
                recipient_role=str(meta.get("recipient_role") or ""),
                region=str(meta.get("region") or ""),
                store_code=str(meta.get("store_code") or ""),
                store_name=str(meta.get("store_name") or ""),
                biz_key=str(meta.get("biz_key") or ""),
            )
            return (res.get("notify_result") or {"message_id": res.get("message_id", "")}) if res.get("notify_ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 发送附件失败: {exc}")
            return None
    file_key = _upload_file(file_path)
    if not file_key:
        return None

    ext = Path(file_path).suffix.lstrip(".")
    msg_content = {"file_key": file_key}
    return _send_message(open_id, msg_type="file", content=json.dumps(msg_content))


def _send_message(open_id: str, msg_type: str, content: str) -> dict | None:
    """底层消息发送。"""
    try:
        resp = requests.post(
            f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
            headers={**_auth_headers(), "Content-Type": "application/json"},
            json={"receive_id": open_id, "msg_type": msg_type, "content": content},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[ERROR] 发送消息失败: {data.get('msg')}")
            return None
        return data.get("data")
    except requests.RequestException as e:
        print(f"[ERROR] 发送消息异常: {e}")
        return None


def _upload_file(file_path: str) -> str | None:
    """上传文件到飞书，返回 file_key。"""
    ext_map = {
        "xlsx": "xlsx", "xls": "xlsx", "pdf": "pdf", "docx": "docx",
        "doc": "docx", "pptx": "pptx", "png": "png", "jpg": "png",
        "jpeg": "png", "zip": "stream", "mp4": "stream", "csv": "csv",
    }
    ext = Path(file_path).suffix.lstrip(".").lower()
    file_type = ext_map.get(ext, "stream")

    try:
        with open(file_path, "rb") as f:
            resp = requests.post(
                f"{BASE_URL}/im/v1/files",
                headers=_auth_headers(),
                files={"file": (Path(file_path).name, f)},
                data={"file_type": file_type, "file_name": Path(file_path).name},
                timeout=60,
            )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[ERROR] 上传文件失败: {data.get('msg')}")
            return None
        return data.get("data", {}).get("file_key")
    except requests.RequestException as e:
        print(f"[ERROR] 上传文件异常: {e}")
        return None
# ── Card 模板 ───────────────────────────────────────────────

LEVEL_HEADER_TEMPLATE = {
    "yellow": "turquoise",
    "orange": "orange",
    "red": "red",
}

def build_alert_card(
    alert: dict,
    *,
    action_url: str = "",
    action_label: str = "",
) -> dict:
    """构建单条超期告警卡片，根据级别设置不同颜色并附直达工单按钮。"""
    level = alert.get("level", {})
    icon = level.get("icon", "⚠️")
    label = level.get("label", "超期")
    header_color = LEVEL_HEADER_TEMPLATE.get(level.get("color", "yellow"), "turquoise")

    alert_count = alert.get("alert_count", 1)
    first_alert_date = alert.get("first_alert_date", "")

    # 非首次提醒时追加提醒次数信息
    reminder_note = ""
    if alert_count > 1 and first_alert_date:
        reminder_note = f"\n这是第{alert_count}次提醒，首次提醒时间：{first_alert_date}"

    eff_url, eff_label = accident_action_link(
        "overdue_days",
        action_url=action_url,
        action_label=action_label,
    )

    return ensure_card_action_button(
        {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"{icon} {label} — 事故车超期提醒"},
                "template": header_color,
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**门店**: {mask_sensitive_text(alert.get('store_name', ''))}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**车型**: {mask_sensitive_text(alert.get('vehicle_model', ''))}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**进店时间**: {alert.get('entry_date', '')}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**已进店**: {alert.get('days_in_shop', 0)} 天"}},
                    ],
                },
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**VIN**: {alert.get('vin', '')}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**当前节点**: {mask_sensitive_text(alert.get('current_stage', ''))}"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"请及时跟进维修进度，完工后待办将自动结案。{reminder_note}"},
                },
            ],
        },
        eff_url,
        eff_label,
    )


def build_store_report_card(
    store_name: str,
    data: dict,
    *,
    action_url: str = "",
    action_label: str = "",
) -> dict:
    """构建门店每日报表卡片（附查看事故车工单按钮）。"""
    overdue_rows = ""
    for v in data.get("overdue_vehicles", []):
        level = v.get("level")
        icon = level.get("icon", "⚠️") if level else "⚠️"
        overdue_rows += f"\n{icon} VIN: {v['vin'][-8:]} | {v['days_in_shop']}天 | 节点: {mask_sensitive_text(v['current_stage'])}"

    date_range = data.get("date_range", "")
    title_suffix = f"（{date_range}）" if date_range else ""
    eff_url, eff_label = accident_action_link(
        "store_daily_summary",
        action_url=action_url,
        action_label=action_label,
    )

    return ensure_card_action_button(
        {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"📋 {store_name} — 事故维修未完工日报{title_suffix}"},
                "template": "blue",
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**7~10天未完工**: {data.get('count_7d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**10~14天未完工**: {data.get('count_10d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**≥14天未完工**: {data.get('count_14d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**在修总数**: {data.get('total', 0)} 台"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**超期车辆明细**：{overdue_rows if overdue_rows else '无'}"},
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": f"数据截止: {data.get('snapshot_date', '')} | 详细报表见附件 Excel"}],
                },
            ],
        },
        eff_url,
        eff_label,
    )


def build_region_report_card(
    region_name: str,
    data: dict,
    *,
    action_url: str = "",
    action_label: str = "",
) -> dict:
    """构建区域每日报表卡片（附下载事故车报表按钮）。"""
    store_rows = ""
    for s in data.get("stores_summary", []):
        store_rows += f"\n- {s['store_name']}: 7~10天 {s['count_7d']}台 / 10~14天 {s['count_10d']}台 / ≥14天 {s['count_14d']}台"

    date_range = data.get("date_range", "")
    title_suffix = f"（{date_range}）" if date_range else ""
    eff_url, eff_label = accident_action_link(
        "region_national_report",
        action_url=action_url,
        action_label=action_label,
    )

    return ensure_card_action_button(
        {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"📊 {region_name} — 事故维修超期区域日报{title_suffix}"},
                "template": "green",
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**门店总数**: {data.get('store_count', 0)}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**在修车辆**: {data.get('total_vehicles', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**7天未完工**: {data.get('count_7d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**10天未完工**: {data.get('count_10d', 0)} 台"}},
                    ],
                },
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**14天未完工**: {data.get('count_14d', 0)} 台"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**各门店情况**：{store_rows if store_rows else '无超期门店'}"},
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": f"数据截止: {data.get('snapshot_date', '')} | 详细报表见附件 Excel"}],
                },
            ],
        },
        eff_url,
        eff_label,
    )


def build_national_summary_card(
    data: dict,
    *,
    action_url: str = "",
    action_label: str = "",
) -> dict:
    """构建全国每日报表摘要卡片（配合 Excel 文件发送，附下载事故车报表按钮）。"""
    region_rows = ""
    for r in data.get("regions", []):
        region_rows += f"\n- {r['region']}: 7~10天 {r['count_7d']}台 / 10~14天 {r['count_10d']}台 / ≥14天 {r['count_14d']}台"

    date_range = data.get("date_range", "")
    title_suffix = f"（{date_range}）" if date_range else ""
    eff_url, eff_label = accident_action_link(
        "report_ready",
        action_url=action_url,
        action_label=action_label,
    )

    return ensure_card_action_button(
        {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"🏢 全国事故维修超期日报{title_suffix}"},
                "template": "red",
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**全国在修**: {data.get('total_vehicles', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**7~10天未完工**: {data.get('count_7d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**10~14天未完工**: {data.get('count_10d', 0)} 台"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**≥14天未完工**: {data.get('count_14d', 0)} 台"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**各区域汇总**：{region_rows}"},
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**30天内事故工单7天完工率**: {data.get('kpi_7d_rate', '-')}\n"
                            f"**30天内事故工单10天完工率**: {data.get('kpi_10d_rate', '-')}"
                        ),
                    },
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": f"数据截止: {data.get('snapshot_date', '')} | 详细报表见附件 Excel"}],
                },
            ],
        },
        eff_url,
        eff_label,
    )


if __name__ == "__main__":
    # 快速验证：向管理员发送测试消息
    admin_mobile = os.getenv("ADMIN_MOBILE", "")
    if admin_mobile:
        oid = resolve_phone_to_open_id(admin_mobile)
        if oid:
            print(f"管理员 open_id: {oid}")
            result = send_text_message(oid, "✅ 事故车提醒系统飞书客户端测试成功")
            print(f"发送结果: {result}")
        else:
            print(f"无法解析管理员手机号: {admin_mobile}")
