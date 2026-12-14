# -*- coding: utf-8 -*-
"""米游币社区任务。"""

from __future__ import annotations

import json
import random
import time
from typing import Any, Callable

from .. import constants as c
from ..auth.login import refresh_cookie_token
from ..core import captcha, crypto
from ..core import device as devicelib
from ..core.config import parse_bool
from ..core.http import ApiClient
from ..core.verification import CAPTCHA_RETCODE, Verifier, app_headers, captcha_max_retries


MISSION_IDS = {58: "checkin", 59: "read", 60: "like", 61: "share"}
MISSION_KEYS = {"continuous_sign": "checkin", "view_post_0": "read", "post_up_0": "like", "share_post_0": "share"}
TASK_NAMES = {"checkin": "社区签到", "read": "看帖任务", "like": "点赞任务", "share": "分享任务"}


def pending_missions(state: dict[str, Any], forum_count: int) -> dict[str, int]:
    """按当前账号进度安排待执行的已支持任务（社区签到/看帖/点赞/分享）。

    getUserMissionsState 的 states 只返回今日已触发过（happened_times >= 1）的任务：
    - can_get_points <= 0 时今日米游币已达上限，直接跳过；
    - can_get_points > 0 时，states 中未出现的已支持任务视为尚未开始。
    """
    can_get = parse_optional_int(state.get("can_get_points"))
    if can_get is not None and can_get <= 0:
        return {}
    defaults = {"checkin": max(1, forum_count), "read": 3, "like": 5, "share": 1}
    seen: dict[str, int] = {}
    for mission in state.get("states") or []:
        if not isinstance(mission, dict):
            continue
        task = MISSION_KEYS.get(str(mission.get("mission_key"))) or MISSION_IDS.get(
            parse_optional_int(mission.get("mission_id"))
        )
        if not task:
            continue
        if parse_bool(mission.get("is_get_award", False)):
            seen[task] = 0
            continue
        target = parse_optional_int(mission.get("threshold"))
        if target is None:
            target = defaults[task]
        done = max(0, parse_optional_int(mission.get("happened_times")) or 0)
        seen[task] = max(seen.get(task, 0), max(0, target - done))

    remaining: dict[str, int] = {}
    for task in TASK_NAMES:
        if task in seen:
            if seen[task] > 0:
                remaining[task] = seen[task]
        elif can_get is not None and can_get > 0:
            remaining[task] = defaults[task]
    return remaining


class BbsTasks:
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
        self.bbs_config = config.get("bbs", {})
        self.device = config["device"]
        self.emit = emit
        self.verifier = Verifier(client, config, account, self.device, emit)

    def run(self) -> list[str]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        self._add(messages, "== 米游币社区任务 ==")
        self._add(messages, "正在获取米游币任务状态")
        try:
            state = self._task_state()
        except Exception as exc:
            self._add(messages, f"米游币任务状态请求异常: {exc}")
            state = {}
        if not state:
            self._add(messages, "任务状态获取失败，请检查 cookie/stoken")
            return messages
        can_get = int(state.get("can_get_points") or 0)
        received = int(state.get("already_received_points") or 0)
        total = int(state.get("total_points") or 0)
        smart = self.bbs_config.get("smart_mode", True)
        sign_forums = self._forums()
        possible_today = received + can_get
        self._add(messages, f"米游币今日进度：已获得 {received}，还可获得 {can_get}，预计总共可获得 {possible_today}")
        if smart:
            plan = pending_missions(state, len(sign_forums))
            skipped.extend(name for key, name in TASK_NAMES.items() if key not in plan)
            empty_hint = "今日米游币已达上限，无需执行任务" if can_get <= 0 else "没有待执行的已支持任务"
            if plan and not sign_forums:
                failed.append("未选择有效版块")
                self._add(messages, "未选择有效版块，请在米游币任务中选择版块")
                plan.clear()
        else:
            plan = {}
            task_flags = self._task_flags(state)
            if task_flags["sign"]:
                # 手动模式下，米游币任务完成后仍可单独签到星布谷地。
                sign_forums = [i for i in sign_forums if int(i) == c.PLANET_BBS_GID]
                task_flags["sign"] = not sign_forums
            for key, name in TASK_NAMES.items():
                flag = "sign" if key == "checkin" else key
                if not self.bbs_config.get(key, True):
                    skipped.append(f"{name}未开启")
                    self._add(messages, f"{name}未开启，跳过")
                elif task_flags[flag]:
                    skipped.append(f"{name}已完成")
                    self._add(messages, f"{name}已完成，跳过")
                else:
                    plan[key] = task_flags.get(f"{flag}_num", 1)
        if not plan and (smart or can_get == 0):
            if not smart:
                self._add(messages, f"今日任务已完成，今日已得 {received}，当前总计 {total}")
            elif not failed:
                self._add(messages, f"智能模式：{empty_hint}")
            self._add(messages, f"米游币任务汇总：成功 0，失败 {len(failed)}，跳过 {len(skipped)}，今日总共可获得 {possible_today}，实际已获得 {received}，本次新增 0")
            return messages
        if "checkin" in plan:
            if smart:
                self._add(messages, "智能模式本次执行任务：社区签到")
            result = self._community_sign(sign_forums, plan["checkin"]) if smart else self._community_sign(sign_forums)
            messages.extend(result["messages"])
            success.extend(result["success"])
            failed.extend(result["failed"])
            self._sleep()
            if smart and any(plan.get(key, 0) > 0 for key in ("read", "like", "share")):
                # 社区签到后复查一次进度：新规号打完卡 can_get_points 会直接归零，避免白跑看帖/点赞/分享
                try:
                    after_sign = self._task_state()
                except Exception:
                    after_sign = {}
                if after_sign:
                    state = after_sign
                    refreshed = pending_missions(state, len(sign_forums))
                    for key in ("read", "like", "share"):
                        if key in plan and key not in refreshed:
                            plan.pop(key, None)
                            skipped.append(TASK_NAMES[key])
                        elif key in refreshed:
                            plan[key] = refreshed[key]
                    if not any(plan.get(key, 0) > 0 for key in ("read", "like", "share")):
                        remaining_points = parse_optional_int(state.get("can_get_points"))
                        if remaining_points is not None and remaining_points <= 0:
                            self._add(messages, "智能模式：社区签到后今日米游币已达上限，跳过看帖/点赞/分享")
                        else:
                            self._add(messages, "智能模式：社区签到后无剩余看帖/点赞/分享任务，已跳过")
        interactions = {"read": self._read, "like": self._like, "share": self._share}
        post_count = max(plan.get(key, 0) for key in interactions)
        if post_count:
            self._add(messages, "正在获取帖子列表")
            try:
                posts = self._posts(post_count) if smart else self._posts()
            except Exception as exc:
                self._add(messages, f"帖子列表请求异常: {exc}")
                posts = []
            if posts:
                if smart:
                    summary = "、".join(
                        f"{TASK_NAMES[flag]} × {min(plan[flag], len(posts))}"
                        for flag in interactions
                        if plan.get(flag, 0) > 0
                    )
                    if summary:
                        self._add(messages, f"智能模式本次执行任务：{summary}")
                for flag, action in interactions.items():
                    limit = plan.get(flag, 0)
                    if limit:
                        if smart and limit > len(posts):
                            failed.append(f"{TASK_NAMES[flag]}可用帖子不足，缺 {limit - len(posts)} 篇")
                        result = action(posts[:limit])
                        messages.extend(result["messages"])
                        success.extend(result["success"])
                        failed.extend(result["failed"])
            else:
                failed.append("获取帖子列表失败")
                self._add(messages, "获取帖子列表失败，无法执行看帖/点赞/分享")
        try:
            state = self._task_state() or state
        except Exception as exc:
            self._add(messages, f"米游币最终进度请求异常，沿用此前数据: {exc}")
        final_received = int(state.get("already_received_points") or received)
        final_can_get = max(possible_today - final_received, 0)
        final_total = int(state.get("total_points") or total)
        gained = max(final_received - received, 0)
        final_possible = max(possible_today, final_received)
        self._add(
            messages,
            "社区任务结束："
            f"今日已得 {final_received}，"
            f"还能获得 {final_can_get}，"
            f"当前总计 {final_total}",
        )
        self._add(
            messages,
            f"米游币任务汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}，"
            f"今日总共可获得 {final_possible}，实际已获得 {final_received}，本次新增 {gained}",
        )
        if success:
            self._add(messages, f"米游币成功项：{'; '.join(success)}")
        if failed:
            self._add(messages, f"米游币失败项：{'; '.join(failed)}")
        return messages

    def _headers(self) -> dict[str, str]:
        return app_headers(self.account, self.device)

    def _web_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://webstatic.mihoyo.com",
            "User-Agent": devicelib.mobile_ua(self.device),
            "Referer": "https://webstatic.mihoyo.com",
            "Accept-Language": "zh-CN,en-US;q=0.8",
            "X-Requested-With": "com.mihoyo.hyperion",
            "Cookie": str(self.account.get("cookie") or ""),
        }

    def _task_state(self, retried: bool = False) -> dict[str, Any]:
        data = self.verifier.get(c.BBS_TASKS_URL, self._web_headers, "米游币任务状态", params={"point_sn": "myb"})
        if data.get("retcode") == -100 and not retried:
            if refresh_cookie_token(self.client, self.account, self.device):
                return self._task_state(retried=True)
        return data.get("data", {}) if data.get("retcode") == 0 else {}

    def _task_flags(self, state: dict[str, Any]) -> dict[str, Any]:
        flags = {"sign": False, "read": False, "read_num": 3, "like": False, "like_num": 5, "share": False}
        missions = state.get("states") or []
        mapping = {
            58: ("sign", None),
            59: ("read", "read_num"),
            60: ("like", "like_num"),
            61: ("share", None),
        }
        for mission in missions:
            task_id = mission.get("mission_id")
            if task_id not in mapping:
                continue
            flag, num_key = mapping[task_id]
            if mission.get("is_get_award"):
                flags[flag] = True
            elif num_key:
                flags[num_key] = max(int(flags[num_key]) - int(mission.get("happened_times") or 0), 0)
        return flags

    def _forums(self) -> list[int]:
        ids = (parse_optional_int(item) for item in self.bbs_config.get("forums", [5, 2]))
        return list(dict.fromkeys(i for i in ids if i is not None and i in c.BBS_FORUMS))

    def _community_sign(self, forum_ids: list[int], remaining: int | None = None) -> dict[str, list[str]]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        headers = self._headers()
        for forum_id in forum_ids:
            forum = c.BBS_FORUMS.get(int(forum_id))
            if not forum:
                continue
            try:
                self._add(messages, f"正在进行{forum['name']}社区签到")
                body = json.dumps({"gids": forum["id"]}, separators=(",", ":"))
                data = self.verifier.send(
                    lambda extra: self._community_sign_once(headers, body, extra),
                    "社区签到",
                    lambda message: self._add(messages, message),
                )
                if data.get("retcode") == 0:
                    self._add(messages, f"{forum['name']} 社区签到成功")
                    success.append(f"{forum['name']}社区签到")
                    if remaining is not None:
                        remaining -= 1
                elif data.get("retcode") == 1008:
                    self._add(messages, f"{forum['name']} 社区签到成功（今日已签到）")
                    success.append(f"{forum['name']}社区签到")
                elif data.get("retcode") == CAPTCHA_RETCODE:
                    self._add(messages, self._captcha_failure(f"{forum['name']} 社区签到"))
                    failed.append(f"{forum['name']}社区签到触发验证码")
                else:
                    reason = str(data.get("message") or "未知错误")
                    self._add(messages, f"{forum['name']} 社区签到失败: {reason}")
                    failed.append(f"{forum['name']}社区签到 {reason}")
            except Exception as exc:
                # 单个条目的网络异常只记为失败，不能连累后面的条目和任务
                reason = f"请求异常: {exc}"
                self._add(messages, f"{forum['name']} 社区签到失败: {reason}")
                failed.append(f"{forum['name']}社区签到 {reason}")
            if remaining == 0:
                break
            self._sleep()
        return {"messages": messages, "success": success, "failed": failed}

    def _posts(self, required: int | None = None) -> list[tuple[str, str, str]]:
        forums = self._forums()
        limit = required if required is not None else int(self.bbs_config.get("post_limit") or 5)
        posts = {}
        for forum_id in forums if required is not None else forums[:1]:
            try:
                batch = self._forum_posts(c.BBS_FORUMS[forum_id])
            except Exception:
                if len(forums) == 1 or required is None:
                    raise
                continue
            for post in batch:
                posts.setdefault(post[0], post)
            if len(posts) >= limit:
                break
        return list(posts.values())[:limit]

    def _forum_posts(self, forum: dict[str, str]) -> list[tuple[str, str, str]]:
        gids = forum["id"]
        data = self.verifier.get(
            c.BBS_POST_LIST_URL,
            self._headers,
            "获取帖子列表",
            params={
                "forum_id": forum["forum_id"],
                "is_good": "false",
                "is_hot": "false",
                "page_size": 20,
                "sort_type": 1,
            },
        )
        raw_posts = data.get("data", {}).get("list", []) if data.get("retcode") == 0 else []
        posts: list[tuple[str, str, str]] = []
        for item in raw_posts:
            post = item.get("post", {})
            post_id = str(post.get("post_id") or "")
            title = str(post.get("subject") or post_id)
            if post_id:
                posts.append((post_id, title, gids))
        random.shuffle(posts)
        return posts

    def _read(self, posts: list[tuple[str, str, str]]) -> dict[str, list[str]]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        for post_id, title, _gids in posts:
            try:
                self._add(messages, f"正在浏览: {title}")
                data = self.verifier.get(
                    c.BBS_DETAIL_URL, self._headers, "看帖", lambda m: self._add(messages, m), params={"post_id": post_id}
                )
                if data.get("message") == "OK":
                    self._add(messages, f"阅读成功: {title}")
                    success.append(f"看帖 {title}")
                else:
                    reason = str(data.get("message") or "未知错误")
                    self._add(messages, f"阅读失败: {title} ({reason})")
                    failed.append(f"看帖 {title} {reason}")
            except Exception as exc:
                # 单个条目的网络异常只记为失败，不能连累后面的条目和任务
                reason = f"请求异常: {exc}"
                self._add(messages, f"阅读失败: {title} ({reason})")
                failed.append(f"看帖 {title} {reason}")
            self._sleep()
        return {"messages": messages, "success": success, "failed": failed}

    def _like(self, posts: list[tuple[str, str, str]]) -> dict[str, list[str]]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        for post_id, title, gids in posts:
            try:
                self._add(messages, f"正在点赞: {title}")
                data = self._upvote(post_id, gids, False, lambda m: self._add(messages, m))
                if data.get("message") == "OK":
                    self._add(messages, f"点赞成功: {title}")
                    success.append(f"点赞 {title}")
                    if self.bbs_config.get("cancel_like", True):
                        self._sleep()
                        self._add(messages, f"正在取消点赞: {title}")
                        self._upvote(post_id, gids, True, lambda m: self._add(messages, m))
                elif data.get("retcode") == CAPTCHA_RETCODE:
                    self._add(messages, self._captcha_failure(f"点赞 {title}"))
                    failed.append(f"点赞 {title} 触发验证码")
                else:
                    reason = str(data.get("message") or "未知错误")
                    self._add(messages, f"点赞失败: {title} ({reason})")
                    failed.append(f"点赞 {title} {reason}")
            except Exception as exc:
                # 单个条目的网络异常只记为失败，不能连累后面的条目和任务
                reason = f"请求异常: {exc}"
                if f"点赞 {title}" in success:
                    # 点赞已经成功，只是取消点赞时网络异常，不影响米游币
                    self._add(messages, f"取消点赞异常: {title} ({reason})")
                else:
                    self._add(messages, f"点赞失败: {title} ({reason})")
                    failed.append(f"点赞 {title} {reason}")
            self._sleep()
        return {"messages": messages, "success": success, "failed": failed}

    def _share(self, posts: list[tuple[str, str, str]]) -> dict[str, list[str]]:
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        for post_id, title, _gids in posts:
            try:
                self._add(messages, f"正在分享: {title}")
                data = self.verifier.get(
                    c.BBS_SHARE_URL,
                    self._headers,
                    "分享",
                    lambda m: self._add(messages, m),
                    params={"entity_id": post_id, "entity_type": 1},
                )
                if data.get("message") == "OK":
                    self._add(messages, f"分享成功: {title}")
                    success.append(f"分享 {title}")
                else:
                    reason = str(data.get("message") or "未知错误")
                    self._add(messages, f"分享失败: {title} ({reason})")
                    failed.append(f"分享 {title} {reason}")
            except Exception as exc:
                # 单个条目的网络异常只记为失败，不能连累后面的条目和任务
                reason = f"请求异常: {exc}"
                self._add(messages, f"分享失败: {title} ({reason})")
                failed.append(f"分享 {title} {reason}")
            self._sleep()
        return {"messages": messages, "success": success, "failed": failed}

    def _add(self, messages: list[str], message: str) -> None:
        messages.append(message)
        if self.emit:
            self.emit(message)

    def _community_sign_once(self, base_headers: dict[str, str], body: str, extra: dict[str, str]) -> dict[str, Any]:
        headers = {**base_headers, **extra, "DS": crypto.ds_x6(body=body)}
        return self.client.post_json(c.BBS_SIGN_URL, content=body, headers=headers)

    def _upvote(self, post_id: str, gids: str, cancel: bool, log: Callable[[str], None]) -> dict[str, Any]:
        return self.verifier.post(
            c.BBS_LIKE_URL,
            self._headers,
            "取消点赞" if cancel else "点赞",
            log,
            json={"post_id": post_id, "is_cancel": cancel, "gids": gids},
        )

    def _captcha_failure(self, scene: str) -> str:
        if not captcha.is_enabled(self.config):
            return f"{scene} 触发验证码，未开启验证码识别，已跳过"
        return f"{scene} 触发验证码，识别 {captcha_max_retries(self.config)} 次仍未通过"

    def _sleep(self) -> None:
        span = self.bbs_config.get("delay_seconds", [1, 3])
        try:
            low, high = int(span[0]), int(span[1])
        except (TypeError, ValueError, IndexError):
            low, high = 1, 3
        time.sleep(random.uniform(max(low, 0), max(high, low)))


def parse_optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
