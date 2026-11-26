"""Keep the clear operation exclusive with requests and their background writes."""

import asyncio

from starlette.responses import JSONResponse


class LibraryMutationMiddleware:
    def __init__(self, app):
        self.app = app
        self.writers = 0
        self.clearing = False
        self.idle = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        path = scope["path"].rstrip("/")
        method = scope["method"]
        clear = method == "POST" and path == "/admin/clear-all"
        writes = (
            method == "POST" and (path.startswith(("/papers/", "/pipeline/")) or path == "/agent/chat")
            or method == "DELETE" and path.startswith("/papers/")
        )
        if not (clear or writes):
            return await self.app(scope, receive, send)
        if self.clearing:
            response = JSONResponse({"detail": "文献库正在清空，请稍后重试。"}, status_code=409)
            return await response(scope, receive, send)

        if clear:
            self.clearing = True
            try:
                if self.writers:
                    self.idle = asyncio.Event()
                    await self.idle.wait()
                return await self.app(scope, receive, send)
            finally:
                self.idle = None
                self.clearing = False

        # ASGI 调用在响应的 BackgroundTasks 完成后才返回。
        self.writers += 1
        try:
            return await self.app(scope, receive, send)
        finally:
            self.writers -= 1
            if not self.writers and self.idle is not None:
                self.idle.set()
