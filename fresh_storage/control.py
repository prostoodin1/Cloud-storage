"""Owner-only control listener: loopback, random port and per-process bearer token."""

import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .database import now, opaque


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + opaque() + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class LocalControl:
    def __init__(self, app, server, settings):
        self.app, self.server, self.settings = app, server, settings
        self.path = settings.directory.resolve() / ".server" / "runtime.json"
        self.token = opaque()
        control = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, *args):
                pass

            def send_json(self, status, value):
                body = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def allowed(self):
                supplied = self.headers.get("Authorization", "")
                return not self.headers.get("Origin") and secrets.compare_digest(
                    supplied.encode("utf-8"), ("Bearer " + control.token).encode("utf-8")
                )

            def do_GET(self):
                if not self.allowed():
                    return self.send_json(403, {"error": "Local owner authentication required"})
                if self.path != "/status":
                    return self.send_json(404, {})
                try:
                    self.send_json(200, control.snapshot())
                except Exception:
                    self.send_json(503, {"error": "Не удалось прочитать состояние сервера"})

            def do_POST(self):
                if not self.allowed():
                    return self.send_json(403, {"error": "Local owner authentication required"})
                if self.path == "/stop":
                    self.send_json(200, {"state": "stopping"})
                    control.server.should_exit = True
                    return
                if self.path in {"/pause-update", "/resume-update"}:
                    if self.path == "/resume-update" and getattr(
                        control.app.state, "update_probe", False
                    ):
                        try:
                            control.app.state.files.recover()
                            control.app.state.update_probe = False
                        except Exception:
                            return self.send_json(
                                503, {"error": "Восстановление файлов ещё не завершено"}
                            )
                    control.app.state.update_gate.pause(self.path == "/pause-update")
                    self.send_json(200, control.app.state.update_gate.snapshot())
                    return
                if self.path != "/user":
                    return self.send_json(404, {})
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 4096:
                        raise ValueError()
                    value = json.loads(self.rfile.read(size))
                    ident, enabled = value["id"], value["enabled"]
                    if not re.fullmatch("[a-f0-9]{32}", ident) or type(enabled) is not bool:
                        raise ValueError()
                    with control.app.state.db.transaction() as db:
                        if not db.execute(
                            "UPDATE users SET enabled=?,approved=CASE WHEN ?=1 THEN 1 ELSE approved END WHERE id=?",
                            (int(enabled), int(enabled), ident),
                        ).rowcount:
                            raise ValueError()
                        if not enabled:
                            db.execute("DELETE FROM sessions WHERE user=?", (ident,))
                            db.execute("UPDATE shares SET revoked=1 WHERE owner=?", (ident,))
                    self.send_json(200, {"ok": True})
                except Exception:
                    self.send_json(400, {"error": "Не удалось изменить доступ пользователя"})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        atomic_json(
            self.path,
            {
                "pid": os.getpid(),
                "port": self.http.server_port,
                "token": self.token,
                "version": __version__,
            },
        )

    def snapshot(self):
        with self.app.state.db.connect() as db:
            users = [
                dict(row)
                for row in db.execute(
                    "SELECT id,email,enabled,verified,approved FROM users ORDER BY (verified=1 AND enabled=1 AND approved=0) DESC,created LIMIT 200"
                )
            ]
            total_users = db.execute("SELECT count(*) FROM users").fetchone()[0]
            transfers = [
                dict(row)
                for row in db.execute(
                    "SELECT id,name,size,received FROM uploads WHERE state='uploading' ORDER BY created LIMIT 100"
                )
            ]
            sessions = db.execute(
                "SELECT count(DISTINCT user) FROM sessions WHERE expires>?", (now(),)
            ).fetchone()[0]
            used = db.execute("SELECT coalesce(sum(size),0) FROM entries").fetchone()[0]
        return {
            "state": "stopping"
            if self.server.should_exit
            else ("running" if self.server.started else "starting"),
            "version": __version__,
            "update_gate": self.app.state.update_gate.snapshot(),
            "users": users,
            "total_users": total_users,
            "transfers": transfers,
            "sessions": sessions,
            "used": used,
            "url": self.settings.origin,
            "name": self.settings.name,
            "mesh": self.app.state.mesh_node.snapshot()
            if hasattr(self.app.state, "mesh_node")
            else None,
            "public_tunnel": self.app.state.public_tunnel.snapshot()
            if hasattr(self.app.state, "public_tunnel")
            else None,
        }

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=3)
        try:
            if json.loads(self.path.read_text(encoding="utf-8")).get("token") == self.token:
                self.path.unlink()
        except (OSError, ValueError):
            pass
