"""httpx integration (URL qualification probes).

    async with httpx.AsyncClient(headers=..., timeout=..., **httpx_client_kwargs(project_id)) as client:

Returns ``{}`` (a plain direct client) when proxies are disabled or no project is in scope; otherwise a
transport that routes through the project's proxy and reports every request (including each redirect
hop) to the ProxyManager. The proxy is chosen once, when the client is created, so one qualification job
keeps one IP; a proxy that gets quarantined mid-job takes effect from the next job.
"""

from __future__ import annotations

from typing import Optional

import httpx

from .manager import get_proxy_manager
from .outcomes import record_exception, record_response


class _ReportingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncHTTPTransport, proxy, project_id: Optional[str]):
        self._inner, self._proxy, self._project = inner, proxy, project_id

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        try:
            response = await self._inner.handle_async_request(request)
        except Exception as exc:
            record_exception(self._proxy, exc, url, self._project)
            raise
        record_response(self._proxy, response.status_code, None, url, self._project)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def httpx_client_kwargs(project_id: Optional[str] = None) -> dict:
    manager = get_proxy_manager()
    proxy = manager.get_proxy(project_id)
    if proxy is None:
        return {}
    project = project_id
    if project is None:
        from .scope import current_project_id
        project = current_project_id()
    inner = httpx.AsyncHTTPTransport(proxy=proxy.httpx_proxy())
    return {"transport": _ReportingTransport(inner, proxy, project)}
