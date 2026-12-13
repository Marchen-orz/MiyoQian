# -*- coding: utf-8 -*-
"""国内云游戏每日签到与凭证自动刷新。"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
import uuid
from typing import Any, Callable

from .. import constants as c
from ..core import cookies, crypto
from ..core import device as devicelib
from ..core.http import ApiClient, ApiError

PASSPORT_INVALID_RETCODES = {-100, -3003, -3239}


class CloudAuthError(RuntimeError):
    """通过米游社 stoken 自动换取云游戏凭证失败。"""

    def __init__(self, message: str, *, passport_invalid: bool = False) -> None:
        super().__init__(message)
        self.passport_invalid = passport_invalid


class CloudGameCheckin:
    def __init__(
        self,
        client: ApiClient,
        config: dict[str, Any],
        account: dict[str, Any],
        emit: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.account = account
        self.emit = emit
        self._passport_invalid_reason = ""

    def run(self) -> list[str]:
        cloud_games = self.account.setdefault("cloud_games", {})
        if not isinstance(cloud_games, dict):
            cloud_games = {}
            self.account["cloud_games"] = cloud_games
        tokens = cloud_games.setdefault("tokens", {})
        if not isinstance(tokens, dict):
            tokens = {}
            cloud_games["tokens"] = tokens

        enabled_games = self.config.get("cloud_games", {}).get("enabled", [])
        if not isinstance(enabled_games, list):
            enabled_games = list(c.CLOUD_GAMES)
        enabled_games = [
            game_key
            for game_key in enabled_games
            if game_key in c.CLOUD_GAMES
        ]

        if isinstance(cloud_games.get("enabled"), list):
            account_enabled = [
                game_key
                for game_key in cloud_games["enabled"]
                if game_key in c.CLOUD_GAMES
            ]
        else:
            account_enabled = [
                game_key
                for game_key in enabled_games
                if str(tokens.get(game_key) or "").strip()
            ]
        target_games = [
            game_key
            for game_key in enabled_games
            if game_key in account_enabled
        ]

        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []

        self._add(messages, "== 云游戏签到 ==")
        if not enabled_games:
            skipped.append("未启用具体云游戏")
            self._add(messages, "云游戏总开关已开启，但未选择具体云游戏，已跳过")
            self._add(messages, f"云游戏签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
            return messages
        if not account_enabled:
            skipped.append("账号未勾选云游戏")
            self._add(messages, "本账号未勾选需要签到的云游戏，已跳过")
            self._add(messages, f"云游戏签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
            return messages
        if not target_games:
            skipped.append("所选云游戏未在任务配置中启用")
            self._add(messages, "本账号勾选的云游戏未在任务配置中启用，已跳过")
            self._add(messages, f"云游戏签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
            return messages

        for game_key in target_games:
            game = c.CLOUD_GAMES.get(game_key)
            if not game:
                skipped.append(game_key)
                self._add(messages, f"[跳过] 未知云游戏配置: {game_key}")
                continue
            token = str(tokens.get(game_key) or "").strip()
            result = self._run_game(game, token, game_key=game_key)
            messages.extend(result["messages"])
            success.extend(result["success"])
            failed.extend(result["failed"])
            skipped.extend(result["skipped"])
            sleep_by_config(self.config)

        self._add(messages, f"云游戏签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
        if success:
            self._add(messages, f"云游戏成功项：{'; '.join(success)}")
        if failed:
            self._add(messages, f"云游戏失败项：{'; '.join(failed)}")
        return messages

    def _run_game(self, game: dict[str, Any], token: str, game_key: str = "") -> dict[str, list[str]]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        name = str(game["name"])
        self._add(messages, f"正在进行{name}签到")

        refreshed = False
        if not token:
            try:
                token = self._refresh_token(game_key, game, messages, reason="尚未缓存云游戏凭证")
            except CloudAuthError as exc:
                reason = str(exc)
                self._add(messages, f"{name} 签到失败: {reason}")
                failed.append(f"{name} {reason}")
                return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
            refreshed = True

        try:
            data = self._request_wallet(game, token)
        except Exception as exc:
            reason = f"请求异常: {type(exc).__name__}"
            self._add(messages, f"{name} 签到失败: {reason}")
            failed.append(f"{name} {reason}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

        if str(data.get("retcode")) == "-100" and not refreshed:
            try:
                token = self._refresh_token(game_key, game, messages, reason="云游戏凭证已失效（-100）")
            except CloudAuthError as exc:
                reason = str(exc)
                self._add(messages, f"{name} 签到失败: {reason}")
                failed.append(f"{name} {reason}")
                return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
            refreshed = True
            try:
                data = self._request_wallet(game, token)
            except Exception as exc:
                reason = f"刷新凭证后请求异常: {type(exc).__name__}"
                self._add(messages, f"{name} 签到失败: {reason}")
                failed.append(f"{name} {reason}")
                return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

        retcode = data.get("retcode")
        if str(retcode) == "-100":
            reason = "登录已失效或受限（-100），自动刷新后仍无法签到，请检查米游社账号状态"
            self._add(messages, f"{name} 签到失败: {reason}")
            failed.append(f"{name} {reason}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        if retcode != 0:
            reason = f"{data.get('message')}({retcode})".replace(token, "***")
            self._add(messages, f"{name} 签到失败: {reason}")
            failed.append(f"{name} {reason}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

        wallet = data.get("data") or {}
        if not valid_wallet(wallet):
            reason = "未收到有效时长数据，无法确认签到"
            self._add(messages, f"{name} {reason}")
            failed.append(f"{name} {reason}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        free_time = free_time_minutes(wallet)
        send_free_time = send_free_time_minutes(wallet)
        gained = send_free_time
        if gained <= 0 and free_time < 600:
            time.sleep(random.randint(3, 6))
            try:
                latest = self._request_wallet(game, token)
            except Exception:
                latest = {}
            if str(latest.get("retcode")) == "-100" and not refreshed:
                try:
                    token = self._refresh_token(game_key, game, messages, reason="云游戏凭证在复查时失效（-100）")
                    refreshed = True
                    latest = self._request_wallet(game, token)
                except CloudAuthError as exc:
                    reason = f"时长复查失败，{exc}"
                    self._add(messages, f"{name} {reason}")
                    self._add(messages, describe_wallet(game, wallet))
                    failed.append(f"{name} {reason}")
                    return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
                except Exception:
                    latest = {}
            if latest.get("retcode") != 0 or not valid_wallet(latest.get("data")):
                reason = "时长复查失败，无法确认签到"
                if str(latest.get("retcode")) == "-100":
                    reason += "（-100），请检查米游社账号状态"
                self._add(messages, f"{name} {reason}")
                self._add(messages, describe_wallet(game, wallet))
                failed.append(f"{name} {reason}")
                return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
            wallet = latest["data"]
            gained = max(free_time_minutes(wallet) - free_time, send_free_time_minutes(wallet))
        elif gained > 0:
            # 签到响应的 free_time 是发放前快照，展示时补上本次到账的时长
            free_time_info = dict(wallet.get("free_time") or {})
            free_time_info["free_time"] = str(free_time + gained)
            wallet = {**wallet, "free_time": free_time_info}

        if gained > 0:
            self._add(messages, f"{name} 签到成功，获得 {gained} 分钟免费时长")
            success.append(f"{name} 获得 {gained} 分钟免费时长")
        else:
            self._add(messages, f"{name} 今日已签到或免费时长已达上限")
            success.append(f"{name} 已签到或已达上限")
        self._add(messages, describe_wallet(game, wallet))
        return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

    def _refresh_token(
        self,
        game_key: str,
        game: dict[str, Any],
        messages: list[str],
        *,
        reason: str,
    ) -> str:
        name = str(game["name"])
        if self._passport_invalid_reason:
            raise CloudAuthError(self._passport_invalid_reason, passport_invalid=True)
        self._add(messages, f"{name} {reason}，正在通过米游社登录自动换取云游戏凭证")
        device = self.config.get("device") if isinstance(self.config.get("device"), dict) else {}
        try:
            new_token = fetch_cloud_game_token(self.client, game, self.account, device)
        except CloudAuthError as exc:
            if exc.passport_invalid:
                self._passport_invalid_reason = str(exc)
            raise
        except Exception as exc:
            raise CloudAuthError(f"自动换取云游戏凭证异常: {type(exc).__name__}") from exc
        if game_key:
            cloud_games = self.account.setdefault("cloud_games", {})
            if isinstance(cloud_games, dict):
                tokens = cloud_games.setdefault("tokens", {})
                if isinstance(tokens, dict):
                    tokens[game_key] = new_token
        self._add(messages, f"{name} 已通过米游社登录自动获取新凭证")
        return new_token

    def _request_wallet(self, game: dict[str, Any], token: str) -> dict[str, Any]:
        for attempt in range(2):
            try:
                data = self.client.get_json(
                    str(game["sign_url"]), headers=cloud_headers(game, token), follow_redirects=False,
                )
            except ApiError as exc:
                status = getattr(getattr(exc.__cause__, "response", None), "status_code", None)
                if attempt or status not in (502, 503, 504):
                    raise
            else:
                if attempt or data.get("retcode") != 0 or valid_wallet(data.get("data")):
                    return data
            time.sleep(random.randint(3, 6))
        raise RuntimeError("云游戏查询未完成")

    def _add(self, messages: list[str], message: str) -> None:
        messages.append(message)
        if self.emit:
            self.emit(message)


def fetch_cloud_game_token(
    client: ApiClient,
    game: dict[str, Any],
    account: dict[str, Any],
    device: dict[str, Any] | None = None,
) -> str:
    """用米游社 v2 stoken 走最短路径换取对应云游戏的 x-rpc-combo_token。

    路径：web/createQRLogin -> app/scanQRLogin -> app/confirmQRLogin
          -> web/queryQRLoginStatus(Set-Cookie) -> combo/granter/login/webLogin
          -> 本地 HMAC-SHA256 签名拼装 x-rpc-combo_token。
    """
    cookie = str(account.get("cookie") or "")
    stoken = str(account.get("stoken") or "").strip()
    mid = str(account.get("mid") or cookies.guess_mid(cookie)).strip()
    uid = str(account.get("stuid") or cookies.guess_uid(cookie)).strip()
    if not stoken.startswith("v2_") or not mid or not uid:
        raise CloudAuthError("缺少有效的米游社 stoken 凭证，请重新登录米游社账号", passport_invalid=True)

    device = device if isinstance(device, dict) else {}
    device_id = str(device.get("id") or "").strip() or str(uuid.uuid4())
    device_fp = devicelib.effective_fp(device)
    game_biz = str(game["game_biz"])
    app_id = int(game["app_id"])
    channel_id = int(game.get("channel_id", 1))
    app_key = str(game["app_key"])
    passport_app_id = str(game["passport_app_id"])
    combo_web_login_url = str(game["combo_web_login_url"])

    web_headers = {
        "x-rpc-app_id": passport_app_id,
        "x-rpc-client_type": "22",
        "x-rpc-device_id": device_id,
        "x-rpc-game_biz": game_biz,
        "Origin": "https://user.mihoyo.com",
        "Referer": "https://user.mihoyo.com/",
    }
    if device_fp:
        web_headers["x-rpc-device_fp"] = device_fp

    def app_headers(body: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Cookie": f"stuid={uid}; stoken={stoken}; mid={mid}",
            "x-rpc-app_id": c.PASSPORT_APP_ID,
            "x-rpc-app_version": c.BBS_VERSION,
            "x-rpc-client_type": "2",
            "x-rpc-device_id": device_id,
            "x-rpc-game_biz": "bbs_cn",
            "x-rpc-sdk_version": c.PASSPORT_SDK_VERSION,
            "x-rpc-account_version": c.PASSPORT_SDK_VERSION,
            "User-Agent": devicelib.mobile_ua(device),
            "DS": crypto.ds_x4(body=body),
        }
        if device_fp:
            headers["x-rpc-device_fp"] = device_fp
        return headers

    # 1. 创建游戏通行证网页二维码票据
    qr_create = client.post_json(
        c.PASSPORT_WEB_QR_CREATE_URL,
        json={"token_type": 4},
        headers=web_headers,
    )
    if qr_create.get("retcode") != 0:
        raise CloudAuthError(f"创建云游戏登录票据失败: {qr_create.get('message')}({qr_create.get('retcode')})")
    ticket = str((qr_create.get("data") or {}).get("ticket") or "").strip()
    if not ticket:
        raise CloudAuthError("创建云游戏登录票据失败: 接口未返回 ticket")

    # 2. 用米游社 stoken 扫码并确认（服务端强制要求先 scan 再 confirm）
    qr_body = json.dumps({"ticket": ticket, "token_types": [4]}, separators=(",", ":"))
    for step_label, url in (
        ("扫码", c.PASSPORT_APP_QR_SCAN_URL),
        ("确认登录", c.PASSPORT_APP_QR_CONFIRM_URL),
    ):
        resp = client.post_json(url, content=qr_body, headers=app_headers(qr_body))
        retcode = resp.get("retcode")
        if retcode == 0:
            continue
        if retcode in PASSPORT_INVALID_RETCODES:
            raise CloudAuthError(
                f"米游社凭证已失效（{retcode}），无法自动刷新云游戏凭证，请重新登录米游社账号",
                passport_invalid=True,
            )
        raise CloudAuthError(f"米游社自动{step_label}失败: {resp.get('message')}({retcode})")

    # 3. 拉取确认后的游戏域 Web Cookie
    qr_status, response_headers = client.post_json_with_headers(
        c.PASSPORT_WEB_QR_QUERY_URL,
        json={"ticket": ticket, "token_type": 4},
        headers=web_headers,
    )
    inner_client = getattr(client, "_client", None)
    if inner_client is not None and hasattr(inner_client, "cookies"):
        inner_client.cookies.clear()
    if qr_status.get("retcode") != 0:
        raise CloudAuthError(
            f"查询云游戏登录状态失败: {qr_status.get('message')}({qr_status.get('retcode')})"
        )
    qr_data = qr_status.get("data") or {}
    status = str(qr_data.get("status") or "")
    if status != "Confirmed":
        raise CloudAuthError(f"云游戏登录未确认: status={status or 'unknown'}")
    realname_info = qr_data.get("realname_info")
    if isinstance(realname_info, dict) and realname_info.get("required"):
        raise CloudAuthError("该账号未完成实名认证，无法登录云游戏")
    if qr_data.get("need_realperson"):
        raise CloudAuthError("该账号需要完成实人认证，无法自动登录云游戏")
    web_cookie = extract_cookie_header(response_headers)
    if not web_cookie:
        raise CloudAuthError("云游戏登录成功但未返回游戏域 Cookie")

    # 4. 用游戏域 Cookie 换取 combo_token
    combo_headers = {
        "Cookie": web_cookie,
        "Content-Type": "application/json",
        "x-rpc-device_id": device_id,
        "x-rpc-language": "zh-cn",
        "x-rpc-client_type": "22",
        "x-rpc-game_biz": game_biz,
        "x-rpc-mdk_version": c.CLOUD_SDK_MDK_VERSION,
        "x-rpc-channel_id": str(channel_id),
    }
    if device_fp:
        combo_headers["x-rpc-device_fp"] = device_fp
    combo_resp = client.post_json(
        combo_web_login_url,
        json={"app_id": app_id, "channel_id": channel_id},
        headers=combo_headers,
    )
    if combo_resp.get("retcode") != 0:
        raise CloudAuthError(
            f"换取云游戏 combo_token 失败: {combo_resp.get('message')}({combo_resp.get('retcode')})"
        )
    combo_data = combo_resp.get("data") or {}
    open_id = str(combo_data.get("open_id") or "").strip()
    combo_token = str(combo_data.get("combo_token") or "").strip()
    if not open_id or not combo_token:
        raise CloudAuthError("换取云游戏 combo_token 失败: 接口未返回 open_id 或 combo_token")

    return build_combo_token(app_id, channel_id, open_id, combo_token, app_key, game_biz)


def build_combo_token(
    app_id: int,
    channel_id: int,
    open_id: str,
    combo_token: str,
    app_key: str,
    game_biz: str,
) -> str:
    params = {
        "app_id": str(app_id),
        "channel_id": str(channel_id),
        "combo_token": combo_token,
        "open_id": open_id,
    }
    raw = "&".join(f"{key}={params[key]}" for key in sorted(params))
    sign = hmac.new(app_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ai={app_id};ci={channel_id};oi={open_id};ct={combo_token};si={sign};bi={game_biz}"


def extract_cookie_header(headers: Any) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get_list"):
        raw_cookies = list(headers.get_list("set-cookie"))
    elif isinstance(headers, dict):
        raw_cookies = []
        for key, value in headers.items():
            if str(key).lower() != "set-cookie":
                continue
            if isinstance(value, (list, tuple)):
                raw_cookies.extend(str(item) for item in value)
            else:
                raw_cookies.append(str(value))
    else:
        raw_cookies = []

    pairs: dict[str, str] = {}
    for item in raw_cookies:
        first = str(item).split(";", 1)[0].strip()
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        if name:
            pairs[name] = value.strip()
    return "; ".join(f"{name}={value}" for name, value in pairs.items())


def cloud_headers(game: dict[str, Any], token: str) -> dict[str, str]:
    headers = {
        "Host": str(game["host"]),
        "Accept": "*/*",
        "x-rpc-combo_token": token,
        "Accept-Encoding": "gzip, deflate",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/99.0.4844.84 Safari/537.36"
        ),
    }
    if game.get("app_id"):
        headers["x-rpc-app_id"] = str(game["app_id"])
    referer = str(game.get("referer") or "")
    if referer:
        headers["Referer"] = referer
    return headers


def valid_wallet(wallet: Any) -> bool:
    info = wallet.get("free_time") if isinstance(wallet, dict) else None
    return isinstance(info, dict) and str(info.get("free_time")).isdecimal()


def free_time_minutes(wallet: dict[str, Any]) -> int:
    return safe_int((wallet.get("free_time") or {}).get("free_time"))


def send_free_time_minutes(wallet: dict[str, Any]) -> int:
    return safe_int((wallet.get("free_time") or {}).get("send_freetime"))


def describe_wallet(game: dict[str, Any], wallet: dict[str, Any]) -> str:
    free_time = free_time_minutes(wallet)
    play_card = str((wallet.get("play_card") or {}).get("short_msg") or "未知")
    coin_num = safe_int((wallet.get("coin") or {}).get("coin_num"))
    return (
        f"{game['name']} 当前免费时长 {format_minutes(free_time)}，"
        f"畅玩卡状态 {play_card}，拥有{game['coin_name']} {coin_num} 枚"
    )


def format_minutes(minutes: int) -> str:
    minutes = max(minutes, 0)
    hours, minute = divmod(minutes, 60)
    if hours and minute:
        return f"{hours}小时{minute}分钟"
    if hours:
        return f"{hours}小时"
    return f"{minute}分钟"


def safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def sleep_by_config(config: dict[str, Any]) -> None:
    span = config.get("bbs", {}).get("delay_seconds", [1, 3])
    try:
        low, high = int(span[0]), int(span[1])
    except (TypeError, ValueError, IndexError):
        low, high = 1, 3
    time.sleep(random.uniform(max(low, 0), max(high, low)))
