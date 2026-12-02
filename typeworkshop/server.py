"""Stdlib HTTP/JSON API for the 书院数字工房 type workshop.

Endpoints (all request/response bodies are JSON; UTF-8):

  GET  /                       human/API landing + endpoint manifest
  GET  /health                 liveness
  GET  /openapi.json          minimal endpoint description
  POST /solve                  solve a layout (pure; persists solution)
  POST /exhaust                brute-force exhaustive rerun (small box)
  POST /validate              validate a plan against an instance
  POST /install               confirm installation page-by-page (实装)
  POST /remove                simulated removal receipt (卸版回执)
  GET  /impressions            old installed sheets (旧印张查询, 按实装读取)
  GET  /impressions/<id>       one impression
  GET  /receipts              install/removal receipts with server seq
  GET  /blocks                 current box/mounted inventory
  POST /blocks/claim           atomic block claim (concurrency primitive)
  POST /reprint-batch          legal reprint batch + printing order (plan)
  POST /reprint-batch/execute  plan then install in the confirmed order
  POST /admin/seed             seed catalog + old pages (scenario fixtures)
  POST /admin/reset            wipe state (tests/demo)
  GET  /admin/state            full state snapshot

Common aliases: /api/<name>, /v1/<name>, plus /typeset, /mount, /unmount,
/sheets, /print-sheets.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

from . import ConflictError, InstanceError, NoSolution, WorkshopError, __version__
from .service import WorkshopService

log = logging.getLogger("typeworkshop.http")

API_MANIFEST = {
    "service": "shuyuan-digital-typeworkshop",
    "version": __version__,
    "protocol": "typeworkshop.plan/v1",
    "endpoints": [
        {"method": "GET", "path": "/health"},
        {"method": "POST", "path": "/solve", "aliases": ["/api/solve", "/v1/solve", "/typeset"]},
        {"method": "POST", "path": "/exhaust", "aliases": ["/api/exhaust", "/v1/exhaust"]},
        {"method": "POST", "path": "/validate", "aliases": ["/api/validate"]},
        {"method": "POST", "path": "/install", "aliases": ["/api/install", "/v1/install", "/mount", "/api/mount"]},
        {"method": "POST", "path": "/remove", "aliases": ["/api/remove", "/v1/remove", "/unmount", "/api/unmount"]},
        {"method": "GET", "path": "/impressions", "aliases": ["/api/impressions", "/sheets", "/api/sheets", "/print-sheets"]},
        {"method": "GET", "path": "/impressions/{id}"},
        {"method": "GET", "path": "/receipts", "aliases": ["/api/receipts"]},
        {"method": "GET", "path": "/blocks", "aliases": ["/api/blocks", "/inventory"]},
        {"method": "POST", "path": "/blocks/claim", "aliases": ["/api/blocks/claim", "/claim"]},
        {"method": "POST", "path": "/reprint-batch", "aliases": ["/api/reprint-batch", "/batch/reprint", "/reprint"]},
        {"method": "POST", "path": "/reprint-batch/execute", "aliases": ["/api/reprint-batch/execute"]},
        {"method": "POST", "path": "/admin/seed"},
        {"method": "POST", "path": "/admin/reset"},
        {"method": "GET", "path": "/admin/state"},
    ],
}

LANDING_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>书院数字工房 · 木活字整版排印服务</title>
<style>body{font-family:system-ui,"Noto Sans CJK SC",sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;line-height:1.7;color:#1f2937}
code,pre{background:#f3f4f6;border-radius:6px}code{padding:.1em .4em}pre{padding:1rem;overflow:auto}
h1{border-bottom:3px solid #7c2d12;padding-bottom:.4rem}h2{color:#7c2d12;margin-top:2rem}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #d1d5db;padding:.4rem .6rem;text-align:left}
.ok{color:#166534}.bad{color:#991b1b}</style></head><body>
<h1>书院数字工房 · 模拟木活字整版排印</h1>
<p>HTTP 求解 / 逐页实装 / 卸版回执 / 旧印张查询 / 补印批次与开印次序。纯 Python 标准库实现，结构化字形（字符＋格宽＋首选标记），不依赖字体。</p>
<p>健康检查：<a href="/health">GET /health</a>　接口清单：<a href="/openapi.json">GET /openapi.json</a>　状态：<a href="/admin/state">GET /admin/state</a></p>
<h2>最小调用</h2>
<pre>curl -s -X POST http://localhost:8000/solve \\
  -H 'Content-Type: application/json' \\
  -d @examples/small_box.json | python3 -m json.tool</pre>
<h2>生命周期</h2>
<pre># 1) 求解（返回 solution_id 与逐页排版）
curl -X POST localhost:8000/solve -d @small_box.json -H 'Content-Type: application/json'
# 2) 逐页确认实装（占用字块，返回实装回执与服务器序号）
curl -X POST localhost:8000/install -H 'Content-Type: application/json' \\
  -d '{"solution_id":"SOL-...","page":1,"idempotency_key":"job-1-p1"}'
# 3) 凭卸版回执归还字块到公用盒
curl -X POST localhost:8000/remove -H 'Content-Type: application/json' \\
  -d '{"impression_id":"IMP-...","idempotency_key":"rm-1"}'
# 4) 按实装查询旧印张
curl localhost:8000/impressions
# 5) 小字盒全枚举复跑
python3 -m typeworkshop exhaust examples/small_box.json</pre>
<h2>优化目标（严格字典序）</h2>
<ol><li>最少页数；</li><li>最少非首选字形；</li>
<li>按阅读顺序比较行断点（各行独占尾端全局偏移元组，先出现更早断点者胜）；</li>
<li>字块编号序列（自然序排名元组，字典序最小）。</ol>
<h2>主要端点</h2>
<table><tr><th>方法</th><th>路径</th><th>说明</th></tr>
<tr><td>POST</td><td><code>/solve</code></td><td>求解整版；无解返回 <code>ok:false</code> 与原因码（字形稀缺/版面限制等）</td></tr>
<tr><td>POST</td><td><code>/exhaust</code></td><td>小字盒完整穷举复跑，含枚举统计与最优键</td></tr>
<tr><td>POST</td><td><code>/validate</code></td><td>独立校验任意 plan</td></tr>
<tr><td>POST</td><td><code>/install</code></td><td>实装确认（<code>page</code> 可指定页/列表/all）；并发争用返回 409</td></tr>
<tr><td>POST</td><td><code>/remove</code></td><td>卸版回执，字块归还公用盒</td></tr>
<tr><td>GET</td><td><code>/impressions</code></td><td>旧印张查询，读取服务器记录的实装快照</td></tr>
<tr><td>GET</td><td><code>/receipts</code></td><td>实装/卸版回执及服务器确认序号</td></tr>
<tr><td>GET</td><td><code>/blocks</code></td><td>字块盒库存与上机占用</td></tr>
<tr><td>POST</td><td><code>/blocks/claim</code></td><td>原子领取字块（并发测试原语）</td></tr>
<tr><td>POST</td><td><code>/reprint-batch</code></td><td>补印批次规划：合法排版＋开印次序，只用已确认归还/在盒字块</td></tr>
<tr><td>POST</td><td><code>/reprint-batch/execute</code></td><td>按次序实装执行批次</td></tr>
<tr><td>POST</td><td><code>/admin/seed</code> / <code>/admin/reset</code></td><td>场景播种 / 状态重置</td></tr></table>
<p>完整字段契约见仓库 <code>README.md</code> 与 <code>examples/</code>。</p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = f"TypeWorkshop/{__version__}"
    service: WorkshopService = None  # injected by make_server

    # silence default access logs into our logger
    def log_message(self, fmt, *args):  # noqa: N802
        log.info("%s - %s", self.address_string(), fmt % args)

    # -- response helpers --------------------------------------------------
    def _send_json(self, obj: Any, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise InstanceError(f"请求体不是合法 JSON：{e}")
        if not isinstance(data, dict):
            raise InstanceError("请求体 JSON 必须是对象")
        return data

    # -- routing ----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path).rstrip("/") or "/"
            q = parse_qs(parsed.query)
            if path == "/":
                accept = self.headers.get("Accept", "")
                if "application/json" in accept:
                    self._send_json(API_MANIFEST)
                else:
                    self._send_html(LANDING_HTML)
                return
            if path in ("/health", "/healthz", "/api/health"):
                self._send_json({"ok": True, "service": "typeworkshop",
                                 "version": __version__, "time": _now_iso()})
                return
            if path in ("/openapi.json", "/api/openapi.json"):
                self._send_json(API_MANIFEST)
                return
            if path in ("/impressions", "/api/impressions", "/sheets",
                        "/api/sheets", "/print-sheets", "/api/print-sheets"):
                self._send_json(self.service.impressions({
                    "status": q.get("status", [None])[0],
                    "job_id": q.get("job_id", [None])[0],
                    "include_removed": q.get("include_removed", ["true"])[0],
                }))
                return
            if path.startswith("/impressions/") or path.startswith("/api/impressions/"):
                iid = path.rsplit("/", 1)[-1]
                self._send_json(self.service.impression(iid))
                return
            if path in ("/receipts", "/api/receipts"):
                self._send_json(self.service.receipts({"limit": q.get("limit", ["200"])[0]}))
                return
            if path in ("/blocks", "/api/blocks", "/inventory", "/api/inventory"):
                self._send_json(self.service.inventory())
                return
            if path in ("/admin/state", "/api/admin/state"):
                self._send_json(self.service.state())
                return
            self._send_json({"ok": False, "code": "NOT_FOUND",
                             "reason": f"未知路径 {path}"}, status=404)
        except WorkshopError as e:
            self._handle_workshop_error(e)
        except Exception as e:  # pragma: no cover - defensive
            log.error("GET %s failed: %s\n%s", self.path, e, traceback.format_exc())
            self._send_json({"ok": False, "code": "INTERNAL", "reason": str(e)},
                            status=500)

    def do_POST(self):  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path).rstrip("/")
            body = self._read_json()
            svc = self.service

            if path in ("/solve", "/api/solve", "/v1/solve", "/typeset",
                        "/api/typeset"):
                try:
                    plan = svc.solve(body)
                    self._send_json(plan)
                except NoSolution as e:
                    self._send_json(e.to_dict(), status=200)
                return
            if path in ("/exhaust", "/api/exhaust", "/v1/exhaust"):
                try:
                    report = svc.exhaust(body=body)
                    self._send_json(report, status=200 if report.get("ok") else 422)
                except NoSolution as e:
                    self._send_json(e.to_dict(), status=200)
                return
            if path in ("/validate", "/api/validate", "/v1/validate"):
                self._send_json(svc.validate(body))
                return
            if path in ("/install", "/api/install", "/v1/install", "/mount",
                        "/api/mount", "/实装"):
                self._send_json(svc.install(body), status=201)
                return
            if path in ("/remove", "/api/remove", "/v1/remove", "/unmount",
                        "/api/unmount", "/卸版"):
                self._send_json(svc.remove(body))
                return
            if path in ("/blocks/claim", "/api/blocks/claim", "/claim",
                        "/api/claim"):
                self._send_json(svc.claim(body), status=201)
                return
            if path in ("/reprint-batch", "/api/reprint-batch", "/batch/reprint",
                        "/reprint", "/api/reprint"):
                self._send_json(svc.reprint_batch(body, execute=False))
                return
            if path in ("/reprint-batch/execute",
                        "/api/reprint-batch/execute", "/batch/reprint/execute"):
                self._send_json(svc.reprint_batch(body, execute=True))
                return
            if path in ("/admin/seed", "/api/admin/seed"):
                self._send_json(svc.seed(body))
                return
            if path in ("/admin/reset", "/api/admin/reset"):
                self._send_json(svc.reset())
                return
            self._send_json({"ok": False, "code": "NOT_FOUND",
                             "reason": f"未知路径 {path}"}, status=404)
        except WorkshopError as e:
            self._handle_workshop_error(e)
        except Exception as e:  # pragma: no cover - defensive
            log.error("POST %s failed: %s\n%s", self.path, e, traceback.format_exc())
            self._send_json({"ok": False, "code": "INTERNAL", "reason": str(e),
                             "trace": traceback.format_exc(limit=3)}, status=500)

    def _handle_workshop_error(self, e: WorkshopError):
        if isinstance(e, ConflictError) or e.code == "BLOCK_ALREADY_MOUNTED" \
                or e.code == "CONFLICT":
            status = 409
        elif isinstance(e, InstanceError) or e.code == "INVALID_INPUT":
            status = 400
        elif e.code in ("IMPRESSION_NOT_FOUND", "SOLUTION_NOT_FOUND",
                        "RECEIPT_NOT_FOUND", "NOT_FOUND"):
            status = 404
        elif e.code in ("SEARCH_SPACE_TOO_LARGE", "NO_FEASIBLE_PLAN"):
            status = 422
        else:
            status = 422
        self._send_json(e.to_dict(), status=status)


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def make_server(host: str = "0.0.0.0", port: int = 8000,
                db_path: str | None = None,
                service: WorkshopService | None = None) -> ThreadingHTTPServer:
    svc = service or WorkshopService(db_path=db_path)
    handler = type("BoundHandler", (Handler,), {"service": svc})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None):
    import argparse
    parser = argparse.ArgumentParser(description="书院数字工房 HTTP 服务")
    parser.add_argument("--host", default=os.environ.get("TYPEWORKSHOP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT") or
                                    os.environ.get("TYPEWORKSHOP_PORT") or 8000))
    parser.add_argument("--db", default=os.environ.get(
        "TYPEWORKSHOP_DB", "/workspace/state/workshop.db"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    httpd = make_server(args.host, args.port, db_path=args.db)
    log.info("书院数字工房 HTTP 服务监听 http://%s:%d  (db=%s)",
             args.host, args.port, args.db)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
