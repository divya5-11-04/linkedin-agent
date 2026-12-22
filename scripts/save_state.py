"""Commit the agent's state files and push them, or fail loudly.

GitHub runners are thrown away after each run, so state exists only once it is
pushed. check_and_post.py calls this *before* posting, and both workflows call
it at the end of the job.
"""

import os
import subprocess
import sys
import time

STATE_FILES = ("telegram_offset.json", "pending_draft.json", "posted.json")


class StateSaveError(Exception):
    """The state did not reach the remote, so it must not be relied on."""


def _git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def _must(*args):
    result = _git(*args)
    if result.returncode != 0:
        raise StateSaveError(f"git {args[0]} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def save_state(message="chore: update agent state [skip ci]", attempts=3):
    _must("config", "user.name", "linkedin-agent-bot")
    _must("config", "user.email", "actions@github.com")
    for name in STATE_FILES:
        # One `git add` per file: naming a missing path makes git stage nothing
        # at all, which used to drop the offset while posted.json didn't exist.
        # A tracked but deleted file still has to be staged, as a removal.
        if os.path.exists(name) or _must("ls-files", "--", name):
            _must("add", "-A", "--", name)
    if _git("diff", "--staged", "--quiet").returncode != 0:
        _must("commit", "-q", "-m", message)
    # Checked even with nothing new to commit: an earlier push may have failed.
    if _must("rev-list", "--count", "@{upstream}..HEAD") == "0":
        return

    error = ""
    for attempt in range(1, attempts + 1):
        pull = _git("pull", "-q", "--rebase")
        if pull.returncode != 0:
            _git("rebase", "--abort")
            error = pull.stderr.strip()
        else:
            push = _git("push", "-q")
            if push.returncode == 0:
                return
            error = push.stderr.strip()
        if attempt < attempts:
            print(f"Saving state failed (attempt {attempt}), retrying...")
            time.sleep(attempt * 5)
    raise StateSaveError(f"could not push state: {error[:300]}")


if __name__ == "__main__":
    try:
        save_state(*sys.argv[1:2])
    except StateSaveError as e:
        print(f"::error::{e}. The next run may not know what this one did.")
        sys.exit(1)
