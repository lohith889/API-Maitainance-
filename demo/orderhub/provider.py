"""Six fake provider APIs on one local server, each switchable between v1 and v2.

    python -m demo.orderhub serve            (http://127.0.0.1:8770)

GET  /<api>/<route>         the API's response at its current version
GET  /__admin/versions      {"shipping": "v1", ...}
POST /__admin/version       {"api": "tax", "version": "v2"}
POST /__admin/reset         every API back to v1
GET  /healthz
"""

from __future__ import annotations

from fastapi import Body, FastAPI, HTTPException

from demo.orderhub.incidents import INCIDENTS


def create_app() -> FastAPI:
    app = FastAPI(title="Order Hub providers", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.versions = {api: "v1" for api in INCIDENTS}

    def serve(api):
        incident = INCIDENTS[api]

        def handler():
            return incident.v2 if app.state.versions[api] == "v2" else incident.v1

        handler.__name__ = f"{api}_{incident.route.strip('/')}"
        return handler

    for api, incident in INCIDENTS.items():
        app.get(f"/{api}{incident.route}")(serve(api))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/__admin/versions")
    def versions():
        return app.state.versions

    @app.post("/__admin/version")
    def set_version(body: dict = Body(...)):  # noqa: B008
        api, version = body.get("api"), body.get("version")
        if api not in INCIDENTS or version not in ("v1", "v2"):
            raise HTTPException(422, f"unknown api or version: {api!r} {version!r}")
        app.state.versions[api] = version
        return app.state.versions

    @app.post("/__admin/reset")
    def reset():
        app.state.versions = {api: "v1" for api in INCIDENTS}
        return app.state.versions

    return app


app = create_app()
