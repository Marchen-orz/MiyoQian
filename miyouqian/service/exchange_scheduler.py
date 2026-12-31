# -*- coding: utf-8 -*-
"""商品兑换计划调度器。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import httpx

from .. import constants as c

LogFn = Callable[[str], None]
RunPlanFn = Callable[[str], None]

PRECISE_WAIT_SECONDS = 180
CHECK_INTERVAL_SECONDS = 0.1
# 开抢前自动预检登录态与预热 cookie_token 的提前量（12 小时前巡检一次，1 小时前预热一次）
PRECHECK_LEAD_SECONDS = (12 * 3600, 3600)
# 距离开抢不足该秒数时不再执行预检，避免拖慢开抢首枪
PRECHECK_MIN_REMAINING_SECONDS = 30

# 线程所处的阶段，界面用来解释「为什么还没动静」
PHASE_WAITING = "waiting"
PHASE_CALIBRATING = "calibrating"
PHASE_PRECISE = "precise"


class ExchangeScheduler:
    """计划一律用 id 标识：下标会随删除、排序变化，正在执行的计划不能因此串号。"""

    def __init__(
        self,
        config: dict[str, Any],
        run_plan_fn: RunPlanFn,
        log_fn: LogFn,
        precheck_fn: RunPlanFn | None = None,
    ) -> None:
        self.config = config
        self.run_plan_fn = run_plan_fn
        self.log = log_fn
        self.precheck_fn = precheck_fn
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._workers: dict[str, PlanWorker] = {}
        self._running_plans: set[str] = set()
        self._progress: dict[str, dict[str, Any]] = {}
        self._last_error = ""

    def start(self) -> None:
        self._stop.clear()
        self._rebuild_workers()

    def stop(self) -> None:
        self._stop.set()
        self._stop_workers()

    def reload(self, config: dict[str, Any]) -> None:
        self.config = config
        if not self._stop.is_set():
            self._rebuild_workers()

    def status(self) -> dict[str, Any]:
        with self._lock:
            running_plans = sorted(self._running_plans)
            running_progress = {plan_id: dict(v) for plan_id, v in self._progress.items()}
            last_error = self._last_error
            workers = list(self._workers.values())
        next_plan = self._next_plan()
        return {
            "enabled": bool(self._shop_config().get("enable", False)),
            "running_plans": running_plans,
            "running_count": len(running_plans),
            "running_progress": running_progress,
            "worker_count": len(workers),
            "phases": {worker.plan_id: worker.phase for worker in workers},
            "next_run": format_ts(next_plan[1]) if next_plan else "",
            "next_run_ts": next_plan[1] if next_plan else 0,
            "next_plan": next_plan[0] if next_plan else None,
            "next_goods_name": next_plan[2] if next_plan else "",
            "last_error": last_error,
            # 浏览器和服务器可能不在同一台机器上，页面按这个时间判断「还没到点 / 已错过」
            "now": time.time(),
        }

    def begin(self, plan_id: str, goods_name: str = "") -> bool:
        """登记一次兑换开始。该计划已经在兑换时返回 False，
        避免定时触发和手动执行（或连点两次）同时下单。"""
        with self._lock:
            if plan_id in self._running_plans:
                return False
            self._running_plans.add(plan_id)
            self._progress[plan_id] = self._initial_progress(plan_id, goods_name)
            return True

    def end(self, plan_id: str) -> None:
        """登记兑换结束，同时清掉实时进度，使前端回落到最终结果展示。"""
        with self._lock:
            self._running_plans.discard(plan_id)
            self._progress.pop(plan_id, None)

    def update_progress(self, plan_id: str, *, attempt: int | None = None, message: str | None = None) -> None:
        """更新某条兑换计划的实时进度（并发安全，供 Web 层在重试过程中回调）。"""
        with self._lock:
            entry = self._progress.get(plan_id)
            if entry is None:
                # 已经 end 的计划不再复活进度，否则界面会一直显示「兑换中」
                return
            if attempt is not None:
                entry["attempt"] = attempt
            if message is not None:
                entry["message"] = message

    def _initial_progress(self, plan_id: str, goods_name: str = "") -> dict[str, Any]:
        if not goods_name:
            plan = self._find_plan(plan_id)
            goods_name = str((plan or {}).get("goods_name") or (plan or {}).get("goods_id") or "兑换计划")
        return {
            "goods_name": goods_name,
            "attempt": 0,
            "message": "准备兑换",
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }

    def _find_plan(self, plan_id: str) -> dict[str, Any] | None:
        for plan in self._shop_config().get("plans") or []:
            if isinstance(plan, dict) and plan.get("id") == plan_id:
                return plan
        return None

    def _rebuild_workers(self) -> None:
        if self._stop.is_set():
            return
        shop = self._shop_config()
        desired: dict[str, tuple[int, dict, int]] = {}
        if shop.get("enable", False):
            now = time.time()
            for index, plan in enumerate(shop.get("plans") or []):
                if not isinstance(plan, dict) or not plan.get("id"):
                    continue
                exchange_at = parse_ts(plan.get("exchange_at"))
                if not plan.get("enable", True) or not plan.get("auto", True) or exchange_at <= 0:
                    continue
                attempt_key = self._attempt_key(plan, exchange_at)
                if str(plan.get("last_attempt_key") or "") == attempt_key:
                    continue
                if exchange_at <= now:
                    continue
                worker_key = self._worker_key(plan, exchange_at)
                desired[worker_key] = (index, plan, exchange_at)

        with self._lock:
            current_keys = set(self._workers.keys())
            desired_keys = set(desired.keys())
            to_remove = current_keys - desired_keys
            to_add = desired_keys - current_keys

            removed_workers = [self._workers.pop(k) for k in to_remove]
            new_workers: dict[str, PlanWorker] = {}
            for key in current_keys & desired_keys:
                index, plan, _ = desired[key]
                self._workers[key].update(index, plan)
            for key in to_add:
                index, plan, exchange_at = desired[key]
                worker = PlanWorker(
                    index,
                    plan,
                    exchange_at,
                    key,
                    self._run_worker_plan,
                    self.log,
                    precheck_fn=self._run_worker_precheck if self.precheck_fn is not None else None,
                )
                self._workers[key] = worker
                new_workers[key] = worker


        current_thread = threading.current_thread()
        for worker in removed_workers:
            worker.stop()
        for worker in removed_workers:
            if worker.is_current_thread(current_thread):
                continue
            worker.join(timeout=1)

        for worker in new_workers.values():
            worker.start()
        if new_workers:
            self.log(f"已启动 {len(new_workers)} 个商品兑换计划线程")

    def _stop_workers(self) -> None:
        """方法现仅用于整体 stop()"""
        with self._lock:
            workers = list(self._workers.values())
            self._workers = {}
        current_thread = threading.current_thread()
        for worker in workers:
            worker.stop()
        for worker in workers:
            if worker.is_current_thread(current_thread):
                continue
            worker.join(timeout=1)

    def _run_worker_precheck(self, plan_id: str) -> None:
        if self.precheck_fn is None:
            return
        try:
            self.precheck_fn(plan_id)
        except Exception as exc:
            self.log(f"商品兑换计划 {plan_id} 开抢前预检异常: {exc}")

    def _run_worker_plan(self, plan_id: str) -> None:
        # begin / end 由 run_plan_fn 自己负责：它要在写完结果、发推送之前就结束进度
        try:
            self.run_plan_fn(plan_id)
            with self._lock:
                self._last_error = ""
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            self.log(f"商品兑换计划 {plan_id} 执行失败: {exc}")

    def _next_plan(self) -> tuple[str, int, str] | None:
        """最近一个会自动触发的计划：(计划 id, 兑换时间, 商品名)。"""
        shop = self._shop_config()
        if not shop.get("enable", False):
            return None
        now = int(time.time())
        candidates: list[tuple[str, int, str]] = []
        for plan in shop.get("plans") or []:
            if not isinstance(plan, dict) or not plan.get("id"):
                continue
            exchange_at = parse_ts(plan.get("exchange_at"))
            if not plan.get("enable", True) or not plan.get("auto", True) or exchange_at <= now:
                continue
            attempt_key = self._attempt_key(plan, exchange_at)
            if str(plan.get("last_attempt_key") or "") == attempt_key:
                continue
            goods_name = str(plan.get("goods_name") or plan.get("goods_id") or "")
            candidates.append((str(plan["id"]), exchange_at, goods_name))
        return min(candidates, key=lambda item: item[1]) if candidates else None

    def _shop_config(self) -> dict[str, Any]:
        shop = self.config.get("shop_exchange", {})
        return shop if isinstance(shop, dict) else {}

    def _attempt_key(self, plan: dict[str, Any], exchange_at: int) -> str:
        return f"{plan.get('goods_id', '')}:{exchange_at}"

    def _worker_key(self, plan: dict[str, Any], exchange_at: int) -> str:
        """计划线程的唯一键：计划 id 加兑换时间。改了时间就换线程；
        只换账号、地址时线程保留，执行时按 id 取最新的计划。"""
        return f"{plan.get('id', '')}:{exchange_at}"


class PlanWorker:
    def __init__(
        self,
        index: int,
        plan: dict[str, Any],
        exchange_at: int,
        attempt_key: str,
        run_fn: RunPlanFn,
        log_fn: LogFn,
        precheck_fn: RunPlanFn | None = None,
    ) -> None:
        self.index = index  # 只用于日志里的序号，执行靠 plan_id
        self.plan = plan
        self.plan_id = str(plan.get("id") or "")
        self.exchange_at = exchange_at
        self.attempt_key = attempt_key
        self.run_fn = run_fn
        self.log = log_fn
        self.precheck_fn = precheck_fn
        self.phase = PHASE_WAITING
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"miyouqian-exchange-plan-{self.plan_id or index + 1}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def update(self, index: int, plan: dict[str, Any]) -> None:
        """同步配置重排后的计划索引与最新快照。"""
        self.index = index
        self.plan = plan

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def is_current_thread(self, thread: threading.Thread) -> bool:
        return self._thread is thread

    def _loop(self) -> None:
        goods_name = self.plan.get("goods_name") or self.plan.get("goods_id") or f"计划 {self.index + 1}"
        target_text = format_ts(self.exchange_at)
        self.phase = PHASE_CALIBRATING
        time_offset = sync_server_time_offset(self.log)
        now = lambda: time.time() + time_offset
        prewarm_at = max(self.exchange_at - PRECISE_WAIT_SECONDS, 0)
        self.log(f"商品兑换计划线程已创建: {goods_name}，目标时间 {target_text}")
        self.phase = PHASE_WAITING
        if self.precheck_fn is not None:
            checkpoints = sorted(
                {self.exchange_at - lead for lead in PRECHECK_LEAD_SECONDS if lead > PRECISE_WAIT_SECONDS}
            )
            for idx, checkpoint in enumerate(checkpoints):
                is_last = idx == len(checkpoints) - 1
                current = now()
                if checkpoint > current:
                    if not wait_until(checkpoint, self._stop, now):
                        return
                elif not is_last:
                    # 错过较早的巡检点（如 12 小时前）不再补跑，留给临近开抢前的预热点执行
                    continue
                if self._stop.is_set():
                    return
                if self.exchange_at - now() > PRECHECK_MIN_REMAINING_SECONDS:
                    self.precheck_fn(self.plan_id)
        if not wait_until(prewarm_at, self._stop, now):
            return
        self.phase = PHASE_CALIBRATING
        time_offset = sync_server_time_offset(self.log)
        now = lambda: time.time() + time_offset
        self.phase = PHASE_PRECISE
        self.log(f"商品兑换计划进入精确等待: {goods_name}，校准目标时间 {target_text}")
        while not self._stop.is_set():
            if now() >= self.exchange_at:
                self.log(f"商品兑换计划到点触发: {goods_name}")
                self.run_fn(self.plan_id)
                return
            self._stop.wait(CHECK_INTERVAL_SECONDS)


def wait_until(target_ts: int, stop_event: threading.Event, now_fn: Callable[[], float] = time.time) -> bool:
    while not stop_event.is_set():
        delay = target_ts - now_fn()
        if delay <= 0:
            return True
        stop_event.wait(min(delay, 30))
    return False


def sync_server_time_offset(log: LogFn) -> float:
    try:
        before = time.time()
        response = httpx.get(
            c.MALL_GOODS_LIST_URL,
            params={"app_id": 1, "point_sn": "myb", "page_size": 1, "page": 1},
            headers={
                "User-Agent": c.DEFAULT_MOBILE_UA,
                "x-rpc-client_type": "5",
                "Referer": "https://user.mihoyo.com/",
            },
            timeout=10,
        )
        after = time.time()
        response.raise_for_status()
        date_header = response.headers.get("Date")
        if not date_header:
            log("服务器时间校准失败: 响应缺少 Date 头，使用本地时间")
            return 0.0
        server_time = parsedate_to_datetime(date_header).timestamp()
        local_midpoint = (before + after) / 2
        offset = server_time - local_midpoint
        log(f"服务器时间校准完成: 偏移 {offset:+.3f}s，RTT {after - before:.3f}s")
        return offset
    except Exception as exc:
        log(f"服务器时间校准失败: {exc}，使用本地时间")
        return 0.0


def parse_ts(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def format_ts(value: int) -> str:
    return datetime.fromtimestamp(value).isoformat(timespec="seconds") if value else ""
