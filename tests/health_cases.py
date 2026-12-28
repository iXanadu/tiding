"""Readiness response fixtures shared by the server, bridge, and SDK suites."""

import pytest


READY = {"status": "ok", "checks": {"postgres": True, "embeddings": True}}
DEGRADED = {
    "status": "degraded",
    "checks": {**READY["checks"], "role_mail_indexes": False},
    "role_mail_indexes": {"role_mail_inbox_recipient": "missing"},
}
POSTGRES_DOWN = {"status": "ok", "checks": {**READY["checks"], "postgres": False}}
EMBEDDINGS_DOWN = {"status": "ok", "checks": {**READY["checks"], "embeddings": False}}

HEALTH_CASES = [
    pytest.param(200, READY, True, id="ready"),
    pytest.param(200, DEGRADED, True, id="degraded-but-usable"),
    pytest.param(200, POSTGRES_DOWN, False, id="postgres-down"),
    pytest.param(200, EMBEDDINGS_DOWN, False, id="embeddings-down"),
    pytest.param(200, {"status": "ok"}, False, id="checks-missing"),
    pytest.param(200, {**READY, "checks": {**READY["checks"], "postgres": 1}}, False, id="not-a-boolean"),
    pytest.param(201, READY, False, id="other-success-status"),
    pytest.param(503, READY, False, id="http-error"),
]
