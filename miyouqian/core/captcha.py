# -*- coding: utf-8 -*-
"""验证码识别渠道。"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping

from .http import ApiClient

DAMAGOU_URL = "http://api.damagou.top/apiv1/jiyanRecognize.html"
DAMAGOU_V4_URL = "http://api.damagou.top/apiv1/jiyan4Recognize.html"
V4_RESULT_FIELDS = ("lot_number", "captcha_output", "pass_token", "gen_time")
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
}
DAMAGOU_BALANCE_INSUFFICIENT_MESSAGE = "打码狗余额不足，请充值后重试"


@dataclass(frozen=True)
class CaptchaTask:
    """一次待识别的极验验证码，由 parse_task 从米游社返回的 data 中解析。"""

    version: int
    gt: str = ""
    challenge: str = ""
    success: int | None = None
    captcha_id: str = ""
    risk_type: str = ""
    user_info: str = ""


@dataclass(frozen=True)
class CaptchaSolution:
    """极验 v3 识别结果。"""

    validate: str
    challenge: str

    def verification_body(self) -> dict[str, str]:
        return {
            "geetest_challenge": self.challenge,
            "geetest_validate": self.validate,
            "geetest_seccode": f"{self.validate}|jordan",
        }

    def aigis_body(self) -> dict[str, str]:
        return self.verification_body()

    def sign_headers(self) -> dict[str, str]:
        return {
            "x-rpc-challenge": self.challenge,
            "x-rpc-validate": self.validate,
            "x-rpc-seccode": f"{self.validate}|jordan",
        }


@dataclass(frozen=True)
class CaptchaSolutionV4:
    """极验 v4 (GT4) 识别结果，字段与 gt4.js 的 getValidate() 一致。"""

    captcha_id: str
    lot_number: str
    captcha_output: str
    pass_token: str
    gen_time: str

    def verification_body(self) -> dict[str, str]:
        """misc/api/verifyVerification 校验体（米游社 App GeeVerificationVoBean / 米游铺一致）。"""
        return {
            "captcha_version": "v4",
            "lot_number": self.lot_number,
            "captcha_output": self.captcha_output,
            "pass_token": self.pass_token,
            "gen_time": self.gen_time,
        }

    def aigis_body(self) -> dict[str, str]:
        """通行证 x-rpc-aigis 回传体，与 gt4.js 的 getValidate() 原样一致。"""
        return asdict(self)

    def sign_headers(self) -> dict[str, str]:
        """游戏签到 /event/luna/<signgame>/sign 重试请求头。"""
        return {
            "x-rpc-captcha_version": "v4",
            "x-rpc-gt_version": "v4",
            "x-rpc-lot_number": self.lot_number,
            "x-rpc-captcha_output": self.captcha_output,
            "x-rpc-pass_token": self.pass_token,
            "x-rpc-gen_time": self.gen_time,
        }


Solution = CaptchaSolution | CaptchaSolutionV4


def parse_task(raw: Mapping[str, Any], *, user_info: str = "") -> CaptchaTask | None:
    """自动判断验证码版本。

    支持米游社的三种形态：
    - 1034 createVerification：v3 返回 gt/challenge；v4 返回 captcha_id/risk_type（gt 和 challenge 为空）
    - 登录 x-rpc-aigis：v4 仍把 captcha_id 放在 gt 字段，用 use_v4=true 区分，并透传 user_info
    - 游戏签到 /sign：v3 在顶层返回 gt/challenge；v4 在 geetest_v4 或 v4_info 里返回 captcha_id/risk_type
    """
    nested = raw.get("geetest_v4") if isinstance(raw.get("geetest_v4"), Mapping) else raw.get("v4_info")
    if isinstance(nested, Mapping):
        nested_cid = str(nested.get("captcha_id") or nested.get("gt") or "").strip()
        if nested_cid:
            return CaptchaTask(
                version=4,
                captcha_id=nested_cid,
                risk_type=str(nested.get("risk_type") or "").strip(),
                user_info=user_info.strip(),
            )
    captcha_id = str(raw.get("captcha_id") or "").strip()
    gt = str(raw.get("gt") or "").strip()
    challenge = str(raw.get("challenge") or "").strip()
    risk_type = str(raw.get("risk_type") or "").strip()
    if _truthy(raw.get("use_v4")) or (not challenge and (captcha_id or (gt and risk_type))):
        cid = captcha_id or gt
        if not cid:
            return None
        return CaptchaTask(version=4, captcha_id=cid, risk_type=risk_type, user_info=user_info.strip())
    if not gt or not challenge:
        return None
    return CaptchaTask(version=3, gt=gt, challenge=challenge, success=_optional_int(raw.get("success")))


def is_enabled(config: dict[str, Any]) -> bool:
    return _active_channel(config) is not None


def active_provider_label(config: dict[str, Any]) -> str:
    channel = _active_channel(config)
    if not channel:
        return "验证码渠道"
    provider = str(channel.get("provider") or "")
    return PROVIDER_LABELS.get(provider, provider or "验证码渠道")


def solve(
    client: ApiClient,
    config: dict[str, Any],
    task: CaptchaTask,
    emit: Callable[[str], None] | None = None,
) -> Solution | None:
    channel = _active_channel(config)
    if not channel:
        return None
    if channel.get("provider") == "custom":
        return _solve_custom(client, config, channel, task, emit)
    return _solve_damagou(client, config, channel, task, emit)


def _solve_damagou(
    client: ApiClient,
    config: dict[str, Any],
    channel: dict[str, Any],
    task: CaptchaTask,
    emit: Callable[[str], None] | None,
) -> Solution | None:
    try:
        params: dict[str, Any] = {"userkey": str(channel.get("userkey") or "").strip(), "isJson": "2"}
        if task.version == 4:
            url = DAMAGOU_V4_URL
            params["captchaId"] = task.captcha_id
            if task.risk_type:
                params["riskType"] = task.risk_type
        else:
            url = DAMAGOU_URL
            params.update(gt=task.gt, challenge=task.challenge)
            captcha_type = str(channel.get("type") or "").strip()
            if captcha_type:
                params["type"] = captcha_type
            if task.success == 0:
                params["success"] = 0
        # 识别请求不做读超时重试：服务端可能已经开始识别（且按次计费），重发会白等数倍时间
        data = client.get_json(url, params=params, timeout=float(channel.get("timeout") or 60), retries=0)
        if is_damagou_balance_insufficient(data):
            if emit:
                emit(DAMAGOU_BALANCE_INSUFFICIENT_MESSAGE)
            return None
        solution = _parse_damagou_response(data, task)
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
    task: CaptchaTask,
    emit: Callable[[str], None] | None,
) -> Solution | None:
    """调用遵循《自定义打码接口规范》的服务，规范见 webui/custom-captcha-api.md。"""
    label = active_provider_label(config)

    def fail(reason: str) -> None:
        if emit:
            emit(f"{label}验证码识别失败: {reason}")

    try:
        url = str(channel.get("url") or "").strip()
        params: dict[str, Any]
        if task.version == 4:
            params = {"version": 4, "captcha_id": task.captcha_id}
            if task.risk_type:
                params["risk_type"] = task.risk_type
            if task.user_info:
                params["user_info"] = task.user_info
        else:
            params = {"version": 3, "gt": task.gt, "challenge": task.challenge}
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
                solution = _parse_custom_response(data, task)
                if not solution:
                    required = V4_RESULT_FIELDS if task.version == 4 else ("validate",)
                    fail(f"接口返回成功但缺少 {' / '.join(f'data.{name}' for name in required)}")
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


def _parse_custom_response(data: Mapping[str, Any], task: CaptchaTask) -> Solution | None:
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    if task.version == 4:
        fields = {name: str(payload.get(name) or "").strip() for name in V4_RESULT_FIELDS}
        if not all(fields.values()):
            return None
        captcha_id = str(payload.get("captcha_id") or "").strip() or task.captcha_id
        return CaptchaSolutionV4(captcha_id=captcha_id, **fields)
    validate = str(payload.get("validate") or "").strip()
    if not validate:
        return None
    # data.challenge 缺失时以请求值兜底
    challenge = str(payload.get("challenge") or "").strip() or task.challenge
    return CaptchaSolution(validate=validate, challenge=challenge)


def _channel_configured(channel: Mapping[str, Any]) -> bool:
    provider = str(channel.get("provider") or "")
    if provider == "damagou":
        return bool(str(channel.get("userkey") or "").strip())
    if provider == "custom":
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


def _parse_damagou_response(data: dict[str, Any], task: CaptchaTask) -> Solution | None:
    if str(data.get("status")) != "0":
        return None
    raw = str(data.get("data") or "")
    if task.version == 4:
        # 打码狗 v4 返回 lot_number|pass_token|gen_time|captcha_output
        parts = [part.strip() for part in raw.split("|")]
        if len(parts) != 4 or not all(parts):
            return None
        lot_number, pass_token, gen_time, captcha_output = parts
        return CaptchaSolutionV4(
            captcha_id=task.captcha_id,
            lot_number=lot_number,
            captcha_output=captcha_output,
            pass_token=pass_token,
            gen_time=gen_time,
        )
    if "|" not in raw:
        return None
    challenge, validate = raw.split("|", 1)
    challenge = challenge.strip()
    validate = validate.strip()
    if not challenge or not validate:
        return None
    return CaptchaSolution(validate=validate, challenge=challenge)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true"}
    return bool(value)


def _optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_damagou_balance_insufficient(data: dict[str, Any]) -> bool:
    """判断打码狗错误信息中是否包含“余额”。"""
    return str(data.get("status")) != "0" and "余额" in str(data)
