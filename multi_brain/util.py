"""统一工具：日志红线脱敏（P1-7，ChatGPT 审计）。

外部脑原始回复 / 异常里可能夹带 cookie、authorization、api key、token、cf_clearance 等敏感串。
所有写进 runs.jsonl / 打印的 error / answer 都必须先过 `redact()`，避免凭证泄露到日志。
规则：匹配「键=值」形态，值长度 ≥4 即打码；键名命中敏感词表。
"""
from __future__ import annotations

import re

# 敏感键名（不区分大小写）。cf_clearance 单独列出——它本质是绕过 CF 的凭证。
# 注意：authorization 不走这里（其形态是 "Authorization: Bearer <token>"），
# 由下方 Bearer 分支专门处理，避免只打码 "Bearer" 而漏掉后面的 token。
_SENSITIVE_KEYS = (
    "cookie", "session", "sessionid", "api_key", "api-key", "apikey", "token",
    "accesstoken", "access_token", "refresh_token", "password", "passwd",
    "secret", "proxy_pass", "proxypassword", "cf_clearance", "sessionkey",
    "session_key", "private_key",
)

_PATTERN = re.compile(
    r"""(?ix)
    (?P<kv>\b(?P<key>""" + "|".join(re.escape(k) for k in _SENSITIVE_KEYS) + r""")\b
        \s*[:=]\s*["']?(?P<val>[^\s"']{4,}))
    |
    (?P<b>Bearer\s+(?P<btok>[A-Za-z0-9._-]{6,}))
    """
)


def redact(text: str) -> str:
    """把文本里的敏感键值对 / Bearer token 打码；非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text

    def _rep(m: re.Match) -> str:
        if m.group("kv"):
            return f"{m.group('key')}=<redacted>"
        return "Bearer <redacted>"

    return _PATTERN.sub(_rep, text)


def redact_dict(d: dict, *keys: str) -> dict:
    """对 dict 里指定字段做脱敏（返回新 dict，不原地改）。"""
    out = dict(d)
    for k in keys:
        if k in out and isinstance(out[k], str):
            out[k] = redact(out[k])
    return out
