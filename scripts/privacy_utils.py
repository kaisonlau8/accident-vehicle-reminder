"""全平台统一敏感信息脱敏适配层（仅脱敏手机号与 18 位身份证号，其余业务数据保持原样）。

优先复用共享库 ``mhero_auth.privacy``；在未安装 ``mhero_auth`` 的离线环境下自动回退等价标准库实现。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

try:
    from mhero_auth.privacy import (
        mask_id_card as _shared_mask_id_card,
        mask_phone as _shared_mask_phone,
        mask_sensitive_obj as _shared_mask_sensitive_obj,
        mask_sensitive_text as _shared_mask_sensitive_text,
    )
except ImportError:  # pragma: no cover
    _shared_mask_phone = None  # type: ignore[assignment]
    _shared_mask_id_card = None  # type: ignore[assignment]
    _shared_mask_sensitive_text = None  # type: ignore[assignment]
    _shared_mask_sensitive_obj = None  # type: ignore[assignment]

_ID_CARD_EXACT_RE = re.compile(r"^\d{17}[\dXx]$")
_ID_CARD_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-9]\d{5})((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(\d{3}[\dXx])(?![0-9A-Za-z])"
)
_PHONE_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\+?86[\s-]?)?(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})(?![0-9A-Za-z])"
)
_PHONE_KEY_TOKENS = ("phone", "mobile", "tel", "手机", "电话")
_ID_KEY_TOKENS = ("id_card", "id_no", "id_number", "cert_no", "身份证", "证件号")


def mask_phone(value: Any) -> str:
    if _shared_mask_phone is not None:
        return _shared_mask_phone(value)
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return _PHONE_TEXT_RE.sub(lambda m: f"{m.group(1)}****{m.group(2)}", text)


def mask_id_card(value: Any) -> str:
    if _shared_mask_id_card is not None:
        return _shared_mask_id_card(value)
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if _ID_CARD_EXACT_RE.match(text):
        return f"{text[:6]}********{text[-4:]}"
    return _ID_CARD_TEXT_RE.sub(lambda m: f"{m.group(1)}********{m.group(3)}", text)


def mask_sensitive_text(value: Any) -> str:
    if _shared_mask_sensitive_text is not None:
        return _shared_mask_sensitive_text(value)
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    text = _ID_CARD_TEXT_RE.sub(lambda m: f"{m.group(1)}********{m.group(3)}", text)
    text = _PHONE_TEXT_RE.sub(lambda m: f"{m.group(1)}****{m.group(2)}", text)
    return text


def mask_sensitive_obj(obj: Any, *, skip_keys: Iterable[str] = ()) -> Any:
    if _shared_mask_sensitive_obj is not None:
        return _shared_mask_sensitive_obj(obj, skip_keys=skip_keys)
    skip_set = {str(k).lower() for k in skip_keys}

    def _walk(val: Any, key_hint: str = "") -> Any:
        if isinstance(val, dict):
            out = {}
            for k, v in val.items():
                ks = str(k)
                if ks.lower() in skip_set:
                    out[k] = v
                else:
                    out[k] = _walk(v, ks)
            return out
        if isinstance(val, list):
            return [_walk(x, key_hint) for x in val]
        if isinstance(val, tuple):
            return tuple(_walk(x, key_hint) for x in val)
        if isinstance(val, str):
            kl = key_hint.lower()
            if any(tok in kl for tok in _ID_KEY_TOKENS):
                return mask_id_card(val)
            if any(tok in kl for tok in _PHONE_KEY_TOKENS):
                return mask_phone(val)
            return mask_sensitive_text(val)
        return val

    return _walk(obj)
