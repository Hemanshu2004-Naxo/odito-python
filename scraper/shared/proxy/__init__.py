"""Project-scoped proxy management for outbound traffic to TARGET websites.

    scope.py     project_scope() / submit_in_scope()   which project is this code working for
    manager.py   ProxyManager                           the single source of truth: which proxy for which project
    store.py     MongoProxyStore                        shared, restart-safe state (atomic ops only)
    config.py    environment configuration + credential encryption
    classify.py  proxy fault vs. target-site response   (conservative)
    outcomes.py  report request results to the manager
    requests_support.py  proxy-aware requests.get/head  (all `requests` call sites use this)
    httpx_support.py  proxy-aware httpx transport       (URL qualification)
    relay.py     local authenticating relay for Selenium + CONNECT tunnel helper

See config.py for every environment variable. With PROXY_ENABLED unset the layer is inert.
"""

from .config import ProxyConfigError, ProxySettings, encrypt_credential, decrypt_credential, load_settings
from .manager import (ProxyManager, ProxyUnavailableError, get_proxy_manager, set_proxy_manager)
from .models import Outcome, ProxyEndpoint, ProxyState
from .outcomes import record_exception, record_response
from .scope import current_project_id, map_in_scope, project_scope, submit_in_scope

__all__ = [
    "ProxyConfigError", "ProxySettings", "encrypt_credential", "decrypt_credential", "load_settings",
    "ProxyManager", "ProxyUnavailableError", "get_proxy_manager", "set_proxy_manager",
    "Outcome", "ProxyEndpoint", "ProxyState", "record_exception", "record_response",
    "current_project_id", "map_in_scope", "project_scope", "submit_in_scope",
]
