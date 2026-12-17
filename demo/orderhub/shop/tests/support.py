"""Replays recorded provider responses offline: a stand-in for the httpx package in tests."""

import contextlib
import copy
import sys
import types

PAYLOADS = {}


class Response:
    def __init__(self, url, data):
        self.url = url
        self._data = data
        self.status_code = 404 if data is None else 200

    def json(self):
        return copy.deepcopy(self._data)

    def raise_for_status(self):
        if self._data is None:
            raise RuntimeError(f"no recorded response for {self.url}")
        return self


def _lookup(url):
    url = str(url).split("?", 1)[0]
    return Response(url, PAYLOADS.get(url))


def get(url, **kwargs):
    return _lookup(url)


class Client:
    def __init__(self, base_url="", **kwargs):
        self.base_url = str(base_url).rstrip("/")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def get(self, url, **kwargs):
        url = str(url)
        return _lookup(self.base_url + url if url.startswith("/") else url)


class AsyncClient(Client):
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aclose(self):
        pass

    async def get(self, url, **kwargs):
        return Client.get(self, url)


_module = types.ModuleType("httpx")
_module.get, _module.Client, _module.AsyncClient = get, Client, AsyncClient
_module.Response = Response
sys.modules["httpx"] = _module


@contextlib.contextmanager
def replay(routes):
    """routes: {"http://127.0.0.1:8770/tax/rates": payload, ...}"""
    saved = dict(PAYLOADS)
    PAYLOADS.clear()
    PAYLOADS.update(routes)
    try:
        yield
    finally:
        PAYLOADS.clear()
        PAYLOADS.update(saved)
