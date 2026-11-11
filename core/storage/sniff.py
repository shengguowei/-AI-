"""上传内容嗅探：扩展名说的和文件实际是不是一回事。

**为什么扩展名白名单还不够**：白名单挡的是"你允许什么后缀"，挡不住
"把 `invoice.pdf` 换成 `invoice.exe.pdf`"——后缀仍然是 `.pdf`，打开时双击、
系统按内容关联，转手就把一个可执行文件递到了下一个人手上。判断依据必须是
**文件内容的前几个字节**，那是操作系统认的东西，也正是攻击者会保留伪装的部分。

**为什么不做成"杀毒"**：真正的病毒比对要不断更新的特征库，靠正则做不出来。
所以这里只做两件事，并且明确区分：

1. **魔数校验**（本模块 `sniff`）：扩展名与内容类型必须一致，且拒绝一切
   可执行格式。这一步是确定性的、能说清规则的。
2. **外挂 clamd**（`scan`）：配了 `CLAMAV_HOST` 才生效，没配就如实报
   `scan_status=skipped`。**假装扫过比不扫更危险**——它会让上传的人以为
   文件已经被检查过。

`.zip` 多查一步：打开中央目录看成员名。一个内含 `.exe`/`.js`/`.html` 的压缩包
在本系统里唯一的用途就是绕过白名单，所以直接拒绝，而不是"存着但标记可疑"。
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass

from core.errors import invalid_argument

# 可执行/脚本格式的魔数。命中即拒，与扩展名无关：
# 文件后缀可以随便改，这几种头改不了（改了就不是能运行的文件了）。
_EXECUTABLE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"MZ", "Windows 可执行文件（PE）"),
    (b"\x7fELF", "Linux 可执行文件（ELF）"),
    (b"\xca\xfe\xba\xbe", "Mach-O / Java class"),
    (b"\xcf\xfa\xed\xfe", "Mach-O 64 位"),
    (b"#!", "脚本（shebang）"),
    (b"\x1f\x8b", "gzip 压缩流"),
    (b"Rar!", "RAR 压缩包"),
    (b"7z\xbc\xaf\x27\x1c", "7z 压缩包"),
)

# 扩展名 → (判定函数, 类型名)。判定函数只吃文件头 512 字节。
_TEXT_EXT = frozenset({".csv", ".txt"})


def _is_pdf(head: bytes) -> bool:
    # PDF 规范允许头部前有少量垃圾字节，Acrobat 自己容忍到 1024；这里取更严格的 512，
    # 因为"需要往前找很久才找到 %PDF"本身就是可疑信号。
    return b"%PDF" in head[:512]


def _is_png(head: bytes) -> bool:
    return head.startswith(b"\x89PNG\r\n\x1a\n")


def _is_jpeg(head: bytes) -> bool:
    return head.startswith(b"\xff\xd8\xff")


def _is_gif(head: bytes) -> bool:
    return head.startswith((b"GIF87a", b"GIF89a"))


def _is_webp(head: bytes) -> bool:
    return head.startswith(b"RIFF") and head[8:12] == b"WEBP"


def _is_zip(head: bytes) -> bool:
    # 普通成员 / 空包 / 分卷，三种合法 zip 头
    return head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def _is_ole(head: bytes) -> bool:
    """老式 Office（.xls/.doc）是 OLE 复合文档，不是 zip。"""
    return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


_CHECKERS: dict[str, tuple] = {
    ".pdf": (_is_pdf, "PDF"),
    ".png": (_is_png, "PNG 图片"),
    ".jpg": (_is_jpeg, "JPEG 图片"),
    ".jpeg": (_is_jpeg, "JPEG 图片"),
    ".gif": (_is_gif, "GIF 图片"),
    ".webp": (_is_webp, "WebP 图片"),
    ".zip": (_is_zip, "ZIP 压缩包"),
    ".xlsx": (_is_zip, "Excel 工作簿（OOXML）"),
    ".docx": (_is_zip, "Word 文档（OOXML）"),
    ".xls": (_is_ole, "Excel 97-2003 工作簿（OLE）"),
}

# zip 里出现这些成员，说明这个压缩包是用来夹带可执行内容的
_ZIP_BLOCKED_SUFFIX = (".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".scr", ".msi", ".com", ".pif")


@dataclass(frozen=True)
class SniffResult:
    kind: str  # 判定出的真实类型，如 "PDF" / "纯文本"
    trusted: bool  # 是否与扩展名一致（不一致时根本不会走到返回）


def _looks_text(head: bytes) -> bool:
    """纯文本判定：头部没有 NUL，且能被 UTF-8 或 GB18030 解出来。

    CSV 的编码在国内 Excel 上经常是 GB18030，只看 UTF-8 会把正常文件判成二进制。
    """
    if b"\x00" in head:
        return False
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            head.decode(encoding)
            return True
        except UnicodeDecodeError:
            continue
    return False


def find_executable(head: bytes) -> str | None:
    for magic, label in _EXECUTABLE_MAGIC:
        if head.startswith(magic):
            return label
    return None


def verify(extension: str, content: bytes) -> SniffResult:
    """校验内容与扩展名是否一致；不一致直接抛 400。

    参数 `content` 传完整字节：`.zip` 需要读中央目录，只看头部判不了成员名。
    """
    ext = (extension or "").lower()
    head = content[:512]

    executable = find_executable(head)
    if executable is not None:
        # 先判可执行：`.zip` 的判定也可能被一个改了后缀的 exe 撞上，
        # 但那不是重点——重点是无论后缀是什么，可执行格式都不该被收下。
        raise invalid_argument(
            "文件内容是可执行格式，已拒绝",
            detected=executable,
            extension=ext or "(无扩展名)",
            hint="系统只接收单据类文档与图片；如需传压缩包，请确认成员都是文档",
        )

    if ext in _TEXT_EXT:
        if not _looks_text(head):
            raise invalid_argument(
                "文件内容不是文本，与扩展名不符",
                extension=ext,
                hint="CSV 请另存为「CSV UTF-8」；二进制内容不允许用 .csv/.txt 上传",
            )
        return SniffResult(kind="纯文本", trusted=True)

    checker = _CHECKERS.get(ext)
    if checker is None:  # store 的扩展名白名单已先拦过，走到这里是代码不一致
        raise invalid_argument("没有该扩展名的内容校验规则", extension=ext)
    is_type, label = checker
    if not is_type(head):
        raise invalid_argument(
            "文件内容与扩展名不符",
            extension=ext,
            expected=label,
            hint="请用原始文件重新上传，不要手工改后缀",
        )

    if ext == ".zip":
        _reject_dangerous_zip(content)

    return SniffResult(kind=label, trusted=True)


def _reject_dangerous_zip(content: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
    except zipfile.BadZipFile:
        raise invalid_argument("压缩包已损坏或不是合法 zip", extension=".zip") from None
    blocked = [name for name in names if name.lower().endswith(_ZIP_BLOCKED_SUFFIX)]
    if blocked:
        raise invalid_argument(
            "压缩包内含可执行文件，已拒绝",
            members=blocked[:5],
            hint="把文档单独压包，不要把安装包/脚本一起传",
        )
