"""Stop a run at every step, start the next one, and count the LinkedIn posts.

Git is real (a local bare remote); Telegram and LinkedIn are fakes. `Crash` is
a BaseException so that the script's own `except Exception` can't catch it.
"""

import json
import os
import subprocess
import sys

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import check_and_post as cap
import save_state as ss

DRAFT = "hello world"


class Crash(BaseException):
    pass


class Resp:
    text = ""

    def __init__(self, status=200, payload=None):
        self.status_code, self.payload = status, payload

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


def git(*args, cwd):
    return subprocess.run(["git", *map(str, args)], cwd=cwd, check=True, capture_output=True, text=True).stdout


class World:
    """The remote repo, the Telegram inbox and LinkedIn. They outlive every run."""

    def __init__(self, root, monkeypatch, posted_exists):
        self.root, self.mp = root, monkeypatch
        self.posts, self.told, self.updates = [], [], []
        self.clones, self.crash_at, self.steps, self.lose_response = 0, None, 0, False
        root.mkdir()
        seed = root / "seed"
        seed.mkdir()
        files = {"pending_draft.json": {"draft": DRAFT}, "telegram_offset.json": {"last_update_id": 4}}
        if posted_exists:
            files["posted.json"] = {"hashes": []}
        for name, data in files.items():
            (seed / name).write_text(json.dumps(data))
        git("init", "-q", "-b", "main", cwd=seed)
        git("add", "-A", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed", cwd=seed)
        git("clone", "-q", "--bare", seed, root / "remote.git", cwd=root)

        real = {"save": cap._save, "remove": cap._remove}
        monkeypatch.setattr(cap, "_save", self.stepped(real["save"]))
        monkeypatch.setattr(cap, "_remove", self.stepped(real["remove"]))
        monkeypatch.setattr(cap, "save_state", self.stepped(ss.save_state))
        monkeypatch.setattr(cap.requests, "get", self.get)
        monkeypatch.setattr(cap.requests, "post", self.stepped(self.post))
        monkeypatch.setattr("time.sleep", lambda s: None)
        for k, v in {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "42",
                     "LINKEDIN_ACCESS_TOKEN": "l", "LINKEDIN_PERSON_URN": "u"}.items():
            monkeypatch.setenv(k, v)

    def stepped(self, fn):
        def wrapper(*args, **kwargs):
            self.step()
            result = fn(*args, **kwargs)
            self.step()
            return result
        return wrapper

    def step(self):
        self.steps += 1
        if self.steps == self.crash_at:
            raise Crash

    def get(self, url, params, **kw):
        self.updates = [u for u in self.updates if u["update_id"] >= params["offset"]]
        return Resp(payload={"result": list(self.updates)})

    def post(self, url, json, **kw):
        if "linkedin" not in url:
            self.told.append(json["text"])
            return Resp()
        self.posts.append(json["specificContent"]["com.linkedin.ugc.ShareContent"]["shareCommentary"]["text"])
        if self.lose_response:
            self.lose_response = False
            raise requests.exceptions.ReadTimeout
        return Resp(201)

    def say(self, uid, text):
        self.updates.append({"update_id": uid, "message": {"chat": {"id": 42}, "text": text}})

    def checkout(self):
        self.clones += 1
        path = self.root / f"clone{self.clones}"
        git("clone", "-q", self.root / "remote.git", path, cwd=self.root)
        return path

    def job(self, crash_at=None, runner_lost=False, clone=None):
        """One workflow run. Returns True if it crashed."""
        self.mp.chdir(clone or self.checkout())
        self.crash_at, self.steps = crash_at, 0
        crashed = False
        try:
            cap.main()
        except Crash:
            crashed = True
        self.crash_at = None
        if not (crashed and runner_lost):
            ss.save_state()  # the `if: always()` step
        return crashed

    def remote(self, name):
        out = subprocess.run(["git", "show", f"main:{name}"], cwd=self.root / "remote.git",
                             capture_output=True, text=True)
        return json.loads(out.stdout) if out.returncode == 0 else None


@pytest.mark.parametrize("posted_exists", [False, True])
@pytest.mark.parametrize("runner_lost", [False, True])
def test_crash_at_every_step_never_posts_twice_or_forgets(tmp_path, monkeypatch, runner_lost, posted_exists):
    crash_at = 0
    while True:
        crash_at += 1
        with monkeypatch.context() as mp:
            w = World(tmp_path / str(crash_at), mp, posted_exists)
            w.say(5, "/approve")
            if not w.job(crash_at, runner_lost):
                break  # past the last step
            w.job()
            where = f"crash at step {crash_at}"
            assert len(w.posts) <= 1, where
            assert w.told, f"{where}: the user heard nothing"
            pending = w.remote("pending_draft.json")
            if pending is not None:
                # It stopped to ask. Do what the message says.
                assert pending["status"] == "uncertain", where
                assert "check your LinkedIn" in w.told[-1], where
                w.say(6, "/reject" if w.posts else "/approve")
                w.job()
            assert w.posts == [DRAFT], where
            assert w.remote("pending_draft.json") is None, where
    assert w.posts == [DRAFT]
    assert crash_at > 12  # the loop really did visit the steps


@pytest.mark.parametrize("posted_exists", [False, True])
def test_lost_response_is_not_posted_again_by_the_next_run(tmp_path, monkeypatch, posted_exists):
    w = World(tmp_path / "w", monkeypatch, posted_exists)
    w.say(5, "/approve")
    w.lose_response = True
    w.job()
    w.job()
    assert w.posts == [DRAFT]
    assert w.remote("telegram_offset.json") == {"last_update_id": 5}
    assert w.remote("pending_draft.json")["status"] == "uncertain"


def test_nothing_is_posted_when_state_cannot_be_pushed(tmp_path, monkeypatch):
    w = World(tmp_path / "w", monkeypatch, True)
    w.say(5, "/approve")
    clone = w.checkout()
    git("remote", "set-url", "origin", tmp_path / "missing.git", cwd=clone)
    with pytest.raises(ss.StateSaveError):
        w.job(clone=clone)
    assert w.posts == [] and "Not posted" in w.told[-1]


@pytest.mark.parametrize("first_run_dies", [False, True])
def test_run_with_an_out_of_date_checkout_does_not_post(tmp_path, monkeypatch, first_run_dies):
    w = World(tmp_path / "w", monkeypatch, True)
    w.say(5, "/approve")
    stale = w.checkout()
    if first_run_dies:  # right after LinkedIn accepted the post
        real_save = cap._save
        monkeypatch.setattr(cap, "_save", lambda path, data: (_ for _ in ()).throw(Crash())
                            if path == cap.POSTED_FILE else real_save(path, data))
        assert w.job(runner_lost=True)
        monkeypatch.setattr(cap, "_save", real_save)
    else:
        w.job()
    with pytest.raises(ss.StateSaveError):
        w.job(clone=stale)
    assert w.posts == [DRAFT]


def test_reply_sent_before_the_warning_is_ignored(tmp_path, monkeypatch):
    w = World(tmp_path / "w", monkeypatch, True)
    w.say(5, "/approve")
    real_post = w.post

    def post_then_die(url, **kw):
        real_post(url, **kw)
        raise Crash

    monkeypatch.setattr(cap.requests, "post", post_then_die)
    assert w.job(runner_lost=True)
    monkeypatch.setattr(cap.requests, "post", real_post)
    w.say(6, "/approve")  # impatient, sent before the warning
    w.job()
    w.job()
    assert w.posts == [DRAFT]
    assert w.remote("pending_draft.json")["status"] == "uncertain"


def test_unpushed_commit_is_pushed_by_a_later_save(tmp_path, monkeypatch):
    w = World(tmp_path / "w", monkeypatch, True)
    clone = w.checkout()
    monkeypatch.chdir(clone)
    (clone / "telegram_offset.json").write_text('{"last_update_id": 9}')
    git("remote", "set-url", "origin", tmp_path / "missing.git", cwd=clone)
    with pytest.raises(ss.StateSaveError):
        ss.save_state()
    git("remote", "set-url", "origin", w.root / "remote.git", cwd=clone)
    ss.save_state()
    assert w.remote("telegram_offset.json") == {"last_update_id": 9}


def test_interrupted_write_keeps_the_old_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cap._save("x.json", {"a": 1})

    def die(*args, **kwargs):
        raise Crash

    monkeypatch.setattr(cap.json, "dump", die)
    with pytest.raises(Crash):
        cap._save("x.json", {"a": 2})
    assert cap._load("x.json", None) == {"a": 1}
