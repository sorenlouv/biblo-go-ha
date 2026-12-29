"""First-run UI on the admin-only ingress panel. No HA credentials or writes."""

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


def application(users):
    @web.middleware
    async def ingress(request, handler):
        user = request.headers.get("X-Remote-User-Name")
        if (request.remote != "172.30.32.2" or not user
                or not request.headers.get("X-Remote-User-Id")
                or (users and user not in users)):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.update(HEADERS)
        return response

    app = web.Application(middlewares=[ingress], client_max_size=65536)
    register_setup(app, users)
    return app


def register_setup(app, users, *, profiles=False):
    """The same admin form runs at first install and from the shelf's account menu."""
    page = "/profiles" if profiles else "/"

    async def asset(request):
        name = {page: "setup.html", "/setup.js": "setup.js", "/setup.css": "setup.css"}
        return web.FileResponse(HERE / name[request.path])

    async def identity(request):
        identity = {"username": request.headers["X-Remote-User-Name"],
                    "id": request.headers.get("X-Remote-User-Id")}
        if profiles:
            identity["profiles"] = [profile.id for profile in settings.PROFILES]
        return web.json_response(identity)

    async def validate(request):
        if request.content_type != "application/json":
            raise web.HTTPForbidden()
        try:
            if profiles:
                # The player limits ordinary control requests to 2 KiB.
                request = request.clone(client_max_size=65536)
            proposed = await request.json()
            settings.validate(proposed)
            if proposed["users"] != (users or [request.headers["X-Remote-User-Name"]]):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError):
            raise web.HTTPBadRequest() from None
        return web.json_response({"valid": True})

    for route in (page, "/setup.css", "/setup.js"):
        app.router.add_get(route, asset)
    app.router.add_get("/identity", identity)
    app.router.add_post("/validate", validate)


if __name__ == "__main__":
    web.run_app(application(settings.USERS), host="172.30.32.1", port=8973, access_log=None, print=None)
