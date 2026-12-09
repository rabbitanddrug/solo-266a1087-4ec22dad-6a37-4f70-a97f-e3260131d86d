# -*- coding: utf-8 -*-
"""生成演示用的增量更新 PDF（三稿有效 + 第四稿写坏）。

用法：python3 -I scripts/make_demo.py [输出路径]
脚本与样本目录分离，仅写指定输出文件。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.pdfbuild import PdfBuilder, build_three_revision_pdf, content_stream  # noqa: E402


def main() -> int:
    out = sys.argv[1] if len(sys.argv) > 1 else "samples/demo.pdf"
    b, revs = build_three_revision_pdf()
    # 第四稿：内容流对象被释放但页面仍引用它 —— 服务应回退到第三稿
    b.free_object(6)
    b.save_revision(1, prev=revs[-1][0])
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "wb") as f:
        f.write(b.bytes())
    print(f"wrote {out} ({len(b.bytes())} bytes)")
    print("usable revision end offsets:", revs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
