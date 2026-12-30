# -*- coding: utf-8 -*-
"""HTTP 客户端封装。"""

from __future__ import annotations

import time
from typing import Any

import httpx

# 不要给 httpx.Client 传自定义 transport：那样会忽略 HTTP_PROXY 等环境变量里的代理。
# 连接失败时请求还没发出，任何方法都能安全重试；首次立即重试，避免耽误定点兑换。
CONNECT_RETRY_DELAYS = (0, 0.5, 1)
READ_RETRIES = 2
RETRY_BACKOFF_SECONDS = 1.5

CONNECT_RETRYABLE_ERRORS = (httpx.ConnectTimeout, httpx.ConnectError)
READ_RETRYABLE_ERRORS = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError)


class ApiError(RuntimeError):
    """接口或网络错误。"""


class ApiClient:
    def __init__(self, timeout: float = 30.0) -> None:
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
        )

    def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("GET", url, **kwargs)

    def post_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("POST", url, **kwargs)

    def get_json_with_headers(self, url: str, **kwargs: Any) -> tuple[dict[str, Any], httpx.Headers]:
        return self._request_json_with_headers("GET", url, **kwargs)

    def get_json_any_status(self, url: str, **kwargs: Any) -> tuple[dict[str, Any], httpx.Headers]:
        """GET 并解析 JSON，HTTP 4xx/5xx 不抛错，供错误信息写在响应体里的接口使用。"""
        return self._request_json_with_headers("GET", url, check_status=False, **kwargs)

    def post_json_with_headers(self, url: str, **kwargs: Any) -> tuple[dict[str, Any], httpx.Headers]:
        return self._request_json_with_headers("POST", url, **kwargs)

    def _request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        data, _headers = self._request_json_with_headers(method, url, **kwargs)
        return data

    def _request_json_with_headers(
        self, method: str, url: str, check_status: bool = True, retries: int | None = None, **kwargs: Any
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """retries 是读超时等错误的额外重试次数，缺省时只有 GET 重试，POST 不重试；连接失败不受它限制。

        POST 读超时时服务端可能已经处理了请求，重发会造成重复提交；调用方也可以显式传
        retries=0 关闭重试（如验证码识别：重试会白等数倍时间，还可能消耗掉同一个 challenge）。
        """
        if retries is None:
            retries = READ_RETRIES if method == "GET" else 0
        try:
            response = self._send(method, url, retries, **kwargs)
            if check_status:
                response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise ApiError(f"网络请求失败: {url} ({exc})") from exc
        except ValueError as exc:
            raise ApiError(f"接口返回不是 JSON: {url}") from exc
        if not isinstance(data, dict):
            raise ApiError(f"接口返回格式异常: {url}")
        return data, response.headers

    def _send(self, method: str, url: str, retries: int, **kwargs: Any) -> httpx.Response:
        connect_attempt = 0
        read_attempt = 0

        while True:
            try:
                return self._client.request(method, url, **kwargs)

            except CONNECT_RETRYABLE_ERRORS:
                if connect_attempt >= len(CONNECT_RETRY_DELAYS):
                    raise
                time.sleep(CONNECT_RETRY_DELAYS[connect_attempt])
                connect_attempt += 1

            except READ_RETRYABLE_ERRORS:
                if read_attempt >= retries:
                    raise
                read_attempt += 1
                time.sleep(RETRY_BACKOFF_SECONDS * read_attempt)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ApiClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
