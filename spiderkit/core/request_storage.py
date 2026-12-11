"""用于 SQLite frontier 的版本化请求格式。"""
from __future__ import annotations

import base64
import json
from dataclasses import fields
from urllib.parse import parse_qsl, urlsplit

from .models import Request

_SECRET_KEYS = {
    "authorization", "proxyauthorization", "cookie", "setcookie", "cookies",
    "auth", "credentials", "password", "passwd", "secret", "clientsecret",
    "apikey", "xapikey", "token", "accesstoken", "refreshtoken", "idtoken",
    "xauthtoken", "proxy", "proxyurl", "xamzcredential", "xamzsignature",
    "xamzsecuritytoken",
}


class FrontierError(RuntimeError):
    """请求无法持久化、读取或确认。"""


def _secret_key(name: str) -> bool:
    return "".join(c for c in name.lower() if c.isalnum()) in _SECRET_KEYS


def check_request_url(url: str) -> None:
    """拒绝含认证字段的 URL，避免进入前沿队列或请求诊断。"""
    parts = urlsplit(url)
    if parts.username is not None or any(
        _secret_key(key) for key, _ in parse_qsl(parts.query)
    ):
        raise FrontierError("frontier URL 含认证信息，请在抓取时注入凭证")


def _check_data(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise FrontierError("frontier 字典键必须是字符串")
            if _secret_key(key):
                raise FrontierError("frontier 请求含认证字段，请在抓取时注入凭证")
            if key.lower() in {"referer", "origin"} and isinstance(nested, str):
                check_request_url(nested)
            _check_data(nested)
    elif isinstance(value, list):
        for nested in value:
            _check_data(nested)
    elif value is not None and not isinstance(value, (str, bool, int, float)):
        raise FrontierError(f"frontier 不支持持久化 {type(value).__name__} 类型")


def _check_encoded_body(data: object, headers: dict[str, str]) -> None:
    if not isinstance(data, (str, bytes)):
        return
    content_type = next((
        value.partition(";")[0].strip().lower()
        for key, value in headers.items() if key.lower() == "content-type"
    ), "")
    if content_type == "application/x-www-form-urlencoded":
        form = data.decode("utf-8") if isinstance(data, bytes) else data
        if any(_secret_key(key) for key, _ in parse_qsl(form)):
            raise FrontierError("frontier 表单含认证字段，请在抓取时注入凭证")
    elif content_type == "application/json" or content_type.endswith("+json"):
        _check_data(json.loads(data))


def encode_request(request: Request) -> str:
    if type(request) is not Request:
        raise FrontierError("SQLite frontier 只支持 Request 类型")
    try:
        check_request_url(request.url)
        if request.callback is not None and (
            not isinstance(request.callback, str) or not request.callback.isidentifier()
        ):
            raise FrontierError("frontier 回调必须是 Spider 方法名")
        values = {field.name: getattr(request, field.name) for field in fields(Request)}
        payload = {"version": 1, "request": values}
        if isinstance(request.data, bytes):
            payload["data_base64"] = base64.b64encode(request.data).decode("ascii")
            values["data"] = None
        _check_data(values)
        _check_encoded_body(request.data, request.headers)
        # not_before 是当前进程的单调时钟值。续跑时重新接受原有限速。
        values["meta"] = {key: value for key, value in request.meta.items() if key != "not_before"}
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (AttributeError, TypeError, ValueError, RecursionError) as exc:
        raise FrontierError("frontier 请求必须能无损转换为 JSON") from exc


def decode_request(payload: str) -> Request:
    try:
        stored = json.loads(payload)
        if stored["version"] != 1:
            raise FrontierError("frontier 请求版本不受支持")
        values = stored["request"]
        if "data_base64" in stored:
            values["data"] = base64.b64decode(stored["data_base64"], validate=True)
        return Request(**values)
    except (TypeError, ValueError, KeyError) as exc:
        raise FrontierError("frontier 请求载荷无效，已保留原记录") from exc
