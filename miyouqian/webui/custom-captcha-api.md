# 自定义打码接口规范

「自定义接口」渠道会按本规范调用你提供的打码服务。只要按下面的格式接收请求、返回结果即可，服务内部如何识别、是否限流或排队等，均不作要求。

同一个接口地址需要同时支持极验三代（v3）和四代（v4 / GT4）。客户端会根据米游社返回的验证码自动判断版本，并通过 `version` 参数告诉服务端。

## 1. 请求

```http
GET {接口地址}?version=3&gt=<gt>&challenge=<challenge> HTTP/1.1
X-API-Key: <API Key>
```

```http
GET {接口地址}?version=4&captcha_id=<captcha_id>&risk_type=<risk_type>&user_info=<user_info> HTTP/1.1
X-API-Key: <API Key>
```

| 参数 | 版本 | 说明 |
|---|---|---|
| `version` | 全部 | `3` 或 `4`。旧版客户端不会发送该参数，缺省时请按 `3` 处理 |
| `gt` | v3 | 极验 `gt`，客户端原样传入 |
| `challenge` | v3 | 极验 `challenge`，客户端原样传入，用过一次即作废 |
| `captcha_id` | v4 | 极验 `captcha_id`，即 `gcaptcha4.geetest.com/load` 请求中的同名参数 |
| `risk_type` | v4 | 选填。米游社指定的验证形式（可能是纯类型名如 `slide`、`icon`，也可能是带签名的串如 `icon\|<ts>\|<nonce>\|<hmac>`），没有时不发送；服务端 `load` 时必须原样带上，不要截断或校验枚举值 |
| `user_info` | v4 | 选填。部分场景（如通行证登录 AIGIS）会传 JSON 字符串（如 `{"session_id":"..."}`），没有时不发送；服务端 `load` 时应原样作为 `user_info` 参数带上 |

| 项 | 说明 |
|---|---|
| 接口地址 | 用户在客户端中填写的完整地址，路径不限，客户端不会自动追加路径 |
| `X-API-Key` | 选填。用户在客户端中填写了 API Key 才会发送该请求头，留空则不发送；是否校验由服务端决定 |

客户端默认等待响应 120 秒，超时视为失败。

## 2. 响应

响应体为 JSON，成功与失败使用同一结构，只有 `data` 的内容随版本不同。

v3：

```json
{
  "code": 0,
  "message": "ok",
  "request_id": "8c7519cd63bc7346",
  "data": {
    "challenge": "5c1b6973e6a0d0d8291fbc5cb54f15d2",
    "validate": "e89d1b017f8d689efb36e890c23ea5bd"
  }
}
```

v4：

```json
{
  "code": 0,
  "message": "ok",
  "request_id": "8c7519cd63bc7346",
  "data": {
    "captcha_id": "e392e1d7fd421dc63325744d5a2b9c73",
    "lot_number": "e6c3bed2854f41f880662c48afff5dcb",
    "captcha_output": "fN36ufW6cQN4SQ-JRDQC70nSq9UcQBg==",
    "pass_token": "fad5eb52fc83bf7617402fcccfb211a21e0aa1d1044",
    "gen_time": "1693924478"
  }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `code` | 是 | 整数，`0` 表示成功，非 `0` 表示失败。客户端仅以此判断成败 |
| `message` | 否 | 描述信息，失败时会写入日志 |
| `request_id` | 否 | 请求标识，返回时会一并写入日志，便于排查 |
| `data.validate` | v3 成功时必填 | 极验 `validate`，必须非空 |
| `data.challenge` | 否 | v3 提交时使用的 `challenge`；缺省时使用请求中的 `challenge` |
| `data.lot_number` | v4 成功时必填 | 极验 `getValidate()` 返回的同名字段，必须非空 |
| `data.captcha_output` | v4 成功时必填 | 同上，原样返回，不要做 URL 编码 |
| `data.pass_token` | v4 成功时必填 | 同上 |
| `data.gen_time` | v4 成功时必填 | 同上，字符串或整数均可 |
| `data.captcha_id` | 否 | v4 缺省时使用请求中的 `captcha_id` |

- 失败时 `data` 可为 `null`。
- 其他多余字段会被忽略。
- 客户端只读取响应体，不依赖 HTTP 状态码，但响应体必须是 JSON。建议失败时返回对应的 4xx / 5xx。
- 不支持某个版本时，请返回非 `0` 的 `code` 并在 `message` 中说明，例如 `{"code": 40002, "message": "unsupported version 4"}`。

失败示例：

```json
{ "code": 40101, "message": "invalid api key", "request_id": "034e6f585a0af740", "data": null }
```

## 3. 失败时的客户端行为

`code` 的取值由服务端自定，客户端只对下表中的值做特殊处理，其余非 `0` 的值一律视为失败，不重试：

| `code` | 含义（建议） | 客户端行为 |
|---|---|---|
| `42901` | 请求过于频繁 | 按响应头 `Retry-After`（秒，缺省 5）等待后重试；超过 60 秒则不再等待，直接失败 |
| `50301` | 服务繁忙 | 同上 |
| `50302` | 排队超时 | 同上 |

- 只有上表三个值会用同样的参数重发，单次识别最多请求 3 次。极验的 `challenge` 用过一次就作废，所以识别失败、上游异常（含 `50001` / `50000`）都不会原样重发，客户端会重新获取新的验证码后再次调用。v4 遵循同样的规则。
- 无法识别时请直接返回非 `0` 的 `code`，无需服务端处理重试。如果服务端还没开始识别就拒绝了请求（限流、排队），才应该使用上表的值让客户端等待后重试。
