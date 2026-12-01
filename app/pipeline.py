"""三步分析管道：逐篇结构化摘要 → 跨文献缺口识别（溯源校验）→ 选题推导。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

from . import llm, report, storage
from .pdfparse import fuzzy_quote_match
from .storage import db, dumps_json, loads_json, now_ts, query_all, query_one

log = logging.getLogger("litgap.pipeline")

PROMPT_VERSION = "litgap-p0-2026-11-30.v1"
SUMMARY_TEMPERATURE = 0.2
SYNTH_TEMPERATURE = 0.2
PER_PAPER_TIMEOUT = 120.0
TASK_TIMEOUT_SECONDS = 20 * 60
SUMMARY_CONCURRENCY = 2

FATAL_ERROR_CODES = llm.FATAL_CODES


class SummaryFormatError(Exception):
    pass


class SynthesisFormatError(Exception):
    pass


# ---------------------------------------------------------------------------
# JSON schema 校验
# ---------------------------------------------------------------------------

def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _list_of_text(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("text") or item.get("content") or item.get("description") or ""
            text = _text(item)
            if text:
                out.append(text)
        return out
    return []


def _first(obj: dict, keys: tuple[str, ...], default=None):
    for key in keys:
        if key in obj and obj[key] not in (None, "", [], {}):
            return obj[key]
    return default


def validate_summary(obj, fallback_title: str) -> dict:
    if not isinstance(obj, dict):
        raise ValueError("summary 不是 JSON 对象")
    question = _text(_first(obj, ("research_question", "researchProblem", "research_problem",
                                  "question", "研究问题")))
    methods = _list_of_text(_first(obj, ("methods", "method", "研究方法", "方法")))
    conclusions = _list_of_text(_first(obj, ("conclusions", "conclusion", "findings",
                                             "主要结论", "结论")))
    limitations = _list_of_text(_first(obj, ("limitations", "limitation", "局限",
                                             "研究局限")))
    if not question:
        raise ValueError("缺少 research_question")
    if not methods or not conclusions or not limitations:
        raise ValueError("methods/conclusions/limitations 不完整")
    return {
        "title": _text(obj.get("title")) or fallback_title,
        "research_question": question,
        "methods": methods,
        "conclusions": conclusions,
        "limitations": limitations,
        "keywords": _list_of_text(obj.get("keywords")),
    }


def _paper_id(value) -> str:
    s = str(value or "").strip().upper()
    if re.fullmatch(r"\d+", s):
        return "P" + s
    return s


def _extract_paper_ids(item: dict) -> list[str]:
    raw = _first(item, ("paper_ids", "paperIds", "papers", "evidence", "source_papers"), [])
    if isinstance(raw, (str, int)):
        raw = [raw]
    out: list[str] = []
    if isinstance(raw, list):
        for x in raw:
            if isinstance(x, dict):
                x = x.get("paper_id") or x.get("id") or x.get("number")
            pid = _paper_id(x)
            if pid and pid not in out:
                out.append(pid)
    return out


def _extract_quotes(item: dict, paper_ids: list[str]) -> list[dict]:
    raw = _first(item, ("quotes", "evidence_quotes", "citations", "quote", "引句"), [])
    if isinstance(raw, str):
        raw = [{"paper_id": paper_ids[0] if paper_ids else "", "quote": raw}]
    elif isinstance(raw, dict):
        raw = [raw]
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for q in raw:
        if isinstance(q, str):
            quote = q.strip()
            pid = paper_ids[0] if len(paper_ids) == 1 else ""
        elif isinstance(q, dict):
            quote = _text(q.get("quote") or q.get("text") or q.get("sentence") or q.get("excerpt"))
            pid = _paper_id(q.get("paper_id") or q.get("id") or q.get("number"))
        else:
            continue
        if quote:
            out.append({"paper_id": pid, "quote": quote})
    return out


def validate_gaps(obj, papers_by_id: dict[str, dict], texts: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """返回 (有效缺口, 丢弃记录)。任一 paper_id/引句不通过，整条丢弃并记录。"""
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        items = obj.get("gaps")
        if items is None:
            items = obj.get("research_gaps") or obj.get("items") or []
    else:
        raise ValueError("gaps 输出不是对象或数组")
    if not isinstance(items, list):
        raise ValueError("gaps 字段不是数组")

    valid: list[dict] = []
    discarded: list[dict] = []
    for raw in items:
        reason = None
        item = raw if isinstance(raw, dict) else {}
        title = _text(item.get("title") or item.get("name"))
        description = _text(item.get("description") or item.get("gap") or item.get("content"))
        if not description:
            if title:
                description = title
            else:
                reason = "缺少缺口描述"
        paper_ids = _extract_paper_ids(item)
        if not reason and not paper_ids:
            reason = "缺少 paper_ids"
        if not reason:
            for pid in paper_ids:
                if pid not in papers_by_id:
                    reason = f"paper_id {pid} 不在本次文献集合内"
                    break
        quotes = _extract_quotes(item, paper_ids)
        if not reason and not quotes:
            reason = "缺少原文引句"
        if not reason:
            for q in quotes:
                pid = q.get("paper_id") or ""
                if pid not in paper_ids:
                    reason = f"引句 paper_id {pid or '空'} 不在该缺口 paper_ids 中"
                    break
                if not fuzzy_quote_match(texts.get(pid, ""), q.get("quote", "")):
                    reason = f"引句无法在 {pid} 抽取文本中匹配"
                    break
        if reason:
            discarded.append({"payload": item, "reason": reason})
            continue
        confidence = _text(item.get("confidence")).lower()
        if confidence not in ("high", "medium", "low"):
            confidence = "medium"
        valid.append({
            "title": title or (description[:36] + ("…" if len(description) > 36 else "")),
            "description": description,
            "paper_ids": paper_ids,
            "quotes": quotes,
            "confidence": confidence,
        })
    return valid, discarded


def _parse_source_ids(item: dict) -> list[int]:
    raw = _first(item, ("source_gap_ids", "source_gaps", "gap_ids", "source_gap", "来源缺口"), [])
    if isinstance(raw, (int, str)):
        raw = [raw]
    out: list[int] = []
    if isinstance(raw, list):
        for x in raw:
            if isinstance(x, dict):
                x = x.get("id") or x.get("index") or x.get("gap_id")
            if isinstance(x, str):
                m = re.search(r"\d+", x)
                if m:
                    x = m.group(0)
            try:
                n = int(x)
            except Exception:
                continue
            if n not in out:
                out.append(n)
    return out


def validate_topics(obj, gap_count: int) -> tuple[list[dict], list[dict]]:
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        items = obj.get("topics") or obj.get("research_topics") or obj.get("items") or []
    else:
        raise ValueError("topics 输出不是对象或数组")
    if not isinstance(items, list):
        raise ValueError("topics 字段不是数组")

    valid: list[dict] = []
    discarded: list[dict] = []
    for raw in items:
        item = raw if isinstance(raw, dict) else {}
        reason = None
        title = _text(item.get("title") or item.get("topic") or item.get("name"))
        feasibility = _text(_first(item, ("feasibility", "feasibility_analysis", "可行性")))
        risk = _text(_first(item, ("risk", "risks", "风险")))
        source_ids = _parse_source_ids(item)
        if not title:
            reason = "缺少选题名称"
        elif not source_ids:
            reason = "缺少来源缺口 source_gap_ids"
        elif any(n < 1 or n > gap_count for n in source_ids):
            reason = "来源缺口编号越界"
        elif not feasibility:
            reason = "缺少可行性"
        elif not risk:
            reason = "缺少风险"
        if reason:
            discarded.append({"payload": item, "reason": reason})
            continue
        valid.append({
            "title": title,
            "source_gap_ids": source_ids,
            "feasibility": feasibility,
            "risk": risk,
        })
    return valid, discarded


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

SUMMARY_SYSTEM = (
    "你是严谨的学术文献分析助手。请按原文语言理解文献，用中文输出结构化摘要。"
    "只输出严格 JSON，不要 Markdown 代码块，不要额外解释。"
)
SUMMARY_TEMPLATE = """请阅读以下文献抽取文本，输出 JSON：
{{
  "title": "文献标题（可从文本推断）",
  "research_question": "研究问题",
  "methods": ["研究方法1", "研究方法2"],
  "conclusions": ["主要结论1", "主要结论2"],
  "limitations": ["局限1", "局限2"],
  "keywords": ["关键词1", "关键词2"]
}}
四项 research_question / methods / conclusions / limitations 必填且不得为空。

文献编号：{paper_id}
文件名：{filename}

抽取文本：
{text}
"""

GAP_SYSTEM = (
    "你是学术选题分析专家。你的任务是跨文献识别研究缺口。只输出严格 JSON，不要 Markdown。"
    "每条缺口必须给出 paper_ids 与原文引句 quotes，引句必须逐字摘自对应文献的原文节选，"
    "不得改写、不得编造。"
)
GAP_TEMPLATE = """以下是本次纳入分析的文献摘要与原文节选。请识别 2–6 条跨文献研究缺口，输出 JSON：
{{
  "gaps": [
    {{
      "title": "缺口名称",
      "description": "缺口说明（为什么现有文献尚未解决）",
      "paper_ids": ["P1", "P2"],
      "quotes": [
        {{"paper_id": "P1", "quote": "逐字摘自 P1 原文节选的句子"}}
      ],
      "confidence": "high|medium|low"
    }}
  ]
}}
要求：
1. 每条缺口至少 1 个 paper_id，且必须来自下列文献编号集合；
2. 每条缺口至少 1 条引句，引句必须逐字出现在对应文献的「原文节选」中；
3. 只输出 JSON。

文献材料：
{papers}
"""

TOPIC_SYSTEM = (
    "你是研究生选题指导专家。基于已通过溯源校验的研究缺口推导候选选题。"
    "只输出严格 JSON，不要 Markdown。"
)
TOPIC_TEMPLATE = """以下是已通过校验的研究缺口。请推导 3–5 个候选研究选题，输出 JSON：
{{
  "topics": [
    {{
      "title": "选题名称",
      "source_gap_ids": [1],
      "feasibility": "可行性：数据、方法、工作量说明",
      "risk": "风险说明"
    }}
  ]
}}
source_gap_ids 使用下列缺口的编号（1 开始），每项必须来源至少一个缺口。

缺口：
{gaps}
"""


# ---------------------------------------------------------------------------
# 管道
# ---------------------------------------------------------------------------

def _row_task(task_id: str):
    return query_one("SELECT * FROM tasks WHERE id=?", (task_id,))


def _get_papers(task_id: str):
    return query_all("SELECT * FROM papers WHERE task_id=? ORDER BY number", (task_id,))


def _read_text(paper) -> str:
    path = paper["text_path"]
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""


def _update_task(task_id: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now_ts()
    cols = ", ".join(f"{k}=?" for k in fields)
    with db() as conn:
        conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))


def _set_paper_failed(paper_pk: int, message: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE papers SET summary_status='failed', summary_error=?, updated_at=? WHERE id=?",
            (message[:500], now_ts(), paper_pk),
        )


def _save_summary(paper_pk: int, summary: dict) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE papers SET summary_json=?, summary_status='done', summary_error=NULL, updated_at=? WHERE id=?",
            (dumps_json(summary), now_ts(), paper_pk),
        )


def _cancel_if_requested(task_id: str) -> bool:
    row = _row_task(task_id)
    if row is None:
        return True
    if row["status"] in ("report_ready", "partial_ready", "failed_no_input",
                         "expired", "cancelled"):
        return True
    if int(row["cancel_requested"] or 0) == 1:
        with db() as conn:
            conn.execute(
                "UPDATE tasks SET status='cancelled', completed_at=?, updated_at=? WHERE id=?",
                (now_ts(), now_ts(), task_id),
            )
        return True
    return False


def _pause(task_id: str, code: str, message: str) -> None:
    row = _row_task(task_id)
    if row is None or row["status"] in ("report_ready", "partial_ready",
                                        "failed_no_input", "expired", "cancelled"):
        return
    storage.set_rate_outcome(task_id, "paused")
    _update_task(
        task_id,
        status="paused_error",
        error_code=code,
        error_message=message[:800],
    )


def _mark_failed_no_input(task_id: str, message: str) -> None:
    storage.release_rate_event(task_id, "refunded")
    _update_task(
        task_id,
        status="failed_no_input",
        error_code="no_parsable",
        error_message=message,
        completed_at=now_ts(),
    )


def _finalize(task_id: str, topics: list[dict], warnings: list[str]) -> None:
    task = _row_task(task_id)
    if task is None or task["status"] in ("expired", "cancelled"):
        return
    data = report.build_report(task, topics, warnings)
    status = "partial_ready" if data.get("partial") else "report_ready"
    _update_task(
        task_id,
        status=status,
        report_json=dumps_json(data),
        completed_at=now_ts(),
        error_code=None,
        error_message=None,
    )
    storage.set_rate_outcome(task_id, "success")


class PipelineManager:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[str] | None = None
        self.worker: asyncio.Task | None = None

    async def start(self) -> None:
        self.queue = asyncio.Queue()
        # 重启恢复：未完成的任务重新排队；paused_error 不自动续跑。
        rows = query_all(
            "SELECT id, status FROM tasks WHERE status IN ('queued','parsing','analyzing','synthesizing')"
        )
        for row in rows:
            _update_task(row["id"], status="queued")
            await self.queue.put(row["id"])
        self.worker = asyncio.create_task(self._loop(), name="litgap-pipeline-worker")
        log.info("pipeline worker started, recovered %s task(s)", len(rows))

    async def stop(self) -> None:
        if self.worker:
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
            self.worker = None

    async def enqueue(self, task_id: str) -> None:
        if self.queue is None:
            self.queue = asyncio.Queue()
        await self.queue.put(task_id)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._loop(), name="litgap-pipeline-worker")

    async def _loop(self) -> None:
        assert self.queue is not None
        while True:
            task_id = await self.queue.get()
            try:
                await self.process(task_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 防止单任务异常杀死 worker
                log.exception("task %s crashed", task_id)
                _pause(task_id, "internal_error", f"内部错误（{type(exc).__name__}），请续跑重试。")
            finally:
                self.queue.task_done()

    async def process(self, task_id: str) -> None:
        task = _row_task(task_id)
        if task is None:
            return
        if task["status"] in ("cancelled", "expired", "report_ready", "partial_ready",
                              "failed_no_input", "draft", "paused_error"):
            return
        if _cancel_if_requested(task_id):
            return

        papers = _get_papers(task_id)
        parsable = [p for p in papers if p["status"] == "parsed"]
        if not parsable:
            _mark_failed_no_input(task_id, "未找到可解析文献（0 篇），请检查文件后重新上传。")
            return

        _update_task(task_id, status="parsing", error_code=None, error_message=None)
        # 上传阶段已完成文本抽取；此处只做完整性检查，缺失文本的篇目按摘要失败处理。
        _update_task(task_id, status="analyzing")

        try:
            paused = await self._summarize_all(task_id, parsable)
            if paused:
                return
            if _cancel_if_requested(task_id):
                return

            current = _row_task(task_id)
            if current is None:
                return
            if current["summary_only"] or int(current["parsable_count"]) < 3:
                warnings = []
                if current["summary_only"]:
                    warnings.append("本次为仅生成摘要模式：可解析文献不足 3 篇或用户选择只生成摘要。")
                _finalize(task_id, [], warnings)
                return

            _update_task(task_id, status="synthesizing")
            gaps, gap_warnings = await self._identify_gaps(task_id)
            if _cancel_if_requested(task_id):
                return
            topics, topic_warnings = await self._derive_topics(task_id, gaps)
            if _cancel_if_requested(task_id):
                return
            _finalize(task_id, topics, gap_warnings + topic_warnings)
        except llm.LLMError as exc:
            _pause(task_id, exc.code, exc.message)
        except (SynthesisFormatError, SummaryFormatError) as exc:
            _pause(task_id, "output_invalid", str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("task %s failed", task_id)
            _pause(task_id, "internal_error", f"内部错误（{type(exc).__name__}），请续跑重试。")

    # -- 摘要 --------------------------------------------------------------

    async def _summarize_all(self, task_id: str, parsable: list) -> bool:
        """返回 True 表示任务已暂停/取消，调用方应停止。"""
        pending = [p for p in parsable if p["summary_status"] != "done"]
        if not pending:
            return False

        started = now_ts()
        consecutive_failures = 0
        for offset in range(0, len(pending), SUMMARY_CONCURRENCY):
            if _cancel_if_requested(task_id):
                return True
            if now_ts() - started > TASK_TIMEOUT_SECONDS:
                _pause(task_id, "task_timeout", "任务超过 20 分钟上限，已暂停；可续跑未完成篇目。")
                return True

            batch = pending[offset:offset + SUMMARY_CONCURRENCY]
            results = await asyncio.gather(
                *(self._summarize_one(task_id, p) for p in batch),
                return_exceptions=True,
            )
            for paper, result in zip(batch, results):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, llm.LLMError):
                    if result.code in FATAL_ERROR_CODES:
                        _set_paper_failed(paper["id"], result.message)
                        _pause(task_id, result.code, result.message)
                        return True
                    _set_paper_failed(paper["id"], result.message)
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        _pause(
                            task_id, result.code,
                            f"连续 3 篇文献调用失败，任务已暂停。最后错误：{result.message}",
                        )
                        return True
                elif isinstance(result, SummaryFormatError):
                    _set_paper_failed(paper["id"], "模型返回非 JSON（已重试 1 次），该篇摘要失败。")
                elif isinstance(result, Exception):
                    log.exception("summary error for %s", paper["paper_id"])
                    _set_paper_failed(paper["id"], f"摘要失败（{type(result).__name__}）")
                else:
                    consecutive_failures = 0
            _update_task(task_id)
        return False

    async def _summarize_one(self, task_id: str, paper) -> dict:
        text = _read_text(paper)
        if not text.strip():
            raise SummaryFormatError("抽取文本缺失")
        task = _row_task(task_id)
        if task is None:
            raise asyncio.CancelledError()
        messages = [
            {"role": "system", "content": SUMMARY_SYSTEM},
            {"role": "user", "content": SUMMARY_TEMPLATE.format(
                paper_id=paper["paper_id"], filename=paper["filename"], text=text,
            )},
        ]
        context = {
            "purpose": "summary",
            "task_id": task_id,
            "paper_id": paper["paper_id"],
            "title": Path(paper["filename"]).stem,
            "text": text,
        }
        client = llm.get_client()
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                raw = await client.chat(
                    messages,
                    model=task["model"],
                    base_url=task["base_url"],
                    api_key=storage.decrypt_secret(task["api_key_enc"] or ""),
                    temperature=SUMMARY_TEMPERATURE,
                    max_tokens=8000,
                    timeout=PER_PAPER_TIMEOUT,
                    purpose="summary",
                    context=context,
                )
                obj = llm.parse_json_content(raw)
                summary = validate_summary(obj, Path(paper["filename"]).stem)
                _save_summary(paper["id"], summary)
                return summary
            except llm.LLMError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    continue
                raise SummaryFormatError(str(last_error) or "输出非 JSON")
        raise SummaryFormatError("输出非 JSON")

    # -- 缺口 --------------------------------------------------------------

    async def _synthesis_call(self, task_id: str, purpose: str, system: str,
                              user: str, context: dict, max_tokens: int = 12000):
        task = _row_task(task_id)
        if task is None:
            raise asyncio.CancelledError()
        client = llm.get_client()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                raw = await client.chat(
                    messages,
                    model=task["model"],
                    base_url=task["base_url"],
                    api_key=storage.decrypt_secret(task["api_key_enc"] or ""),
                    temperature=SYNTH_TEMPERATURE,
                    max_tokens=max_tokens,
                    timeout=PER_PAPER_TIMEOUT,
                    purpose=purpose,
                    context=context,
                )
                return llm.parse_json_content(raw)
            except llm.LLMError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    continue
                raise SynthesisFormatError(f"{purpose} 输出非 JSON（已重试 1 次）：{last_error}")
        raise SynthesisFormatError(f"{purpose} 输出非 JSON")

    async def _identify_gaps(self, task_id: str) -> tuple[list[dict], list[str]]:
        papers = [p for p in _get_papers(task_id) if p["status"] == "parsed"]
        papers_by_id = {p["paper_id"]: p for p in papers}
        texts = {p["paper_id"]: _read_text(p) for p in papers}

        context_papers = []
        prompt_parts = []
        for p in papers:
            summary = loads_json(p["summary_json"], {}) or {}
            excerpt = texts.get(p["paper_id"], "")[:3000]
            context_papers.append({
                "paper_id": p["paper_id"],
                "title": summary.get("title") or Path(p["filename"]).stem,
                "text": texts.get(p["paper_id"], ""),
            })
            prompt_parts.append(
                f"### {p['paper_id']} {summary.get('title') or Path(p['filename']).stem}\n"
                f"摘要：{json.dumps(summary, ensure_ascii=False)[:2500]}\n"
                f"原文节选：{excerpt}\n"
            )
        prompt = GAP_TEMPLATE.format(papers="\n".join(prompt_parts))
        context = {"purpose": "gaps", "task_id": task_id, "papers": context_papers}

        obj = await self._synthesis_call(task_id, "gaps", GAP_SYSTEM, prompt, context)
        try:
            valid, discarded = validate_gaps(obj, papers_by_id, texts)
        except ValueError as exc:
            raise SynthesisFormatError(f"缺口 JSON schema 不合法：{exc}")

        now = now_ts()
        with db() as conn:
            conn.execute("DELETE FROM gaps WHERE task_id=?", (task_id,))
            for idx, gap in enumerate(valid, start=1):
                conn.execute(
                    "INSERT INTO gaps(task_id, idx, valid, title, payload, created_at) VALUES(?,?,?,?,?,?)",
                    (task_id, idx, 1, gap["title"], dumps_json(gap), now),
                )
            for item in discarded:
                conn.execute(
                    "INSERT INTO gaps(task_id, idx, valid, title, payload, reason, created_at) VALUES(?,?,?,?,?,?,?)",
                    (task_id, 0, 0, None, dumps_json(item.get("payload")), item.get("reason"), now),
                )
        warnings = []
        if discarded:
            warnings.append(f"有 {len(discarded)} 条缺口未通过溯源校验，已丢弃并记录。")
        return valid, warnings

    # -- 选题 --------------------------------------------------------------

    async def _derive_topics(self, task_id: str, gaps: list[dict]) -> tuple[list[dict], list[str]]:
        if not gaps:
            return [], ["没有有效缺口，无法推导候选选题。"]
        gap_context = []
        for i, gap in enumerate(gaps, start=1):
            gap_context.append({
                "id": i,
                "title": gap.get("title"),
                "description": gap.get("description"),
                "paper_ids": gap.get("paper_ids"),
            })
        prompt = TOPIC_TEMPLATE.format(gaps=json.dumps(gap_context, ensure_ascii=False))
        context = {"purpose": "topics", "task_id": task_id, "gaps": gap_context}
        obj = await self._synthesis_call(task_id, "topics", TOPIC_SYSTEM, prompt, context)
        try:
            valid, discarded = validate_topics(obj, len(gaps))
        except ValueError as exc:
            raise SynthesisFormatError(f"选题 JSON schema 不合法：{exc}")

        now = now_ts()
        with db() as conn:
            conn.execute("DELETE FROM discarded_topics WHERE task_id=?", (task_id,))
            for item in discarded:
                conn.execute(
                    "INSERT INTO discarded_topics(task_id, payload, reason, created_at) VALUES(?,?,?,?)",
                    (task_id, dumps_json(item.get("payload")), item.get("reason"), now),
                )
        warnings = []
        if discarded:
            warnings.append(f"有 {len(discarded)} 个选题未通过 schema 校验，已丢弃并记录。")
        return valid, warnings


manager = PipelineManager()
