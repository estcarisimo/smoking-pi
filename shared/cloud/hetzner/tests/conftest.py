"""Runs the real OpenTofu and Hetzner provider against a fake API on loopback.

No test needs a token or an account. `tofu init` downloads the provider that
the lock file pins; TF_PLUGIN_CACHE_DIR avoids repeating that.
"""

import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fake_hetzner import FakeHetzner

MODULES = Path(__file__).resolve().parents[1]
# The provider accepts only a token of 64 characters.
TOKEN = "NotARealToken".ljust(64, "x")


@dataclass
class Tofu:
    """One module, installed read-only as a package does, with its state apart."""

    module: Path
    work: Path
    env: dict[str, str]
    variables: dict[str, str] = field(default_factory=dict)

    @property
    def state(self) -> Path:
        return self.work / "terraform.tfstate"

    def run(
        self, *args: str, ok: tuple[int, ...] = (0,)
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["tofu", f"-chdir={self.module}", *args],
            env=self.env | {"TF_DATA_DIR": str(self.work / "data")},
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert result.returncode in ok, result.stdout + result.stderr
        return result

    def init(self) -> None:
        self.run(
            "init",
            "-input=false",
            "-lockfile=readonly",
            f"-backend-config=path={self.state}",
        )

    def with_vars(
        self, command: str, *args: str, ok: tuple[int, ...] = (0,), **overrides: str
    ) -> subprocess.CompletedProcess:
        variables = self.variables | overrides
        flags = [f"-var={name}={value}" for name, value in variables.items()]
        return self.run(command, "-input=false", "-no-color", *args, *flags, ok=ok)

    def apply(self, **overrides: str) -> None:
        self.with_vars("apply", "-auto-approve", **overrides)

    def destroy(self, ok: tuple[int, ...] = (0,), **overrides: str) -> str:
        return self.with_vars("destroy", "-auto-approve", ok=ok, **overrides).stderr

    def has_changes(self, **overrides: str) -> bool:
        plan = self.with_vars("plan", "-detailed-exitcode", ok=(0, 2), **overrides)
        return plan.returncode == 2

    def output(self, name: str) -> str:
        return self.run("output", "-raw", name).stdout


@pytest.fixture
def api() -> Iterator[FakeHetzner]:
    with FakeHetzner(TOKEN) as fake:
        yield fake


@pytest.fixture
def make_tofu(api: FakeHetzner, tmp_path: Path):
    """Returns a function that installs a module and initializes it."""
    # Nothing of the developer's own settings: a real HCLOUD_TOKEN, TF_VAR_*
    # or TF_CLI_ARGS in the shell must not reach a test.
    env = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "TMPDIR", "TF_PLUGIN_CACHE_DIR")
        if name in os.environ
    }
    env |= {
        "HCLOUD_TOKEN": api.token,
        "HCLOUD_ENDPOINT": api.endpoint,
        "CHECKPOINT_DISABLE": "1",
    }

    def make(name: str, /, **variables: str) -> Tofu:
        module = tmp_path / "opt" / name
        shutil.copytree(
            MODULES / name, module, ignore=shutil.ignore_patterns(".terraform")
        )
        for path in (*module.iterdir(), module):
            path.chmod(path.stat().st_mode & ~0o222)
        work = tmp_path / "state" / name
        work.mkdir(parents=True)
        tofu = Tofu(module, work, env, variables)
        tofu.init()
        return tofu

    return make
