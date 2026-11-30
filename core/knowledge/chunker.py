"""解析、规范化与切块。

为什么按标题切块（而不是按固定长度）：跨境电商的制度文档结构清晰，
按标题切能让 `heading_path` 进入引用，回答"依据在哪一节"时直接给出
路径（"第三章 / 退货时限 / 超期处理"），而不是一个孤立段落——引用
能不能点回原文位置，取决于这一步。

规范化砍三类噪声：PDF 的重复页眉页脚（召回噪声的最大来源）、软换行
（一行被排版截断成两行）、全角空白。都在切块**之前**做，否则页眉会
被切进块里，向量检索会把"第 3 页"当关键词召回。

依赖边界：pypdf / python-docx 都是可选依赖（`.[rag]` extra）。缺包
不算系统故障——是**这一份文档**解析不了，HTTP 层不报错，失败体现在
文档状态 `failed` + `error_code`（方案 §10：入库是异步语义）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 支持的解析格式。ext 全小写；docx 需要 python-docx，未安装时按"不支持"处理。
PARSABLE_EXTS: frozenset[str] = frozenset({".txt", ".md", ".markdown", ".pdf", ".docx"})

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_PAGE_NO_RE = re.compile(r"^\s*[-—–]?\s*(?:第\s*\d+\s*页|[Pp]age\s*\d+|第?\s*\d+\s*/\s*\d+)\s*[-—–]?\s*$")
_BLANK_LINE_RE = re.compile(r"\n{3,}")
_FULLWIDTH_SPACE_RE = re.compile(r"[\u3000]+")
# 结构行：标题、列表、引用。软换行合并绝不能碰它们——"行尾无句读"对
# 这些行是常态而非排版截断，合并会把标题标题名并进正文（# 退货政策
# 所有商品支持7天退货）、把相邻列表项粘成一个词串。
_STRUCTURAL_RE = re.compile(r"^\s*(?:#{1,6}\s|>|[-*+]\s|\d+[.、)）]\s*)")


class ParseError(Exception):
    """解析失败。`code` 落 kb_document.error_code，HTTP 层不报错。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Segment:
    """一个切块。heading_path 是"第一章 / 退货时限"式的路径，空文档给 None。"""

    seq: int
    heading_path: str | None
    text: str


def parse_document(ext: str, content: bytes) -> str:
    """把原始字节转成纯文本。不认识的格式直接抛 ParseError，不做猜测。"""
    ext = ext.lower()
    if ext in (".txt", ".md", ".markdown"):
        return _decode_text(content)
    if ext == ".pdf":
        return _parse_pdf(content)
    if ext == ".docx":
        return _parse_docx(content)
    raise ParseError("parse_unsupported", f"不支持的文档格式：{ext or '(无扩展名)'}")


def _decode_text(content: bytes) -> str:
    for encoding in ("utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    # 都解不开：按 UTF-8 带替换符解，让管线走完、状态落到 failed 之外的 ready。
    # 纯文本"彻底解不开"极罕见（多半是二进制冒充 .txt），替换符会污染向量，
    # 所以这里宁可显式失败。
    raise ParseError("parse_encoding", "文本既不是 UTF-8 也不是 GB 编码")


def _parse_pdf(content: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - 环境缺包时才走到
        raise ParseError("parse_dependency", "解析 PDF 需要安装 pypdf（pip install .[rag]）") from exc
    import io

    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            # 加密 PDF 无密码时 extract_text 会抛，但先显式拒绝更清楚：
            # "加密"与"损坏"的处置建议不同（前者要密码，后者要重新导出）。
            raise ParseError("parse_encrypted", "PDF 已加密，无法解析")
        pages = [page.extract_text() or "" for page in reader.pages]
    except ParseError:
        raise
    except Exception as exc:  # noqa: BLE001 - pypdf 对损坏文件的异常类型不可枚举
        raise ParseError("parse_failed", f"PDF 解析失败：{exc}") from exc
    if not any(pages):
        raise ParseError("parse_empty", "PDF 没有可提取的文本层（可能是扫描件，需要 OCR，本期不支持）")
    return "\n".join(pages)


def _parse_docx(content: bytes) -> str:
    try:
        import docx  # noqa: F401 - python-docx
    except ImportError as exc:  # pragma: no cover
        raise ParseError("parse_dependency", "解析 docx 需要安装 python-docx（pip install .[rag]）") from exc
    import io

    try:
        document = docx.Document(io.BytesIO(content))
    except Exception as exc:  # noqa: BLE001
        raise ParseError("parse_failed", f"docx 解析失败：{exc}") from exc
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    if not parts:
        raise ParseError("parse_empty", "docx 没有文本内容")
    return "\n".join(parts)


def normalize(text: str) -> str:
    """规范化：去页眉页脚、合并软换行、统一全角空白、压掉连续空行。

    顺序有讲究：页码行必须在合并软换行**之前**删——否则它与相邻行粘成
    一段，正则就再也认不出它了。

    软换行合并只发生在**空行隔开的段落内部**：先把双换行当段落边界切开，
    段落内"行尾无句读"才接下一行。直接对全文做正则会出两个事故——
    无句读结尾的段落与下一段粘成一段（段落边界丢失）；标题/列表行被
    吞进正文（heading_path 从此对不上原文位置）。标题、列表、引用行
    永不参与合并（_STRUCTURAL_RE）。
    """
    lines: list[str] = []
    seen_transitions: dict[str, int] = {}
    prev: str | None = None
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _FULLWIDTH_SPACE_RE.sub(" ", raw.rstrip())
        if _PAGE_NO_RE.match(line):
            continue
        lines.append(line)
        # 页眉判定：重复 ≥3 次，**且每次出现都被其他内容隔开**（transition 计数）。
        # 只数次数会误杀表格数据——几十行"无"的列会被整列删掉；页眉的特征
        # 恰恰是"每页都有、页与页之间隔着正文"，表格里相同的行是连着的。
        if line.strip() and len(line.strip()) <= 60 and line != prev:
            seen_transitions[line] = seen_transitions.get(line, 0) + 1
        prev = line
    headers = {line for line, count in seen_transitions.items() if count >= 3}
    lines = [line for line in lines if line not in headers]
    joined = _BLANK_LINE_RE.sub("\n\n", "\n".join(lines))

    paragraphs = joined.split("\n\n")
    rebuilt: list[str] = []
    for para in paragraphs:
        buf: list[str] = []
        for line in para.split("\n"):
            if not buf:
                buf.append(line)
                continue
            if _STRUCTURAL_RE.match(line) or _STRUCTURAL_RE.match(buf[-1]):
                buf.append(line)  # 结构行独立成行，不接上、不接纳
            elif not line:
                buf.append(line)  # 空行是硬边界（段内只可能来自原样保留）
            elif buf[-1] and buf[-1][-1] not in "。！？；.!?；：:":
                buf[-1] += line  # 软换行：上一行行尾无句读，接上
            else:
                buf.append(line)  # 行尾有句读：并列行，保留换行
        rebuilt.append("\n".join(buf))
    return "\n\n".join(rebuilt).strip()


def chunk(text: str, *, max_chars: int = 800, overlap: int = 120) -> list[Segment]:
    """按标题层级切块：标题给出 heading_path，正文段落在块内累积。

    规则（方案 §6.1）：
    - 单块上限 max_chars；超出按句读（。！？；）切，切不动才硬切；
    - 相邻块重叠 overlap 字，避免关键句正好跨在边界上两块都沾不到；
    - 空文档返回空列表——调用方据此把文档标 failed（parse_empty）。
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须为正")
    if overlap < 0 or overlap >= max_chars:
        raise ValueError("overlap 必须在 [0, max_chars) 之内")

    segments: list[Segment] = []
    heading: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        text_blob = "\n".join(part for part in buffer if part.strip()).strip()
        buffer.clear()
        if not text_blob:
            return
        if len(text_blob) <= max_chars:
            segments.append(Segment(0, " / ".join(heading) or None, text_blob))
            return
        for piece in _split_long(text_blob, max_chars, overlap):
            segments.append(Segment(0, " / ".join(heading) or None, piece))

    for raw_line in text.split("\n"):
        match = _HEADING_RE.match(raw_line)
        if match:
            flush()
            level = len(match.group(1))
            title = match.group(2).strip()
            # 标题栈：## 出现在 # 之后时，弹掉层级更深的旧标题。
            # heading_path 因此始终是"从文档根到当前位置"的真实路径。
            del heading[level - 1 :]
            heading.append(title)
            continue
        if raw_line.strip():
            buffer.append(raw_line.strip())
        elif buffer:
            # 空行 = 段落边界。段落结束先落一段，别把两个不相关段落挤进同一块。
            flush()
    flush()

    for seq, segment in enumerate(segments):
        segments[seq] = Segment(seq, segment.heading_path, segment.text)
    return segments


def _split_long(blob: str, max_chars: int, overlap: int) -> list[str]:
    """超长段落切分：优先句读，切不动硬切；块间保留 overlap 字尾巴。"""
    pieces: list[str] = []
    start = 0
    length = len(blob)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            window = blob[start:end]
            cut = max(window.rfind("。"), window.rfind("！"), window.rfind("？"), window.rfind("；"))
            if cut > max_chars // 2:
                # 句读在窗口后半：从句读后断句，句子保持完整
                end = start + cut + 1
            # 切不动（一整句比 max_chars 还长）：就按 max_chars 硬切，
            # 不为了一句超长的话把整篇文档都变成失败。
        pieces.append(blob[start:end].strip())
        if end >= length:
            break
        start = max(end - overlap, start + 1)  # +1 防 overlap 过大导致原地踏步
    return [piece for piece in pieces if piece]
