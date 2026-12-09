# -*- coding: utf-8 -*-
"""恢复器与 HTTP 服务的单元/集成测试。

运行：python3 -I tests/test_recovery.py
（样本全部生成在临时目录，仓库代码与样本目录分离。）
"""

from __future__ import annotations

import http.client
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import server as server_mod  # noqa: E402
from app.recovery import (  # noqa: E402
    CountingReader,
    InvalidRequest,
    NoGoodRevision,
    recover_last_good,
)
from tests.pdfbuild import PdfBuilder, build_three_revision_pdf, content_stream  # noqa: E402


class RecoveryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dirpath = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.dirpath, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_full_three_revisions_returns_latest(self) -> None:
        b, revs = build_three_revision_pdf()
        path = self._write("a.pdf", b.bytes())
        result = recover_last_good(path)
        self.assertEqual(result.end_offset, revs[-1][1])
        self.assertEqual(result.data, b.bytes()[: result.end_offset])
        self.assertGreater(result.bytes_read, 0)

    def test_truncated_during_last_revision_falls_back(self) -> None:
        b, revs = build_three_revision_pdf()
        full = b.bytes()
        x1, e1 = revs[0]
        x2, e2 = revs[1]
        x3, e3 = revs[2]

        # 恰好截到第二稿结尾
        r = recover_last_good(self._write("t1.pdf", full[:e2]))
        self.assertEqual(r.end_offset, e2)
        self.assertEqual(r.data, full[:e2])

        # 截在第三稿写到一半（startxref 信封尚未写完）
        r = recover_last_good(self._write("t2.pdf", full[:e3 - 4]))
        self.assertEqual(r.end_offset, e2)

        # 截在第三稿 xref 表内部（信封完整但表损坏）
        r = recover_last_good(self._write("t3.pdf", full[: x3 + 10]))
        self.assertEqual(r.end_offset, e2)

        # 无可用稿场景另用专门用例 test_corrupt_offset_reported_for_truncated_single_revision
        # 覆盖；这里再验证一次：信封完整但 xref 表截断时给出损坏位置
        single = PdfBuilder()
        s_body, _ = content_stream()
        single.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        single.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        single.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        single.add_object(4, s_body)
        sx, _ = single.save_revision(1)
        sx_marker = single.bytes().find(b"startxref")
        # 保留信封，只把 xref 表大部分内容截掉
        broken_single = single.bytes()[: sx + 12] + single.bytes()[sx_marker:]
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("t4.pdf", broken_single))
        self.assertGreaterEqual(ctx.exception.offset, sx)
        self.assertGreater(ctx.exception.bytes_read, 0)

    def test_bytes_read_counts_rereads_and_is_deterministic(self) -> None:
        b, _ = build_three_revision_pdf()
        path = self._write("a.pdf", b.bytes())
        r1 = recover_last_good(path)
        r2 = recover_last_good(path)
        self.assertEqual(r1.bytes_read, r2.bytes_read)  # 确定性

        # 读取器层面：重读同一位置必须重复计数
        with CountingReader(path) as rd:
            rd.seek(0)
            rd.read(10)
            rd.seek(0)
            rd.read(10)
            self.assertEqual(rd.bytes_read, 20)

        # 稿越多，判定读取量越大（链要重读）
        one = PdfBuilder()
        body, _ = content_stream()
        one.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        one.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        one.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        one.add_object(4, body)
        one.save_revision(1)
        r_one = recover_last_good(self._write("one.pdf", one.bytes()))
        self.assertLess(r_one.bytes_read, r1.bytes_read)

    def test_freed_referenced_object_is_missing(self) -> None:
        b, revs = build_three_revision_pdf()
        # 第四稿把内容流对象 6 释放，但页面仍引用它：第四稿必须被拒绝。
        # 第三稿自身仍完整（对象 6 在第三稿表内为在用且在第三稿字节范围内），
        # 因此最近可用稿回退到第三稿。
        b.free_object(6)
        b.save_revision(1, prev=revs[-1][0])
        path = self._write("freed.pdf", b.bytes())
        r = recover_last_good(path)
        self.assertEqual(r.end_offset, revs[2][1])  # 回退到第三稿
        self.assertEqual(r.data, b.bytes()[: revs[2][1]])

        # 再验证“已释放即缺失”的判定本身：唯一候选稿的 xref 中内容对象为 free，
        # 但页面仍引用它 —— 必须以 freed 错误拒绝
        single = PdfBuilder()
        s_body, _ = content_stream()
        single.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        single.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        single.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        single.add_object(4, s_body)
        single.free_object(4)  # 写入的是释放条目，页面仍指向 4
        single.save_revision(1)
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("freed_only.pdf", single.bytes()))
        self.assertIn("freed", ctx.exception.attempts[0]["error"])

    def test_eof_markers_inside_content_stream_are_plain_bytes(self) -> None:
        b = PdfBuilder()
        ops = b"%%EOF\nBT (x) Tj ET\nstartxref\n999\n%%EOF"
        body = b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"\nendstream"
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        x1, e1 = b.save_revision(1)
        # 第二稿继续正常增量
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 5 0 R >>")
        b.add_object(5, body)
        x2, _ = b.save_revision(1, prev=x1)
        e2 = b.revision_eof_ends[-1]
        r = recover_last_good(self._write("stream.pdf", b.bytes()))
        self.assertEqual(r.end_offset, e2)
        self.assertEqual(r.data, b.bytes()[:e2])

    def test_encrypted_revision_rejected_with_fallback(self) -> None:
        b, revs = build_three_revision_pdf()
        b.add_object(7, b"<< /Filter /Standard /V 2 /R 3 >>")
        b.save_revision(1, prev=revs[-1][0],
                        extra_trailer={b"/Encrypt": b"7 0 R"})
        r = recover_last_good(self._write("enc.pdf", b.bytes()))
        self.assertEqual(r.end_offset, revs[-1][1])  # 加密稿拒绝，取上一稿

    def test_xref_stream_revision_rejected(self) -> None:
        b = PdfBuilder()
        body, _ = content_stream()
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        x1, _ = b.save_revision(1)
        # 追加一个 xref 流修订并让 startxref 指向它
        off7 = len(b.buf)
        b.raw_append(
            b"7 0 obj\n<< /Type /XRef /Size 8 /Root 1 0 R /W [1 2 1] /Length 6 >>\n"
            b"stream\n00 00 00\nendstream\nendobj\n"
        )
        b.raw_append(b"startxref\n%d\n%%%%EOF\n" % off7)
        data = b.bytes()
        path = self._write("xs.pdf", data)

        # 完整文件：xref 流稿被拒，回退到传统表旧稿
        r = recover_last_good(path)
        self.assertEqual(r.end_offset, b.revision_eof_ends[0])

        # 抹掉旧稿的 startxref/%%EOF 信封，只留 xref 流这一候选稿
        old_sx = data.rfind(b"startxref", 0, off7)
        self.assertGreater(old_sx, 0)
        only_stream = data[:old_sx] + data[off7:]
        p2 = self._write("xs_only.pdf", only_stream)
        with self.assertRaises(NoGoodRevision) as ctx2:
            recover_last_good(p2)
        self.assertIn("traditional xref", ctx2.exception.attempts[0]["error"])

    def test_compressed_content_stream_rejected(self) -> None:
        b = PdfBuilder()
        raw = b"stream bytes"
        compressed = (b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(raw)
                      + raw + b"\nendstream")
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, compressed)
        x1, e1 = b.save_revision(1)
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("flt.pdf", b.bytes()))
        self.assertIn("compressed", ctx.exception.attempts[0]["error"])

    def test_multipage_rejected(self) -> None:
        b = PdfBuilder()
        body1, _ = content_stream(b"BT (p1) Tj ET")
        body2, _ = content_stream(b"BT (p2) Tj ET")
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body1)
        b.add_object(5, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 6 0 R >>")
        b.add_object(6, body2)
        b.save_revision(1)
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("two.pdf", b.bytes()))
        self.assertIn("exactly one page", ctx.exception.attempts[0]["error"])

    def test_wrong_object_offset_in_xref_rejected(self) -> None:
        b, revs = build_three_revision_pdf()
        data = bytearray(b.bytes())
        x3, _ = revs[-1]
        # 把第三稿 xref 中最后一个在用条目的偏移改成 0（每条严格 20 字节）
        marker = b"0000000000 00000 n\r\n"
        pos = bytes(data).rfind(b" n\r\n", x3, len(data))
        line_start = pos - 16  # 10 偏移 + 空格 + 5 代号 + 空格 = 17，pos 落在标记列
        data[line_start:line_start + 10] = b"0000000000"
        self.assertEqual(bytes(data[line_start:line_start + 20]), marker)
        r = recover_last_good(self._write("badoff.pdf", bytes(data)))
        self.assertEqual(r.end_offset, revs[1][1])

    def test_broken_prev_chain_falls_back(self) -> None:
        b, revs = build_three_revision_pdf()
        data = bytearray(b.bytes())
        x3, _ = revs[-1]
        old = (b" /Prev %d" % revs[1][0])
        new = (b" /Prev %0" + str(len(str(revs[1][0]))).encode() + b"d") % (revs[1][0] + 7)
        self.assertEqual(len(old), len(new))
        idx = data.find(old, x3)
        self.assertGreater(idx, 0)
        data[idx:idx + len(old)] = new
        r = recover_last_good(self._write("badprev.pdf", bytes(data)))
        self.assertEqual(r.end_offset, revs[1][1])

    def test_missing_endstream_rejected(self) -> None:
        b = PdfBuilder()
        ops = b"BT (x) Tj ET"
        broken = b"<< /Length %d >>\nstream\n" % len(ops) + ops  # 无 endstream
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, broken)
        b.save_revision(1)
        with self.assertRaises(NoGoodRevision):
            recover_last_good(self._write("noend.pdf", b.bytes()))

    def test_trailing_junk_excluded_from_end_offset(self) -> None:
        b, revs = build_three_revision_pdf()
        good_prefix = b.bytes()[: revs[-1][1]]
        data = b.bytes() + b"\nGARBAGE BYTES AFTER LAST EOF\n"
        r = recover_last_good(self._write("junk.pdf", data))
        self.assertEqual(r.end_offset, revs[-1][1])
        self.assertEqual(r.data, good_prefix)

    def test_not_pdf_and_no_envelope(self) -> None:
        p1 = self._write("x.bin", b"not a pdf at all")
        with self.assertRaises(InvalidRequest):
            recover_last_good(p1)
        p2 = self._write("y.pdf", b"%PDF-1.4\njust some bytes without markers")
        with self.assertRaises(InvalidRequest):
            recover_last_good(p2)

    def test_envelope_across_one_mib_chunk_boundary(self) -> None:
        # 构造 >1 MiB 的内容流，把 startxref 信封推过块边界
        b = PdfBuilder()
        padding = b"\x00" * (1 << 20)
        ops = b"BT (x) Tj ET" + padding
        body = b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"\nendstream"
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        x1, _ = b.save_revision(1)
        self.assertGreater(len(b.bytes()), 1 << 20)
        r = recover_last_good(self._write("big.pdf", b.bytes()))
        self.assertEqual(r.end_offset, b.revision_eof_ends[0])
        self.assertEqual(r.data, b.bytes()[: r.end_offset])

    def test_fake_markers_inside_binary_stream_ignored(self) -> None:
        # 二进制内容中包含多组 startxref/%%EOF 字样（含完整形状的伪信封）
        fake = b"\x01\x02startxref\n12345\n%%EOF\xff\xfe" * 3
        ops = b"BT (x) Tj ET" + fake
        body = b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"\nendstream"
        b = PdfBuilder()
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        b.save_revision(1)
        r = recover_last_good(self._write("fake.pdf", b.bytes()))
        # 伪信封指向的 12345 不是 xref 表，唯一真信封仍然胜出
        self.assertEqual(r.end_offset, b.revision_eof_ends[0])

    def test_no_good_revision_reports_earliest_corrupt_offset(self) -> None:
        # 两个候选稿都损坏：返回的 corrupt_offset 是各稿损坏点中最早的
        b = PdfBuilder()
        body, _ = content_stream()
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        x1, _ = b.save_revision(1)
        # 第二稿：新增对象 5，但其 xref 表随后被截断
        b.add_object(5, body)
        x2, _ = b.save_revision(1, prev=x1)
        full = b.bytes()
        sx1 = full.find(b"startxref")
        sx2 = full.find(b"startxref", sx1 + 1)
        # 拼接：第一稿截断表 + 第一信封；第二稿截断表 + 第二信封
        broken = full[: x1 + 12] + full[sx1:x2 + 12] + full[sx2:]
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("both.pdf", broken))
        self.assertEqual(len(ctx.exception.attempts), 2)
        offsets = [a["error_offset"] for a in ctx.exception.attempts]
        self.assertEqual(ctx.exception.offset, min(offsets))

    def test_corrupt_offset_reported_for_truncated_single_revision(self) -> None:
        b = PdfBuilder()
        body, _ = content_stream()
        b.add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        b.add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        b.add_object(3, b"<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 4 0 R >>")
        b.add_object(4, body)
        x1, e1 = b.save_revision(1)
        # 保留完整 startxref/%%EOF 信封，仅截断 xref 表主体：
        # 信封指向的表无法解析 -> 无可用稿，必须报告损坏位置
        sx_marker = b.bytes().find(b"startxref")
        broken = b.bytes()[: x1 + 12] + b.bytes()[sx_marker:]
        with self.assertRaises(NoGoodRevision) as ctx:
            recover_last_good(self._write("trunc.pdf", broken))
        self.assertGreaterEqual(ctx.exception.offset, x1)
        self.assertGreater(ctx.exception.bytes_read, 0)


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        b, revs = build_three_revision_pdf()
        cls.good = os.path.join(cls.tmp.name, "good.pdf")
        with open(cls.good, "wb") as f:
            f.write(b.bytes())
        cls.expected_end = revs[-1][1]
        bad = os.path.join(cls.tmp.name, "bad.pdf")
        with open(bad, "wb") as f:
            sx = b.bytes().find(b"startxref")
            f.write(b.bytes()[: revs[0][0] + 12] + b.bytes()[sx:])

        # 进程内起真实 HTTP 服务（独立线程 + 独立 socket）
        old_dir = server_mod.READONLY_DIR
        server_mod.READONLY_DIR = cls.tmp.name
        cls._old_dir = old_dir
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        server_mod.READONLY_DIR = cls._old_dir
        cls.tmp.cleanup()

    def _get(self, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        return resp, body

    def test_health(self) -> None:
        resp, body = self._get("/healthz")
        self.assertEqual(resp.status, 200)

    def test_recover_success_headers_and_body(self) -> None:
        resp, body = self._get("/recover?filename=good.pdf")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "application/pdf")
        self.assertEqual(int(resp.getheader("X-End-Offset")), self.expected_end)
        self.assertGreater(int(resp.getheader("X-Bytes-Read")), 0)
        self.assertEqual(len(body), self.expected_end)
        with open(self.good, "rb") as f:
            self.assertEqual(body, f.read()[: self.expected_end])

    def test_recover_corrupt_returns_offset(self) -> None:
        resp, body = self._get("/recover?filename=bad.pdf")
        self.assertEqual(resp.status, 422)
        import json
        payload = json.loads(body.decode())
        self.assertIn("corrupt_offset", payload)
        self.assertIn("bytes_read", payload)
        self.assertIsInstance(payload["attempts"], list)

    def test_missing_and_traversal(self) -> None:
        resp, _ = self._get("/recover?filename=nope.pdf")
        self.assertEqual(resp.status, 404)
        resp, _ = self._get("/recover?filename=../etc/passwd")
        self.assertEqual(resp.status, 400)
        resp, _ = self._get("/recover?filename=")
        self.assertEqual(resp.status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
