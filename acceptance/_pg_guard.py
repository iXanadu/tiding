import os


def pg_port_error(test_port: int | None, *, configured_port: int, missing_port: str) -> str | None:
    """TEST-PG-2 checks ports alone because host aliases can reach the same instance."""
    if test_port is None:
        return missing_port
    if test_port == configured_port and os.environ.get("ENGRAM_TEST_DB_ALLOW_PORT") != str(test_port):
        return (
            f"ENGRAM_TEST_DB_PORT={test_port} matches the configured "
            f"database port {configured_port}. Only if this instance is disposable, "
            f"set ENGRAM_TEST_DB_ALLOW_PORT={test_port}."
        )
    return None
