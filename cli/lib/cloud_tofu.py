"""OpenTofu, as the `smoking-pi cloud` commands run it.

cloud_hetzner.py and cloud_access.py use this; it is never run on its own. A
module's state, its data directory and its saved plan are under the caller's
directory on this machine, because a package installs the modules where the
operator cannot write.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LIBC = ctypes.CDLL(None)
PR_SET_PDEATHSIG = 1
#: What a changed resource says when OpenTofu is done with it.
DONE = {"create": "created", "update": "changed", "delete": "deleted"}


class Refused(Exception):
    """Why the command stops, in words for a person."""


def read_json(path: Path) -> dict:
    """A state, or a file of ours beside it. No file is an empty one."""
    text = path.read_text() if path.exists() else ""
    try:
        return json.loads(text or "{}")
    except ValueError:
        raise Refused(f"{path} is not a state this command can read.") from None


class Tofu:
    #: OpenTofu's type of each resource, and our word for it.
    words: dict[str, str]
    #: What a person reads after Ctrl-C.
    stopped = (
        "Stopped. What was made is in this machine's state. The same command again"
        " goes on from there."
    )

    def __init__(self, binary: str, modules: Path, home: Path) -> None:
        self.binary, self.modules, self.home = binary, modules, home

    def _call(self, module: str, *args: str) -> dict:
        # Not the person's own OpenTofu settings: TF_WORKSPACE would look at
        # another state, and TF_VAR_* would answer for a variable.
        env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
        env |= {
            "TF_DATA_DIR": str(self.home / module / "data"),
            "TF_PLUGIN_CACHE_DIR": os.environ["TF_PLUGIN_CACHE_DIR"],
        }
        return {
            "args": [self.binary, f"-chdir={self.modules / module}", *args],
            "env": env,
            "stdin": subprocess.DEVNULL,
            "text": True,
            # Ctrl-C is for this process to handle.
            "start_new_session": True,
        }

    def _run(self, module: str, *args: str) -> subprocess.CompletedProcess:
        """Run what changes nothing outside this machine. When this process is
        stopped or, on Linux, killed, OpenTofu is asked to stop. Its output goes to
        files: a pipe that nobody reads kills it before it stops its provider,
        which would be left with the API token."""
        call = self._call(module, *args)
        with (
            tempfile.TemporaryFile("w+") as output,
            tempfile.TemporaryFile("w+") as problems,
        ):
            tofu = subprocess.Popen(
                **call,
                stdout=output,
                stderr=problems,
                preexec_fn=stop_with_parent,
            )
            with interrupting(tofu, insist=True) as stopped:
                tofu.wait()
            if stopped:
                raise KeyboardInterrupt
            output.seek(0)
            problems.seek(0)
            return subprocess.CompletedProcess(
                call["args"], tofu.returncode, output.read(), problems.read()
            )

    def init(self, module: str) -> None:
        state = self.home / module / "terraform.tfstate"
        ready = self._run(
            module,
            "init",
            "-reconfigure",
            "-input=false",
            "-no-color",
            "-lockfile=readonly",
            f"-backend-config=path={state}",
        )
        if ready.returncode:
            raise Refused(f"tofu init failed in {module}:\n{ready.stderr.strip()}")

    def changes(
        self, module: str, variables: dict, *options: str, lock: str
    ) -> dict[str, str]:
        """What an apply would do now: our word for a resource, then the action."""
        self.init(module)
        planned = self._run(
            module,
            "plan",
            "-json",
            "-input=false",
            lock,
            *options,
            *(
                f"-var={name}={value if isinstance(value, str) else json.dumps(value)}"
                for name, value in variables.items()
            ),
        )
        events = [json.loads(line) for line in planned.stdout.splitlines()]
        if planned.returncode:
            raise Refused(
                f"OpenTofu refuses this plan ({module}):\n"
                + (errors(events) or planned.stderr.strip())
            )
        actions = {
            e["change"]["resource"]["resource_type"]: e["change"]["action"]
            for e in events
            if e["type"] == "planned_change"
        }
        return {word: actions[t] for t, word in self.words.items() if t in actions}

    def make(self, module: str, saved: Path) -> None:
        """Apply a saved plan, so that OpenTofu always gets to write its state.

        A resource that is created and not in the state is one that no command
        here can find again. So OpenTofu is asked to stop once, as Ctrl-C does,
        and waited for. It also outlives this process: its output goes to a
        file, because a pipe that nobody reads kills it.
        """
        output = saved.with_name("output")
        with output.open("w") as file:
            tofu = subprocess.Popen(
                **self._call(module, "apply", "-json", "-input=false", str(saved)),
                stdout=file,
                stderr=subprocess.STDOUT,
            )
        events, other = [], []
        with interrupting(tofu) as stopped:
            for line in follow(output, tofu):
                try:
                    event = json.loads(line)
                except ValueError:
                    other.append(line)
                    continue
                events.append(event)
                if event["type"] == "apply_complete":
                    hook = event["hook"]
                    if word := self.words.get(hook["resource"]["resource_type"]):
                        say(f"  {word} {DONE[hook['action']]}")
            if stopped or tofu.returncode:
                # Nothing cuts this short: a signal waits until it is done.
                signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
                self.cut(module)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
        output.unlink()
        if stopped:
            raise Refused(self.stopped)
        if tofu.returncode:
            raise Refused(
                f"OpenTofu stopped in {module}:\n"
                + (errors(events) or "".join(other).strip())
                + "\nWhat was made before that is in this machine's state. The same"
                " command again goes on from there."
            )

    def cut(self, module: str) -> None:
        """What to do about a state that an apply left half-way."""


def stop_with_parent() -> None:
    """In a new child: Linux sends it Ctrl-C when this process is killed."""
    if sys.platform == "linux":
        LIBC.prctl(PR_SET_PDEATHSIG, signal.SIGINT)


@contextlib.contextmanager
def interrupting(
    tofu: subprocess.Popen, *, insist: bool = False
) -> Iterator[list[int]]:
    """A signal that would end this process stops OpenTofu, once, as Ctrl-C does.
    With `insist`, the next one kills it. Gives the signals that came."""
    stopped = []

    def stop(signum: int, frame: object) -> None:
        if tofu.poll() is None and (insist or not stopped):
            os.killpg(tofu.pid, signal.SIGKILL if stopped else signal.SIGINT)
        stopped.append(signum)

    # (Not a SIGHUP that nohup has this process ignore.)
    taken = [
        number
        for number in SIGNALS
        if number != signal.SIGHUP or signal.getsignal(number) != signal.SIG_IGN
    ]
    before = {number: signal.signal(number, stop) for number in taken}
    try:
        yield stopped
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def follow(path: Path, process: subprocess.Popen) -> Iterator[str]:
    """The lines that a process writes to a file, until it ends."""
    line = ""
    with path.open() as file:
        while True:
            ended = process.poll() is not None
            while piece := file.readline():
                line += piece
                if line.endswith("\n"):
                    yield line
                    line = ""
            if ended:
                return
            time.sleep(0.1)


def errors(events: list[dict]) -> str:
    """What OpenTofu says went wrong, from its -json output."""
    return "\n".join(
        f"  {e['diagnostic']['summary']}\n  {e['diagnostic']['detail']}".rstrip()
        for e in events
        if e["type"] == "diagnostic" and e["diagnostic"]["severity"] == "error"
    )


def say(line: str) -> None:
    """Print, or not: a terminal that closed is no reason to stop half-way."""
    try:
        print(line, flush=True)
    except OSError:
        pass
