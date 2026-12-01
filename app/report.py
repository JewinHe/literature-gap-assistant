"""报告数据组装、示例报告、docx 导出与 PDF（headless Chrome / 网页打印降级）。"""

from __future__ import annotations

import html
import io
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from . import storage
from .storage import RETENTION_SECONDS, db, fmt_ts, fmt_ts_full, loads_json, now_ts

DISCLAIMER = (
    "免责声明：本报告由 AI 生成，仅供选题参考。研究缺口是否成立、引文是否准确，"
    "请务必自行检索原文验证；选题使用前请与导师讨论。"
)
SAMPLE_DISCLAIMER = DISCLAIMER + " 本页为示例报告，文献与结论均为虚构，不代表真实研究。"


# ---------------------------------------------------------------------------
# 报告数据
# ---------------------------------------------------------------------------

def _topic_normalize(topics: list | None) -> list:
    out = []
    for i, t in enumerate(topics or []):
        if not isinstance(t, dict):
            continue
        item = dict(t)
        item.setdefault("id", i + 1)
        item["id"] = i + 1
        out.append(item)
    return out


def build_report(task, topics: list | None, warnings: list[str] | None = None) -> dict:
    """从库中组装三段式报告数据。task 为 tasks 表的 sqlite Row。"""
    task_id = task["id"]
    with db() as conn:
        papers = conn.execute(
            "SELECT * FROM papers WHERE task_id=? ORDER BY number", (task_id,)
        ).fetchall()
        gap_rows = conn.execute(
            "SELECT * FROM gaps WHERE task_id=? AND valid=1 ORDER BY idx", (task_id,)
        ).fetchall()
        discarded_gap_count = conn.execute(
            "SELECT COUNT(*) AS c FROM gaps WHERE task_id=? AND valid=0", (task_id,)
        ).fetchone()["c"]
        discarded_topic_count = conn.execute(
            "SELECT COUNT(*) AS c FROM discarded_topics WHERE task_id=?", (task_id,)
        ).fetchone()["c"]

    abstracts = []
    mapping = []
    excluded = []
    summary_failures = 0
    for p in papers:
        number = p["paper_id"]
        summary = loads_json(p["summary_json"], None)
        if p["status"] == "parsed":
            if p["summary_status"] == "done" and summary:
                pass
            elif p["summary_status"] == "failed":
                summary_failures += 1
            abstracts.append({
                "paper_id": number,
                "number": number,
                "filename": p["filename"],
                "title": (summary or {}).get("title") or Path(p["filename"]).stem,
                "summary": summary,
                "summary_status": p["summary_status"],
                "summary_error": p["summary_error"],
                "status": p["status"],
            })
            mapping.append({
                "number": number,
                "filename": p["filename"],
                "status": "included" if p["summary_status"] == "done" else "summary_failed",
                "status_text": "纳入分析" if p["summary_status"] == "done" else "纳入但摘要失败",
                "reason": p["summary_error"],
            })
        else:
            excluded.append({
                "number": number,
                "filename": p["filename"],
                "reason": p["fail_reason"] or "解析失败",
            })
            mapping.append({
                "number": number,
                "filename": p["filename"],
                "status": "excluded",
                "status_text": "未纳入",
                "reason": p["fail_reason"] or "解析失败",
            })

    gaps = []
    for i, g in enumerate(gap_rows):
        payload = loads_json(g["payload"], {})
        item = dict(payload) if isinstance(payload, dict) else {}
        item["id"] = i + 1
        item.setdefault("title", g["title"] or f"缺口 {i + 1}")
        item.setdefault("paper_ids", [])
        item.setdefault("quotes", [])
        gaps.append(item)

    topics_out = _topic_normalize(topics)
    for t in topics_out:
        ids = t.get("source_gap_ids") or []
        t["source_gap_labels"] = [f"缺口 {x}" for x in ids]

    warn = list(warnings or [])
    if excluded:
        warn.append(f"有 {len(excluded)} 篇文献解析失败，未纳入分析，详见未纳入清单。")
    if summary_failures:
        warn.append(f"有 {summary_failures} 篇文献摘要生成失败，报告仅保留其余篇目。")
    if task["summary_only"]:
        warn.append("本次任务为「仅生成摘要」模式，未进入跨文献缺口识别与选题推导。")
    if task["parsable_count"] >= 3 and not task["summary_only"] and not gaps:
        warn.append("本次未产出通过溯源校验的研究缺口，请补充文献或重试。")
    if discarded_gap_count:
        warn.append(f"有 {discarded_gap_count} 条缺口因 paper_id 或引句未通过服务端校验被丢弃。")

    partial = bool(excluded) or summary_failures > 0
    created = float(task["created_at"])
    data = {
        "task_id": task_id,
        "sample": False,
        "status": task["status"],
        "summary_only": bool(task["summary_only"]),
        "partial": partial,
        "overview": {
            "total": int(task["file_count"]),
            "included": int(task["parsable_count"]),
            "excluded": len(excluded),
            "gaps": len(gaps),
            "topics": len(topics_out),
            "generated_at": fmt_ts_full(now_ts()),
            "created_at": fmt_ts_full(created),
            "expires_at": fmt_ts_floats(created + RETENTION_SECONDS),
            "prompt_version": task["prompt_version"],
            "model": task["model"],
            "vendor": task["vendor"],
        },
        "abstracts": abstracts,
        "gaps": gaps,
        "topics": topics_out,
        "mapping": mapping,
        "excluded": excluded,
        "warnings": warn,
        "validation": {
            "discarded_gaps": int(discarded_gap_count),
            "discarded_topics": int(discarded_topic_count),
        },
        "disclaimer": DISCLAIMER,
    }
    return data


def fmt_ts_floats(ts: float) -> str | None:
    return fmt_ts(ts)


def sample_report() -> dict:
    now = now_ts()
    papers = [
        {
            "paper_id": "P1", "number": "P1", "filename": "大语言模型在教育测评中的应用综述（示例·虚构）.pdf",
            "title": "大语言模型在教育测评中的应用综述（示例·虚构）",
            "summary_status": "done", "status": "parsed",
            "summary": {
                "title": "大语言模型在教育测评中的应用综述（示例·虚构）",
                "research_question": "大语言模型在自动阅卷与教育测评中的有效性、可解释性与适用边界。",
                "methods": ["系统综述（2019–2024，84 篇文献）", "基准测试对比"],
                "conclusions": ["中等规模模型在英语测试集可达较高评分一致性。", "提示工程可提升评分可解释性。"],
                "limitations": ["仅在英语测试集验证，中文场景未知。", "缺少跨学科、跨学段的对照证据。"],
                "keywords": ["示例", "虚构", "教育测评"],
            },
            "summary_error": None,
        },
        {
            "paper_id": "P2", "number": "P2", "filename": "基于提示工程的作文自动评分研究（示例·虚构）.pdf",
            "title": "基于提示工程的作文自动评分研究（示例·虚构）",
            "summary_status": "done", "status": "parsed",
            "summary": {
                "title": "基于提示工程的作文自动评分研究（示例·虚构）",
                "research_question": "思维链提示能否提升作文自动评分的准确性与可解释性？",
                "methods": ["准实验（N=240）", "人工双评对照"],
                "conclusions": ["思维链提示使评分偏差降低约 19%。"],
                "limitations": ["未涉及跨学科作文；样本来自单一学校。"],
                "keywords": ["示例", "虚构", "自动评分"],
            },
            "summary_error": None,
        },
        {
            "paper_id": "P3", "number": "P3", "filename": "多模态学习分析技术综述（示例·虚构）.pdf",
            "title": "多模态学习分析技术综述（示例·虚构）",
            "summary_status": "done", "status": "parsed",
            "summary": {
                "title": "多模态学习分析技术综述（示例·虚构）",
                "research_question": "行为、生理与文本多模态信号如何用于学习投入预测？",
                "methods": ["系统综述", "技术路线归纳"],
                "conclusions": ["多模态融合优于单模态，可提升学习投入预测效果。"],
                "limitations": ["数据隐私与伦理讨论不足，缺少统一审查框架。"],
                "keywords": ["示例", "虚构", "学习分析"],
            },
            "summary_error": None,
        },
        {
            "paper_id": "P4", "number": "P4", "filename": "自适应学习系统的效果元分析（示例·虚构）.pdf",
            "title": "自适应学习系统的效果元分析（示例·虚构）",
            "summary_status": "done", "status": "parsed",
            "summary": {
                "title": "自适应学习系统的效果元分析（示例·虚构）",
                "research_question": "自适应学习系统对学习成效的整体效应如何？",
                "methods": ["元分析（31 项实验）"],
                "conclusions": ["整体效应量为 0.42，中等偏上。"],
                "limitations": ["极少研究关注教师侧的适应与负担。"],
                "keywords": ["示例", "虚构", "自适应学习"],
            },
            "summary_error": None,
        },
    ]
    gaps = [
        {
            "id": 1,
            "title": "中文教育场景下的 LLM 自动阅卷一致性缺乏实证（示例·虚构）",
            "description": "现有评分研究集中于英语测试集，中文作文自动评分的信效度证据几乎空白。",
            "paper_ids": ["P1", "P2"],
            "quotes": [
                {"paper_id": "P1", "quote": "仅在英语测试集验证，中文场景未知。"},
                {"paper_id": "P2", "quote": "未涉及跨学科作文；样本来自单一学校。"},
            ],
            "confidence": "high",
        },
        {
            "id": 2,
            "title": "学习分析的数据隐私与伦理规范缺位（示例·虚构）",
            "description": "多模态学习分析综述指出隐私讨论不足，且缺少统一的伦理审查框架。",
            "paper_ids": ["P3"],
            "quotes": [{"paper_id": "P3", "quote": "数据隐私与伦理讨论不足，缺少统一审查框架。"}],
            "confidence": "medium",
        },
        {
            "id": 3,
            "title": "自适应学习中的教师侧适应研究不足（示例·虚构）",
            "description": "元分析显示整体有效，但教师如何调整教学、承担何种额外负担仍缺少研究。",
            "paper_ids": ["P4"],
            "quotes": [{"paper_id": "P4", "quote": "极少研究关注教师侧的适应与负担。"}],
            "confidence": "medium",
        },
    ]
    topics = [
        {
            "id": 1,
            "title": "面向中文作文的 LLM 评分一致性实证研究（示例·虚构）",
            "source_gap_ids": [1],
            "source_gap_labels": ["缺口 1"],
            "feasibility": "可行：复用公开中文作文语料，采用人工双评 + Kappa 一致性检验；主要为标注与 API 成本。",
            "risk": "中文语料标注质量依赖合作教师，需预留复核时间。",
        },
        {
            "id": 2,
            "title": "多模态学习分析的伦理审查框架构建（示例·虚构）",
            "source_gap_ids": [2],
            "source_gap_labels": ["缺口 2"],
            "feasibility": "可行：以德尔菲法汇集专家意见，形成框架草案并在小样本中试用。",
            "risk": "专家资源与周期较长。",
        },
        {
            "id": 3,
            "title": "自适应学习中的教师负担与适应机制研究（示例·虚构）",
            "source_gap_ids": [3],
            "source_gap_labels": ["缺口 3"],
            "feasibility": "可行：混合方法，教师访谈 + 课堂观察，硕士论文体量内可完成。",
            "risk": "需要学校配合与伦理审查。",
        },
    ]
    return {
        "task_id": "SAMPLE",
        "sample": True,
        "status": "sample",
        "summary_only": False,
        "partial": False,
        "overview": {
            "total": 4,
            "included": 4,
            "excluded": 0,
            "gaps": len(gaps),
            "topics": len(topics),
            "generated_at": fmt_ts_full(now),
            "created_at": None,
            "expires_at": None,
            "prompt_version": "sample",
            "model": "示例模型",
            "vendor": "sample",
        },
        "abstracts": papers,
        "gaps": gaps,
        "topics": topics,
        "mapping": [
            {"number": p["paper_id"], "filename": p["filename"], "status": "included",
             "status_text": "纳入分析", "reason": None}
            for p in papers
        ],
        "excluded": [],
        "warnings": ["本报告为示例·虚构数据，仅用于展示产出形态，不消耗额度。"],
        "validation": {"discarded_gaps": 0, "discarded_topics": 0},
        "disclaimer": SAMPLE_DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------

def _set_run_font(run, *, cn="宋体", ascii_font="Times New Roman", size=10.5,
                  bold=False, color: RGBColor | None = None) -> None:
    run.font.name = ascii_font
    run.font.size = Pt(size)
    run.font.bold = bold
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), cn)
    rfonts.set(qn("w:ascii"), ascii_font)
    rfonts.set(qn("w:hAnsi"), ascii_font)
    if color is not None:
        run.font.color.rgb = color


def _para(doc, text: str = "", *, cn="宋体", size=10.5, bold=False,
          color=None, align=None, space_after=4, space_before=0):
    p = doc.add_paragraph()
    if align is not None:
        p.alignment = align
    pf = p.paragraph_format
    pf.space_after = Pt(space_after)
    pf.space_before = Pt(space_before)
    pf.line_spacing = 1.25
    if text:
        r = p.add_run(text)
        _set_run_font(r, cn=cn, size=size, bold=bold, color=color)
    return p


def _heading(doc, text: str, level: int = 1) -> None:
    size = {1: 15, 2: 12.5, 3: 11}.get(level, 11)
    _para(doc, text, cn="黑体", size=size, bold=True,
          space_before=10 if level == 1 else 6, space_after=4)


def _add_page_field(paragraph) -> None:
    run = paragraph.add_run()
    _set_run_font(run, size=9)
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    placeholder = OxmlElement("w:t")
    placeholder.text = "1"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(separate)
    run._r.append(placeholder)
    run._r.append(end)


def _configure_docx(document: Document, report: dict) -> None:
    section = document.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.2)
    section.bottom_margin = Cm(2.2)
    section.left_margin = Cm(2.4)
    section.right_margin = Cm(2.4)
    section.header_distance = Cm(1.0)
    section.footer_distance = Cm(1.0)

    normal = document.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(10.5)
    rpr = normal.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), "宋体")

    header = section.header
    hp = header.paragraphs[0]
    hp.paragraph_format.tab_stops.add_tab_stop(Cm(16.2), WD_TAB_ALIGNMENT.RIGHT)
    r = hp.add_run("免责声明：本报告由 AI 生成，仅供选题参考，缺口与引文请自行核验。")
    _set_run_font(r, size=8.5, color=RGBColor(0x66, 0x66, 0x66))
    hp.add_run("\t")
    r2 = hp.add_run("第 ")
    _set_run_font(r2, size=8.5, color=RGBColor(0x66, 0x66, 0x66))
    _add_page_field(hp)
    r3 = hp.add_run(" 页")
    _set_run_font(r3, size=8.5, color=RGBColor(0x66, 0x66, 0x66))

    footer = section.footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fr = fp.add_run(
        f"生成时间：{report['overview'].get('generated_at') or ''} · 文献缺口分析工具"
    )
    _set_run_font(fr, size=8, color=RGBColor(0x88, 0x88, 0x88))


def _cell_text(cell, text: str, *, bold=False, size=9) -> None:
    cell.text = ""
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(text)
    _set_run_font(r, size=size, bold=bold)


def build_docx(report: dict) -> bytes:
    document = Document()
    _configure_docx(document, report)
    ov = report["overview"]

    _para(document, "文献缺口分析报告", cn="黑体", size=20, bold=True,
          align=WD_ALIGN_PARAGRAPH.CENTER, space_after=4)
    subtitle = (
        f"文献 {ov.get('total', 0)} 篇 · 纳入 {ov.get('included', 0)} 篇 · "
        f"缺口 {ov.get('gaps', 0)} 条 · 候选选题 {ov.get('topics', 0)} 个"
    )
    _para(document, subtitle, size=9.5, color=RGBColor(0x55, 0x55, 0x55),
          align=WD_ALIGN_PARAGRAPH.CENTER, space_after=2)
    meta = f"生成时间：{ov.get('generated_at') or ''}"
    if ov.get("expires_at"):
        meta += f" · 报告保留至：{ov.get('expires_at')}"
    _para(document, meta, size=9, color=RGBColor(0x77, 0x77, 0x77),
          align=WD_ALIGN_PARAGRAPH.CENTER, space_after=10)

    _para(document, report["disclaimer"], size=9.5, color=RGBColor(0x8a, 0x5a, 0x00),
          space_after=10)

    for w in report.get("warnings") or []:
        _para(document, f"提示：{w}", size=9, color=RGBColor(0x66, 0x66, 0x66), space_after=2)

    _heading(document, "一、文献综述摘要", 1)
    if not report["abstracts"]:
        _para(document, "本次没有可纳入分析的文献。")
    for item in report["abstracts"]:
        s = item.get("summary") or {}
        title = s.get("title") or item.get("title") or item["filename"]
        _heading(document, f"{item['paper_id']}　{title}", 2)
        _para(document, f"文件：{item['filename']}", size=9,
              color=RGBColor(0x66, 0x66, 0x66), space_after=3)
        if item.get("summary_status") != "done" or not s:
            _para(document, f"摘要生成失败：{item.get('summary_error') or '未知原因'}", size=10)
            continue
        _para(document, f"研究问题：{s.get('research_question', '')}", size=10)
        _para(document, "研究方法：" + "；".join(s.get("methods") or []), size=10)
        _para(document, "主要结论：" + "；".join(s.get("conclusions") or []), size=10)
        _para(document, "局限：" + "；".join(s.get("limitations") or []), size=10)

    _heading(document, "二、研究缺口清单", 1)
    if not report["gaps"]:
        _para(document, "本次没有通过溯源校验的研究缺口。")
    for g in report["gaps"]:
        _heading(document, f"缺口 {g.get('id')}：{g.get('title') or ''}", 2)
        _para(document, g.get("description") or "", size=10)
        ids = "、".join(f"#{x}" for x in (g.get("paper_ids") or []))
        _para(document, f"依据：文献 {ids}", size=9.5, color=RGBColor(0x4c, 0x1d, 0x95))
        for q in g.get("quotes") or []:
            _para(document, f"原文引句（{q.get('paper_id')}）：“{q.get('quote')}”",
                  size=9.5, color=RGBColor(0x55, 0x55, 0x55))

    _heading(document, "三、候选研究选题", 1)
    if not report["topics"]:
        _para(document, "本次没有产出候选选题。")
    for t in report["topics"]:
        _heading(document, f"选题 {t.get('id')}：{t.get('title') or ''}", 2)
        labels = "、".join(t.get("source_gap_labels") or [
            f"缺口 {x}" for x in (t.get("source_gap_ids") or [])
        ])
        _para(document, f"来源缺口：{labels or '未标注'}", size=10)
        _para(document, f"可行性：{t.get('feasibility') or ''}", size=10)
        _para(document, f"风险：{t.get('risk') or ''}", size=10)

    _heading(document, "附：文献编号映射表", 1)
    table = document.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    headers = ["编号", "文件名", "状态", "说明"]
    for i, text in enumerate(headers):
        _cell_text(table.rows[0].cells[i], text, bold=True)
    for row in report.get("mapping") or []:
        cells = table.add_row().cells
        _cell_text(cells[0], row.get("number") or "")
        _cell_text(cells[1], row.get("filename") or "")
        _cell_text(cells[2], row.get("status_text") or row.get("status") or "")
        _cell_text(cells[3], row.get("reason") or "")

    _heading(document, "附：未纳入分析的文献", 1)
    if report.get("excluded"):
        for item in report["excluded"]:
            _para(document, f"{item['number']}　{item['filename']} —— {item['reason']}", size=9.5)
    else:
        _para(document, "无。", size=9.5)

    _para(document, "", space_before=8)
    _para(document, report["disclaimer"], size=9,
          color=RGBColor(0x66, 0x66, 0x66))

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 打印用 HTML + PDF
# ---------------------------------------------------------------------------

def _e(value) -> str:
    return html.escape(str(value if value is not None else ""))


def render_print_html(report: dict) -> str:
    ov = report["overview"]

    def abstract_html(item: dict) -> str:
        s = item.get("summary") or {}
        title = s.get("title") or item.get("title") or item.get("filename")
        if item.get("summary_status") != "done" or not s:
            return f"""<div class="paper"><h3>{_e(item['paper_id'])}　{_e(title)}</h3>
            <p class="muted">摘要生成失败：{_e(item.get('summary_error') or '未知原因')}</p></div>"""
        return f"""<div class="paper"><h3>{_e(item['paper_id'])}　{_e(title)}</h3>
        <p class="muted">文件：{_e(item['filename'])}</p>
        <p><b>研究问题：</b>{_e(s.get('research_question'))}</p>
        <p><b>研究方法：</b>{_e('；'.join(s.get('methods') or []))}</p>
        <p><b>主要结论：</b>{_e('；'.join(s.get('conclusions') or []))}</p>
        <p><b>局限：</b>{_e('；'.join(s.get('limitations') or []))}</p></div>"""

    def gap_html(g: dict) -> str:
        ids = "、".join("#" + _e(x) for x in (g.get("paper_ids") or []))
        quotes = "".join(
            '<p class="quote">原文引句（' + _e(q.get("paper_id")) + "）：“" +
            _e(q.get("quote")) + "”</p>"
            for q in (g.get("quotes") or [])
        )
        return (
            '<div class="gap"><h3>缺口 ' + _e(g.get("id")) + "：" + _e(g.get("title")) + "</h3>"
            "<p>" + _e(g.get("description")) + "</p>"
            '<p class="evidence">依据：文献 ' + ids + "</p>" + quotes + "</div>"
        )

    def topic_html(t: dict) -> str:
        labels = t.get("source_gap_labels") or [
            "缺口 " + str(x) for x in (t.get("source_gap_ids") or [])
        ]
        return (
            '<div class="topic"><h3>选题 ' + _e(t.get("id")) + "：" + _e(t.get("title")) + "</h3>"
            "<p><b>来源缺口：</b>" + _e("、".join(labels)) + "</p>"
            "<p><b>可行性：</b>" + _e(t.get("feasibility")) + "</p>"
            "<p><b>风险：</b>" + _e(t.get("risk")) + "</p></div>"
        )

    gaps_html = "".join(gap_html(g) for g in report["gaps"]) or \
        "<p>本次没有通过溯源校验的研究缺口。</p>"
    topics_html = "".join(topic_html(t) for t in report["topics"]) or \
        "<p>本次没有产出候选选题。</p>"

    mapping_rows = "".join(
        f"<tr><td>{_e(m.get('number'))}</td><td>{_e(m.get('filename'))}</td>"
        f"<td>{_e(m.get('status_text') or m.get('status'))}</td><td>{_e(m.get('reason') or '')}</td></tr>"
        for m in report.get("mapping") or []
    )
    excluded_html = "".join(
        f"<li>{_e(x.get('number'))}　{_e(x.get('filename'))} —— {_e(x.get('reason'))}</li>"
        for x in report.get("excluded") or []
    ) or "<li>无。</li>"
    warnings_html = "".join(f"<li>{_e(w)}</li>" for w in report.get("warnings") or [])
    sample_badge = (
        '<div class="sample">示例 · 虚构文献：本页数据仅用于展示报告形态。</div>'
        if report.get("sample") else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<title>文献缺口分析报告</title>
<style>
@page {{ size: A4; margin: 18mm 16mm 16mm 16mm; }}
* {{ box-sizing: border-box; }}
body {{ font-family: "SimSun","宋体","Microsoft YaHei",serif; color:#1a1a1a; font-size:10.5pt; line-height:1.65; margin:0; }}
.print-head {{ display:flex; justify-content:space-between; font-size:8.5pt; color:#666; border-bottom:1px solid #bbb; padding-bottom:4px; margin-bottom:12px; }}
h1 {{ font-family:"SimHei","黑体",sans-serif; text-align:center; font-size:20pt; margin:8px 0 4px; }}
.sub {{ text-align:center; color:#555; font-size:9.5pt; margin-bottom:10px; }}
.disclaimer {{ background:#fff8e6; border:1px solid #e6c35c; padding:8px 10px; font-size:9pt; margin:10px 0 14px; }}
h2 {{ font-family:"SimHei","黑体",sans-serif; font-size:14pt; border-left:4px solid #6d28d9; padding-left:8px; margin:18px 0 8px; }}
h3 {{ font-family:"SimHei","黑体",sans-serif; font-size:11pt; margin:10px 0 4px; }}
p {{ margin:3px 0; }}
.muted {{ color:#666; font-size:9pt; }}
.evidence {{ color:#5b21b6; font-size:9.5pt; }}
.quote {{ color:#555; background:#f7f5fb; border-left:3px solid #8b5cf6; padding:4px 8px; font-size:9.5pt; }}
table {{ width:100%; border-collapse:collapse; font-size:9pt; margin-top:6px; }}
th,td {{ border:1px solid #999; padding:5px 6px; text-align:left; vertical-align:top; }}
th {{ background:#efeaf8; }}
.sample {{ background:#f3e8ff; border:1px dashed #9333ea; padding:6px 10px; font-size:9pt; margin-bottom:10px; }}
.toolbar {{ position:fixed; right:20px; top:20px; z-index:9; }}
.toolbar button {{ font-size:14px; padding:10px 18px; border:0; border-radius:8px; background:#6d28d9; color:#fff; cursor:pointer; }}
.toolbar .hint {{ font-size:12px; color:#666; margin-top:6px; max-width:220px; text-align:right; }}
@media print {{ .toolbar {{ display:none; }} body {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }} }}
</style></head><body>
<div class="toolbar"><button onclick="window.print()">打印 / 另存为 PDF</button>
<div class="hint">在打印对话框中选择「另存为 PDF」即可导出。</div></div>
<div class="print-head"><span>免责声明：本报告由 AI 生成，仅供选题参考，缺口与引文请自行核验。</span><span>文献缺口分析工具</span></div>
{sample_badge}
<h1>文献缺口分析报告</h1>
<div class="sub">文献 {_e(ov.get('total'))} 篇 · 纳入 {_e(ov.get('included'))} 篇 · 缺口 {_e(ov.get('gaps'))} 条 · 候选选题 {_e(ov.get('topics'))} 个<br>
生成时间：{_e(ov.get('generated_at'))}{(' · 报告保留至：' + _e(ov.get('expires_at'))) if ov.get('expires_at') else ''}</div>
<div class="disclaimer">{_e(report.get('disclaimer'))}</div>
{('<ul class="muted">' + warnings_html + '</ul>') if warnings_html else ''}
<h2>一、文献综述摘要</h2>
{''.join(abstract_html(x) for x in report['abstracts']) or '<p>本次没有可纳入分析的文献。</p>'}
<h2>二、研究缺口清单</h2>
{gaps_html}
<h2>三、候选研究选题</h2>
{topics_html}
<h2>附：文献编号映射表</h2>
<table><thead><tr><th>编号</th><th>文件名</th><th>状态</th><th>说明</th></tr></thead>
<tbody>{mapping_rows}</tbody></table>
<h2>附：未纳入分析的文献</h2><ul>{excluded_html}</ul>
<p class="muted">{_e(report.get('disclaimer'))}</p>
</body></html>"""


def find_chrome() -> str | None:
    env = os.environ.get("LITGAP_CHROME_PATH") or os.environ.get("CHROME_PATH")
    if env and Path(env).exists():
        return env
    names = ["chrome", "google-chrome", "google-chrome-stable", "chromium",
             "chromium-browser", "msedge", "microsoft-edge"]
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            candidates.extend([
                Path(base) / "Google/Chrome/Application/chrome.exe",
                Path(base) / "Microsoft/Edge/Application/msedge.exe",
            ])
    candidates.extend([
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/chromium"),
    ])
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def html_to_pdf(html_text: str, out_path: Path) -> tuple[bool, str | None]:
    chrome = find_chrome()
    if not chrome:
        return False, "no_chrome"
    storage.TMP_DIR.mkdir(parents=True, exist_ok=True)
    src = storage.TMP_DIR / f"print_{uuid.uuid4().hex}.html"
    src.write_text(html_text, encoding="utf-8")
    try:
        for mode in ("--headless=new", "--headless"):
            cmd = [
                chrome, mode, "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
                "--no-pdf-header-footer", f"--print-to-pdf={out_path}",
                src.resolve().as_uri(),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=90)
            except Exception as exc:
                return False, f"{type(exc).__name__}: {exc}"
            if out_path.exists() and out_path.stat().st_size > 1000:
                return True, None
            if proc.returncode == 0 and out_path.exists():
                return True, None
        return False, "chrome_failed"
    finally:
        try:
            src.unlink(missing_ok=True)
        except Exception:
            pass
