"""
Pytest fixtures for the web-admin test suite.

Environment is prepared BEFORE the app package is imported so that the
fail-fast SECRET_KEY check and the credential warnings behave predictably.
"""

import os
import sys
from pathlib import Path

import pytest

MODULE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_ROOT))

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-pytest')
os.environ['WEB_ADMIN_USERNAME'] = 'admin'
os.environ['WEB_ADMIN_PASSWORD'] = 'test-password'
os.environ.pop('WEB_ADMIN_PASSWORD_HASH', None)
os.environ.pop('ENABLE_SCHEDULER', None)
# The notification ledger is read beside the alerter's state file.
os.environ.pop('ALERT_STATE_FILE', None)
# A config-manager call a test forgot to stub is refused at once on the
# loopback discard port instead of trying the compose hostname for 30 s.
os.environ['CONFIG_MANAGER_URL'] = 'http://127.0.0.1:9'
# The assistant's microcut tool reads the shared threshold from the
# environment (common.microcuts); a developer's exported value would move
# every cut/floor assertion in the suite. Its loss and diagnosis tools read
# the alerter's thresholds the same way (common.definitions).
for _name in ('MICROCUT_LOSS_PCT', 'WIFI_WEAK_DBM', 'WIFI_WEAK_SAMPLES',
              'WIDESPREAD_PCT', 'WIDESPREAD_LOSS_PCT', 'VERDICT_BROAD_PCT'):
    os.environ.pop(_name, None)
# A light probe (SMOKING_PI_ROLE=probe) re-points or hides its Grafana links,
# and with MEASUREMENT_SINK=spool it keeps no database at all: its pages say
# so and its assistant's tools answer from nothing (app/services/store.py).
for _name in ('SMOKING_PI_ROLE', 'FLEET_NODE_ID', 'FLEET_LEAD_GRAFANA_URL',
              'MEASUREMENT_SINK'):
    os.environ.pop(_name, None)

from app import create_app  # noqa: E402


@pytest.fixture()
def app():
    """App with CSRF disabled for functional tests."""
    application = create_app('testing')
    application.config['WTF_CSRF_ENABLED'] = False
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def csrf_app():
    """App with CSRF enforcement left on (as in production)."""
    application = create_app('testing')
    application.config['WTF_CSRF_ENABLED'] = True
    yield application


@pytest.fixture()
def csrf_client(csrf_app):
    return csrf_app.test_client()


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """The login rate limiter is process-global; isolate tests from each other."""
    from app.routes import auth
    auth._login_failures.clear()
    yield
    auth._login_failures.clear()


def login(client, username='admin', password='test-password'):
    return client.post(
        '/login',
        data={'username': username, 'password': password},
        follow_redirects=False,
    )
