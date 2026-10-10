# Proxy layer (project-scoped IPs for target-website traffic)

`FetchChain` decides *which scraping technology* to try; `ProxyManager` decides *which IP a project uses*.
Every engine asks the manager and gets the same answer for the same project.

```
job ─ project_scope(projectId) ─▶ ProxyManager.get_proxy() ─▶ sticky proxy for the project
                                   (Mongo: proxy_pool + proxy_assignments)
   Requests ─ Playwright ─ Selenium ─ Scrapy ─ httpx ─ SSL check ─▶ target website
```

## Turn it on / off
| | |
|---|---|
| Off (default) | `PROXY_ENABLED=0` (or unset). Nothing is imported from Mongo; every call is a direct connection. |
| On | `PROXY_ENABLED=1` + `PROXY_POOL` (or `PROXY_HOST/PORT/USERNAME/PASSWORD`). An invalid config stops the worker at startup. |

Variables and defaults are documented at the top of `config.py`. Key ones: `PROXY_MAX_PROJECTS=25`,
`PROXY_STRATEGY=pack|spread`, `PROXY_FAILURE_THRESHOLD=3`, `PROXY_BLOCK_THRESHOLD=5`,
`PROXY_BLOCK_MIN_HOSTS=2`, `PROXY_QUARANTINE_SECONDS=900`, `PROXY_ON_EXHAUSTED=direct|overflow|fail`,
`PROXY_ASSIGNMENT_TTL_DAYS=30`.

## Pool format
```
PROXY_POOL=[{"id":"dc-1","host":"1.2.3.4","port":8000,"username":"u","password":"p","max_projects":25}]
PROXY_POOL=http://user:pass@1.2.3.4:8000,http://user:pass@5.6.7.8:8000
```
Credentials live **only** in the environment. To keep plaintext out of the env file, set
`PROXY_CREDENTIAL_ENCRYPTION_KEY` (64 hex) and store `"password":"enc:v1:..."` (JSON form only;
same AES-256-GCM format as the Node backend):
`python -c "from scraper.shared.proxy import encrypt_credential; print(encrypt_credential('the-password'))"`

## Operating it
* State: Mongo `proxy_pool` (health, `current_projects`) and `proxy_assignments` (project → proxy). No credentials.
* Disable one proxy: `db.proxy_pool.updateOne({_id:"dc-1"},{$set:{state:"DISABLED"}})` – its projects move on next use.
* Free a project's slot: `ProxyManager.release_proxy(projectId)` (also automatic after `PROXY_ASSIGNMENT_TTL_DAYS` idle, when the pool is full).
* Repair counters after a crash: happens automatically when the pool looks full (`reconcile_counts`).
* Look at it: `get_proxy_manager().snapshot()`; logs use `proxy_id=` only (`PROXY_ASSIGNED`, `PROXY_ROTATED`, `PROXY_QUARANTINED`, `PROXY_UNAVAILABLE`, `PROXY_UNSCOPED_REQUEST`).
* All workers must run with the same `PROXY_POOL`; a proxy missing from one worker's env is treated as gone by that worker.

## Rules for code that talks to a target site
1. Open `project_scope(project_id)` at the job entry (`main.process_claimed_job` already does).
2. Use `requests_support.get/head`, `httpx_client_kwargs()`, or `fetch_html_ex()`; never a bare `requests.get`.
3. In a `ThreadPoolExecutor`, use `submit_in_scope` / `map_in_scope` – pool threads do not inherit the scope.
   A forgotten one connects directly and shows up as `PROXY_UNSCOPED_REQUEST` + `stats["unscoped_requests"]`.
4. Third-party URLs (e.g. broken-link checks) pass `report_blocks=False`: their 403/429 say nothing about the proxy.

## Tests
```
python -m unittest scraper.shared.proxy.test_proxy_manager scraper.shared.proxy.test_proxy_integration
```
(`pip install -r requirements-dev.txt` for mongomock. Local servers only; the integration tests use the real
engines through `fake_proxy.py`. `scraper/shared` has no `__init__.py`, so `unittest discover` does not find these.)
