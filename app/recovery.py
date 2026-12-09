# -*- coding: utf-8 -*-
"""纯标准库实现的 PDF「最后可用稿」恢复器。

接受的修订（稿）必须同时满足：
  * 未加密（任一 trailer 中存在 /Encrypt 即拒绝）；
  * 使用传统交叉引用表（xref 表，不接受 xref 流，也不接受 /XRefStm 混合引用）；
  * 单页文件，且页树完整、无环；
  * 页内容流为单个间接对象，存在且未压缩（无 /Filter，且具备完整 stream/endstream）；
  * 交叉引用链完整：startxref 指向的 xref 表可解析，所有 Prev 链接有效且无环；
  * 交叉引用中每个在用条目都能在其所声明的偏移上找到对象头；
  * 被引用但处于释放（free）状态的对象按缺失处理。

内容流内部的 %%EOF / startxref 等字节仅作为普通字节：修订边界只能由
文件顶层的 ``startxref <偏移> %%EOF`` 信封定位，信封本身还要能在偏移处
解析出真正的 xref 表才会被采信。

字节计数规则：判定阶段对源文件的每次 read 返回的字节都计入，重读同一
区间同样累计；seek 不计。计数由 :class:`CountingReader` 统一完成。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

WHITESPACE = b"\x00\t\n\x0c\r "
DELIMITERS = b"()<>[]{}/%"

XREF_ENTRY_RE = re.compile(rb"^(\d{10}) (\d{5}) ([fn])(?:\r\n|\r|\n)$")

MAX_ENVELOPE = 128  # startxref + EOL + 偏移数字 + EOL + %%EOF 的窗口上限


class RecoveryError(Exception):
    """恢复失败的基类。"""


class InvalidRequest(RecoveryError):
    """文件无法作为候选源读取（不是 PDF 或不存在可识别的修订信封）。"""


class CorruptRevision(RecoveryError):
    """某个修订稿损坏。``offset`` 为判定阶段读到的损坏字节位置。"""

    def __init__(self, message: str, offset: int):
        super().__init__(message)
        self.offset = offset
        self.message = message


@dataclass
class XRefSection:
    """一次 xref 表解析的结果。"""

    entries: Dict[int, Tuple[int, int, str]]  # objnum -> (offset/next_free, gen, f/n)
    entry_offsets: Dict[int, int]             # objnum -> 该条目在文件中的字节位置
    trailer: Dict[Name, Any]
    trailer_offset: int
    table_offset: int


@dataclass
class Revision:
    """一个可用修订（稿）。"""

    end_offset: int
    xref_offset: int
    object_count: int


@dataclass
class RecoveryResult:
    """恢复成功的结果。"""

    data: bytes
    end_offset: int
    bytes_read: int
    revision: Revision


# ---------------------------------------------------------------------------
# 带计数的只读文件读取器
# ---------------------------------------------------------------------------
class CountingReader:
    """只读二进制文件读取器，累计判定阶段实际读到的字节数。

    只重写 read：每次 read 返回多少字节就计多少，重复读取同一位置会重复
    计数（满足“重读也计入”）。seek/tell 不产生字节读取，因此不计。
    """

    def __init__(self, path: str):
        # 以 rb 打开，保证只读，绝不写回源目录。
        self._f = open(path, "rb")
        self.bytes_read = 0
        self.file_size = self._f.seek(0, 2)
        self._f.seek(0)

    def read(self, n: int = -1) -> bytes:
        data = self._f.read(n)
        self.bytes_read += len(data)
        return data

    def seek(self, pos: int, whence: int = 0) -> int:
        return self._f.seek(pos, whence)

    def tell(self) -> int:
        return self._f.tell()

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "CountingReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 词法层
# ---------------------------------------------------------------------------
class Name:
    """PDF 名称对象（/Name）。"""

    __slots__ = ("value",)

    def __init__(self, value: str):
        self.value = value

    def __repr__(self) -> str:
        return f"Name({self.value!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Name) and other.value == self.value

    def __hash__(self) -> int:
        return hash(("Name", self.value))


def _is_ws(b: int) -> bool:
    return b in WHITESPACE


def _is_delim(b: int) -> bool:
    return b in DELIMITERS


def skip_ws_and_comments(r: CountingReader) -> None:
    while True:
        b = r.read(1)
        if not b:
            return
        c = b[0]
        if _is_ws(c):
            continue
        if c == 0x25:  # '%' 注释，跳到行尾
            while True:
                ch = r.read(1)
                if not ch or ch in (b"\n", b"\r"):
                    break
            continue
        r.seek(r.tell() - 1)
        return


def _read_literal_string(r: CountingReader) -> bytes:
    """当前位置在 '(' 上，读取到匹配的 ')'（处理嵌套与转义）。"""

    start = r.tell()
    depth = 1
    out = bytearray()
    while True:
        b = r.read(1)
        if not b:
            raise CorruptRevision("unterminated literal string", start)
        c = b[0]
        if c == 0x5C:  # 反斜杠转义，原样保留转义序列
            nxt = r.read(1)
            if not nxt:
                raise CorruptRevision("bad string escape", r.tell())
            out.append(0x5C)
            out.append(nxt[0])
            continue
        if c == 0x28:  # '('
            depth += 1
            out.append(c)
            continue
        if c == 0x29:  # ')'
            depth -= 1
            if depth == 0:
                return bytes(out)
            out.append(c)
            continue
        out.append(c)


def _read_hex_string(r: CountingReader) -> bytes:
    start = r.tell()
    out = bytearray()
    while True:
        b = r.read(1)
        if not b:
            raise CorruptRevision("unterminated hex string", start)
        c = b[0]
        if c == 0x3E:  # '>'
            if len(out) % 2:
                out.append(0x30)  # 奇数长度补 0
            try:
                return bytes.fromhex(out.decode("ascii"))
            except ValueError:
                raise CorruptRevision("bad hex string", start)
        if _is_ws(c):
            continue
        out.append(c)


def _read_name(r: CountingReader) -> Name:
    out = bytearray()
    while True:
        b = r.read(1)
        if not b:
            break
        c = b[0]
        if _is_ws(c) or _is_delim(c):
            r.seek(r.tell() - 1)
            break
        out.append(c)
    # 名称中的 #xx 转码
    decoded = bytearray()
    i = 0
    while i < len(out):
        if out[i] == 0x23 and i + 2 < len(out):
            try:
                decoded.append(int(out[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        decoded.append(out[i])
        i += 1
    return Name(decoded.decode("latin-1"))


def next_token(r: CountingReader):
    """读取下一个顶层 token。

    返回：bytes（关键字/普通字节串）、int、float、bool、None、Name、
    list、bytes（字符串）。
    """

    skip_ws_and_comments(r)
    start = r.tell()
    b = r.read(1)
    if not b:
        return None
    c = b[0]

    if c == 0x28:  # '('
        return _read_literal_string(r)
    if c == 0x3C:  # '<<' 或 '<'
        b2 = r.read(1)
        if b2 == b"<":
            return b"<<"
        if b2:
            r.seek(r.tell() - 1)
        return _read_hex_string(r)
    if c == 0x3E:
        b2 = r.read(1)
        if b2 == b">":
            return b">>"
        raise CorruptRevision("unexpected '>'", start)
    if c == 0x5B:  # '['
        return _read_array(r)
    if c == 0x5D:  # ']'
        return b"]"
    if c == 0x7B:  # '{'
        return b"{"
    if c == 0x7D:  # '}'
        return b"}"
    if c == 0x29:  # ')'
        return b")"
    if c == 0x2F:  # '/'
        return _read_name(r)
    if c in b"+-.0123456789":
        r.seek(start)
        return _read_number_or_keyword(r)
    # 其它关键字/普通 token
    r.seek(start)
    return _read_plain_token(r)


def _read_number_or_keyword(r: CountingReader):
    raw = _read_plain_token(r)
    try:
        if b"." in raw:
            return float(raw)
        return int(raw)
    except ValueError:
        return raw


def _read_plain_token(r: CountingReader) -> bytes:
    out = bytearray()
    while True:
        b = r.read(1)
        if not b:
            break
        c = b[0]
        if _is_ws(c) or _is_delim(c):
            r.seek(r.tell() - 1)
            break
        out.append(c)
    if not out:
        # 起始字节就是分隔符（调用方应已显式处理），按损坏处理而非死循环
        raise CorruptRevision("unexpected delimiter byte", r.tell())
    return bytes(out)


def _read_array(r: CountingReader) -> list:
    arr: list = []
    while True:
        tok = next_token(r)
        if tok is None:
            raise CorruptRevision("unterminated array", r.tell())
        if tok == b"]":
            return arr
        tok = _maybe_ref(r, tok)
        arr.append(tok)


class Parser:
    """带一个 token 回退槽的对象解析器。"""

    def __init__(self, r: CountingReader):
        self.r = r
        self._pushed: list = []

    def push(self, tok: Any) -> None:
        self._pushed.append(tok)

    def token(self):
        if self._pushed:
            return self._pushed.pop()
        return next_token(self.r)

    def parse_object(self):
        tok = self.token()
        tok = _maybe_ref(self.r, tok, self)
        if tok == b"<<":
            return self._parse_dict()
        if isinstance(tok, list):
            return tok
        return tok

    def _parse_dict(self) -> Dict[Name, Any]:
        d: Dict[Name, Any] = {}
        while True:
            key = self.token()
            if key == b">>":
                return d
            if key is None:
                raise CorruptRevision("unterminated dictionary", self.r.tell())
            if not isinstance(key, Name):
                raise CorruptRevision("dictionary key must be a name", self.r.tell() - 1)
            val_tok = self.token()
            val_tok = _maybe_ref(self.r, val_tok, self)
            if val_tok == b"<<":
                val = self._parse_dict()
            elif isinstance(val_tok, list):
                val = val_tok
            else:
                val = val_tok
            d[key] = val


def _maybe_ref(r: CountingReader, tok: Any, parser: Optional[Parser] = None) -> Any:
    """若 tok 起头为 ``n g R`` 模式，返回 (n, g, 'R') 间接引用三元组。"""

    if not isinstance(tok, int):
        return tok
    n = tok
    tok2 = next_token(r)
    if not isinstance(tok2, int):
        if parser is not None:
            parser.push(tok2)
        else:
            r.seek(r.tell() - 1)
        return n
    tok3 = next_token(r)
    if tok3 == b"R":
        return (n, tok2, "R")
    if parser is not None:
        parser.push(tok3)
        parser.push(tok2)
    else:
        # 无法精确回退多 token 的词法位置，非 Parser 路径只用于数组等简单场景
        raise CorruptRevision("expected 'R' in indirect reference", r.tell())
    return n


# ---------------------------------------------------------------------------
# 传统 xref 表解析
# ---------------------------------------------------------------------------
def parse_xref_table(r: CountingReader, offset: int) -> XRefSection:
    if offset < 0 or offset >= r.file_size:
        raise CorruptRevision("startxref offset out of range", offset)
    r.seek(offset)
    mark_start = r.tell()
    tok = next_token(r)
    if tok != b"xref":
        # xref 流（以 "n g obj" 起头）或其它内容：传统交叉引用表要求不满足
        raise CorruptRevision("not a traditional xref table", mark_start)

    entries: Dict[int, Tuple[int, int, str]] = {}
    entry_offsets: Dict[int, int] = {}
    while True:
        sub_start = r.tell()
        first_tok = next_token(r)
        if first_tok == b"trailer":
            break
        if not isinstance(first_tok, int):
            raise CorruptRevision("bad xref subsection header", sub_start)
        count_tok = next_token(r)
        if not isinstance(count_tok, int):
            raise CorruptRevision("bad xref subsection count", r.tell())
        first, count = first_tok, count_tok
        # 子节区头后的行结束符不属于定宽条目，先跳过空白
        skip_ws_and_comments(r)
        for i in range(count):
            line_start = r.tell()
            line = r.read(20)
            if len(line) < 20:
                raise CorruptRevision("truncated xref entry", line_start)
            m = XREF_ENTRY_RE.match(line)
            if not m:
                raise CorruptRevision("malformed xref entry", line_start)
            objnum = first + i
            entries[objnum] = (int(m.group(1)), int(m.group(2)), m.group(3).decode())
            entry_offsets[objnum] = line_start

    trailer_start = r.tell()
    trailer_tok = next_token(r)
    if trailer_tok != b"<<":
        raise CorruptRevision("missing trailer dictionary", trailer_start)
    p = Parser(r)
    trailer = p._parse_dict()
    return XRefSection(
        entries=entries,
        entry_offsets=entry_offsets,
        trailer=trailer,
        trailer_offset=trailer_start,
        table_offset=offset,
    )


# ---------------------------------------------------------------------------
# 修订信封扫描（顶层 startxref ... %%EOF；流内标记只是普通字节）
# ---------------------------------------------------------------------------
def scan_revision_envelopes(r: CountingReader) -> List[Tuple[int, int, int]]:
    """扫描文件中所有顶层 ``startxref <off> ... %%EOF`` 信封。

    返回 (xref_offset, startxref_marker_offset, eof_end_offset) 列表，
    按 startxref 位置升序、去重。内容流里即使出现 startxref/%%EOF 字样，
    也必须同时满足信封形状才会被找到；之后还要能在偏移处解析出真正的
    xref 表才算数（见 :func:`validate_revision`）。
    """

    CHUNK = 1 << 20          # 1 MiB
    OVERLAP = 40             # 重叠窗口，信封最长只需要几十字节
    needle = b"startxref"
    pos = 0
    found: List[Tuple[int, int, int]] = []
    seen_eof_ends: set = set()
    while True:
        r.seek(pos)
        chunk = r.read(CHUNK)
        if not chunk:
            break
        base = pos
        # 标记起点只接受非重叠区域内的位置；跨块信封靠下一块的重叠区覆盖。
        # 搜索范围仍覆盖整个块，避免漏掉紧贴块尾的标记。
        limit = len(chunk) if len(chunk) < CHUNK else len(chunk) - OVERLAP
        idx = 0
        while idx < limit:
            si = chunk.find(needle, idx)
            if si < 0 or si >= limit:
                break
            abs_si = base + si
            env = _read_envelope_at(r, chunk, si, abs_si)
            if env is not None:
                xref_off, eof_end = env
                if eof_end not in seen_eof_ends:
                    seen_eof_ends.add(eof_end)
                    found.append((xref_off, abs_si, eof_end))
            idx = si + 1
        if len(chunk) < CHUNK:
            break
        pos = base + len(chunk) - OVERLAP
    found.sort(key=lambda t: t[1])
    return found


def _read_envelope_at(r: CountingReader, chunk: bytes, si: int,
                      abs_si: int) -> Optional[Tuple[int, Optional[int]]]:
    """优先用当前块内窗口解析；信封跨块时从源文件重读该窗口（重读计数）。"""

    window = chunk[si:si + MAX_ENVELOPE]
    env = _envelope_from_window(window, abs_si)
    if env is not None and env[1] is not None:
        return env
    # 块内窗口不完整，直接从源文件该标记处重读
    r.seek(abs_si)
    window2 = r.read(MAX_ENVELOPE)
    return _envelope_from_window(window2, abs_si)


def _envelope_from_window(window: bytes, start: int) -> Optional[Tuple[int, Optional[int]]]:
    """解析窗口内的 ``startxref EOL 数字 EOL %%EOF`` 形状。"""

    if not window.startswith(b"startxref"):
        return None
    i = len(b"startxref")
    if i >= len(window) or window[i] not in (0x0D, 0x0A):
        return None
    # 行结束符（CRLF 算两个）
    i += 1
    if i < len(window) and window[i - 1] == 0x0D and window[i] == 0x0A:
        i += 1
    j = i
    while j < len(window) and window[j] in b"0123456789":
        j += 1
    if j == i or j >= len(window):
        return None
    try:
        xref_off = int(window[i:j])
    except ValueError:
        return None
    if window[j] not in (0x0D, 0x0A):
        return None
    k = j + 1
    if k < len(window) and window[j] == 0x0D and window[k] == 0x0A:
        k += 1
    if window[k:k + 5] != b"%%EOF":
        return None
    eof_end = start + k + 5
    return xref_off, eof_end


# ---------------------------------------------------------------------------
# 修订校验
# ---------------------------------------------------------------------------
def validate_revision(r: CountingReader, xref_offset: int,
                      envelope_end: int) -> Revision:
    """校验一个修订稿；失败抛 :class:`CorruptRevision`。"""

    # 1) 沿 Prev 收集整条交叉引用链（检测无环、传统表、无加密/无 xref 流）
    chain: List[XRefSection] = []
    seen_offsets = set()
    cur = xref_offset
    while cur is not None:
        if cur in seen_offsets:
            raise CorruptRevision("xref Prev loop detected", cur)
        seen_offsets.add(cur)
        section = parse_xref_table(r, cur)
        if section.table_offset >= envelope_end:
            raise CorruptRevision("xref table beyond revision end", section.table_offset)
        if Name("XRefStm") in section.trailer:
            raise CorruptRevision("hybrid XRefStm not supported", section.trailer_offset)
        if Name("Encrypt") in section.trailer:
            raise CorruptRevision("encrypted document", section.trailer_offset)
        chain.append(section)
        prev = section.trailer.get(Name("Prev"))
        if prev is None:
            cur = None
        elif isinstance(prev, tuple) and prev[2] == "R":
            raise CorruptRevision("Prev must be an integer offset", section.trailer_offset)
        elif isinstance(prev, int):
            if prev < 0 or prev >= envelope_end:
                raise CorruptRevision("Prev points beyond revision end",
                                      section.trailer_offset)
            cur = prev
        else:
            raise CorruptRevision("bad Prev value", section.trailer_offset)

    # 2) 自最新到最旧合并条目；链上最新出现的条目获胜
    #    （含 free 条目：对象被释放即视为缺失，不能被旧稿在用条目覆盖）
    merged: Dict[int, Tuple[int, int, str]] = {}
    entry_origin: Dict[int, int] = {}
    newest_trailer = chain[0].trailer
    for section in chain:
        for objnum, entry in section.entries.items():
            if objnum not in merged:
                merged[objnum] = entry
                entry_origin[objnum] = section.entry_offsets[objnum]

    size = newest_trailer.get(Name("Size"))
    if not isinstance(size, int):
        raise CorruptRevision("trailer missing /Size", chain[0].trailer_offset)
    if any(n >= size for n in merged):
        raise CorruptRevision("object number exceeds /Size", chain[0].trailer_offset)

    # 3) 每个在用条目都必须在声明的偏移上具备匹配的对象头，
    #    且对象必须完整落在当前修订的字节范围内
    in_use = {n: e for n, e in merged.items() if e[2] == "n"}
    for objnum, (off, gen, kind) in in_use.items():
        _check_object_header(r, objnum, gen, off, envelope_end)

    # 4) 根 catalog
    root = newest_trailer.get(Name("Root"))
    if not (isinstance(root, tuple) and root[2] == "R"):
        raise CorruptRevision("trailer missing /Root", chain[0].trailer_offset)
    root_obj, _root_parser = _resolve(r, merged, entry_origin, root,
                                      chain[0].trailer_offset, envelope_end)
    if not isinstance(root_obj, dict) or root_obj.get(Name("Type")) != Name("Catalog"):
        raise CorruptRevision("root object is not a catalog", chain[0].trailer_offset)
    pages_ref = root_obj.get(Name("Pages"))
    if not (isinstance(pages_ref, tuple) and pages_ref[2] == "R"):
        raise CorruptRevision("catalog missing /Pages", chain[0].trailer_offset)

    # 5) 页树：完整、无环、且恰好一页
    page_count_holder = {"count": 0}
    _walk_pages(r, merged, entry_origin, pages_ref, set(), page_count_holder,
                envelope_end)
    if page_count_holder["count"] != 1:
        raise CorruptRevision(
            f"document must have exactly one page, found {page_count_holder['count']}",
            entry_origin.get(pages_ref[0], 0),
        )

    return Revision(
        end_offset=envelope_end,
        xref_offset=xref_offset,
        object_count=len(in_use),
    )


def _check_object_header(r: CountingReader, objnum: int, gen: int, offset: int,
                         limit: int) -> None:
    if offset < 0 or offset >= limit or offset >= r.file_size:
        raise CorruptRevision(f"object {objnum} offset out of revision range",
                              max(offset, 0))
    r.seek(offset)
    n_tok = next_token(r)
    g_tok = next_token(r)
    kw = next_token(r)
    if not (isinstance(n_tok, int) and n_tok == objnum
            and isinstance(g_tok, int) and g_tok == gen
            and kw == b"obj"):
        raise CorruptRevision(f"object {objnum} header mismatch at declared offset", offset)


def _resolve(r: CountingReader, merged: Dict[int, Tuple[int, int, str]],
             entry_origin: Dict[int, int], ref: Tuple[int, int, str],
             referrer_offset: int, limit: int) -> Tuple[Any, Parser]:
    objnum, gen, marker = ref
    if marker != "R":
        raise CorruptRevision("bad indirect reference", referrer_offset)
    entry = merged.get(objnum)
    if entry is None:
        # 被引用但交叉引用中没有该对象：缺失
        raise CorruptRevision(f"referenced object {objnum} is missing", referrer_offset)
    off, entry_gen, kind = entry
    if kind == "f":
        # 已释放对象视为缺失
        raise CorruptRevision(
            f"referenced object {objnum} has been freed",
            entry_origin.get(objnum, off),
        )
    if entry_gen != gen:
        raise CorruptRevision(f"object {objnum} generation mismatch",
                              entry_origin.get(objnum, off))
    if off < 0 or off >= limit or off >= r.file_size:
        raise CorruptRevision(
            f"referenced object {objnum} lies beyond revision end",
            max(off, 0),
        )
    r.seek(off)
    p = Parser(r)
    n = p.token()
    g = p.token()
    kw = p.token()
    if not (isinstance(n, int) and n == objnum and isinstance(g, int)
            and g == gen and kw == b"obj"):
        raise CorruptRevision(f"object {objnum} header mismatch", off)
    return p.parse_object(), p


def _walk_pages(r: CountingReader, merged, entry_origin, ref, visited, holder,
                limit: int) -> None:
    objnum = ref[0]
    if objnum in visited:
        raise CorruptRevision("page tree cycle detected", entry_origin.get(objnum, 0))
    visited.add(objnum)
    node, _ = _resolve(r, merged, entry_origin, ref,
                       entry_origin.get(objnum, 0), limit)
    if not isinstance(node, dict):
        raise CorruptRevision("page tree node is not a dictionary", entry_origin.get(objnum, 0))
    node_type = node.get(Name("Type"))
    if node_type == Name("Pages"):
        kids = node.get(Name("Kids"))
        if not isinstance(kids, list) or not kids:
            raise CorruptRevision("Pages node missing /Kids", entry_origin.get(objnum, 0))
        declared = node.get(Name("Count"))
        if not isinstance(declared, int):
            raise CorruptRevision("Pages node missing /Count", entry_origin.get(objnum, 0))
        walked = 0
        for kid in kids:
            if not (isinstance(kid, tuple) and kid[2] == "R"):
                raise CorruptRevision("page /Kids entry must be indirect",
                                      entry_origin.get(objnum, 0))
            before = holder["count"]
            _walk_pages(r, merged, entry_origin, kid, visited, holder, limit)
            walked += holder["count"] - before
        if walked != declared:
            raise CorruptRevision("page tree /Count mismatch", entry_origin.get(objnum, 0))
    elif node_type == Name("Page"):
        holder["count"] += 1
        _check_page_content(r, merged, entry_origin, node,
                            entry_origin.get(objnum, 0), limit)
    else:
        raise CorruptRevision("page tree node missing valid /Type",
                              entry_origin.get(objnum, 0))


def _check_page_content(r: CountingReader, merged, entry_origin, page: dict,
                        page_entry_offset: int, limit: int) -> None:
    contents = page.get(Name("Contents"))
    if contents is None:
        raise CorruptRevision("page missing /Contents", page_entry_offset)
    # 只接受单个间接内容流；数组形式不满足“页内容流”单一完整流的要求
    if not (isinstance(contents, tuple) and contents[2] == "R"):
        raise CorruptRevision("page /Contents must be a single indirect stream",
                              page_entry_offset)
    obj, parser = _resolve(r, merged, entry_origin, contents, page_entry_offset, limit)
    if not isinstance(obj, dict):
        raise CorruptRevision("content object is not a stream dictionary",
                              entry_origin.get(contents[0], 0))
    if Name("Filter") in obj:
        filt = obj[Name("Filter")]
        # 空过滤器数组视为未压缩；任何实际过滤器都意味着压缩/解码，拒绝
        if filt != []:
            raise CorruptRevision("compressed page content stream is not allowed",
                                  entry_origin.get(contents[0], 0))
    length = obj.get(Name("Length"))
    if not isinstance(length, int) or length < 0:
        raise CorruptRevision("content stream missing integer /Length",
                              entry_origin.get(contents[0], 0))
    if r.tell() + length > limit:
        raise CorruptRevision("content stream reaches beyond revision end",
                              entry_origin.get(contents[0], 0))
    _validate_stream_body(r, parser, length, entry_origin.get(contents[0], 0), limit)


def _validate_stream_body(r: CountingReader, parser: Parser, length: int,
                          err_offset: int, limit: int) -> None:
    kw = parser.token()
    if kw != b"stream":
        raise CorruptRevision("missing stream keyword", err_offset)
    # 规范要求 stream 之后是 CRLF 或 LF
    after = r.read(2)
    if after == b"\r\n":
        pass
    elif after[:1] == b"\n":
        r.seek(r.tell() - 1)
    elif after[:1] == b"\r":
        r.seek(r.tell() - 1)
    else:
        raise CorruptRevision("malformed stream EOL", r.tell() - 2)
    start = r.tell()
    if start + length > limit or start + length > r.file_size:
        raise CorruptRevision("stream length exceeds revision end", start)
    body = r.read(length)  # 内容按普通字节读取，不做任何解码
    if len(body) != length:
        raise CorruptRevision("truncated stream data", start)
    # endstream 前允许一个 EOL
    sep = r.read(1)
    if sep == b"\r":
        if r.read(1) != b"\n":
            r.seek(r.tell() - 1)
    elif sep != b"\n":
        r.seek(r.tell() - 1)
    end_kw = next_token(r)
    if end_kw != b"endstream":
        raise CorruptRevision("missing endstream keyword", r.tell())


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------
def recover_last_good(path: str) -> RecoveryResult:
    """读取 ``path``，返回截至最后一份可用稿结尾的原始字节。"""

    with CountingReader(path) as r:
        if r.file_size < 5:
            raise InvalidRequest("file too small to be a PDF")
        r.seek(0)
        head = r.read(5)
        if head != b"%PDF-":
            raise InvalidRequest("not a PDF file (missing %PDF- header)")

        envelopes = scan_revision_envelopes(r)
        if not envelopes:
            raise InvalidRequest("no startxref/%%EOF revision envelope found")

        attempts: List[Dict[str, Any]] = []
        # 从最新（文件最后）的稿开始往旧稿判定
        for xref_off, sx_off, end_off in reversed(envelopes):
            try:
                revision = validate_revision(r, xref_off, end_off)
            except CorruptRevision as exc:
                attempts.append({
                    "xref_offset": xref_off,
                    "end_offset": end_off,
                    "error": exc.message,
                    "error_offset": exc.offset,
                })
                continue
            # 判定阶段到此结束，快照判定读取量；随后读取输出前缀不计入该值
            judgment_bytes = r.bytes_read
            r.seek(0)
            data = r.read(revision.end_offset)
            if len(data) != revision.end_offset:
                raise CorruptRevision("truncated revision prefix", len(data))
            return RecoveryResult(
                data=data,
                end_offset=revision.end_offset,
                bytes_read=judgment_bytes,
                revision=revision,
            )

        # 没有可用稿：报告损坏字节位置（取最早损坏点，并附各稿明细）
        earliest = min(a["error_offset"] for a in attempts)
        latest = attempts[0]
        raise NoGoodRevision(
            message=latest["error"],
            offset=earliest,
            bytes_read=r.bytes_read,
            attempts=list(reversed(attempts)),
        )


class NoGoodRevision(RecoveryError):
    """所有候选稿均不可用。"""

    def __init__(self, message: str, offset: int, bytes_read: int,
                 attempts: List[Dict[str, Any]]):
        super().__init__(message)
        self.message = message
        self.offset = offset
        self.bytes_read = bytes_read
        self.attempts = attempts
