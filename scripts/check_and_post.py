"""Poll Telegram for /approve, /edit, /reject and post approved drafts to LinkedIn.

Delivery guarantees (the parts that used to be wrong):

* The LinkedIn POST is not idempotent, so it is only retried when the
  request provably did not take effect (connection never established,
  429, or a 502/503/504 gateway error). A read timeout or an unexpected
  error means LinkedIn *may* have published it, so we stop, mark the
  draft "uncertain" and ask the human to check before re-posting.
* Before posting, the draft is marked "posting" and that is pushed. If the
  push fails, nothing is posted. If a later run finds "posting", an earlier
  run died part-way and may have published it, so we ask the human instead
  of posting again.
* The pending draft is only deleted after LinkedIn confirms 201. If
  posting fails, the draft is kept with status "failed" and the user can
  reply /approve again to retry.
* The Telegram offset is saved after the command has been dealt with (or
  marked "posting"), so a crash before that replays the command.
* Every successfully posted text is recorded by hash in posted.json, and
  a text whose hash is already there is never posted again.
"""

import hashlib
import json
import os
import sys
import uuid

import requests

from retry import with_retries
from save_state import StateSaveError, save_state

STATE_FILE = "telegram_offset.json"
PENDING_FILE = "pending_draft.json"
POSTED_FILE = "posted.json"

# Gateway / throttling responses where LinkedIn has not created the post.
SAFE_RETRY_STATUSES = {429, 502, 503, 504}


class LinkedInPostError(Exception):
    def __init__(self, message, *, status=None, retryable=False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def text_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def is_safe_to_retry(exc: Exception) -> bool:
    """True only if the failed POST definitely did not publish anything."""
    if isinstance(exc, LinkedInPostError):
        return exc.retryable
    # ConnectTimeout: the TCP connection was never made, nothing was sent.
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    # A read timeout, reset mid-response, etc.: the request may have landed.
    return False


def classify_failure(exc: Exception) -> str:
    """'failed' = LinkedIn definitely rejected it; 'uncertain' = it may be live."""
    if isinstance(exc, LinkedInPostError) and exc.status is not None:
        # 4xx (except 429) is a clean rejection; 5xx is ambiguous.
        return "failed" if 400 <= exc.status < 500 else "uncertain"
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "failed"
    return "uncertain"


def decide_action(updates, chat_id, offset, pending):
    """Pure decision step: which command (if any) to act on, and the new offset.

    Returns (new_offset, action, text) where action is one of
    None, "post", "reject", "no_draft".
    """
    new_offset = offset
    action, text = None, None
    for u in updates:
        new_offset = max(new_offset, u["update_id"])
        msg = u.get("message", {})
        if str(msg.get("chat", {}).get("id")) != str(chat_id):
            continue
        body = msg.get("text", "").strip()
        if body.startswith("/approve"):
            if pending and pending.get("draft"):
                action, text = "post", pending["draft"]
            else:
                action, text = "no_draft", None
        elif body.startswith("/edit"):
            edited = body[len("/edit"):].strip()
            if edited:
                action, text = "post", edited
        elif body.startswith("/reject"):
            action, text = "reject", None
    return new_offset, action, text


def _load(path, default):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default


def _save(path, data):
    # Write a copy, then swap it in. Writing in place empties the file first, and
    # a crash at that moment would leave invalid JSON that breaks every later run.
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _remove(path):
    if os.path.exists(path):
        os.remove(path)


def _recover(pending, posted, notify, save_offset):
    """An earlier run stopped after deciding to post. Never post from here."""
    if text_hash(pending["draft"]) in posted["hashes"]:
        notify("✅ Posted to LinkedIn!")
        _remove(PENDING_FILE)
        save_offset()
        return 0
    told = notify(
        "⚠️ A run stopped while posting, so I'm not sure whether this went live:\n\n"
        f"{pending['draft'][:500]}\n\n"
        "Please check your LinkedIn profile. If it isn't there, reply /approve to post it; "
        "otherwise /reject. I ignored any reply sent before this message."
    )
    if not told:
        print("Could not ask on Telegram; will try again next run.")
        return 1  # still "posting", so the next run comes back here
    # Offset first: "uncertain" allows posting again, so the old /approve must be gone.
    save_offset()
    _save(PENDING_FILE, {**pending, "status": "uncertain"})
    print("An earlier run was interrupted while posting; asked the user to check.")
    return 0


def main():
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = str(os.environ["TELEGRAM_CHAT_ID"])
    li_token = os.environ["LINKEDIN_ACCESS_TOKEN"]
    li_urn = os.environ["LINKEDIN_PERSON_URN"]  # e.g. "urn:li:person:XXXXXXX"

    offset = _load(STATE_FILE, {}).get("last_update_id", 0)
    pending = _load(PENDING_FILE, None)
    posted = _load(POSTED_FILE, {"hashes": []})

    def notify(text):
        """Send a Telegram message. True if Telegram accepted it."""
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=30,
            )
            resp.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Telegram notify failed: {type(e).__name__}")  # str(e) can contain the bot token
            return False

    def _get_updates():
        resp = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getUpdates",
            params={"offset": offset + 1, "timeout": 0},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json().get("result", [])

    updates = with_retries(
        _get_updates,
        attempts=3,
        base_delay=2.0,
        on_retry=lambda a, exc, d: print(f"getUpdates failed (attempt {a}): {exc}. Retrying in {d:.0f}s..."),
    )

    new_offset, action, post_text = decide_action(updates, chat_id, offset, pending)

    def save_offset():
        _save(STATE_FILE, {"last_update_id": new_offset})

    if pending and pending.get("status") == "posting":
        return _recover(pending, posted, notify, save_offset)

    if action is None:
        save_offset()
        print("No approval/edit/reject command in new messages.")
        return 0
    if action == "no_draft":
        print("WARNING: /approve received but there is no pending draft; skipping.")
        notify("⚠️ /approve received but there's no pending draft to post.")
        save_offset()
        return 0
    if action == "reject":
        _remove(PENDING_FILE)
        save_offset()
        print("Draft rejected by user. Nothing posted.")
        return 0

    # action == "post"
    h = text_hash(post_text)
    if h in posted["hashes"]:
        print("This exact text was already posted; refusing to post a duplicate.")
        notify("⚠️ That text is already on LinkedIn, so I didn't post it again.")
        _remove(PENDING_FILE)
        save_offset()
        return 0

    # Say what we are about to do, and push it, before doing it. "posting" goes
    # first: if we die between these two saves, the next run asks the human.
    # The id makes this commit unique. Without it, a run with an out-of-date
    # checkout makes the same commit as the run that already posted, and
    # `git pull --rebase` drops it as a repeat instead of reporting a conflict.
    _save(PENDING_FILE, {"draft": post_text, "status": "posting", "attempt": uuid.uuid4().hex})
    save_offset()
    try:
        save_state("chore: about to post [skip ci]")
    except StateSaveError as e:
        _save(PENDING_FILE, {"draft": post_text, "status": "failed", "error": str(e)[:300]})
        notify(f"❌ Not posted: I couldn't save my state first ({e}).\nReply /approve to try again, or /reject.")
        print(f"Not posting: {e}")
        return 1

    def _post_to_linkedin():
        resp = requests.post(
            "https://api.linkedin.com/v2/ugcPosts",
            headers={
                "Authorization": f"Bearer {li_token}",
                "Content-Type": "application/json",
                "X-Restli-Protocol-Version": "2.0.0",
            },
            json={
                "author": li_urn,
                "lifecycleState": "PUBLISHED",
                "specificContent": {
                    "com.linkedin.ugc.ShareContent": {
                        "shareCommentary": {"text": post_text},
                        "shareMediaCategory": "NONE",
                    }
                },
                "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
            },
            timeout=(10, 30),  # (connect, read)
        )
        if resp.status_code not in (200, 201):
            raise LinkedInPostError(
                f"LinkedIn post failed: {resp.status_code} {resp.text[:300]}",
                status=resp.status_code,
                retryable=resp.status_code in SAFE_RETRY_STATUSES,
            )
        return resp

    try:
        with_retries(
            _post_to_linkedin,
            attempts=3,
            base_delay=3.0,
            should_retry=is_safe_to_retry,
            on_retry=lambda a, exc, d: print(f"LinkedIn post failed safely (attempt {a}): {exc}. Retrying in {d:.0f}s..."),
        )
    except Exception as e:  # noqa: BLE001
        status = classify_failure(e)
        _save(PENDING_FILE, {"draft": post_text, "status": status, "error": str(e)[:300]})
        if status == "failed":
            notify(f"❌ LinkedIn rejected the post: {e}\nThe draft is kept. Reply /approve to try again, or /reject.")
        else:
            notify(
                f"⚠️ Not sure whether the post went live ({e}).\n"
                "Please check your LinkedIn profile before doing anything. "
                "If it isn't there, reply /approve to post it; otherwise /reject."
            )
        print(f"LinkedIn post {status}: {e}")
        return 1

    posted["hashes"].append(h)
    _save(POSTED_FILE, posted)
    print("✅ Posted to LinkedIn successfully.")
    notify("✅ Posted to LinkedIn!")
    _remove(PENDING_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
