import os


def pg_port_error(settings, *, missing_port: str) -> str | None:
    """TEST-PG-2 checks ports alone because host aliases can reach the same instance."""
    port = settings.test_db_port
    if port is None:
        return missing_port
    if port == settings.db_port and os.environ.get("ENGRAM_TEST_DB_ALLOW_PORT") != str(port):
        return (
            f"ENGRAM_TEST_DB_PORT={port} matches the configured "
            f"database port {settings.db_port}. Only if this instance is disposable, "
            f"set ENGRAM_TEST_DB_ALLOW_PORT={port}."
        )
    return None
