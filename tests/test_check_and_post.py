import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import check_and_post as cap
from check_and_post import LinkedInPostError, classify_failure, decide_action, is_safe_to_retry
from retry import with_retries

CHAT = "42"


def upd(uid, text, chat=CHAT):
    return {"update_id": uid, "message": {"chat": {"id": int(chat)}, "text": text}}


# --- decide_action -------------------------------------------------------

def test_approve_uses_pending_draft_and_advances_offset():
    off, action, text = decide_action([upd(5, "/approve")], CHAT, 1, {"draft": "hello"})
    assert (off, action, text) == (5, "post", "hello")


def test_edit_posts_edited_text():
    _, action, text = decide_action([upd(5, "/edit my version")], CHAT, 1, {"draft": "x"})
    assert (action, text) == ("post", "my version")


def test_empty_edit_is_ignored():
    _, action, _ = decide_action([upd(5, "/edit   ")], CHAT, 1, {"draft": "x"})
    assert action is None


def test_approve_without_draft_is_flagged():
    _, action, _ = decide_action([upd(5, "/approve")], CHAT, 1, None)
    assert action == "no_draft"


def test_messages_from_other_chats_are_ignored_but_offset_advances():
    off, action, _ = decide_action([upd(9, "/approve", chat="7")], CHAT, 1, {"draft": "x"})
    assert (off, action) == (9, None)


# --- retry safety --------------------------------------------------------

def test_read_timeout_is_not_retried_because_post_may_be_live():
    assert not is_safe_to_retry(requests.exceptions.ReadTimeout())
    assert classify_failure(requests.exceptions.ReadTimeout()) == "uncertain"


def test_connect_timeout_is_retried_and_counts_as_failed():
    assert is_safe_to_retry(requests.exceptions.ConnectTimeout())
    assert classify_failure(requests.exceptions.ConnectTimeout()) == "failed"


@pytest.mark.parametrize("status,retry,outcome", [
    (429, True, "failed"),
    (503, True, "uncertain"),
    (500, False, "uncertain"),
    (401, False, "failed"),
    (422, False, "failed"),
])
def test_http_status_handling(status, retry, outcome):
    exc = LinkedInPostError("x", status=status, retryable=status in cap.SAFE_RETRY_STATUSES)
    assert is_safe_to_retry(exc) is retry
    assert classify_failure(exc) == outcome


def test_with_retries_stops_immediately_on_unsafe_error():
    calls = []

    def fn():
        calls.append(1)
        raise requests.exceptions.ReadTimeout()

    with pytest.raises(requests.exceptions.ReadTimeout):
        with_retries(fn, attempts=3, base_delay=0, should_retry=is_safe_to_retry)
    assert len(calls) == 1  # a second POST could have duplicated the post


# --- end to end with fake network ----------------------------------------

class FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k, v in {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": CHAT,
                 "LINKEDIN_ACCESS_TOKEN": "l", "LINKEDIN_PERSON_URN": "urn:li:person:1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(cap, "save_state", lambda message: None)  # real git: test_crash_safety.py
    return tmp_path


def run(monkeypatch, updates, linkedin):
    """linkedin: callable returning a FakeResp or raising. Returns (exit, li_calls, tg_msgs)."""
    li_calls, tg_msgs = [], []

    def fake_get(url, **kw):
        return FakeResp(200, {"result": updates})

    def fake_post(url, **kw):
        if "linkedin" in url:
            li_calls.append(kw["json"])
            return linkedin()
        tg_msgs.append(kw["json"]["text"])
        return FakeResp(200)

    monkeypatch.setattr(cap.requests, "get", fake_get)
    monkeypatch.setattr(cap.requests, "post", fake_post)
    return cap.main(), li_calls, tg_msgs


def write(name, data):
    with open(name, "w") as f:
        json.dump(data, f)


def test_success_deletes_draft_and_records_hash(env, monkeypatch):
    write("pending_draft.json", {"draft": "hello world"})
    code, li, _ = run(monkeypatch, [upd(5, "/approve")], lambda: FakeResp(201))
    assert code == 0 and len(li) == 1
    assert not os.path.exists("pending_draft.json")
    assert len(json.load(open("posted.json"))["hashes"]) == 1


def test_read_timeout_posts_once_keeps_draft_as_uncertain(env, monkeypatch):
    write("pending_draft.json", {"draft": "hello world"})

    def li():
        raise requests.exceptions.ReadTimeout()

    code, calls, tg = run(monkeypatch, [upd(5, "/approve")], li)
    assert code == 1 and len(calls) == 1
    assert json.load(open("pending_draft.json"))["status"] == "uncertain"
    assert json.load(open("telegram_offset.json"))["last_update_id"] == 5
    assert "check your LinkedIn" in tg[-1]


def test_definite_failure_keeps_draft_so_user_can_retry(env, monkeypatch):
    write("pending_draft.json", {"draft": "hello world"})
    code, _, _ = run(monkeypatch, [upd(5, "/approve")], lambda: FakeResp(401))
    assert code == 1
    pending = json.load(open("pending_draft.json"))
    assert pending["status"] == "failed" and pending["draft"] == "hello world"

    # User replies /approve again and LinkedIn works this time.
    code, li, _ = run(monkeypatch, [upd(6, "/approve")], lambda: FakeResp(201))
    assert code == 0 and len(li) == 1
    assert not os.path.exists("pending_draft.json")


def test_already_posted_text_is_never_posted_again(env, monkeypatch):
    write("pending_draft.json", {"draft": "hello world"})
    write("posted.json", {"hashes": [cap.text_hash("hello world")]})
    code, li, _ = run(monkeypatch, [upd(5, "/approve")], lambda: FakeResp(201))
    assert code == 0 and li == []
