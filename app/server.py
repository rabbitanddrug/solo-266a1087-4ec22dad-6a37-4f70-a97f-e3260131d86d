# -*- coding: utf-8 -*-
"""只读 PDF 恢复 API。

GET /healthz  存活探针
GET /recover?filename=<文件名>
    成功：200，application/pdf，原始字节为最后可用稿前缀，响应头携带
          X-End-Offset、X-Bytes-Read。
    失败：JSON（400/404/422），无可用稿时 422 并给出损坏字节位置。
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .recovery import (
    InvalidRequest,
    NoGoodRevision,
    recover_last_good,
)

READONLY_DIR = os.environ.get("PDF_READONLY_DIR", "/data/readonly")


def _safe_resolve(filename: str) -> str:
    """把文件名限制在只读目录内，拒绝路径分隔与穿越。"""

    if not filename:
        raise ValueError("filename is required")
    if "\x00" in filename:
        raise ValueError("invalid filename")
    # 只允许普通文件名：禁止任何目录成分与绝对路径
    if filename in (".", "..") or "/" in filename or "\\" in filename:
        raise ValueError("only plain filenames are allowed")
    base = os.path.realpath(READONLY_DIR)
    target = os.path.realpath(os.path.join(base, filename))
    if os.path.dirname(target) != base or not os.path.isfile(target):
        raise FileNotFoundError(filename)
    return target


class Handler(BaseHTTPRequestHandler):
    server_version = "PDFRecovery/1.0"

    def log_message(self, fmt: str, *args: object) -> None:  # 安静一点
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (stdlib 命名)
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        if parsed.path != "/recover":
            self._send_json(404, {"error": "not found"})
            return

        qs = parse_qs(parsed.query)
        filename = (qs.get("filename") or [""])[0]
        try:
            path = _safe_resolve(filename)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": "file not found", "filename": filename})
            return

        try:
            result = recover_last_good(path)
        except FileNotFoundError:
            self._send_json(404, {"error": "file not found", "filename": filename})
            return
        except PermissionError:
            self._send_json(403, {"error": "permission denied", "filename": filename})
            return
        except OSError as exc:
            self._send_json(500, {"error": f"read error: {exc.__class__.__name__}"})
            return
        except InvalidRequest as exc:
            self._send_json(422, {
                "error": str(exc),
                "filename": filename,
            })
            return
        except NoGoodRevision as exc:
            self._send_json(422, {
                "error": "no usable revision",
                "detail": exc.message,
                "corrupt_offset": exc.offset,
                "bytes_read": exc.bytes_read,
                "attempts": exc.attempts,
                "filename": filename,
            })
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(result.data)))
        self.send_header("X-End-Offset", str(result.end_offset))
        self.send_header("X-Bytes-Read", str(result.bytes_read))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{os.path.basename(path)}"',
        )
        self.end_headers()
        self.wfile.write(result.data)


def build_server(host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    host = os.environ.get("HTTP_HOST", "0.0.0.0")
    port = int(os.environ.get("HTTP_PORT", "8080"))
    os.makedirs(READONLY_DIR, exist_ok=True)
    server = build_server(host, port)
    print(f"PDF recovery service listening on {host}:{port}, dir={READONLY_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
