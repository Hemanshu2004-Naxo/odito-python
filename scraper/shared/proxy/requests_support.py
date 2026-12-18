"""Drop-in replacements for ``requests.get`` / ``requests.head`` that honour the project's proxy.

    from scraper.shared.proxy import requests_support as proxy_http
    resp = proxy_http.get(url, headers=h, timeout=10)                  # project taken from project_scope
    resp = proxy_http.get(url, session=my_session, project_id=pid)     # explicit / custom session

Same signature as requests (plus ``project_id`` and ``session``). With proxies disabled, or no
project in scope, the call goes straight to ``requests`` unchanged. Otherwise the project's proxy is
injected per call (so pooling per proxy is kept) and the outcome is reported for health tracking.
"""

from __future__ import annotations

from typing import Optional

import requests

from ..crawl_guard import assert_public_url, check_redirect
from .manager import get_proxy_manager
from .outcomes import record_exception, record_response

_BODY_SNIFF_LIMIT = 20_000  # only tiny bodies are checked for challenge pages


def request(method: str, url: str, *, project_id: Optional[str] = None,
            session: Optional[requests.Session] = None, report_blocks: bool = True,
            **kwargs) -> requests.Response:
    """``report_blocks=False``: 403/429 from this URL are not evidence against the proxy (third-party hosts)."""
    assert_public_url(url)
    kwargs.setdefault("hooks", {"response": check_redirect})
    proxy = get_proxy_manager().get_proxy(project_id)
    if proxy is not None:
        kwargs.setdefault("proxies", proxy.requests_proxies())
    sender = session if session is not None else requests
    # Call requests.get / requests.head (or the session's) - not requests.request - so that with proxies
    # off this is exactly the call the code made before, and existing mocks of requests.get still apply.
    send = getattr(sender, method.lower())
    try:
        response = send(url, **kwargs)
    except Exception as exc:
        if proxy is not None:
            record_exception(proxy, exc, url, project_id)
        raise
    if proxy is not None:
        body = None
        if not kwargs.get("stream") and len(response.content or b"") <= _BODY_SNIFF_LIMIT:
            body = response.text
        record_response(proxy, response.status_code, body, url, project_id, count_blocks=report_blocks)
    return response


def get(url: str, **kwargs) -> requests.Response:
    kwargs.setdefault("allow_redirects", True)
    return request("GET", url, **kwargs)


def head(url: str, **kwargs) -> requests.Response:
    kwargs.setdefault("allow_redirects", False)  # same default as requests.head
    return request("HEAD", url, **kwargs)
