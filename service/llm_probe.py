"""保存模型配置后自动探测一次「真能调通吗」。

为什么需要：规格明确不做「测试连接」按钮，但**没有替代手段时，Key 填错要等到
早上 9 点那轮任务全部失败才会被发现**。这里在保存后异步发一次最小请求
（``max_tokens=1``，5 秒超时），结果写进 ``runtime_state``，状态带上直接显示
「通 / 不通 / 未验证」。

三条克制：

1. **不阻塞保存**：探测跑在后台，保存的响应不等它；
2. **只在保存大模型配置时跑一次**，不轮询、不按页触发；
3. **没配 api_key 就不探测**，避免对着空 Key 打请求、也避免误判。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from core.logging import get_logger
from model.runtime_state import RuntimeState

logger = get_logger(__name__)

#: 探测超时。比正常调用（45s）短得多：探测只是"能不能说上话"，不是跑业务。
PROBE_TIMEOUT = 5.0


@dataclass
class ProbeResult:
    ok: bool
    provider: str
    detail: str
    latency_ms: int


PostFunc = Callable[[str, dict, dict], Awaitable[tuple[int, str]]]


async def _http_post(url: str, payload: dict, headers: dict) -> tuple[int, str]:
    import httpx

    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
        response = await client.post(url, json=payload, headers=headers)
        return response.status_code, response.text[:300]


def _first_enabled(settings: Any) -> dict[str, str] | None:
    for item in settings.llm_provider_chain:
        return item
    return None


async def probe(
    provider: dict[str, str], *, post: PostFunc | None = None
) -> ProbeResult:
    """对单个供应商发一次最小请求。永远返回结果，不抛异常。"""
    name = str(provider.get("name") or provider.get("model") or "")
    model = str(provider.get("model") or "")
    base = str(provider.get("api_base") or "").rstrip("/")
    api_key = str(provider.get("api_key") or "")

    if not base:
        return ProbeResult(False, name, "这条供应商没有填接口地址，无法探测", 0)
    if not api_key:
        return ProbeResult(False, name, "这条供应商没有 API Key，跳过探测", 0)

    # litellm 的模型名带供应商前缀（openai/xxx），直连时要去掉
    body_model = model.split("/", 1)[-1] if "/" in model else model
    payload = {
        "model": body_model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}

    started = time.perf_counter()
    try:
        status, text = await (post or _http_post)(f"{base}/chat/completions", payload, headers)
    except Exception as exc:  # noqa: BLE001 - 网络错误也是探测结果
        return ProbeResult(
            False, name, f"{type(exc).__name__}: {exc}"[:200], round((time.perf_counter() - started) * 1000)
        )
    latency = round((time.perf_counter() - started) * 1000)

    if status >= 400:
        # 401/404 是最常见的两种：Key 错、地址少 /v1
        hint = {401: "（Key 不对）", 403: "（无权限）", 404: "（地址不对，检查是否少了 /v1）"}.get(status, "")
        return ProbeResult(False, name, f"HTTP {status}{hint}：{text[:120]}", latency)
    return ProbeResult(True, name, f"HTTP {status}", latency)


async def probe_and_record(container: Any, services: Any = None) -> ProbeResult | None:
    """探测第一个启用的供应商，并把结果写进 runtime_state。

    ``services`` 给了就复用它的事件仓库（页面保存时传进来），否则自己开一个会话。
    整个函数不抛异常：探测失败只影响状态带上那个灯，不影响任何业务。
    """
    settings = container.settings
    provider = _first_enabled(settings)
    if provider is None:
        return None

    result = await probe(provider)
    logger.info(
        "llm.probe",
        extra={"ok": result.ok, "provider": result.provider, "latency_ms": result.latency_ms},
    )
    await _record(container, result, services)
    return result


async def _record(container: Any, result: ProbeResult, services: Any = None) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    own_session = False
    session = getattr(services, "session", None)
    if session is None:
        session = container.session_factory()
        own_session = True

    try:
        row = await session.get(RuntimeState, 1)
        if row is None:
            row = RuntimeState(id=1, active_im_channel="")
            session.add(row)
        row.llm_probe_ok = result.ok
        row.llm_probe_detail = f"{result.provider}：{result.detail}"[:255]
        row.llm_probe_at = now
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - 记录失败不影响业务
        logger.warning("llm.probe_record_failed", extra={"error": str(exc)})
    finally:
        if own_session:
            await session.close()


__all__ = ["PROBE_TIMEOUT", "ProbeResult", "probe", "probe_and_record"]
