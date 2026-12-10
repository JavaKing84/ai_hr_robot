"""配置台登录：网址口令进、签名 cookie 留。

为什么不是「每个链接都带 token」：配置台有多个页面和表单，纯网址口令方案要
给每个 ``<a>`` 和 ``<form action>`` 都拼上 ``?token=``，漏一处就掉登录，而且
口令会一直留在地址栏、浏览器历史和截图里。折中做法是：**第一次用网址口令
进来，校验通过后种一个 24 小时的签名 cookie**，之后正常浏览。

不引入 ``itsdangerous`` / ``passlib``：

- 签名用标准库 ``hmac``，cookie 值形如 ``<过期时间戳>.<签名>``；
- 签名密钥由口令派生，**改口令 = 所有已登录浏览器立刻失效**，不用做「踢人」功能；
- 口令比对用 ``secrets.compare_digest``，避免按字符比较的时序差。

刻意不做的三件事：多账号、找回密码、角色权限。这套系统的配置台只有一两个人用，
和「路由器管理后台」是同一种体验，加账号体系只会让人多记一个密码。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from config.settings import Settings

#: cookie 名。带前缀避免和别的本地服务撞名。
COOKIE_NAME = "hr_admin"

#: 登录有效期（秒）。24 小时：早上装完，第二天再来一次。
SESSION_SECONDS = 24 * 3600

#: 连续失败多少次后锁定。
MAX_FAILS = 5
LOCK_SECONDS = 10 * 60

#: 进程内失败计数：``{ip: (次数, 首次失败时间)}``。
#: 单进程够用；重启清零不是问题（重启本身就要几分钟，暴力尝试的收益远低于成本）。
_FAILS: dict[str, tuple[int, float]] = {}


# --------------------------------------------------------------------------- #
# 口令
# --------------------------------------------------------------------------- #
def password_candidates(settings: Settings) -> list[str]:
    """参与比对的口令。``ADMIN_PASSWORD`` 优先，其次兼容运维令牌 ``API_TOKEN``。"""
    out: list[str] = []
    for value in (settings.admin_password, settings.api_token):
        v = (value or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def is_configured(settings: Settings) -> bool:
    """配置台是否可用。**一个口令都没配 = 拒绝打开**，绝不「留空就放行」。"""
    return bool(password_candidates(settings))


def entry_token(settings: Settings) -> str:
    """首次进入用的网址口令。``ADMIN_ENTRY_TOKEN`` 留空则等于登录口令。"""
    explicit = (settings.admin_entry_token or "").strip()
    if explicit:
        return explicit
    candidates = password_candidates(settings)
    return candidates[0] if candidates else ""


def check_password(settings: Settings, given: str) -> bool:
    value = (given or "").strip()
    if not value:
        return False
    ok = False
    for candidate in password_candidates(settings):
        # compare_digest 要等长：先比长度再比内容，两种写法都调用它
        if secrets.compare_digest(value, candidate):
            ok = True
    return ok


# --------------------------------------------------------------------------- #
# 签名 cookie
# --------------------------------------------------------------------------- #
def _secret(settings: Settings) -> bytes:
    seed = "|".join(password_candidates(settings))
    if not seed:
        return b""
    return hashlib.sha256(f"hr-admin::{seed}".encode("utf-8")).digest()


def _sign(settings: Settings, payload: str) -> str:
    key = _secret(settings)
    if not key:
        return ""
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_cookie(settings: Settings) -> str:
    expires = int(time.time()) + SESSION_SECONDS
    payload = str(expires)
    return f"{payload}.{_sign(settings, payload)}"


def verify_cookie(settings: Settings, raw: str | None) -> bool:
    if not raw or "." not in raw:
        return False
    payload, _, signature = raw.partition(".")
    if not payload.isdigit() or not signature:
        return False
    if int(payload) < int(time.time()):
        return False
    expected = _sign(settings, payload)
    if not expected:
        return False
    return secrets.compare_digest(signature, expected)


# --------------------------------------------------------------------------- #
# 失败限流
# --------------------------------------------------------------------------- #
def is_locked(client_ip: str) -> int:
    """还在锁定期就返回剩余秒数，否则 0。"""
    count, first_ts = _FAILS.get(client_ip, (0, 0.0))
    if count < MAX_FAILS:
        return 0
    remain = int(LOCK_SECONDS - (time.time() - first_ts))
    if remain <= 0:
        _FAILS.pop(client_ip, None)
        return 0
    return remain


def note_failure(client_ip: str) -> int:
    """记一次失败；返回剩余锁定秒数（0 = 还没锁）。"""
    count, first_ts = _FAILS.get(client_ip, (0, 0.0))
    now = time.time()
    if count == 0 or now - first_ts > LOCK_SECONDS:
        count, first_ts = 1, now
    else:
        count += 1
    _FAILS[client_ip] = (count, first_ts)
    if count >= MAX_FAILS:
        return max(1, int(LOCK_SECONDS - (now - first_ts)))
    return 0


def clear_failures(client_ip: str) -> None:
    _FAILS.pop(client_ip, None)


__all__ = [
    "COOKIE_NAME",
    "LOCK_SECONDS",
    "MAX_FAILS",
    "SESSION_SECONDS",
    "check_password",
    "clear_failures",
    "entry_token",
    "is_configured",
    "is_locked",
    "issue_cookie",
    "note_failure",
    "password_candidates",
    "verify_cookie",
]
