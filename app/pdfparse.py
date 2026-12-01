"""PDF 校验、文本抽取与引句模糊匹配。

PyMuPDF 负责解析；失败一律返回结构化原因，由调用方逐篇标红，不中断整批。
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

try:  # PyMuPDF 1.24+ 推荐 import pymupdf，旧版本仍是 fitz
    import pymupdf as fitz  # type: ignore
except Exception:  # pragma: no cover
    import fitz  # type: ignore

MAX_FILES = 20
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_PAGES = 300
MAX_TEXT_CHARS = 60_000
MIN_TEXT_CHARS = 30

_REFERENCE_MARKERS = ("参考文献", "References", "REFERENCES", "Bibliography")
_PUNCT_RE = re.compile(
    r"[\s　，。、；：！？,.!?;:\"'“”‘’（）()\[\]【】《》<>〈〉—\-–_…·]+"
)


def is_pdf_extension(filename: str) -> bool:
    return Path(filename).suffix.lower() == ".pdf"


def magic_error(header: bytes) -> str | None:
    """返回格式原因；None 表示看起来是 PDF。"""
    head = header[:1024].lstrip()
    if head.startswith(b"PK\x03\x04"):
        return "格式不支持（疑似压缩包伪装为 PDF）"
    if b"%PDF-" not in header[:1024]:
        return "格式不支持（非 PDF 文件）"
    return None


def inspect_pdf(path: str | Path, filename: str) -> dict:
    """打开并抽取 PDF。

    返回:
      {"ok": bool, "reason": str|None, "page_count": int,
       "text": str, "char_count": int}
    """
    p = Path(path)
    result = {"ok": False, "reason": None, "page_count": 0, "text": "", "char_count": 0}

    if not is_pdf_extension(filename):
        result["reason"] = "格式不支持（非 PDF）"
        return result
    try:
        if not p.exists():
            result["reason"] = "文件不存在或读取失败"
            return result
        size = p.stat().st_size
        if size <= 0:
            result["reason"] = "0 字节文件"
            return result
        with p.open("rb") as fh:
            fmt = magic_error(fh.read(1024))
        if fmt:
            result["reason"] = fmt
            return result
    except OSError:
        result["reason"] = "文件读取失败"
        return result

    doc = None
    try:
        doc = fitz.open(str(p))
        if getattr(doc, "needs_pass", False) or getattr(doc, "is_encrypted", False):
            result["reason"] = "PDF 已加密，无法解析"
            return result
        page_count = int(doc.page_count)
        result["page_count"] = page_count
        if page_count <= 0:
            result["reason"] = "PDF 无有效页面（0 页）"
            return result
        if page_count > MAX_PAGES:
            result["reason"] = f"超过单篇 {MAX_PAGES} 页上限（{page_count} 页）"
            return result

        chunks: list[str] = []
        for idx in range(page_count):
            page = doc.load_page(idx)
            chunks.append(page.get_text("text") or "")
        full = "\n".join(chunks).replace("\x00", " ")
        full = re.sub(r"[ \t]+\n", "\n", full)
        meaningful = re.sub(r"\s+", "", full)
        result["char_count"] = len(meaningful)
        if len(meaningful) < MIN_TEXT_CHARS:
            result["reason"] = "扫描版或空文本（无可抽取文字，暂不支持 OCR）"
            return result

        result["ok"] = True
        result["text"] = sample_text(full)
        return result
    except Exception as exc:  # PyMuPDF 对损坏文件抛出多种异常
        name = type(exc).__name__
        result["reason"] = f"PDF 损坏或无法打开（{name}）"
        return result
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


def _strip_references(text: str) -> str:
    """去掉末尾参考文献段；只在标记位于全文 40% 之后时裁剪，避免误伤正文。"""
    cut = len(text)
    for marker in _REFERENCE_MARKERS:
        idx = text.rfind(marker)
        if idx > int(len(text) * 0.4):
            cut = min(cut, idx)
    return text[:cut]


def sample_text(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    """按首尾 + 均匀抽样压缩到上限，尽量保留摘要/方法/结果/讨论等段落。"""
    text = _strip_references(text)
    if len(text) <= limit:
        return text

    head_len = 24_000
    tail_len = 12_000
    middle_budget = max(0, limit - head_len - tail_len)
    middle_start = head_len
    middle_end = len(text) - tail_len
    span = max(1, middle_end - middle_start)
    windows = 8
    window = max(500, middle_budget // windows)
    parts = [text[:head_len]]
    for i in range(windows):
        pos = middle_start + int(span * (i + 0.5) / windows)
        parts.append(text[max(middle_start, pos - window // 2): min(middle_end, pos + window // 2)])
    parts.append(text[-tail_len:])
    return "\n……\n".join(parts)[:limit]


def normalize_for_match(value: str) -> str:
    return _PUNCT_RE.sub("", value or "").lower()


def fuzzy_quote_match(text: str, quote: str) -> bool:
    """引句必须能在抽取文本中找到：先精确（忽略空白标点），再做相似匹配。"""
    q = normalize_for_match(quote)
    if len(q) < 4:
        return False
    t = normalize_for_match(text)
    if not t:
        return False
    if q in t:
        return True

    # 抽样文本中可能出现「……」截断；逐段尝试。
    for seg in re.split(r"[…]{2,}|\.{3,}", quote):
        s = normalize_for_match(seg)
        if len(s) >= 8 and s in t:
            return True

    try:
        matcher = difflib.SequenceMatcher(None, q, t, autojunk=False)
        match = matcher.find_longest_match(0, len(q), 0, len(t))
        required = max(12, int(len(q) * 0.72))
        return match.size >= required
    except Exception:
        return False
