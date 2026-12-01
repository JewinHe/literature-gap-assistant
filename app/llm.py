"""厂商预设、OpenAI 兼容 httpx 调用、错误映射与 MockLLM。

测试注入：设置 LITGAP_LLM_MOCK=1 启用 MockLLM。
Mock 脚本（JSON 文件路径放在 LITGAP_LLM_MOCK_SCRIPT，或 LITGAP_LLM_MOCK_SCRIPT_JSON）示例：

{
  "global_error": "429",
  "test_connection": "401",
  "summary_default": "ok",
  "summaries": {"P2": ["nonjson", "ok"], "P5": "timeout"},
  "gaps": "ok",              // 或 "402" / "nonjson" / 缺口数组
  "topics": "ok",            // 或 "402" / "nonjson" / 选题数组
  "delay": 0.05
}

错误码可取：401 402 403 404 429 5xx 500 timeout dns network nonjson empty
每个键的值给数组时按调用次数依次消费，最后一个值重复。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

VENDORS: dict[str, dict] = {
    "zhipu": {
        "key": "zhipu",
        "name": "智谱 AI（国内）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "docs": "https://open.bigmodel.cn/dev/api",
        "models": [
            {"id": "glm-4-flash", "label": "glm-4-flash（低价，推荐试用）"},
            {"id": "glm-4-air", "label": "glm-4-air"},
            {"id": "glm-4-plus", "label": "glm-4-plus"},
        ],
        "supports_json": True,
        "supports_stream": True,
    },
    "deepseek": {
        "key": "deepseek",
        "name": "DeepSeek（国内）",
        "base_url": "https://api.deepseek.com/v1",
        "docs": "https://platform.deepseek.com/api_docs",
        "models": [
            {"id": "deepseek-chat", "label": "deepseek-chat（推荐）"},
            {"id": "deepseek-reasoner", "label": "deepseek-reasoner"},
        ],
        "supports_json": True,
        "supports_stream": True,
    },
    "openai": {
        "key": "openai",
        "name": "OpenAI（国际）",
        "base_url": "https://api.openai.com/v1",
        "docs": "https://platform.openai.com/docs",
        "models": [
            {"id": "gpt-4o-mini", "label": "gpt-4o-mini（低价）"},
            {"id": "gpt-4o", "label": "gpt-4o"},
        ],
        "supports_json": True,
        "supports_stream": True,
    },
    "custom": {
        "key": "custom",
        "name": "自定义（OpenAI 格式兼容）",
        "base_url": "",
        "docs": "",
        "models": [],
        "supports_json": True,
        "supports_stream": True,
    },
}

# 估算价（人民币元 / 百万 token），仅用于开始前费用提示，以厂商账单为准。
PRICE_TABLE: dict[str, dict[str, tuple[float, float]]] = {
    "zhipu": {
        "glm-4-flash": (0.1, 0.1),
        "glm-4-air": (1.0, 1.0),
        "glm-4-plus": (5.0, 5.0),
    },
    "deepseek": {
        "deepseek-chat": (2.0, 8.0),
        "deepseek-reasoner": (4.0, 16.0),
    },
    "openai": {
        "gpt-4o-mini": (1.1, 4.4),
        "gpt-4o": (18.0, 72.0),
    },
}

ERROR_MESSAGES = {
    "invalid_key": "API Key 无效（401），请检查 Key 是否复制完整、是否属于所选厂商。",
    "insufficient_balance": "余额不足（402），请充值或更换 Key 后续跑；已完成篇目会保留。",
    "forbidden": "无访问权限（403），请检查 Key 权限或该模型是否已开通。",
    "model_not_found": "接口或模型不存在（404），请检查 base_url 与模型名是否正确。",
    "rate_limited": "请求过于频繁或额度受限（429），请稍后重试。",
    "server_error": "模型服务暂时不可用（5xx），请稍后重试。",
    "timeout": "连接超时，模型服务未在限定时间内响应，请检查网络或稍后重试。",
    "dns_error": "无法解析模型服务地址（DNS 失败），请检查 base_url 与网络环境。",
    "network_error": "网络连接失败，请检查网络或 base_url 是否可访问。",
    "empty_response": "模型返回空内容，请稍后重试。",
    "bad_response": "接口返回内容不是有效 JSON，请确认 base_url 兼容 OpenAI 格式。",
    "bad_request": "请求参数错误（400），请检查模型名与 base_url。",
}

RETRYABLE_CODES = {"rate_limited", "server_error", "timeout", "network_error"}
FATAL_CODES = {"invalid_key", "insufficient_balance", "forbidden", "model_not_found"}


class LLMError(Exception):
    def __init__(self, code: str, message: str | None = None, *, status: int | None = None,
                 retryable: bool | None = None, raw: str | None = None):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "模型调用失败")
        self.status = status
        self.retryable = RETRYABLE_CODES.__contains__(code) if retryable is None else retryable
        self.raw = raw
        super().__init__(self.message)


def _code_from_status(status: int) -> str:
    if status == 401:
        return "invalid_key"
    if status == 402:
        return "insufficient_balance"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "model_not_found"
    if status == 408:
        return "timeout"
    if status == 429:
        return "rate_limited"
    if status == 400:
        return "bad_request"
    if 500 <= status < 600:
        return "server_error"
    return "network_error"


def _http_error(status: int, body: str = "") -> LLMError:
    code = _code_from_status(status)
    extra = f"（HTTP {status}）"
    message = ERROR_MESSAGES.get(code, "模型调用失败")
    if code in ("server_error", "network_error"):
        message = f"{message}{extra}"
    return LLMError(code, message, status=status, raw=body[:500])


def _exception_error(exc: Exception, timeout: float) -> LLMError:
    if isinstance(exc, httpx.TimeoutException):
        return LLMError("timeout", f"连接超时（{int(timeout)}s），请检查网络或稍后重试。")
    if isinstance(exc, httpx.ConnectError):
        text = str(exc).lower()
        if any(k in text for k in ("name or service", "getaddrinfo", "nodename nor servname",
                                   "temporary failure in name resolution", "no such host")):
            return LLMError("dns_error")
        return LLMError("network_error", raw=str(exc)[:300])
    if isinstance(exc, httpx.RequestError):
        return LLMError("network_error", raw=str(exc)[:300])
    return LLMError("network_error", raw=str(exc)[:300])


def retry_delays() -> list[float]:
    raw = os.environ.get("LITGAP_LLM_RETRY_DELAYS")
    if raw:
        try:
            vals = [float(x) for x in raw.split(",") if x.strip() != ""]
            if vals:
                return vals
        except ValueError:
            pass
    if os.environ.get("LITGAP_LLM_MOCK") == "1":
        return [0.0, 0.0]
    return [2.0, 8.0]


def endpoint_for(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def resolve_base_url(vendor: str, base_url: str | None) -> str:
    preset = VENDORS.get(vendor)
    if vendor == "custom":
        return (base_url or "").strip().rstrip("/")
    if base_url:
        return base_url.strip().rstrip("/")
    return preset["base_url"] if preset else ""


def default_model(vendor: str) -> str:
    preset = VENDORS.get(vendor)
    if preset and preset["models"]:
        return preset["models"][0]["id"]
    return ""


def vendor_list() -> list[dict]:
    return [dict(v) for v in VENDORS.values()]


def parse_json_content(raw: str) -> Any:
    """从模型输出中提取 JSON，允许 ```json 围栏和前后解释文字。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("empty")
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no json")
    start = min(starts)
    end_obj = text.rfind("}")
    end_arr = text.rfind("]")
    end = max(end_obj, end_arr)
    if end <= start:
        raise ValueError("no json")
    return json.loads(text[start:end + 1])


# ---------------------------------------------------------------------------
# 真实调用
# ---------------------------------------------------------------------------

class RealLLM:
    async def chat(
        self,
        messages: list[dict],
        *,
        model: str,
        base_url: str,
        api_key: str,
        temperature: float = 0.2,
        max_tokens: int = 2000,
        timeout: float = 120.0,
        purpose: str = "chat",
        context: dict | None = None,
    ) -> str:
        url = endpoint_for(base_url)
        if not url:
            raise LLMError("bad_request", "缺少 base_url，请先在配 Key 页选择厂商或填写自定义地址。")
        payload = {
            "model": model,
            "messages": messages,
            "temperature": min(float(temperature), 0.3),
            "max_tokens": int(max_tokens),
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        delays = retry_delays()
        attempts = 1 if purpose == "test" else 3
        last_error: LLMError | None = None
        for attempt in range(attempts):
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(15.0, timeout))) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code != 200:
                    raise _http_error(resp.status_code, resp.text)
                try:
                    data = resp.json()
                except Exception:
                    raise LLMError("bad_response", raw=resp.text[:300])
                choices = data.get("choices") or []
                if not choices:
                    # 测试连接场景：choices 存在性未知，但 200 且无错误字段即视为链路可达
                    if purpose == "test":
                        return ""
                    raise LLMError("empty_response", raw=json.dumps(data, ensure_ascii=False)[:300])
                message = choices[0].get("message") or {}
                content = message.get("content")
                reasoning = message.get("reasoning_content")
                if content is None:
                    content = reasoning
                if not isinstance(content, str) or not content.strip():
                    # 思考型模型（reasoning 模型）思考阶段耗尽 max_tokens 时，
                    # 200 正常返回但正文为空。测试连接：链路+Key 已验证即成功。
                    # 管道调用：若思考内容存在，说明模型「会思考但预算不足」，
                    # 以双倍预算重试一次；仍为空才报错。
                    if purpose == "test":
                        return ""
                    if (isinstance(reasoning, str) and reasoning.strip()
                            and payload["max_tokens"] < 32000):
                        payload["max_tokens"] = min(int(payload["max_tokens"]) * 2, 32000)
                        continue
                    raise LLMError("empty_response")
                return content
            except LLMError as exc:
                last_error = exc
                if exc.retryable and attempt < attempts - 1:
                    delay = delays[min(attempt, len(delays) - 1)]
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                raise
            except Exception as exc:
                err = _exception_error(exc, timeout)
                last_error = err
                if err.retryable and attempt < attempts - 1:
                    delay = delays[min(attempt, len(delays) - 1)]
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                raise err
        raise last_error or LLMError("network_error")


# ---------------------------------------------------------------------------
# Mock 调用
# ---------------------------------------------------------------------------

_MOCK_ERROR_CODES = {
    "401": "invalid_key", "402": "insufficient_balance", "403": "forbidden",
    "404": "model_not_found", "429": "rate_limited", "5xx": "server_error",
    "500": "server_error", "timeout": "timeout", "dns": "dns_error",
    "network": "network_error", "empty": "empty_response", "nonjson": "nonjson",
}


def _load_mock_script() -> dict:
    path = os.environ.get("LITGAP_LLM_MOCK_SCRIPT")
    if path:
        try:
            p = Path(path)
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    raw = os.environ.get("LITGAP_LLM_MOCK_SCRIPT_JSON")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {}


class MockLLM:
    """可脚本化的模型替身；数据不落盘、不访问网络。"""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def _next(self, key: str, value: Any) -> Any:
        if isinstance(value, list):
            idx = self._counts.get(key, 0)
            self._counts[key] = idx + 1
            if not value:
                return "ok"
            return value[min(idx, len(value) - 1)]
        return value

    @staticmethod
    def _raise_for(value: str) -> None:
        code = _MOCK_ERROR_CODES.get(value)
        if code and code != "nonjson":
            raise LLMError(code)

    async def chat(
        self,
        messages: list[dict],
        *,
        model: str = "mock-model",
        base_url: str = "mock://",
        api_key: str = "",
        temperature: float = 0.2,
        max_tokens: int = 2000,
        timeout: float = 120.0,
        purpose: str = "chat",
        context: dict | None = None,
    ) -> str:
        script = _load_mock_script()
        try:
            delay = float(script.get("delay", 0.02))
        except Exception:
            delay = 0.02
        if delay > 0:
            await asyncio.sleep(min(delay, 2.0))

        global_error = script.get("global_error")
        if isinstance(global_error, str) and global_error not in ("ok", "nonjson"):
            self._raise_for(global_error)
        if global_error == "nonjson":
            return "这是 Mock 返回的非 JSON 文本（global_error=nonjson）。"

        if purpose == "test":
            value = self._next("test_connection", script.get("test_connection", "ok"))
            if value == "nonjson":
                return "pong"
            if isinstance(value, str):
                self._raise_for(value)
            return "pong"

        if purpose == "summary":
            paper_id = (context or {}).get("paper_id", "")
            values = script.get("summaries") or {}
            value = values.get(paper_id) if isinstance(values, dict) else None
            if value is None:
                value = script.get("summary_default", "ok")
            value = self._next(f"summary:{paper_id}", value)
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            if value == "nonjson":
                return "抱歉，本次输出不是 JSON（Mock 注入）。"
            if isinstance(value, str):
                self._raise_for(value)
            return self._default_summary(context or {})

        if purpose == "gaps":
            raw = script.get("gaps", "ok")
            # 数组元素为字符串时视为「按调用次数消费的序列」；元素为对象时视为直接返回的缺口数组。
            if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
                value = self._next("gaps", raw)
            else:
                value = raw
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            if isinstance(value, list):
                return json.dumps({"gaps": value}, ensure_ascii=False)
            if value == "nonjson":
                return "缺口识别结果如下（Mock 非 JSON），无法解析为结构化数据。"
            if isinstance(value, str):
                self._raise_for(value)
            return json.dumps(self._default_gaps(context or {}), ensure_ascii=False)

        if purpose == "topics":
            raw = script.get("topics", "ok")
            if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
                value = self._next("topics", raw)
            else:
                value = raw
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            if isinstance(value, list):
                return json.dumps({"topics": value}, ensure_ascii=False)
            if value == "nonjson":
                return "选题推导结果如下（Mock 非 JSON）。"
            if isinstance(value, str):
                self._raise_for(value)
            return json.dumps(self._default_topics(context or {}), ensure_ascii=False)

        # 普通 chat 兜底
        return "Mock response."

    def _default_summary(self, context: dict) -> str:
        title = context.get("title") or context.get("paper_id") or "文献"
        paper_id = context.get("paper_id", "P?")
        data = {
            "title": title,
            "research_question": f"{title}聚焦的核心研究问题及其适用边界是什么？",
            "methods": ["文献综述与实证分析（Mock 数据）"],
            "conclusions": [
                "研究给出了可复用的分析框架与主要发现（Mock 数据）。",
                "结论在特定样本与场景下成立（Mock 数据）。",
            ],
            "limitations": [
                "样本范围与场景有限，跨领域推广仍需验证（Mock 数据）。",
                f"{paper_id} 未覆盖长期追踪与中文场景（Mock 数据）。",
            ],
            "keywords": ["Mock", "文献分析"],
        }
        return json.dumps(data, ensure_ascii=False)

    @staticmethod
    def _pick_quote(text: str) -> str:
        cleaned = re.sub(r"\s+", " ", text or "").strip()
        if not cleaned:
            return "本研究存在一定局限（Mock）"
        parts = [p.strip() for p in re.split(r"[。！？!?\.]", cleaned) if p.strip()]
        preferred = ("局限", "不足", "未", "缺乏", "仅", "未来", "然而", "挑战", "空白")
        for p in parts:
            if 20 <= len(p) <= 220 and any(k in p for k in preferred):
                return p
        for p in parts:
            if 20 <= len(p) <= 220:
                return p
        return cleaned[:180]

    def _default_gaps(self, context: dict) -> dict:
        papers = context.get("papers") or []
        gaps: list[dict] = []
        if not papers:
            return {"gaps": []}
        first = papers[0]
        quote = self._pick_quote(first.get("text", ""))
        paper_ids = [first.get("paper_id", "P1")]
        if len(papers) > 1:
            paper_ids.append(papers[1].get("paper_id", "P2"))
        gaps.append({
            "title": "现有研究在跨场景证据上的缺口（Mock）",
            "description": (
                f"现有文献（如 {first.get('title', 'P1')}）主要在有限样本与单一场景中验证，"
                "缺少跨场景、跨语言的对照证据，难以判断结论的可迁移性。"
            ),
            "paper_ids": paper_ids,
            "quotes": [{"paper_id": first.get("paper_id", "P1"), "quote": quote}],
            "confidence": "medium",
        })
        if len(papers) > 1:
            last = papers[-1]
            quote2 = self._pick_quote(last.get("text", ""))
            gaps.append({
                "title": "长期追踪与机制解释不足（Mock）",
                "description": (
                    f"{last.get('title', 'P2')} 的结论缺少长期追踪与机制层面的解释，"
                    "中介变量与边界条件仍不清晰，存在进一步实证研究的空间。"
                ),
                "paper_ids": [last.get("paper_id", "P2")],
                "quotes": [{"paper_id": last.get("paper_id", "P2"), "quote": quote2}],
                "confidence": "medium",
            })
        return {"gaps": gaps}

    def _default_topics(self, context: dict) -> dict:
        gaps = context.get("gaps") or []
        topics = []
        for i, gap in enumerate(gaps[:3]):
            title = gap.get("title") or f"缺口 {i + 1}"
            topics.append({
                "title": f"围绕「{title}」的实证研究设计（Mock）",
                "source_gap_ids": [i + 1],
                "feasibility": (
                    "可行：可复用公开数据集与已有量表，采用准实验或纵向追踪设计，"
                    "研究生论文体量内可完成。"
                ),
                "risk": "样本获取与伦理审查可能延长周期；需提前与导师确认数据授权。",
            })
        return {"topics": topics}


# ---------------------------------------------------------------------------
# 对外门面
# ---------------------------------------------------------------------------

_mock_singleton = MockLLM()


def get_client():
    if os.environ.get("LITGAP_LLM_MOCK") == "1":
        return _mock_singleton
    return RealLLM()


async def test_connection(vendor: str, base_url: str, model: str, api_key: str) -> dict:
    """验证连接与 Key：对思考型模型（reasoning），空正文不算失败（链路+Key 已验证）。"""
    client = get_client()
    started = time.perf_counter()
    try:
        content = await client.chat(
            [{"role": "user", "content": "ping"}],
            model=model,
            base_url=base_url,
            api_key=api_key,
            temperature=0.0,
            max_tokens=512,
            timeout=15.0,
            purpose="test",
            context={},
        )
        ms = int((time.perf_counter() - started) * 1000)
        if not content.strip():
            # 200 + choices + 空正文：思考型模型在受限 token 下常见，视为连接成功
            return {
                "ok": True,
                "code": "ok",
                "message": f"连接成功（{ms}ms · 该模型为思考型，测试请求仅验证链路与 Key）",
                "latency_ms": ms,
                "model": model,
            }
        return {
            "ok": True,
            "code": "ok",
            "message": f"连接成功（{ms}ms · 消耗约 1 token）",
            "latency_ms": ms,
            "model": model,
        }
    except LLMError as exc:
        ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "latency_ms": ms,
            "model": model,
        }
    except Exception as exc:  # 防御性兜底，绝不把原始堆栈暴露给前端
        ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "code": "network_error",
            "message": "测试连接失败，请检查网络或配置后重试。",
            "latency_ms": ms,
            "model": model,
            "detail": type(exc).__name__,
        }


def _price(vendor: str, model: str) -> tuple[float, float]:
    return PRICE_TABLE.get(vendor, {}).get(model, (5.0, 15.0))


def estimate_cost(paper_count: int, vendor: str, model: str, summary_only: bool = False) -> dict:
    count = max(0, int(paper_count))
    input_tokens = count * 15_000 + (0 if summary_only or count < 3 else 25_000)
    output_tokens = count * 1_200 + (0 if summary_only or count < 3 else 4_000)
    in_price, out_price = _price(vendor, model)
    cost = input_tokens / 1_000_000 * in_price + output_tokens / 1_000_000 * out_price
    minutes = max(1, round(count * 0.75 + (0.5 if (count >= 3 and not summary_only) else 0)))
    return {
        "paper_count": count,
        "vendor": vendor,
        "model": model,
        "summary_only": bool(summary_only),
        "estimated_input_tokens": input_tokens,
        "estimated_output_tokens": output_tokens,
        "estimated_total_tokens": input_tokens + output_tokens,
        "estimated_cost_cny": round(cost, 4),
        "estimated_minutes": minutes,
        "price_note": "估算基于每篇约 1.5 万 input tokens 与常用输出长度，实际以厂商账单为准。",
        "mock": os.environ.get("LITGAP_LLM_MOCK") == "1",
    }
