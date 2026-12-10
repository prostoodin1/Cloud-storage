import asyncio

from fastapi import HTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"


class SecurityMiddleware:
    """Stream limits without BaseHTTPMiddleware's receive task/exception groups."""

    def __init__(self, app, settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)

        async def secured_send(message):
            if message["type"] == "http.response.start":
                result = MutableHeaders(scope=message)
                result["X-Content-Type-Options"] = "nosniff"
                result["Referrer-Policy"] = "no-referrer"
                result["Cache-Control"] = "no-store"
                result.setdefault("Content-Security-Policy", CSP)
            await send(message)

        async def reject(status, message):
            await JSONResponse({"detail": message}, status_code=status)(
                scope, receive, secured_send
            )

        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            origin = headers.get("origin")
            if (origin and origin != self.settings.origin) or headers.get(
                "sec-fetch-site"
            ) == "cross-site":
                return await reject(403, "Запрос с другого сайта запрещён")
        limit = (
            self.settings.max_chunk_bytes
            if scope["method"] == "PUT" and scope["path"].startswith("/api/uploads/")
            else 16384
        )
        try:
            size = int(headers.get("content-length", "0"))
        except ValueError:
            return await reject(400, "Некорректный размер запроса")
        if size < 0 or size > limit:
            return await reject(413, "Запрос слишком большой")
        received = 0

        async def bounded_receive():
            nonlocal received
            try:
                message = await asyncio.wait_for(receive(), timeout=self.settings.receive_timeout)
            except TimeoutError:
                raise HTTPException(
                    408, "Передача остановилась. Загрузку можно продолжить"
                ) from None
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, "Запрос слишком большой")
            return message

        await self.app(scope, bounded_receive, secured_send)
