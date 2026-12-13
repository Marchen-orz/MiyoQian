# -*- coding: utf-8 -*-
"""国内游戏社区签到。"""

from __future__ import annotations

import random
import time
from typing import Any, Callable, Mapping

from .. import constants as c
from ..auth.login import refresh_cookie_token
from ..core import captcha, crypto
from ..core import device as devicelib
from ..core.http import ApiClient
from ..core.verification import CAPTCHA_RETCODE, Verifier, captcha_max_retries


class GameCheckin:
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
        self.device = config["device"]
        self.emit = emit
        self.verifier = Verifier(client, config, account, self.device, emit)

    def run(self, only_games: list[str] | None = None) -> list[str]:
        enabled = self.config.get("games", {}).get("enabled", [])
        if only_games:
            enabled = [game for game in enabled if game in only_games]
        # cookie_token_v2 只有 48 小时有效期，签到接口会拒绝过期的，查角色接口却可能照常放行，
        # 等 -100 再刷新来不及，所以每轮签到前先用 stoken 换一次
        if enabled and self.account.get("stoken"):
            refresh_cookie_token(self.client, self.account, self.device)
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        for game_key in enabled:
            game = c.GAMES.get(game_key)
            if not game:
                self._add(messages, f"[跳过] 未知游戏配置: {game_key}")
                skipped.append(game_key)
                continue
            result = self._run_game(game_key, game)
            messages.extend(result["messages"])
            success.extend(result["success"])
            failed.extend(result["failed"])
            skipped.extend(result["skipped"])
            sleep_by_config(self.config)
        self._add(messages, f"游戏社区签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
        if success:
            self._add(messages, f"游戏社区成功项：{'; '.join(success)}")
        if failed:
            self._add(messages, f"游戏社区失败项：{'; '.join(failed)}")
        return messages

    def _run_game(self, game_key: str, game: dict[str, Any]) -> dict[str, list[str]]:
        name = game["name"]
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        self._add(messages, f"== {name} ==")
        self._add(messages, f"正在获取{name}绑定角色")
        awards: list[dict[str, Any]] = []
        try:
            roles = self._get_roles(game)
            if roles:
                self._add(messages, f"正在获取{name}签到奖励列表")
                awards = self._get_awards(game)
        except Exception as exc:
            reason = f"请求异常: {exc}"
            self._add(messages, f"{name} 签到失败: {reason}")
            failed.append(f"{name} {reason}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        if not roles:
            self._add(messages, "未找到绑定角色")
            skipped.append(f"{name}: 未找到绑定角色")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        blacklist = set(self.config.get("games", {}).get("black_list", {}).get(game_key, []))
        for role in roles:
            uid = str(role.get("game_uid") or "")
            nickname = str(role.get("nickname") or uid)
            label = f"{name} {nickname}({uid})"
            if uid in blacklist:
                self._add(messages, f"{nickname}({uid}) 在黑名单中，跳过")
                skipped.append(label)
                continue
            try:
                self._add(messages, f"正在查询{label}签到状态")
                info = self._get_info(game, role)
                if info.get("first_bind"):
                    self._add(messages, f"{nickname}({uid}) 首次绑定，请先手动签到一次")
                    skipped.append(label)
                    continue
                signed = bool(info.get("is_sign"))
                day_index = max(int(info.get("total_sign_day") or 1) - 1, 0)
                if signed:
                    reward = describe_award(awards, day_index)
                    self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                    success.append(f"{label} 已签到 {reward}")
                    continue
                self._add(messages, f"正在为{label}签到")
                result = self._sign(game, role, log=lambda m: self._add(messages, m))
                if result.get("retcode") == -5003:
                    reward = describe_award(awards, day_index)
                    self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                    success.append(f"{label} 已签到 {reward}")
                    continue
                if result.get("retcode") == CAPTCHA_RETCODE:
                    if captcha.is_enabled(self.config):
                        self._add(messages, f"{nickname}({uid}) 触发验证码，识别后仍未通过")
                    else:
                        self._add(messages, f"{nickname}({uid}) 触发验证码，未开启验证码识别，本次跳过")
                    failed.append(f"{label} 触发验证码")
                    continue
                if result.get("retcode") != 0:
                    reason = f"{result.get('message')}({result.get('retcode')})"
                    self._add(messages, f"{nickname}({uid}) 签到失败: {reason}")
                    failed.append(f"{label} {reason}")
                    continue
                sign_data = result.get("data") or {}
                if is_sign_risk(sign_data):
                    result = self._retry_captcha_sign(messages, game, role, result)
                    if result.get("retcode") == -5003:
                        reward = describe_award(awards, day_index)
                        self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                        success.append(f"{label} 已签到 {reward}")
                        continue
                    sign_data = result.get("data") or {}
                    if result.get("retcode") != 0 or is_sign_risk(sign_data):
                        if not captcha.is_enabled(self.config):
                            self._add(messages, f"{nickname}({uid}) 触发验证码，本次跳过")
                        else:
                            reason = f"{result.get('message')}({result.get('retcode')})"
                            self._add(messages, f"{nickname}({uid}) 验证码处理后仍失败: {reason}")
                        failed.append(f"{label} 触发验证码")
                        continue
                reward = describe_award(awards, day_index + 1)
                self._add(messages, f"{nickname}({uid}) 签到成功，奖励 {reward}")
                success.append(f"{label} {reward}")
            except Exception as exc:
                # 单个角色的网络异常只记为失败，不能连累其它角色、游戏和米游币任务
                reason = f"请求异常: {exc}"
                self._add(messages, f"{nickname}({uid}) 签到失败: {reason}")
                failed.append(f"{label} {reason}")
        return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

    def _add(self, messages: list[str], message: str) -> None:
        messages.append(message)
        if self.emit:
            self.emit(message)

    def _headers(self, game: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "DS": crypto.ds(web=True),
            "x-rpc-channel": "miyousheluodi",
            "Origin": "https://act.mihoyo.com",
            "x-rpc-app_version": c.BBS_VERSION,
            "User-Agent": devicelib.mobile_ua(self.device),
            "x-rpc-client_type": "5",
            "Referer": "https://act.mihoyo.com/",
            "Accept-Language": "zh-CN,en-US;q=0.8",
            "X-Requested-With": "com.mihoyo.hyperion",
            "Cookie": str(self.account.get("cookie") or ""),
            "x-rpc-device_id": str(self.device["id"]),
        }
        headers.update(game.get("extra_headers") or {})
        return headers

    def _get_roles(self, game: dict[str, Any], retried: bool = False) -> list[dict[str, Any]]:
        data = self.verifier.get(
            c.ACCOUNT_ROLES_URL, lambda: self._headers(game), "获取绑定角色", params={"game_biz": game["game_biz"]}
        )
        if data.get("retcode") == -100 and not retried:
            if refresh_cookie_token(self.client, self.account, self.device):
                return self._get_roles(game, retried=True)
        if data.get("retcode") != 0:
            return []
        roles = data.get("data", {}).get("list", [])
        return roles if isinstance(roles, list) else []

    def _get_awards(self, game: dict[str, Any]) -> list[dict[str, Any]]:
        data = self.verifier.get(
            game["home_url"], lambda: self._headers(game), "获取签到奖励", params={"act_id": game["act_id"]}
        )
        if data.get("retcode") != 0:
            return []
        awards = data.get("data", {}).get("awards", [])
        return awards if isinstance(awards, list) else []

    def _get_info(self, game: dict[str, Any], role: dict[str, Any]) -> dict[str, Any]:
        data = self.verifier.get(
            game["info_url"],
            lambda: self._headers(game),
            "查询签到状态",
            params={
                "act_id": game["act_id"],
                "region": role.get("region"),
                "uid": role.get("game_uid"),
            },
        )
        return data.get("data", {}) if data.get("retcode") == 0 else {}

    def _sign(
        self,
        game: dict[str, Any],
        role: dict[str, Any],
        solution: captcha.Solution | None = None,
        log: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        def headers() -> dict[str, str]:
            result = self._headers(game)
            if solution:
                result.update(solution.sign_headers())
            return result

        return self.verifier.post(
            game["sign_url"],
            headers,
            "游戏签到",
            log,
            json={
                "act_id": game["act_id"],
                "region": role.get("region"),
                "uid": role.get("game_uid"),
            },
        )

    def _solve_captcha(
        self,
        messages: list[str],
        sign_data: dict[str, Any],
        attempt: int,
        max_retries: int,
    ) -> captcha.Solution | None:
        # 签到接口的 success 表示是否触发风控，不是极验的宕机标记，不能传给打码渠道
        task = captcha.parse_task({**sign_data, "success": None})
        if not task or not captcha.is_enabled(self.config):
            return None
        provider = captcha.active_provider_label(self.config)
        self._add(messages, f"游戏社区签到触发验证码，正在调用{provider}识别({attempt}/{max_retries})")
        solution = captcha.solve(self.client, self.config, task, self.emit)
        if not solution:
            self._add(messages, "游戏社区签到验证码识别失败，准备重新获取验证码")
            return None
        return solution

    def _retry_captcha_sign(
        self,
        messages: list[str],
        game: dict[str, Any],
        role: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        if not captcha.is_enabled(self.config):
            return result
        max_retries = captcha_max_retries(self.config)
        current = result
        for attempt in range(1, max_retries + 1):
            sign_data = current.get("data") or {}
            solution = self._solve_captcha(messages, sign_data, attempt, max_retries)
            if not solution:
                current = self._sign(game, role, log=lambda m: self._add(messages, m))
                continue
            self._add(messages, "游戏社区签到验证码已处理，正在重试签到")
            current = self._sign(game, role, solution, lambda m: self._add(messages, m))
            if current.get("retcode") == -5003:
                return current
            if current.get("retcode") == 0 and not is_sign_risk(current.get("data") or {}):
                return current
            if attempt < max_retries:
                self._add(messages, "游戏社区签到验证码提交失败，准备重新获取验证码")
                current = self._sign(game, role, log=lambda m: self._add(messages, m))
        return current


def is_sign_risk(sign_data: Mapping[str, Any]) -> bool:
    """判断游戏签到响应是否触发内嵌风控（v3 返回 success=1，v4 返回 is_risk=true）。"""
    return bool(sign_data.get("is_risk")) or sign_data.get("success") == 1


def describe_award(awards: list[dict[str, Any]], index: int) -> str:
    if not awards:
        return "未知"
    index = min(max(index, 0), len(awards) - 1)
    award = awards[index]
    return f"「{award.get('name', '未知')}」x{award.get('cnt', '?')}"


def sleep_by_config(config: dict[str, Any]) -> None:
    span = config.get("bbs", {}).get("delay_seconds", [1, 3])
    try:
        low, high = int(span[0]), int(span[1])
    except (TypeError, ValueError, IndexError):
        low, high = 1, 3
    time.sleep(random.uniform(max(low, 0), max(high, low)))

