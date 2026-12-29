"""Runs the real OpenTofu and Cloudflare provider against a fake API on loopback.

No test needs a token, an account or the network. The provider comes from the
directory in TF_PLUGIN_CACHE_DIR, which a `tofu init` of the module fills
(CONTRIBUTING.md, "Development workflow"). Without it these tests are skipped.
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_cloudflare import ACCOUNT, ZONE, FakeCloudflare

MODULE = Path(__file__).resolve().parents[1]
TOKEN = "NotARealToken".ljust(40, "x")
VARIABLES = {
    "hostname": "grafana.example.com",
    "team": "example",
    "emails": ["you@example.com", "second@example.com"],
    "account_id": ACCOUNT,
    "zone_id": ZONE,
}


def require(present: object, missing: str) -> None:
    """Skip the test on a machine without a tool. CI has to have all of them."""
    if not present:
        (pytest.fail if os.environ.get("CI") else pytest.skip)(missing)


@pytest.fixture(scope="session")
def plugins() -> Path:
    """The directory that holds the provider version of the lock file."""
    require(shutil.which("tofu"), "OpenTofu is not installed")
    lock = (MODULE / ".terraform.lock.hcl").read_text()
    source = re.search(r'provider "(.+)"', lock)[1]
    version = re.search(r'version += "(.+)"', lock)[1]
    cache = Path(os.environ.get("TF_PLUGIN_CACHE_DIR") or "/nonexistent").absolute()
    require(
        (cache / source / version).is_dir(),
        f"TF_PLUGIN_CACHE_DIR does not hold {source} {version}",
    )
    return cache


class Tofu:
    """The module, with its state and its data in a directory of their own."""

    def __init__(self, work: Path, env: dict[str, str]) -> None:
        self.work, self.env = work, env

    def run(
        self, *args: str, ok: tuple[int, ...] = (0,)
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["tofu", f"-chdir={MODULE}", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert result.returncode in ok, result.stdout + result.stderr
        return result

    def with_vars(
        self, command: str, *args: str, ok: tuple[int, ...] = (0,), **overrides: object
    ) -> subprocess.CompletedProcess:
        flags = [
            f"-var={name}={value if isinstance(value, str) else json.dumps(value)}"
            for name, value in (VARIABLES | overrides).items()
        ]
        return self.run(command, "-input=false", "-no-color", *args, *flags, ok=ok)

    def apply(self, ok: tuple[int, ...] = (0,), **overrides: object) -> str:
        return self.with_vars("apply", "-auto-approve", ok=ok, **overrides).stderr

    def destroy(self, ok: tuple[int, ...] = (0,)) -> str:
        return self.with_vars("destroy", "-auto-approve", ok=ok).stderr

    def has_changes(self) -> bool:
        return self.with_vars("plan", "-detailed-exitcode", ok=(0, 2)).returncode == 2


@pytest.fixture
def api(tmp_path: Path) -> Iterator[FakeCloudflare]:
    with FakeCloudflare(TOKEN, connector=tmp_path / "connector") as fake:
        yield fake


@pytest.fixture
def tofu(api: FakeCloudflare, plugins: Path, tmp_path: Path) -> Tofu:
    # Nothing of the developer's own settings: a real CLOUDFLARE_API_TOKEN or
    # TF_VAR_* in the shell must not reach a test.
    env = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "TMPDIR")
        if name in os.environ
    }
    env |= {
        "CLOUDFLARE_API_TOKEN": api.token,
        "CLOUDFLARE_BASE_URL": api.endpoint,
        "TF_DATA_DIR": str(tmp_path / "data"),
    }
    tofu = Tofu(tmp_path, env)
    tofu.run(
        "init",
        "-input=false",
        "-lockfile=readonly",
        f"-plugin-dir={plugins}",
        f"-backend-config=path={tmp_path / 'terraform.tfstate'}",
    )
    return tofu
