# -*- coding: utf-8 -*-
"""测试夹具：手工拼装传统 xref 表结构的 PDF（含增量更新）。"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple


class PdfBuilder:
    """按修订追加对象与完整 xref 表的最小 PDF 构造器。"""

    def __init__(self) -> None:
        self.buf = bytearray()
        # 每个对象号当前的 (偏移, 代号, 在用/释放)
        self.entries: Dict[int, Tuple[int, int, str]] = {}
        self.revision_ends: List[int] = []
        self.revision_xrefs: List[int] = []
        self.revision_eof_ends: List[int] = []
        self._write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    def _write(self, data: bytes) -> int:
        off = len(self.buf)
        self.buf += data
        return off

    def add_object(self, objnum: int, body: bytes, gen: int = 0) -> int:
        off = self._write(f"{objnum} {gen} obj\n".encode() + body + b"\nendobj\n")
        self.entries[objnum] = (off, gen, "n")
        return off

    def raw_append(self, data: bytes) -> int:
        return self._write(data)

    def free_object(self, objnum: int) -> None:
        if objnum not in self.entries:
            self.entries[objnum] = (0, 65535, "f")
        else:
            off, gen, _ = self.entries[objnum]
            self.entries[objnum] = (off, gen + 1, "f")

    def save_revision(self, root_objnum: int,
                      extra_trailer: Optional[Dict[bytes, bytes]] = None,
                      prev: Optional[int] = None) -> Tuple[int, int]:
        """写一份完整 xref 表 + trailer + startxref/%%EOF。"""

        size = max(self.entries) + 1
        # 对象 0 的 head 条目必须存在且为 free
        entries = dict(self.entries)
        entries.setdefault(0, (0, 65535, "f"))
        xref_off = len(self.buf)
        self.buf += b"xref\n"
        # 简化：按连续区间输出
        nums = sorted(entries)
        i = 0
        while i < len(nums):
            first = nums[i]
            j = i
            while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
                j += 1
            count = nums[j] - first + 1
            self.buf += f"{first} {count}\n".encode()
            for n in range(first, first + count):
                off, gen, kind = entries[n]
                # 每条严格 20 字节：10 偏移 + 空格 + 5 代号 + 空格 + 1 标记 + CRLF
                self.buf += f"{off:010d} {gen:05d} {kind}\r\n".encode()
            i = j + 1
        self.buf += b"trailer\n"
        self.buf += b"<< /Size %d /Root %d 0 R" % (size, root_objnum)
        if prev is not None:
            self.buf += b" /Prev %d" % prev
        if extra_trailer:
            for k, v in extra_trailer.items():
                self.buf += b" " + k + b" " + v
        self.buf += b" >>\nstartxref\n%d\n%%%%EOF" % xref_off
        eof_end = len(self.buf)          # %%EOF 之后的精确位置（返回的结束偏移）
        self.buf += b"\n"                # 信封后的常规行结束符
        end = len(self.buf)
        self.revision_ends.append(end)
        self.revision_xrefs.append(xref_off)
        self.revision_eof_ends.append(eof_end)
        return xref_off, end

    def bytes(self) -> bytes:
        return bytes(self.buf)


def content_stream(ops: bytes = b"BT /F1 12 Tf 72 720 Td (hello) Tj ET") -> Tuple[bytes, bytes]:
    """返回 (内容流对象体, 裸内容字节)。"""

    body = b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"\nendstream"
    return body, ops


def build_three_revision_pdf() -> Tuple[PdfBuilder, List[Tuple[int, int]]]:
    """三稿增量 PDF：每稿更新页内容流。"""

    b = PdfBuilder()
    # 修订 1
    content1, _ = content_stream(b"BT (rev1) Tj ET")
    b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
    b.add_object(4, content1)
    x1, e1 = b.save_revision(1)

    # 修订 2：更新内容流（对象 5），页面指向新内容
    content2, _ = content_stream(b"BT (rev2) Tj ET")
    b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 5 0 R >>")
    b.add_object(5, content2)
    x2, e2 = b.save_revision(1, prev=x1)

    # 修订 3：再更新内容流（对象 6）
    content3, _ = content_stream(b"BT (rev3) Tj ET")
    b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 6 0 R >>")
    b.add_object(6, content3)
    x3, _ = b.save_revision(1, prev=x2)
    return b, list(zip(b.revision_xrefs, b.revision_eof_ends))
