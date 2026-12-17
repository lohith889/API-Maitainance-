"""Warehouse API: stock levels, read with an async client."""

BASE = "http://127.0.0.1:8770/inventory"


async def fetch_stock():
    import httpx

    async with httpx.AsyncClient(base_url=BASE, timeout=5) as client:
        response = await client.get("/stock")
        response.raise_for_status()
        return response.json()
