#!/usr/bin/env python3
"""Start a private, loopback-only demo. No dependencies outside Python 3.10+."""

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from post.crm import CRM, out
from post.demo import FAULT, SAMPLES, sample
from post.engine import Engine
from post.model import Local, OpenAI
from post.spool import Spool

ROOT = Path(__file__).resolve().parent


def app(engine, port):
    resources = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
    }
    for subset in ("latin", "cyrillic"):
        font = f"inter-{subset}-wght-normal.woff2"
        resources["/" + font] = (font, "font/woff2")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def end_headers(self):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
            )
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def validhost(self):
            return self.headers.get("Host") in (
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            )

        def do_GET(self):
            if not self.validhost():
                return out(self, 403, {})
            path = urlsplit(self.path).path
            if path == "/api/state":
                try:
                    return out(self, 200, engine.state())
                except (OSError, ValueError):
                    return out(self, 503, {"error": "CRM недоступна для сверки. Письма сохранены."})
            if path not in resources:
                return out(self, 404, {})
            file, ct = resources[path]
            raw = (ROOT / "web" / file).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if (
                not self.validhost()
                or self.headers.get("Origin") not in (None, "http://" + self.headers["Host"])
                or self.headers.get("X-Post-Action") != "1"
                or self.headers.get_content_type() != "application/json"
            ):
                return out(
                    self, 403, {"error": "Действие доступно только из локального интерфейса"}
                )
            if self.path != "/api/action":
                return out(self, 404, {})
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 1 <= n <= 8192:
                    raise ValueError("Слишком большой запрос")
                data = json.loads(self.rfile.read(n))
                action = data["action"]
                i = data.get("id")
                if action == "repeat":
                    raw = sample(SAMPLES[0])
                    with engine.conn() as c:
                        if not c.execute("SELECT 1 FROM mail WHERE raw=?", (raw,)).fetchone():
                            raise ValueError("Нужен стартовый набор писем")
                    i = engine.ingest(raw)
                elif action == "fault":
                    i = engine.ingest(sample(FAULT), True)
                    engine.process(i)
                elif type(i) is not int or not (1 <= i < 2**63):
                    raise ValueError("Укажите номер письма")
                elif action in ("accept", "dismiss", "reopen"):
                    engine.decide(i, action, data.get("email"), data.get("quote"))
                elif action == "redrive":
                    engine.redrive(i)
                elif action == "retry":
                    if engine.record(i)["status"] != "retry":
                        raise ValueError("Повтор не требуется")
                    engine.process(i, True)
                else:
                    raise ValueError("Неизвестное действие")
                out(self, 200, {"id": i, "state": engine.state()})
            except (ValueError, TypeError, KeyError, RecursionError) as e:
                out(self, 400, {"error": str(e)[:150]})
            except OSError:
                out(self, 503, {"error": "Сервис недоступен. Проверьте очередь перед повтором."})

    return ThreadingHTTPServer(("127.0.0.1", port), H)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port", type=int, default=8790)
    p.add_argument("--data", type=Path, default=ROOT / ".demo-v2")
    p.add_argument("--model", choices=["rules", "openai"], default="rules")
    p.add_argument("--import-dir", type=Path, help="Импорт локальных .eml на старте")
    p.add_argument("--empty", action="store_true", help="Не загружать примеры")
    args = p.parse_args()
    if args.model == "openai" and not os.getenv("OPENAI_API_KEY"):
        p.error("OPENAI_API_KEY не задан; используйте локальный --model rules.")
    args.data.mkdir(parents=True, exist_ok=True)
    crm = CRM(args.data / "crm.sqlite3")
    engine = Engine(args.data / "mail.sqlite3", crm, Local() if args.model == "rules" else OpenAI())
    if not args.empty:
        engine.seed()
    if args.import_dir:
        if not args.import_dir.is_dir():
            p.error("Укажите каталог с .eml")
        for file in sorted(args.import_dir.glob("*.eml")):
            if not file.is_file() or file.is_symlink():
                continue
            try:
                with file.open("rb") as f:
                    raw = f.read(1024 * 1024 + 1)
                engine.ingest(raw)
            except (ValueError, OSError) as exc:
                print("Файл не импортирован:", file.name, str(exc), file=sys.stderr)
        engine.tick()
    spool = Spool(args.data / "mailbox", engine)
    srv = app(engine, args.port)
    stop = threading.Event()

    def worker():
        while not stop.wait(1):
            try:
                spool.poll()
                engine.tick()
            except Exception as e:
                print("Обработчик временно недоступен:", type(e).__name__, file=sys.stderr)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    print(f"flow · http://127.0.0.1:{srv.server_port} · {engine.model.name}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
        th.join(2)
        crm.close()


if __name__ == "__main__":
    main()
