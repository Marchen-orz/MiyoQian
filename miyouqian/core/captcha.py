# -*- coding: utf-8 -*-
"""验证码识别渠道。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .http import ApiClient

DAMAGOU_URL = "http://api.damagou.top/apiv1/jiyanRecognize.html"
CUSTOM_DEFAULT_TIMEOUT = 120
CUSTOM_MAX_ATTEMPTS = 3
CUSTOM_MAX_WAIT_SECONDS = 60
CUSTOM_DEFAULT_RETRY_AFTER = 5
# 限流 / 排队类错误：服务端还没开始识别，challenge 没被消耗，可以按 Retry-After 等待后原样重试。
# 50001 / 50000 不在此列：极验的 challenge 用过一次就作废，识别可能已经提交过，
# 原样重发只会被秒拒 (old challenge)，必须交给调用方重新取一个新验证码。
CUSTOM_RETRY_WITH_DELAY = {42901, 50301, 50302}
PROVIDER_LABELS = {
    "damagou": "打码狗",
    "custom": "自定义接口",
    "test_nine": "Test-Nine",
}
DAMAGOU_BALANCE_INSUFFICIENT_MESSAGE = "打码狗余额不足，请充值后重试"


V4_FIELDS = ("lot_number", "captcha_output", "pass_token", "gen_time")


@dataclass(frozen=True)
class CaptchaSolution:
    validate: str = ""
    challenge: str = ""
    # 极验 v4：没有 challenge/validate，改用下面这组证明字段
    captcha_id: str = ""
    lot_number: str = ""
    captcha_output: str = ""
    pass_token: str = ""
    gen_time: str = ""

    @property
    def is_v4(self) -> bool:
        return all(getattr(self, field) for field in V4_FIELDS)


def is_v4_challenge(data: Mapping[str, Any]) -> bool:
    """判断签到/验证码响应是否要求极验 v4。

    米哈游可能用 use_v4、captcha_version 或 gt_version 标记；v4 响应没有 challenge。
    """
    if _truthy(data.get("use_v4")):
        return True
    version = str(data.get("captcha_version") or data.get("gt_version") or "").strip().lower()
    if version in {"4", "v4"}:
        return True
    # v4 带 risk_type 且没有 v3 的 challenge；v3 响应不会返回 risk_type
    return bool(str(data.get("risk_type") or "").strip()) and not str(data.get("challenge") or "").strip()


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def is_enabled(config: dict[str, Any]) -> bool:
    return _active_channel(config) is not None


def active_provider_label(config: dict[str, Any]) -> str:
    channel = _active_channel(config)
    if not channel:
        return "验证码渠道"
    provider = str(channel.get("provider") or "")
    return PROVIDER_LABELS.get(provider, provider or "验证码渠道")


def solve_game_captcha(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    emit: Callable[[str], None] | None = None,
    *,
    use_v4: bool = False,
    risk_type: str = "",
) -> CaptchaSolution | None:
    return _solve(client, config, gt, challenge, None, emit, use_v4=use_v4, risk_type=risk_type)


def solve_bbs_captcha(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None = None,
    emit: Callable[[str], None] | None = None,
    *,
    use_v4: bool = False,
    risk_type: str = "",
) -> CaptchaSolution | None:
    return _solve(
        client,
        config,
        gt,
        challenge,
        geetest_success,
        emit,
        use_v4=use_v4,
        risk_type=risk_type,
    )


def _solve(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None,
    emit: Callable[[str], None] | None,
    *,
    use_v4: bool = False,
    risk_type: str = "",
) -> CaptchaSolution | None:
    channel = _active_channel(config)
    if not channel:
        return None
    provider = channel.get("provider")
    if provider == "custom":
        if use_v4:
            if emit:
                emit(f"{active_provider_label(config)}暂不支持极验 v4")
            return None
        return _solve_custom(client, config, channel, gt, challenge, emit)
    if provider == "test_nine":
        return _solve_test_nine(
            client,
            config,
            channel,
            gt,
            challenge,
            emit,
            use_v4=use_v4,
            risk_type=risk_type,
        )
    if use_v4:
        if emit:
            emit(f"{active_provider_label(config)}暂不支持极验 v4")
        return None
    return _solve_damagou(client, config, channel, gt, challenge, geetest_success, emit)


def _solve_damagou(
    client: ApiClient,
    config: dict[str, Any],
    channel: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None,
    emit: Callable[[str], None] | None,
) -> CaptchaSolution | None:
    try:
        params: dict[str, Any] = {
            "userkey": str(channel.get("userkey") or "").strip(),
            "gt": gt,
            "challenge": challenge,
            "isJson": "2",
        }
        captcha_type = str(channel.get("type") or "").strip()
        if captcha_type:
            params["type"] = captcha_type
        if geetest_success == 0:
            params["success"] = 0
        # 识别请求不做读超时重试：服务端可能已经开始识别（且按次计费），重发会白等数倍时间
        data = client.get_json(DAMAGOU_URL, params=params, timeout=float(channel.get("timeout") or 60), retries=0)
        if is_damagou_balance_insufficient(data):
            if emit:
                emit(DAMAGOU_BALANCE_INSUFFICIENT_MESSAGE)
            return None
        solution = _parse_damagou_response(data)
        if not solution and emit:
            emit(f"{active_provider_label(config)}验证码识别失败: {data.get('msg') or '未知错误'}")
        return solution
    except Exception as exc:
        if emit:
            emit(f"{active_provider_label(config)}验证码识别失败: {exc}")
        return None


def _solve_custom(
    client: ApiClient,
    config: dict[str, Any],
    channel: dict[str, Any],
    gt: str,
    challenge: str,
    emit: Callable[[str], None] | None,
) -> CaptchaSolution | None:
    """调用遵循《自定义打码接口规范》的服务，规范见 webui/custom-captcha-api.md。"""
    label = active_provider_label(config)

    def fail(reason: str) -> None:
        if emit:
            emit(f"{label}验证码识别失败: {reason}")

    try:
        url = str(channel.get("url") or "").strip()
        params = {"gt": gt, "challenge": challenge}
        api_key = str(channel.get("api_key") or "").strip()
        headers = {"X-API-Key": api_key} if api_key else {}
        timeout = float(channel.get("timeout") or CUSTOM_DEFAULT_TIMEOUT)
        for attempt in range(1, CUSTOM_MAX_ATTEMPTS + 1):
            # 同上：读超时不重试，challenge 用过即作废，交给调用方重新取验证码
            data, response_headers = client.get_json_any_status(
                url, params=params, headers=headers, timeout=timeout, retries=0
            )
            code = _response_code(data)
            if code == 0:
                solution = _parse_custom_response(data, challenge)
                if not solution:
                    fail("接口返回成功但缺少 data.validate")
                return solution
            if attempt < CUSTOM_MAX_ATTEMPTS and code in CUSTOM_RETRY_WITH_DELAY:
                delay = _retry_after_seconds(response_headers)
                if delay <= CUSTOM_MAX_WAIT_SECONDS:
                    time.sleep(delay)
                    continue
            fail(_format_custom_error(data, code))
            return None
    except Exception as exc:
        fail(str(exc))
    return None


def _solve_test_nine(
    client: ApiClient,
    config: dict[str, Any],
    channel: dict[str, Any],
    gt: str,
    challenge: str,
    emit: Callable[[str], None] | None,
    *,
    use_v4: bool = False,
    risk_type: str = "",
) -> CaptchaSolution | None:
    """调用无需 Token/API Key 的 Test-Nine 接口。

    v3：GET 只携带 gt、challenge，读取 data.validate。
    v4：GET 携带 version=4、captcha_id（即 gt），可选 risk_type，
        读取 lot_number、captcha_output、pass_token、gen_time。
    """
    label = active_provider_label(config)
    try:
        url = str(channel.get("url") or "").strip()
        if use_v4:
            params: dict[str, Any] = {"version": "4", "captcha_id": gt}
            if risk_type:
                params["risk_type"] = risk_type
        else:
            params = {"gt": gt, "challenge": challenge}
        data = client.get_json(
            url,
            params=params,
            timeout=float(channel.get("timeout") or 120),
            # 与其他识别渠道一致：读超时由原调用方重新获取验证码，避免重复使用 challenge
            retries=0,
        )
        if use_v4:
            solution = _parse_v4_response(data, gt)
            if not solution and emit:
                reason = data.get("message") or data.get("msg") or "返回数据中没有 lot_number 等 v4 字段"
                emit(f"{label}验证码识别失败: {reason}")
            return solution
        payload = data.get("data")
        validate = ""
        if isinstance(payload, Mapping):
            validate = str(payload.get("validate") or "").strip()
        # 兼容少数直接返回 {"validate": "..."} 的接口实现。
        if not validate:
            validate = str(data.get("validate") or "").strip()
        if not validate:
            reason = data.get("message") or data.get("msg") or "返回数据中没有 validate"
            if emit:
                emit(f"{label}验证码识别失败: {reason}")
            return None
        return CaptchaSolution(validate=validate, challenge=challenge)
    except Exception as exc:
        if emit:
            emit(f"{label}验证码识别失败: {exc}")
        return None


def _parse_v4_response(data: Mapping[str, Any], captcha_id: str) -> CaptchaSolution | None:
    """从 Test-Nine 的 v4 响应中提取证明字段。

    兼容字段直接位于顶层、data、data.result 或 result 下的几种返回形式。
    """
    candidates = [data]
    for key in ("data", "result"):
        value = data.get(key)
        if isinstance(value, Mapping):
            candidates.append(value)
            nested = value.get("result")
            if isinstance(nested, Mapping):
                candidates.append(nested)
    for payload in candidates:
        if not all(str(payload.get(field) or "").strip() for field in V4_FIELDS):
            continue
        return CaptchaSolution(
            validate=str(payload.get("validate") or "").strip(),
            challenge=str(payload.get("challenge") or "").strip(),
            captcha_id=str(payload.get("captcha_id") or captcha_id).strip(),
            lot_number=str(payload.get("lot_number") or "").strip(),
            captcha_output=str(payload.get("captcha_output") or "").strip(),
            pass_token=str(payload.get("pass_token") or "").strip(),
            gen_time=str(payload.get("gen_time") or "").strip(),
        )
    return None


def _response_code(data: Mapping[str, Any]) -> int | None:
    try:
        return int(data.get("code"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _retry_after_seconds(headers: Mapping[str, str]) -> int:
    try:
        return max(int(headers.get("Retry-After", CUSTOM_DEFAULT_RETRY_AFTER)), 1)
    except (TypeError, ValueError):
        return CUSTOM_DEFAULT_RETRY_AFTER


def _format_custom_error(data: Mapping[str, Any], code: int | None) -> str:
    text = f"[{code if code is not None else '?'}] {data.get('message') or '未知错误'}"
    request_id = str(data.get("request_id") or "").strip()
    return f"{text} (request_id={request_id})" if request_id else text


def _parse_custom_response(data: Mapping[str, Any], request_challenge: str) -> CaptchaSolution | None:
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    validate = str(payload.get("validate") or "").strip()
    if not validate:
        return None
    # 规范保证 data.challenge 原样回显请求值，缺失时以请求值兜底
    challenge = str(payload.get("challenge") or "").strip() or request_challenge
    return CaptchaSolution(validate=validate, challenge=challenge)


def _channel_configured(channel: Mapping[str, Any]) -> bool:
    provider = str(channel.get("provider") or "")
    if provider == "damagou":
        return bool(str(channel.get("userkey") or "").strip())
    if provider in {"custom", "test_nine"}:
        return bool(str(channel.get("url") or "").strip())
    return False


def _active_channel(config: dict[str, Any]) -> dict[str, Any] | None:
    captcha_config = config.get("captcha", {})
    if not captcha_config.get("enable"):
        return None
    channels = captcha_config.get("channels") or []
    if not isinstance(channels, list):
        return None
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        if channel.get("enable") and _channel_configured(channel):
            return channel
    return None


def _parse_damagou_response(data: dict[str, Any]) -> CaptchaSolution | None:
    if str(data.get("status")) != "0":
        return None
    raw = str(data.get("data") or "")
    if "|" not in raw:
        return None
    challenge, validate = raw.split("|", 1)
    challenge = challenge.strip()
    validate = validate.strip()
    if not challenge or not validate:
        return None
    return CaptchaSolution(validate=validate, challenge=challenge)


def is_damagou_balance_insufficient(data: dict[str, Any]) -> bool:
    """判断打码狗错误信息中是否包含“余额”。"""
    return str(data.get("status")) != "0" and "余额" in str(data)
