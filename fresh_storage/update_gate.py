"""Drain complete ASGI requests, including streaming bodies, before an update."""

import threading

from starlette.responses import JSONResponse


class UpdateGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.paused = False
        self.active = 0

    def pause(self, value):
        with self.lock:
            self.paused = value

    def snapshot(self):
        with self.lock:
            return {"paused": self.paused, "active_requests": self.active}


class UpdateGateMiddleware:
    def __init__(self, app, gate):
        self.app, self.gate = app, gate

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        with self.gate.lock:
            paused = self.gate.paused
            if not paused:
                self.gate.active += 1
        if paused:
            response = JSONResponse(
                {"detail": "Сервер обновляется. Повторите запрос немного позже."},
                status_code=503, headers={"Retry-After": "5", "Cache-Control": "no-store"},
            )
            return await response(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            with self.gate.lock:
                self.gate.active -= 1
