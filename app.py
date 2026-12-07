#!/usr/bin/env python3
"""Servidor local do Contexto de Voto.

Escuta apenas em 127.0.0.1, não guarda nada em disco e não faz chamadas externas.
Uso:  .venv/bin/python app.py [--porta 8765] [--sem-navegador]
"""
import argparse
import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "docs")
sys.path.insert(0, os.path.join(STATIC, "py"))

from anonymizer import CATEGORIES, clear_cache  # noqa: E402
from builder import build  # noqa: E402
from extractors import ExtractionError, extract  # noqa: E402
MAX_UPLOAD = 150 * 1024 * 1024

TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json",
         ".wasm": "application/wasm", ".py": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8"}

CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "ContextoVoto"
    sys_version = ""

    def log_message(self, fmt, *args):  # não registra conteúdo, só método/rota/status
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/":
            path = "/index.html"
        if path == "/api/categorias":
            return self._json(200, CATEGORIES)
        full = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        with open(full, "rb") as f:
            self._send(200, f.read(), TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Requested-By") != "contexto-voto":
            return self._send(403, b"forbidden", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            return self._json(413, {"error": "Arquivo grande demais (limite 150 MB)."})
        data = self.rfile.read(length)
        try:
            if self.path == "/api/extract":
                name = unquote(self.headers.get("X-Filename") or "arquivo")
                return self._json(200, extract(name, data))
            if self.path == "/api/build":
                return self._json(200, build(json.loads(data.decode("utf-8"))))
            if self.path == "/api/reset":
                clear_cache()
                return self._json(200, {"ok": True})
            return self._json(404, {"error": "rota desconhecida"})
        except ExtractionError as e:
            return self._json(422, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": f"Erro ao processar: {type(e).__name__}: {e}"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--porta", type=int, default=8765)
    ap.add_argument("--sem-navegador", action="store_true")
    a = ap.parse_args()
    srv = None
    for porta in range(a.porta, a.porta + 10):      # se a porta estiver ocupada, tenta as seguintes
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", porta), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit(f"Não foi possível abrir nenhuma porta entre {a.porta} e {a.porta + 9}.")
    url = f"http://127.0.0.1:{porta}/"
    print(f"Contexto de Voto rodando em {url}  (Ctrl+C para encerrar)")
    if not a.sem_navegador:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
