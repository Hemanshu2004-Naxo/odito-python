"""Test database guard (python side of odito_backend/src/testing/testDbGuard.js).

Import this in any test that opens a real MongoDB:  import shared.test_db_guard  # noqa: F401
After the import, opening the database odito_dev, or any database on a non-local host, raises
TestDbRefusedError. Every pymongo (and motor) database handle is a pymongo Database, so patching
Database.__init__ covers client["name"], client.get_database(...) and get_default_database().
"""
from pymongo.database import Database

FORBIDDEN_TEST_DB_NAMES = frozenset({"odito_dev"})
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class TestDbRefusedError(RuntimeError):
    pass


def refusal_reason(name, hosts):
    if name and str(name).lower() in FORBIDDEN_TEST_DB_NAMES:
        return f'database "{name}" is the dev database'
    remote = [h for h in hosts if h and str(h).lower() not in _LOCAL_HOSTS]
    if remote:
        return f"host {remote[0]} is not local"
    return None


def _hosts(client):
    try:
        return [host for host, _port in client._topology_settings.seeds]
    except Exception:
        return []


if not getattr(Database, "_odito_test_db_guard", False):
    _orig_init = Database.__init__

    def _guarded_init(self, client, name, *args, **kwargs):
        reason = refusal_reason(name, _hosts(client))
        if reason:
            raise TestDbRefusedError(
                f"Test refused to use MongoDB: {reason}. Use a throwaway database such as odito_test_<name>.")
        _orig_init(self, client, name, *args, **kwargs)

    Database.__init__ = _guarded_init
    Database._odito_test_db_guard = True
