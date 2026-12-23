"""DeepSeek OpenAI-compatible Chat Completions client with SQLite trace logging."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from typing import Any, Iterator, Protocol

from polymarket_agent.models import QuantMetrics
from polymarket_agent.storage.sqlite_store import SQLiteStore


class DeepSeekAPIError(RuntimeError):
    """DeepSeek 接口调用失败或未配置有效 API Key 时抛出的异常。"""


class LLMClientProtocol(Protocol):
    """大模型客户端统一接口协议，便于在真实 DeepSeek 与离线 Mock 之间无缝切换。"""

    model: str

    def chat_json(
        self,
        *,
        messages: list[dict[str, str]],
        trace_type: str,
        prompt_version: str,
        temperature: float = 0.2,
    ) -> tuple[str, dict[str, int]]:
        """发送对话消息并强制要求返回 JSON 格式文本与 Token 用量统计。"""
        ...


class DeepSeekClient:
    """零依赖 DeepSeek HTTP 客户端（兼容 OpenAI `/chat/completions` 协议）。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout: float = 60.0,
        max_retries: int = 2,
        store: SQLiteStore | None = None,
    ) -> None:
        """初始化 DeepSeek 客户端。

        Args:
            api_key: DeepSeek API Key。
            base_url: 接口根地址，默认 `https://api.deepseek.com`。
            model: 模型名称，默认 `deepseek-chat`。
            timeout: 请求超时秒数。
            max_retries: 遇到 429/5xx 或网络错误时的最大重试次数。
            store: 可选的 `SQLiteStore`，用于持久化每次调用的 `llm_traces` 观测日志。
        """
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.store = store

    def chat_json(
        self,
        *,
        messages: list[dict[str, str]],
        trace_type: str,
        prompt_version: str,
        temperature: float = 0.2,
    ) -> tuple[str, dict[str, int]]:
        """调用 DeepSeek 生成严格 JSON 响应，并自动记录全链路 Trace 日志。

        Args:
            messages: 标准 OpenAI 格式的消息列表（含 `system` 与 `user` 角色）。
            trace_type: 日志分类名（如 `trader_profiler`）。
            prompt_version: 本次调用所用的 Prompt 模板版本号。
            temperature: 采样温度，越低输出越稳定。

        Returns:
            `(response_json_str, usage_dict)` 二元组，其中 `usage_dict` 记录 Token 消耗。

        Raises:
            DeepSeekAPIError: API Key 缺失或重试后仍请求失败时抛出。
        """
        if not self.api_key or self.api_key.startswith("sk-your-"):
            raise DeepSeekAPIError(
                "未配置有效的 DEEPSEEK_API_KEY。请在 .env 中填入你的 DeepSeek Key，或使用 --no-llm / demo 模式。"
            )

        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        start = time.monotonic()
        last_error: str | None = None

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                    "User-Agent": "polymarket-trader-agent/0.1",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw_body = resp.read().decode("utf-8")
                    data = json.loads(raw_body)
                    content = str(data["choices"][0]["message"]["content"])
                    usage_raw = data.get("usage") or {}
                    usage = {
                        "prompt_tokens": int(usage_raw.get("prompt_tokens", 0)),
                        "completion_tokens": int(usage_raw.get("completion_tokens", 0)),
                        "total_tokens": int(usage_raw.get("total_tokens", 0)),
                        "cache_hit_tokens": int(usage_raw.get("prompt_cache_hit_tokens", 0)),
                        "cache_miss_tokens": int(usage_raw.get("prompt_cache_miss_tokens", 0)),
                    }
                    latency_ms = int((time.monotonic() - start) * 1000)
                    if self.store:
                        self.store.log_llm_trace(
                            trace_type=trace_type,
                            prompt_version=prompt_version,
                            model=self.model,
                            messages=messages,
                            response_text=content,
                            prompt_tokens=usage["prompt_tokens"],
                            completion_tokens=usage["completion_tokens"],
                            total_tokens=usage["total_tokens"],
                            cache_hit_tokens=usage["cache_hit_tokens"],
                            cache_miss_tokens=usage["cache_miss_tokens"],
                            latency_ms=latency_ms,
                        )
                    return content, usage
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
                last_error = f"HTTP {exc.code}: {err_body or exc.reason}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                break
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                OSError,
                TimeoutError,
                KeyError,
                json.JSONDecodeError,
            ) as exc:
                last_error = str(exc)
                if attempt < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                break

        latency_ms = int((time.monotonic() - start) * 1000)
        if self.store:
            self.store.log_llm_trace(
                trace_type=trace_type,
                prompt_version=prompt_version,
                model=self.model,
                messages=messages,
                response_text=None,
                latency_ms=latency_ms,
                error=last_error,
            )
        raise DeepSeekAPIError(f"DeepSeek API 调用失败: {last_error}")

    def chat_with_tools(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        trace_type: str = "chat_react",
        prompt_version: str = "v1",
        temperature: float = 0.2,
        model_override: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """调用 DeepSeek 原生 Function Calling 对话接口（支持 `deepseek-reasoner` 与 KV-Cache 统计）。

        Args:
            messages: 完整多轮消息列表（含 `system`/`user`/`assistant`/`tool` 角色）。
            tools: OpenAI 兼容格式的工具声明列表；为空时不传递工具。
            trace_type: 写入 `llm_traces` 的调用类型标签。
            prompt_version: 模板版本号。
            temperature: 采样温度（`deepseek-reasoner` 模式下自动省略）。
            model_override: 可选覆写本次路由的模型名称（如 `deepseek-reasoner`）。

        Returns:
            `(assistant_message_dict, usage_dict)` 二元组。

        Raises:
            DeepSeekAPIError: API Key 无效或重试后仍调用失败时抛出。
        """
        if not self.api_key or self.api_key.startswith("sk-your-"):
            raise DeepSeekAPIError("未配置有效的 DEEPSEEK_API_KEY。")

        target_model = model_override or self.model
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
        }
        if "reasoner" not in target_model:
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start = time.monotonic()
        last_error: str | None = None

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                    "User-Agent": "polymarket-trader-agent/0.3",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    msg = data["choices"][0]["message"]
                    usage_raw = data.get("usage") or {}
                    reasoning_text = str(msg.get("reasoning_content") or "")
                    usage = {
                        "prompt_tokens": int(usage_raw.get("prompt_tokens", 0)),
                        "completion_tokens": int(usage_raw.get("completion_tokens", 0)),
                        "total_tokens": int(usage_raw.get("total_tokens", 0)),
                        "cache_hit_tokens": int(usage_raw.get("prompt_cache_hit_tokens", 0)),
                        "cache_miss_tokens": int(usage_raw.get("prompt_cache_miss_tokens", 0)),
                    }
                    latency_ms = int((time.monotonic() - start) * 1000)
                    if self.store:
                        self.store.log_llm_trace(
                            trace_type=trace_type,
                            prompt_version=prompt_version,
                            model=target_model,
                            messages=messages,
                            response_text=json.dumps(msg, ensure_ascii=False),
                            prompt_tokens=usage["prompt_tokens"],
                            completion_tokens=usage["completion_tokens"],
                            total_tokens=usage["total_tokens"],
                            cache_hit_tokens=usage["cache_hit_tokens"],
                            cache_miss_tokens=usage["cache_miss_tokens"],
                            reasoning_chars=len(reasoning_text),
                            latency_ms=latency_ms,
                        )
                    return msg, usage
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
                last_error = f"HTTP {exc.code}: {err_body or exc.reason}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                break
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                OSError,
                TimeoutError,
                KeyError,
                json.JSONDecodeError,
            ) as exc:
                last_error = str(exc)
                if attempt < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                break

        latency_ms = int((time.monotonic() - start) * 1000)
        if self.store:
            self.store.log_llm_trace(
                trace_type=trace_type,
                prompt_version=prompt_version,
                model=target_model,
                messages=messages,
                response_text=None,
                latency_ms=latency_ms,
                error=last_error,
            )
        raise DeepSeekAPIError(f"DeepSeek Tool Calling 调用失败: {last_error}")

    def stream_chat_with_tools(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        trace_type: str = "chat_react_stream",
        prompt_version: str = "v1",
        temperature: float = 0.2,
        model_override: str | None = None,
    ) -> Iterator[tuple[str, Any]]:
        """流式调用 DeepSeek（`stream=True`），实时吐出推理链与文本增量并自动重组 `tool_calls`。

        Args:
            messages: 完整多轮消息列表。
            tools: 可选工具声明列表。
            trace_type: 观测日志标签。
            prompt_version: 模板版本号。
            temperature: 采样温度。
            model_override: 可选覆写路由模型（如 `deepseek-reasoner`）。

        Yields:
            `("reasoning_delta", str)`、`("token_delta", str)` 以及末尾的
            `("message_done", {"message": dict, "usage": dict})`。
        """
        if not self.api_key or self.api_key.startswith("sk-your-"):
            raise DeepSeekAPIError("未配置有效的 DEEPSEEK_API_KEY。")

        target_model = model_override or self.model
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if "reasoner" not in target_model:
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "text/event-stream",
                "User-Agent": "polymarket-trader-agent/0.3",
            },
            method="POST",
        )

        start = time.monotonic()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}
        usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
        }

        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 90.0)) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line.removeprefix("data:").strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    if isinstance(chunk.get("usage"), dict):
                        u = chunk["usage"]
                        usage["prompt_tokens"] = int(u.get("prompt_tokens", usage["prompt_tokens"]))
                        usage["completion_tokens"] = int(u.get("completion_tokens", usage["completion_tokens"]))
                        usage["total_tokens"] = int(u.get("total_tokens", usage["total_tokens"]))
                        usage["cache_hit_tokens"] = int(u.get("prompt_cache_hit_tokens", usage["cache_hit_tokens"]))
                        usage["cache_miss_tokens"] = int(u.get("prompt_cache_miss_tokens", usage["cache_miss_tokens"]))

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    r_piece = delta.get("reasoning_content")
                    if r_piece:
                        reasoning_parts.append(str(r_piece))
                        yield "reasoning_delta", str(r_piece)

                    c_piece = delta.get("content")
                    if c_piece:
                        content_parts.append(str(c_piece))
                        yield "token_delta", str(c_piece)

                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_acc.setdefault(
                            idx,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            entry["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += str(fn["arguments"])
        except (urllib.error.HTTPError, urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            if self.store:
                self.store.log_llm_trace(
                    trace_type=trace_type,
                    prompt_version=prompt_version,
                    model=target_model,
                    messages=messages,
                    response_text=None,
                    latency_ms=latency_ms,
                    error=str(exc),
                )
            raise DeepSeekAPIError(f"DeepSeek 流式调用失败: {exc}") from exc

        assembled_msg: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        reasoning_full = "".join(reasoning_parts)
        if reasoning_full:
            assembled_msg["reasoning_content"] = reasoning_full
        if tool_calls_acc:
            assembled_msg["tool_calls"] = [tool_calls_acc[i] for i in sorted(tool_calls_acc)]

        latency_ms = int((time.monotonic() - start) * 1000)
        if self.store:
            self.store.log_llm_trace(
                trace_type=trace_type,
                prompt_version=prompt_version,
                model=target_model,
                messages=messages,
                response_text=json.dumps(assembled_msg, ensure_ascii=False),
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
                cache_hit_tokens=usage["cache_hit_tokens"],
                cache_miss_tokens=usage["cache_miss_tokens"],
                reasoning_chars=len(reasoning_full),
                latency_ms=latency_ms,
            )

        yield "message_done", {"message": assembled_msg, "usage": usage}


class MockDeepSeekClient:
    """离线确定性 Mock 客户端，用于无 API Key 时的本地演示与自动化回归测试。"""

    def __init__(self, metrics: QuantMetrics, store: SQLiteStore | None = None) -> None:
        """初始化离线 Mock 客户端。

        Args:
            metrics: 上游 Python 引擎算出的量化指标，用于生成贴合数据的模拟画像。
            store: 可选的 `SQLiteStore`，同样写入 Trace 以验证可观测性链路。
        """
        self.model = "deepseek-chat (offline-mock)"
        self._metrics = metrics
        self.store = store

    def chat_json(
        self,
        *,
        messages: list[dict[str, str]],
        trace_type: str,
        prompt_version: str,
        temperature: float = 0.2,
    ) -> tuple[str, dict[str, int]]:
        """基于量化指标确定性生成符合 Schema 的模拟 JSON 画像，并记录 Trace。

        Args:
            messages: 渲染后的完整提示词消息列表。
            trace_type: 调用类型标签。
            prompt_version: Prompt 版本号。
            temperature: 采样温度（Mock 模式下忽略）。

        Returns:
            `(json_str, mock_usage_dict)` 二元组。
        """
        m = self._metrics
        top_cats = list(m.category_breakdown.keys())[:2]
        if not m.filter_verdict.passed:
            result = {
                "verdict": "AVOID",
                "style_summary": f"触发硬过滤（{m.filter_verdict.tag}）的非跟单友好型账号",
                "edge_hypothesis": (
                    f"该地址虽总收益为 ${m.total_pnl_usd:,.2f}，但存在明显的结构性不可复制特征："
                    + "；".join(m.filter_verdict.reasons)
                ),
                "strengths": [
                    f"历史总参与市场数 {m.unique_markets} 个，总成交 {m.total_trades} 笔"
                ],
                "red_flags": list(m.filter_verdict.reasons),
                "copy_advice": {
                    "suitable_for_manual_copy": False,
                    "max_recommended_delay_seconds": 0,
                    "suggested_position_cap_pct": 0,
                    "preferred_categories": [],
                    "execution_notes": "不建议跟单；请标记入黑名单或仅作为市场流动性情绪参考。",
                },
                "confidence": "HIGH",
            }
        else:
            verdict = "RECOMMEND" if m.copyability_score >= 65 else "WATCH"
            result = {
                "verdict": verdict,
                "style_summary": f"深耕 {'/'.join(top_cats) or '多板块'} 的事件驱动波段交易员",
                "edge_hypothesis": (
                    f"平均入场价 {m.avg_entry_price:.2f}、中位持仓 {m.median_holding_hours:.1f} 小时，"
                    f"胜率 {m.win_rate:.0%}、盈亏比 {m.profit_factor:.2f}；"
                    f"模拟延迟 {m.sim_delay_seconds}s 后仍保留 {m.delay_retention_ratio:.0%} 的收益，具备较强可复制性。"
                ),
                "strengths": [
                    f"延迟 {m.sim_delay_seconds}s 模拟跟单收益仍达 ${m.delayed_total_pnl_usd:,.2f}（留存率 {m.delay_retention_ratio:.0%}）",
                    f"覆盖 {m.unique_markets} 个市场，最大单一市场利润占比仅 {m.top_market_profit_share:.0%}，盈利来源分散",
                    f"中位市场流动性 ${m.median_market_liquidity_usd:,.0f}，中小资金跟单滑点可控",
                ],
                "red_flags": [
                    f"历史最大回撤 ${m.max_drawdown_usd:,.2f}，需控制单笔仓位上限以防连续止损",
                    "预测市场存在突发新闻跳空风险，需关注其未平仓头寸的事件临近日期",
                ],
                "copy_advice": {
                    "suitable_for_manual_copy": m.median_holding_hours >= 4.0,
                    "max_recommended_delay_seconds": max(60, m.sim_delay_seconds * 2),
                    "suggested_position_cap_pct": 5 if verdict == "RECOMMEND" else 2,
                    "preferred_categories": top_cats,
                    "execution_notes": "建议按固定比例映射仓位（单市场不超过总资金 5%），避开流动性低于 $20,000 的冷门盘口。",
                },
                "confidence": "HIGH" if m.unique_markets >= 12 else "MEDIUM",
            }

        raw_json = json.dumps(result, ensure_ascii=False)
        usage = {"prompt_tokens": 620, "completion_tokens": 240, "total_tokens": 860}
        if self.store:
            self.store.log_llm_trace(
                trace_type=trace_type,
                prompt_version=prompt_version,
                model=self.model,
                messages=messages,
                response_text=raw_json,
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
                latency_ms=12,
            )
        return raw_json, usage
