"""First-run UI on the admin-only ingress panel. No HA credentials or writes."""

import json
from pathlib import Path

from aiohttp import web

import settings

HERE = Path(__file__).parent
HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'; "
                               "base-uri 'none'; form-action 'none'; object-src 'none'",
}


def application(options):
    @web.middleware
    async def ingress(request, handler):
        user = request.headers.get("X-Remote-User-Name")
        if (request.remote != "172.30.32.2" or not user
                or not request.headers.get("X-Remote-User-Id")
                or (options.get("users") and user not in options["users"])):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.update(HEADERS)
        return response

    async def asset(request):
        name = {"/": "setup.html", "/setup.js": "setup.js", "/setup.css": "setup.css"}
        return web.FileResponse(HERE / name[request.path])

    async def identity(request):
        return web.json_response({"username": request.headers["X-Remote-User-Name"],
                                  "id": request.headers["X-Remote-User-Id"]})

    async def validate(request):
        if request.content_type != "application/json":
            raise web.HTTPForbidden()
        try:
            proposed = await request.json()
            settings.validate(proposed)
            if proposed["users"] != (options.get("users") or [request.headers["X-Remote-User-Name"]]):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError):
            raise web.HTTPBadRequest() from None
        return web.json_response({"valid": True})

    app = web.Application(middlewares=[ingress], client_max_size=65536)
    for route in ("/", "/setup.css", "/setup.js"):
        app.router.add_get(route, asset)
    app.router.add_get("/identity", identity)
    app.router.add_post("/validate", validate)
    return app


if __name__ == "__main__":
    options = json.loads(Path("/tmp/biblo/options.json").read_text())
    web.run_app(application(options), host="172.30.32.1", port=8973, access_log=None, print=None)
