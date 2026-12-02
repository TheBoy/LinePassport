"""Try again after a scheduled send that left chats out: only to those chats."""

from __future__ import annotations

import base64
import copy
import json
import shutil
import subprocess
import threading
import time

import pytest
import requests
from test_schedule_restart import (
    _C,
    _THREE,
    _UNKNOWN,
    _in_the_pause,
    _kill,
    _Killed,
    _killed_after_the_first_chat,
    _logged,
    _round,
    _saved,
    _sent_to,
    _shop,
    _turns,
)
from test_schedule_safety import (
    _A,
    _B,
    _hold_senders,
    _job,
    _only_the_tests_rounds,
    _open_window,
    _SendApi,
    _state,
    _store_fails,
    _wait_until,
)

from okline import webapp as webapp_module
from okline.webapp import OkLineWebHandler, OkLineWebServer, WebError


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """LinePassport with a shop and one LINE account; only the test starts its
    scheduler's rounds."""
    monkeypatch.delenv("OKLINE_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    state = _state(tmp_path)
    owner = _shop(state)
    monkeypatch.setattr(webapp_module, "SCHEDULE_TARGET_GAP_SECONDS", (0.0, 0.0))
    api = _SendApi()
    monkeypatch.setattr(state, "get_api", lambda account_id=None, require_auth=True: api)
    _only_the_tests_rounds(state, monkeypatch)
    try:
        yield state, owner, api
    finally:
        state.close()


@pytest.fixture
def restart(tmp_path, monkeypatch):
    """LinePassport as it starts again on the same stored state."""
    started = []

    def start(api):
        again = _state(tmp_path)
        started.append(again)
        _only_the_tests_rounds(again, monkeypatch)
        monkeypatch.setattr(again, "get_api", lambda account_id=None, require_auth=True: api)
        return again

    yield start
    for state in started:
        state.close()


def _report(job):
    return [
        (chat["name"], chat["state"], chat.get("error", ""))
        for chat in job["runReport"]["chats"]
    ]


def _try_again(state, job, **more):
    """The banner's Try again, and every send it starts to its end."""
    result = state.run_schedule_now(job["id"], "acct", retry=True, **more)
    assert _wait_until(lambda: not state.schedule_inflight)
    return result


def _sent_with_one_blocked(state, api, blocked=(_B,), **body):
    """A send to Ann, Bob and Cat that went out at its time, but for the blocked ones."""
    job = _job(state, targets=_THREE, **body)
    api.fail_for = set(blocked)
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    return job


class _SendersPause:
    """The scheduler's stop event, with the first pause between two chats of a send
    that a sender thread runs replaced by ``then``: what happens while it waits there."""

    def __init__(self, event, then):
        self.event = event
        self.then = then
        self.used = False

    def is_set(self):
        return self.event.is_set()

    def set(self):
        self.event.set()

    def wait(self, timeout=None):
        sender = threading.current_thread().name.startswith("linepassport-schedule")
        if self.used or not sender:
            return self.event.wait(timeout)
        self.used = True
        self.then()
        return self.event.is_set()


def _in_a_senders_pause(state, monkeypatch, then):
    """``then`` happens while a send that a sender runs pauses after its first chat."""
    monkeypatch.setattr(
        state.scheduler, "stop_event", _SendersPause(state.scheduler.stop_event, then)
    )


def _while_its_message_is_made(monkeypatch, then):
    """``then`` happens as a send makes what it sends, before it comes to any chat."""
    making = webapp_module._resolve_job_contents

    def make(*args, **kwargs):
        then()
        return making(*args, **kwargs)

    monkeypatch.setattr(webapp_module, "_resolve_job_contents", make)
    return making


# -- the report a send leaves, and Try again ----------------------------------------------


def test_try_again_sends_only_to_the_chat_that_missed_the_send(ctx):
    # A send to three chats; Bob's fails. The banner's Try again went to all three
    # before, so Ann and Cat got the message twice. The send now leaves what came of each
    # chat in its job, and Try again goes by it: to Bob only. It is that send going
    # on, not a run of its own: the count and the time of the send stay as they are.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    partial = state._find_schedule(job["id"])
    assert partial["lastError"] == "Sent to 2/3 chats. Bob: blocked"
    assert partial["status"] == "error" and partial["sentCount"] == 1
    assert partial["runReport"]["at"] == partial["lastRunAt"]
    assert partial["runReport"]["status"] == "completed"
    assert _report(partial) == [("Ann", "sent", ""), ("Bob", "failed", "blocked"),
                                ("Cat", "sent", "")]
    assert "runProgress" not in partial and _saved(state, job["id"]) == partial
    sent_at, first_line = partial["lastRunAt"], dict(partial["history"][-1])
    api.fail_for = set()
    result = _try_again(state, job)
    assert result["ok"] is True and result["messageIds"] == ["m3"]
    assert api.sent == [("text", _A, "hi Ann"), ("text", _C, "hi Cat"), ("text", _B, "hi Bob")]
    done = state._find_schedule(job["id"])
    assert done["lastError"] is None and done["status"] == "completed"
    assert done["sentCount"] == 1 and done["lastRunAt"] == sent_at
    assert done["lastMessageId"] == "m3" and done["enabled"] is False
    assert "runReport" not in done and "runProgress" not in done and not done["running"]
    assert done["history"][-2] == first_line
    assert done["history"][-1] == {
        "at": done["history"][-1]["at"], "ok": True, "messageIds": ["m3"], "again": True,
    }
    assert _saved(state, job["id"]) == done
    assert _logged(state).count("schedule.run.again") == 1
    # Nothing is left to try again, and nothing is sent to everyone in its place.
    with pytest.raises(WebError) as refused:
        _try_again(state, job)
    assert refused.value.code == "schedule_nothing_missed" and refused.value.status == 409
    assert len(api.sent) == 3 and state._find_schedule(job["id"]) == done


def test_try_again_that_leaves_a_chat_out_again_says_how_the_whole_send_stands(ctx):
    # Bob's and Cat's failed. Try again reaches Cat, and Bob's fails once more: the
    # report and the error are of the whole send again, and the next Try again is for
    # Bob alone.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C), mode="repeat",
                                 intervalMinutes=60, exactTime=True)
    partial = state._find_schedule(job["id"])
    assert partial["lastError"] == "Sent to 1/3 chats. Bob: blocked; Cat: blocked"
    assert partial["runReport"]["status"] == "waiting"
    next_run, sent_at = partial["nextRunAt"], partial["lastRunAt"]
    api.fail_for = {_B}
    assert _try_again(state, job)["queued"] is True  # two chats: not while the request waits
    assert _sent_to(api) == [_A, _C]
    left = state._find_schedule(job["id"])
    assert left["lastError"] == "Sent to 2/3 chats. Bob: blocked" and left["status"] == "error"
    assert _report(left) == [("Ann", "sent", ""), ("Bob", "failed", "blocked"),
                             ("Cat", "sent", "")]
    assert left["runReport"]["status"] == "waiting"
    assert left["history"][-1] == {
        "at": left["history"][-1]["at"], "ok": False, "error": left["lastError"],
        "messageIds": ["m2"], "again": True,
    }
    assert left["sentCount"] == 1 and left["lastRunAt"] == sent_at
    assert left["nextRunAt"] == next_run and left["enabled"] is True
    api.fail_for = set()
    _try_again(state, job)
    assert _sent_to(api) == [_A, _C, _B]
    done = state._find_schedule(job["id"])
    assert done["lastError"] is None and done["status"] == "waiting"
    assert "runReport" not in done and done["sentCount"] == 1 and done["nextRunAt"] == next_run


def test_try_again_reaches_the_chats_a_sign_in_cut_off(ctx):
    # LINE asked to sign in again after the first chat: the two others are named as not
    # sent. Once the account is connected again, Try again sends to those two.
    state, _owner, api = ctx
    job = _job(state, targets=_THREE)
    original = api.send_text

    def send(to, text):
        if to == _A:
            return original(to, text)
        state.account_store.mark_session_reauth_required("acct", "revoked")
        raise webapp_module.LineAuthError("session revoked")

    api.send_text = send
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    cut = state._find_schedule(job["id"])
    assert _report(cut) == [
        ("Ann", "sent", ""),
        ("Bob", "unsent", "LINE asked to sign in again"),
        ("Cat", "unsent", "LINE asked to sign in again"),
    ]
    state.account_store.mark_session_connected("acct")
    api.send_text = original
    _try_again(state, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = state._find_schedule(job["id"])
    assert done["lastError"] is None and "runReport" not in done and done["sentCount"] == 1


def test_try_again_does_not_send_to_a_chat_that_got_part_of_it(ctx):
    # Ann got the text and not its picture: she is named, and Try again leaves her out
    # (it would send the text again). With nobody else left, it is refused.
    state, _owner, api = ctx
    job = _job(state, attachImage=True, imageData=base64.b64encode(b"picture").decode(),
               imageName="sale.png", targets=_THREE[:2])
    upload = api.send_image

    def picture(to, data, name=None):
        if to == _A:
            raise RuntimeError("the picture upload failed")
        return upload(to, data, name=name)

    api.send_image = picture
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    partial = state._find_schedule(job["id"])
    assert _report(partial) == [("Ann", "part", "the picture upload failed"), ("Bob", "sent", "")]
    sent = list(api.sent)
    with pytest.raises(WebError) as refused:
        _try_again(state, job)
    assert refused.value.code == "schedule_nothing_missed" and api.sent == sent
    assert state._find_schedule(job["id"]) == partial


@pytest.mark.parametrize("unsure", [False, True])
def test_a_chat_that_may_not_have_got_it_is_sent_to_only_when_the_owner_says_so(
    ctx, restart, unsure
):
    # Ann's failed, and LinePassport was killed while Bob's message was on its way; Cat
    # got hers after the restart. Try again sends to Ann. Bob, who may have got it, gets
    # it only when the owner ticks his box (and then twice, if it had arrived).
    state, _owner, api = ctx
    job = _job(state, targets=_THREE)
    original = api.send_text

    def send(to, text):
        if to == _B:
            raise _Killed
        return original(to, text)

    api.send_text = send
    api.fail_for = {_A}
    with pytest.raises(_Killed):
        state._execute_schedule(job["id"], manual=False)
    del api.send_text
    again = restart(api)
    _round(again)
    partial = again._find_schedule(job["id"])
    assert partial["lastError"] == f"Sent to 1/3 chats. Ann: blocked; Bob: {_UNKNOWN}"
    assert _report(partial) == [("Ann", "failed", "blocked"), ("Bob", "sending", ""),
                                ("Cat", "sent", "")]
    assert _sent_to(api) == [_C]
    api.fail_for = set()
    _try_again(again, job, include_unsure=unsure)
    done = again._find_schedule(job["id"])
    if unsure:
        assert _sent_to(api) == [_C, _A, _B]
        assert done["lastError"] is None and "runReport" not in done
    else:
        assert _sent_to(api) == [_C, _A]
        assert done["lastError"] == f"Sent to 2/3 chats. Bob: {_UNKNOWN}"
        assert _report(done) == [("Ann", "sent", ""), ("Bob", "sending", ""),
                                 ("Cat", "sent", "")]
        # Only Bob is left, and only with the owner's word.
        with pytest.raises(WebError) as refused:
            _try_again(again, job)
        assert refused.value.code == "schedule_nothing_missed"
        _try_again(again, job, include_unsure=True)
        assert _sent_to(api) == [_C, _A, _B]
        assert again._find_schedule(job["id"])["lastError"] is None
    assert again._find_schedule(job["id"])["sentCount"] == 1


def test_try_again_leaves_the_time_of_a_once_a_day_send_as_it_is(ctx):
    # A once-a-day send goes out once in each window, counted from its last run's time.
    # Try again is that run going on: the time stays, so the send still goes out at
    # its next start.
    state, _owner, api = ctx
    job, _opened = _open_window(state, targets=_THREE)
    api.fail_for = {_B}
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    partial = state._find_schedule(job["id"])
    partial["lastRunAt"] = "2026-11-24T09:00:05"  # (a time no clock gives the test now)
    next_run = partial["nextRunAt"]
    api.fail_for = set()
    _try_again(state, job)
    done = state._find_schedule(job["id"])
    assert _sent_to(api) == [_A, _C, _B] and done["lastError"] is None
    assert done["lastRunAt"] == "2026-11-24T09:00:05" and done["nextRunAt"] == next_run
    assert done["status"] == "waiting" and done["sentCount"] == 1


# -- when the report is dropped -----------------------------------------------------------


def test_send_now_after_a_send_that_left_a_chat_out_goes_to_every_chat(ctx):
    # Send now, from the schedule's menu, is a send of its own to all its chats: it
    # counts, and the report of the send before goes as it sends to its first chat.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    api.fail_for = set()
    assert state.run_schedule_now(job["id"], "acct")["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _C, _A, _B, _C]
    done = state._find_schedule(job["id"])
    assert done["sentCount"] == 2 and done["lastError"] is None and "runReport" not in done
    assert "again" not in done["history"][-1]


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        ({"text": "new {name}"}, False),
        ({"targets": _THREE[:2]}, False),
        ({"targets": [_THREE[1], _THREE[0], _THREE[2]]}, False),
        ({"patternTexts": ["hello {name}", "good day {name}"]}, False),
        ({"encrypt": True}, False),
        ({"attachImage": True, "imageData": base64.b64encode(b"picture").decode()}, False),
        ({"contentSource": "api", "apiUrl": "https://example.com/promo"}, False),
        ({"contentSource": "api", "apiUrl": "https://example.com/promo", "apiMethod": "POST",
          "apiBody": "{}"}, False),
        ({"contentSource": "ai_image", "aiPrompt": "a red sale sign"}, False),
        ({"contentSource": "image", "imageSource": "https://example.com/sale.png"}, False),
        ({"name": "renamed"}, True),
        ({"runAt": "2099-01-01T09:00"}, True),
        ({"exactTime": True, "maxRuns": 1}, True),
    ],
)
def test_an_edit_that_changes_what_is_sent_or_to_whom_drops_the_report(ctx, change, kept):
    # Edited after the send: with another text, picture or source, or other chats, the
    # report is about another send, and Try again no longer goes by it (it is refused:
    # Send now sends the new message to everyone). A new name or time leaves it.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    body = {"accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
            "runAt": "2026-01-01T09:00", "targets": _THREE}
    edited = state.update_schedule(job["id"], {**body, **change})["schedule"]
    assert ("runReport" in edited) is kept
    assert edited["lastError"] == "Sent to 2/3 chats. Bob: blocked"
    api.fail_for = set()
    if kept:
        _try_again(state, job)
        assert _sent_to(api) == [_A, _C, _B]
    else:
        with pytest.raises(WebError) as refused:
            _try_again(state, job)
        assert refused.value.code == "schedule_nothing_missed" and _sent_to(api) == [_A, _C]


@pytest.mark.parametrize(
    "how", ["clear stuck", "a failed send", "a send that cannot be made", "account removed"]
)
def test_the_report_goes_when_it_is_no_longer_about_the_last_send(ctx, monkeypatch, how):
    state, owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60, exactTime=True)
    assert "runReport" in state._find_schedule(job["id"])
    making = webapp_module._resolve_job_contents
    if how == "clear stuck":
        # The failure is cleared, and with it what Try again went by.
        assert state.clear_stuck_schedules("acct", owner)["cleared"] == 1
    elif how == "a failed send":
        # The next send reaches nobody: Try again after that is for every chat.
        api.fail_for = set()
        api.fail_times = 3
        with pytest.raises(WebError):
            state._execute_schedule(job["id"], manual=False)
    elif how == "a send that cannot be made":
        # The next send fails before it comes to a chat: the schedule's failure is
        # that one now, and Try again after it is for every chat as well.
        def cannot(*args, **kwargs):
            raise RuntimeError("temporary network error")

        api.fail_for = set()
        monkeypatch.setattr(webapp_module, "_resolve_job_contents", cannot)
        with pytest.raises(WebError):
            state._execute_schedule(job["id"], manual=False)
        assert state._find_schedule(job["id"])["lastError"] == "temporary network error"
    else:
        state._commit_account_removal("acct")
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    after = state._find_schedule(job["id"])
    assert "runReport" not in after and "runReport" not in _saved(state, job["id"])
    api.fail_times = 0
    sent = list(api.sent)
    if how != "account removed":
        with pytest.raises(WebError) as refused:
            _try_again(state, job)
        assert refused.value.code == "schedule_nothing_missed" and api.sent == sent


def test_clear_stuck_jobs_that_cannot_be_saved_keeps_the_report(ctx, monkeypatch):
    state, owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    before = copy.deepcopy(state._find_schedule(job["id"]))
    _store_fails(state, monkeypatch, lambda key: key == "schedules")
    with pytest.raises(OSError):
        state.clear_stuck_schedules("acct", owner)
    assert state._find_schedule(job["id"]) == before


# -- a Try again that is stopped, or cannot be saved --------------------------------------


def test_a_try_again_killed_partway_goes_on_and_still_counts_as_no_run(
    ctx, restart, monkeypatch
):
    # Bob and Cat missed the send. Try again sends to Bob, and LinePassport is killed in
    # the pause before Cat. The next start goes on with it by itself: Cat gets it, Bob
    # and Ann nothing more, and it ends as a Try again (the send is not counted twice).
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    _in_a_senders_pause(state, monkeypatch, _kill)
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _B]
    left = _saved(state, job["id"])
    assert left["running"] is True and left["runProgress"]["retry"] is True
    assert left["runProgress"]["only"] == [_B, _C]
    assert _turns(left) == [("Ann", "sent"), ("Bob", "sent")]
    assert "runReport" in left  # kept until the Try again ends
    again = restart(api)
    cut = again._find_schedule(job["id"])
    assert not cut["running"] and cut["runProgress"]["cut"] == "stopped"
    _round(again)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["sentCount"] == 1 and done["lastError"] is None and "runReport" not in done
    assert done["history"][-1] == {
        "at": done["history"][-1]["at"], "ok": True, "messageIds": ["m2", "m3"],
        "again": True, "resumed": True,
    }
    assert done["status"] == "completed" and "runProgress" not in done
    _round(again)
    assert len(api.sent) == 3


@pytest.mark.parametrize("stop", ["ctrl-c", "the system", "cannot save the next turn"])
def test_a_try_again_stopped_after_a_chat_got_it_never_sends_to_that_chat_again(
    ctx, restart, monkeypatch, stop
):
    # Bob and Cat missed the send. The Try again reaches Bob, and is stopped in the
    # pause before Cat. Whatever stopped it, Bob has had his turn for good:
    # - Ctrl-C ends it: Cat is named as not reached, to try again for later;
    # - a stop by the system pauses it, and the next start goes on with Cat;
    # - Cat's turn cannot be saved (a full disk): it goes on once it can be.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    full = {"on": False}
    _store_fails(state, monkeypatch, lambda key: full["on"] and key == "schedules")

    def stops():
        if stop == "cannot save the next turn":
            full["on"] = True
        else:
            state.stop_pauses_sends = stop == "the system"
            state.scheduler.stop_event.set()

    _in_a_senders_pause(state, monkeypatch, stops)
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _B]
    left = state._find_schedule(job["id"])
    if stop == "ctrl-c":
        assert left["lastError"] == "Sent to 2/3 chats. Cat: not sent, LinePassport stopped"
        assert _report(left) == [("Ann", "sent", ""), ("Bob", "sent", ""),
                                 ("Cat", "unsent", "LinePassport stopped")]
        assert left["history"][-1]["again"] is True and "runProgress" not in left
        assert left["history"][-1]["messageIds"] == ["m2"] and not left["running"]
        after = restart(api)
    elif stop == "the system":
        assert left["running"] is True and _saved(state, job["id"]) == left
        assert _turns(left) == [("Ann", "sent"), ("Bob", "sent")]
        after = restart(api)
        _round(after)
    else:
        assert not left["running"] and left["runProgress"]["cut"] == "unsaved"
        assert _turns(left) == [("Ann", "sent"), ("Bob", "sent")]
        _round(state)  # (the schedules still cannot be saved: nothing goes on)
        assert _sent_to(api) == [_A, _B]
        full["on"] = False
        after = state
        _round(after)
    if stop == "ctrl-c":
        _round(after)
        assert _sent_to(api) == [_A, _B]
        _try_again(after, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = after._find_schedule(job["id"])
    assert done["lastError"] is None and done["sentCount"] == 1 and "runReport" not in done
    assert done["history"][-1]["again"] is True and done["status"] == "completed"
    assert done["history"][-1].get("resumed", False) is (stop != "ctrl-c")
    _round(after)
    assert len(api.sent) == 3


def test_a_new_send_drops_the_report_as_it_sends_to_its_first_chat(ctx, restart):
    # The schedule's next send begins, and LinePassport is killed while its first chat
    # is being sent to. From that chat's turn on, the report is of a send that is no
    # longer the last: nothing is tried again by it, in this process or the next.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60, exactTime=True)
    assert "runReport" in _saved(state, job["id"])
    original = api.send_text
    seen = []

    def send(to, text):
        seen.append("runReport" in _saved(state, job["id"]))
        raise _Killed

    api.send_text = send
    api.fail_for = set()
    state._find_schedule(job["id"])["nextRunAt"] = time.time() - 60  # its next run is due
    state.save_schedules()
    with pytest.raises(_Killed):
        state._execute_schedule(job["id"], manual=False)
    assert seen == [False] and "runReport" not in state._find_schedule(job["id"])
    api.send_text = original
    again = restart(api)
    assert "runReport" not in again._find_schedule(job["id"])
    _round(again)
    assert _sent_to(api) == [_A, _C, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] == f"Sent to 2/3 chats. Ann: {_UNKNOWN}" and done["sentCount"] == 2
    assert _report(done) == [("Ann", "sending", ""), ("Bob", "sent", ""), ("Cat", "sent", "")]


@pytest.mark.parametrize("stop", ["ctrl-c", "the system", "cannot save its first turn"])
def test_a_try_again_stopped_before_it_came_to_a_chat_did_not_happen(ctx, monkeypatch, stop):
    # LinePassport stops, or the disk fills, as Try again is about to send: nothing went
    # out, and the job is as it was, with the report, so that Try again works later.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    before = copy.deepcopy(state._find_schedule(job["id"]))
    api.fail_for = set()
    full = {"on": False}
    if stop == "cannot save its first turn":
        _store_fails(state, monkeypatch, lambda key: full["on"] and key == "schedules")
        making = webapp_module._resolve_job_contents

        def make(*args, **kwargs):
            full["on"] = True
            return making(*args, **kwargs)

        monkeypatch.setattr(webapp_module, "_resolve_job_contents", make)
    else:
        state.stop_pauses_sends = stop == "the system"
        state.scheduler.stop_event.set()
    with pytest.raises(WebError) as refused:
        state.run_schedule_now(job["id"], "acct", retry=True)
    expected = "schedules_unsaved" if stop == "cannot save its first turn" else "server_stopping"
    assert refused.value.code == expected and _sent_to(api) == [_A, _C]
    assert state._find_schedule(job["id"]) == before
    if stop != "cannot save its first turn":
        assert _saved(state, job["id"]) == before


@pytest.mark.parametrize("killed", ["as it made its message", "after its first send failed"])
def test_a_try_again_killed_before_a_chat_got_it_did_not_happen(
    ctx, restart, monkeypatch, killed
):
    # LinePassport is killed as a Try again begins, or after Bob's send failed once
    # more, before Cat's turn. None of its chats got anything: the next start leaves
    # the job as it was before the Try again, with its report and its error, and sends
    # nothing by itself. The owner tries again.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C), mode="repeat",
                                 intervalMinutes=60, exactTime=True)
    assert state._find_schedule(job["id"])["status"] == "error"
    if killed == "as it made its message":
        # (The owner had switched the schedule off since: that is its status, then.)
        state.toggle_schedule(job["id"], False, "acct")
        api.fail_for = set()
        making = _while_its_message_is_made(monkeypatch, _kill)
        was = "paused"
    else:
        api.fail_for = {_B}
        making = webapp_module._resolve_job_contents
        _in_a_senders_pause(state, monkeypatch, _kill)
        was = "error"
    before = copy.deepcopy(state._find_schedule(job["id"]))
    assert before["status"] == was and before["runReport"]["status"] == "waiting"
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    left = _saved(state, job["id"])
    assert left["running"] is True and left["runProgress"]["only"] == [_B, _C]
    assert left["runProgress"]["was"] == was
    assert left["runProgress"]["status"] == ("waiting" if was == "error" else "paused")
    assert _turns(left) == [("Ann", "sent")] + (
        [] if killed == "as it made its message" else [("Bob", "failed")]
    )
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    api.fail_for = set()
    again = restart(api)
    back, stored = dict(again._find_schedule(job["id"])), _saved(again, job["id"])
    assert back.pop("ownerId") == stored.pop("ownerId")  # (written at each start)
    assert back == before == stored
    _round(again)
    assert _sent_to(api) == [_A]
    _try_again(again, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] is None and done["sentCount"] == 1
    assert done["status"] == ("waiting" if was == "error" else "paused")


def test_a_try_again_that_no_sender_can_take_is_refused(ctx):
    # LinePassport is stopping (its senders are shut down) as the owner tries again
    # for two chats: refused, and nothing is left behind that would go on later.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    before = copy.deepcopy(state._find_schedule(job["id"]))
    api.fail_for = set()
    state.schedule_executor.shutdown(wait=True)
    with pytest.raises(WebError) as refused:
        state.run_schedule_now(job["id"], "acct", retry=True)
    assert refused.value.code == "server_stopping" and _sent_to(api) == [_A]
    assert state._find_schedule(job["id"]) == before == _saved(state, job["id"])
    assert state.schedule_inflight == set()


def test_a_chat_added_while_a_try_again_waits_to_go_on_is_no_part_of_it(
    ctx, restart, monkeypatch
):
    # Bob and Cat missed the send. Its Try again is killed after Bob, and before the
    # next start goes on with it the owner adds Dan to the schedule. The Try again is
    # for the chats that missed that send: Cat gets it. Dan was no part of that send,
    # and gets the schedule's next one.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = {_C}
    _in_a_senders_pause(state, monkeypatch, _kill)
    state.run_schedule_now(job["id"], "acct", retry=True)
    assert _wait_until(lambda: not state.schedule_inflight)
    again = restart(api)
    dan = "u" + "4" * 32
    again.update_schedule(job["id"], {
        "accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
        "runAt": "2026-01-01T09:00", "targets": [*_THREE, {"mid": dan, "name": "Dan"}],
    })
    assert "runReport" not in again._find_schedule(job["id"])  # (its chats changed)
    _round(again)
    assert _sent_to(api) == [_A, _B]
    left = again._find_schedule(job["id"])
    assert left["lastError"] == "Sent to 2/3 chats. Cat: blocked"
    assert _report(left) == [("Ann", "sent", ""), ("Bob", "sent", ""),
                             ("Cat", "failed", "blocked")]
    api.fail_for = set()
    _try_again(again, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] is None and done["sentCount"] == 1 and "runReport" not in done


def test_a_try_again_whose_every_send_fails_names_them_again(ctx):
    # Bob's fails once more, and nothing else is left to send: the send stands as it
    # stood, and the try that failed has its own line.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    before = copy.deepcopy(state._find_schedule(job["id"]))
    result = _try_again(state, job)
    assert result["ok"] is True and result["messageIds"] == []
    left = state._find_schedule(job["id"])
    assert left["history"][-1] == {
        "at": left["history"][-1]["at"], "ok": False, "error": before["lastError"],
        "messageIds": [], "again": True,
    }
    del left["history"][-1]
    # (The report is written anew: it is another one, which says the same.)
    assert left["runReport"]["id"] != before["runReport"]["id"]
    left["runReport"].update(id=before["runReport"]["id"], at=before["runReport"]["at"])
    assert left == before and _sent_to(api) == [_A, _C]


def test_try_again_is_refused_when_the_report_is_not_the_one_that_was_shown(ctx):
    # The page shows that Bob and Cat missed the send. Before the owner presses its
    # button, the send is tried again elsewhere (another tab, a colleague): Bob gets
    # it, Cat's fails once more. The first page's request names the report it showed,
    # which is not the schedule's any more: refused, and nothing is sent, instead of
    # a send to other chats than the page named.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    shown = state._find_schedule(job["id"])["runReport"]["id"]
    assert len(shown) == 12
    api.fail_for = {_C}
    _try_again(state, job, report_id=shown)
    assert _sent_to(api) == [_A, _B]
    before = copy.deepcopy(state._find_schedule(job["id"]))
    assert before["runReport"]["id"] != shown
    api.fail_for = set()
    for stale in (shown, "", "another"):
        with pytest.raises(WebError) as refused:
            state.run_schedule_now(job["id"], "acct", retry=True, report_id=stale)
        assert refused.value.code == "schedule_report_changed" and refused.value.status == 409
    assert _sent_to(api) == [_A, _B] and state._find_schedule(job["id"]) == before
    _try_again(state, job, report_id=before["runReport"]["id"])
    assert _sent_to(api) == [_A, _B, _C]
    # With no report left there is none to name either.
    with pytest.raises(WebError) as refused:
        state.run_schedule_now(job["id"], "acct", retry=True, report_id=shown)
    assert refused.value.code == "schedule_report_changed" and len(api.sent) == 3


def test_a_try_again_whose_message_cannot_be_made_names_its_chats_as_not_sent(
    ctx, monkeypatch
):
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    api.fail_for = set()
    making = webapp_module._resolve_job_contents

    def cannot(*args, **kwargs):
        raise RuntimeError("temporary network error")

    monkeypatch.setattr(webapp_module, "_resolve_job_contents", cannot)
    _try_again(state, job)
    left = state._find_schedule(job["id"])
    assert left["lastError"] == "Sent to 2/3 chats. Bob: not sent, temporary network error"
    assert _report(left) == [("Ann", "sent", ""), ("Bob", "unsent", "temporary network error"),
                             ("Cat", "sent", "")]
    assert left["status"] == "error" and left["sentCount"] == 1 and _sent_to(api) == [_A, _C]
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    _try_again(state, job)
    assert _sent_to(api) == [_A, _C, _B]
    assert state._find_schedule(job["id"])["lastError"] is None


def _nobody_known_to_have_got_it(state, api, restart):
    """A send to Ann and Bob: Ann's failed, and LinePassport was killed while Bob's was
    on its way. Returns LinePassport after its next start, where the send has ended."""
    job = _job(state, targets=_THREE[:2])
    original = api.send_text

    def send(to, text):
        if to == _B:
            raise _Killed
        return original(to, text)

    api.send_text = send
    api.fail_for = {_A}
    with pytest.raises(_Killed):
        state._execute_schedule(job["id"], manual=False)
    del api.send_text
    again = restart(api)
    _round(again)
    ended = again._find_schedule(job["id"])
    assert ended["lastError"] == f"Sent to 0/2 chats. Ann: blocked; Bob: {_UNKNOWN}"
    assert _report(ended) == [("Ann", "failed", "blocked"), ("Bob", "sending", "")]
    assert _sent_to(api) == []
    return again, job


@pytest.mark.parametrize("fails", ["every send", "what it sends", "the sign-in"])
def test_a_try_again_that_fails_as_a_whole_leaves_the_send_as_it_stood(
    ctx, restart, monkeypatch, fails
):
    # No chat is known to have got the send, and the owner tries again for both. The
    # try reaches nobody: the send stands as it stood, with its report (Bob may still
    # have got it the first time), and the try that failed has a line of its own. The
    # next Try again asks about Bob again.
    state, _owner, api = ctx
    again, job = _nobody_known_to_have_got_it(state, api, restart)
    before = copy.deepcopy(again._find_schedule(job["id"]))
    making = webapp_module._resolve_job_contents
    if fails == "every send":
        api.fail_for = {_A, _B}
        error = "blocked"
    elif fails == "what it sends":
        def cannot(*args, **kwargs):
            raise RuntimeError("temporary network error")

        monkeypatch.setattr(webapp_module, "_resolve_job_contents", cannot)
        error = "temporary network error"
    else:
        def sign_in(to, text):
            again.account_store.mark_session_reauth_required("acct", "revoked")
            raise webapp_module.LineAuthError("session revoked")

        api.send_text = sign_in
        error = webapp_module._SCHEDULE_SIGN_IN_ERROR
    assert again.run_schedule_now(job["id"], "acct", retry=True, include_unsure=True)["queued"]
    assert _wait_until(lambda: not again.schedule_inflight)
    left = again._find_schedule(job["id"])
    assert left["history"][-1] == {
        "at": left["history"][-1]["at"], "ok": False, "error": error, "again": True,
    }
    del left["history"][-1]
    assert left == before and _sent_to(api) == []
    assert _saved(again, job["id"])["runReport"] == before["runReport"]
    logged = _logged(again)
    assert logged[-1] == "schedule.run.error" and logged.count("schedule.run.again") == 1
    # Now it works: Ann gets it, and Bob only with the owner's word.
    api.fail_for = set()
    api.__dict__.pop("send_text", None)
    again.account_store.mark_session_connected("acct")
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    _try_again(again, job)
    assert _sent_to(api) == [_A]
    assert again._find_schedule(job["id"])["lastError"] == f"Sent to 1/2 chats. Bob: {_UNKNOWN}"


def test_a_try_again_that_went_on_and_fails_as_a_whole_stays_cut_short(ctx, restart, monkeypatch):
    # (What _undo_try_again does for a Try again that reached chats before it was cut
    # short: it is not forgotten, and goes on at the next round.)
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    _in_a_senders_pause(state, monkeypatch, _kill)
    state.run_schedule_now(job["id"], "acct", retry=True)
    assert _wait_until(lambda: not state.schedule_inflight)
    again = restart(api)
    before, begun = again._begin_schedule_run(job["id"], "acct")
    again._undo_try_again(job["id"], begun["runToken"], before, began=True, error="boom")
    cut = again._find_schedule(job["id"])
    assert not cut["running"] and "runToken" not in cut and cut["status"] == "paused"
    assert cut["runProgress"]["cut"] == "stopped"
    assert _turns(cut) == [("Ann", "sent"), ("Bob", "sent")] and _saved(again, job["id"]) == cut
    # Not for a job that another run has taken over since.
    again._undo_try_again(job["id"], "another run's", before, began=False, error="boom")
    assert again._find_schedule(job["id"]) == cut
    _round(again)
    assert _sent_to(api) == [_A, _B, _C]
    assert again._find_schedule(job["id"])["history"][-1]["again"] is True


def test_a_try_again_killed_while_its_message_is_on_its_way_never_sends_it_again(ctx, restart):
    # Bob and Cat missed the send. LinePassport is killed while the Try again's message
    # to Bob is on its way: nobody knows whether it arrived. The Try again has begun
    # with that: the next start goes on with Cat, and Bob is named as one that may not
    # have got it. He is sent to again only with the owner's word.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    original = api.send_text

    def send(to, text):
        if to == _B:
            raise _Killed
        return original(to, text)

    api.send_text = send
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    left = _saved(state, job["id"])
    assert left["running"] is True and _turns(left) == [("Ann", "sent"), ("Bob", "sending")]
    del api.send_text
    again = restart(api)
    _round(again)
    assert _sent_to(api) == [_A, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] == f"Sent to 2/3 chats. Bob: {_UNKNOWN}" and done["sentCount"] == 1
    assert _report(done) == [("Ann", "sent", ""), ("Bob", "sending", ""), ("Cat", "sent", "")]
    assert done["history"][-1] == {
        "at": done["history"][-1]["at"], "ok": False, "error": done["lastError"],
        "messageIds": ["m2"], "again": True, "resumed": True,
    }
    with pytest.raises(WebError) as refused:
        _try_again(again, job)
    assert refused.value.code == "schedule_nothing_missed" and _sent_to(api) == [_A, _C]
    _try_again(again, job, include_unsure=True)
    assert _sent_to(api) == [_A, _C, _B]
    assert again._find_schedule(job["id"])["lastError"] is None


@pytest.mark.parametrize("stop", ["ctrl-c", "the system", "cannot save the next turn"])
def test_a_try_again_that_went_on_and_is_stopped_again_keeps_what_it_reached(
    ctx, restart, monkeypatch, stop
):
    # The Try again reached Bob and was killed. The next start goes on with it, and is
    # stopped in its turn before Cat's message (or cannot save her turn). It reached
    # nobody at this start, but it is no Try again that did not happen: Bob got it
    # before, and stays a chat that has had his turn.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    _in_a_senders_pause(state, monkeypatch, _kill)
    state.run_schedule_now(job["id"], "acct", retry=True)
    assert _wait_until(lambda: not state.schedule_inflight)
    again = restart(api)
    full = {"on": False}
    _store_fails(again, monkeypatch, lambda key: full["on"] and key == "schedules")
    making = webapp_module._resolve_job_contents
    if stop == "cannot save the next turn":
        _while_its_message_is_made(monkeypatch, lambda: full.update(on=True))
    else:
        again.stop_pauses_sends = stop == "the system"
        again.scheduler.stop_event.set()
    _round(again)
    assert _sent_to(api) == [_A, _B]
    left = again._find_schedule(job["id"])
    if stop == "ctrl-c":
        assert left["lastError"] == "Sent to 2/3 chats. Cat: not sent, LinePassport stopped"
        assert _report(left) == [("Ann", "sent", ""), ("Bob", "sent", ""),
                                 ("Cat", "unsent", "LinePassport stopped")]
        assert "runProgress" not in left and left["history"][-1]["again"] is True
    else:
        assert _turns(left) == [("Ann", "sent"), ("Bob", "sent")]
        assert left["running"] is (stop == "the system")
    full["on"] = False
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    if stop == "cannot save the next turn":
        after = again
        _round(after)
    else:
        after = restart(api)
        _round(after)
        if stop == "ctrl-c":
            assert _sent_to(api) == [_A, _B]
            _try_again(after, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = after._find_schedule(job["id"])
    assert done["lastError"] is None and done["sentCount"] == 1 and "runReport" not in done
    assert done["history"][-1]["again"] is True


@pytest.mark.parametrize("first", ["a Send now", "a Try again"])
def test_try_again_while_a_send_of_the_schedule_is_going_on_is_refused(ctx, monkeypatch, first):
    # A send of the schedule pauses between two chats when Try again is pressed (in
    # another tab, by a colleague): refused, and the send that is going on keeps its
    # record, with the turns of the chats it has reached.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    seen = {}

    def press():
        before = copy.deepcopy(state._find_schedule(job["id"]))
        try:
            state.run_schedule_now(job["id"], "acct", retry=True)
        except WebError as exc:
            seen["refused"] = (exc.status, str(exc))
        seen["as it was"] = state._find_schedule(job["id"]) == before
        seen["turns"] = _turns(before)

    _in_a_senders_pause(state, monkeypatch, press)
    again = first == "a Try again"
    assert state.run_schedule_now(job["id"], "acct", retry=again)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert seen == {
        "refused": (409, "Schedule is already running."),
        "as it was": True,
        "turns": [("Ann", "sent"), ("Bob", "sent")] if again else [("Ann", "sent")],
    }
    assert _sent_to(api) == ([_A, _B, _C] if again else [_A, _A, _B, _C])
    done = state._find_schedule(job["id"])
    assert done["lastError"] is None and done["sentCount"] == (1 if again else 2)


def test_try_again_while_the_schedules_next_send_waits_for_a_sender_is_refused(ctx):
    # The schedule's next send has come due and waits for a free sender when Try again
    # is pressed: refused. That send goes to every chat when its turn comes.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60, exactTime=True)
    api.fail_for = set()
    release = _hold_senders(state)
    state._find_schedule(job["id"])["nextRunAt"] = time.time() - 60
    state.save_schedules()
    state.run_due_schedules()
    assert job["id"] in state.schedule_inflight
    with pytest.raises(WebError) as refused:
        state.run_schedule_now(job["id"], "acct", retry=True)
    assert refused.value.status == 409 and str(refused.value) == "Schedule is already running."
    assert _sent_to(api) == [_A, _C]
    release.set()
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _C, _A, _B, _C]
    assert state._find_schedule(job["id"])["sentCount"] == 2


def test_a_new_send_whose_first_turn_cannot_be_saved_keeps_the_report(ctx, monkeypatch):
    # A Send now cannot save its first chat's turn (a full disk): it is not run, and
    # the report of the send before is still what Try again goes by.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    before = copy.deepcopy(state._find_schedule(job["id"]))
    api.fail_for = set()
    full = {"on": False}
    _store_fails(state, monkeypatch, lambda key: full["on"] and key == "schedules")
    making = _while_its_message_is_made(monkeypatch, lambda: full.update(on=True))
    with pytest.raises(WebError) as refused:
        state._execute_schedule(job["id"], manual=True)
    assert refused.value.code == "schedules_unsaved" and _sent_to(api) == [_A, _C]
    assert state._find_schedule(job["id"]) == before
    full["on"] = False
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    _try_again(state, job)
    assert _sent_to(api) == [_A, _C, _B]


def test_send_now_on_a_try_again_cut_short_with_no_chat_left_writes_its_end(ctx, restart):
    # The Try again for Bob was killed while his message was on its way: nothing of it
    # is left to send, only its end to write. Dan, added to the schedule since, is no
    # part of it. Send now writes that end, and says that nothing was sent.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    api.fail_for = set()
    original = api.send_text

    def send(to, text):
        raise _Killed

    api.send_text = send
    with pytest.raises(_Killed):
        state.run_schedule_now(job["id"], "acct", retry=True)
    api.send_text = original
    again = restart(api)
    dan = "u" + "4" * 32
    again.update_schedule(job["id"], {
        "accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
        "runAt": "2026-01-01T09:00", "targets": [*_THREE, {"mid": dan, "name": "Dan"}],
    })
    with pytest.raises(WebError) as refused:
        again.run_schedule_now(job["id"], "acct")
    assert refused.value.code == "schedule_cut_ended" and _sent_to(api) == [_A, _C]
    assert again.schedule_inflight == set()
    ended = again._find_schedule(job["id"])
    assert ended["lastError"] == f"Sent to 2/3 chats. Bob: {_UNKNOWN}"
    assert ended["history"][-1]["again"] is True and "runProgress" not in ended


def test_a_report_of_an_older_send_counts_for_nothing(ctx, restart):
    # LinePassport was put back to an earlier version for a while. That version knows
    # nothing of reports: it sent the schedule again, counted that send and wrote its
    # failure (Cat's), and left the report on the job, which is of the send before
    # (Bob's failed). Back on this version, Try again must not go by it: Bob got the
    # later send. The report notes the count of the schedule's sends it was written
    # at, and is dropped when that is not the count any more.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60, exactTime=True)
    data = state.store.get("schedules", {"schedules": []})
    [stored] = [item for item in data["schedules"] if item["id"] == job["id"]]
    report = copy.deepcopy(stored["runReport"])
    assert report["sentCount"] == stored["sentCount"] == 1
    stored.update(sentCount=2, lastError="Sent to 2/3 chats. Cat: blocked")
    state.store.set("schedules", data)
    again = restart(api)
    back = again._find_schedule(job["id"])
    assert "runReport" not in back and "runReport" not in _saved(again, job["id"])
    api.fail_for = set()
    with pytest.raises(WebError) as refused:
        again.run_schedule_now(job["id"], "acct", retry=True)
    assert refused.value.code == "schedule_nothing_missed" and _sent_to(api) == [_A, _C]
    # (In one process as well: a report counts only at the count it was written at.)
    read = webapp_module._run_report
    assert read({"sentCount": 1, "runReport": report}) == report
    assert read({"sentCount": 2, "runReport": report}) is None
    for count in ("many", None):
        assert read({"sentCount": 1, "runReport": {**report, "sentCount": count}}) is None
    assert read({"sentCount": 1, "runReport": {"id": "x", "chats": report["chats"]}}) is None
    assert webapp_module._try_again_record({**back, "runReport": report}, True) is None


@pytest.mark.parametrize("change", ["switched off", "moved to a new time", "cleared as stuck"])
def test_a_change_made_while_a_try_again_waits_to_go_on_stands_when_it_ends(
    ctx, restart, monkeypatch, change
):
    # The Try again was killed after Bob. Before the next start goes on with it, the
    # owner switches the schedule off, gives it a new time, or clears its failure.
    # When the Try again has ended, the schedule's status is what that change left: not
    # the one the Try again noted as it began (On for the hourly send, Done for the
    # one that had run).
    state, owner, api = ctx
    hourly = change == "switched off"
    job = _sent_with_one_blocked(
        state, api, blocked=(_B, _C),
        **({"mode": "repeat", "intervalMinutes": 60, "exactTime": True} if hourly else {}),
    )
    assert state._find_schedule(job["id"])["runReport"]["status"] == (
        "waiting" if hourly else "completed"
    )
    api.fail_for = set()
    _in_a_senders_pause(state, monkeypatch, _kill)
    state.run_schedule_now(job["id"], "acct", retry=True)
    assert _wait_until(lambda: not state.schedule_inflight)
    again = restart(api)
    if hourly:
        again.toggle_schedule(job["id"], False, "acct")
    elif change == "cleared as stuck":
        again.clear_stuck_schedules("acct", again.web_auth._find_user(owner["id"]))
    else:
        again.update_schedule(job["id"], {
            "accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
            "runAt": "2099-01-01T09:00", "targets": _THREE, "enabled": True,
        })
    left = "waiting" if change == "moved to a new time" else "paused"
    changed = again._find_schedule(job["id"])
    assert changed["runProgress"]["status"] == changed["status"] == left
    assert changed["runProgress"]["was"] == left
    _round(again)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] is None and done["status"] == left
    assert done["enabled"] is (change == "moved to a new time")


@pytest.mark.parametrize("gone", ["the schedule is deleted", "the account is removed"])
def test_a_try_again_stops_before_its_next_chat_once_its_schedule_is_gone(
    ctx, monkeypatch, gone
):
    # Deleted, or its account removed, while the Try again pauses after Bob: like any
    # send, it goes to no further chat, and writes nothing to what is left.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()

    def remove():
        if gone == "the schedule is deleted":
            state.delete_schedule(job["id"], "acct")
        else:
            state._commit_account_removal("acct")

    _in_a_senders_pause(state, monkeypatch, remove)
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _B]
    left = state._schedule_or_none(job["id"])
    if gone == "the schedule is deleted":
        assert left is None
    else:
        assert left["status"] == "account deleted" and not left["running"]
        assert "runProgress" not in left and "runReport" not in left and "runToken" not in left
        assert left["history"][-1].get("again") is None


def test_try_again_after_the_last_of_a_schedules_runs_leaves_it_done(ctx):
    # The hourly schedule was on the last run its maxRuns allows, and Bob missed it. It
    # is done, and stays done when Bob has got it: no run comes after.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60,
                                 exactTime=True, maxRuns=1)
    partial = state._find_schedule(job["id"])
    assert partial["runReport"]["status"] == "completed" and partial["enabled"] is False
    api.fail_for = set()
    _try_again(state, job)
    done = state._find_schedule(job["id"])
    assert _sent_to(api) == [_A, _C, _B] and done["lastError"] is None
    assert done["status"] == "completed" and done["enabled"] is False
    assert done["sentCount"] == 1 and done["nextRunAt"] is None
    _round(state)
    assert len(api.sent) == 3


def test_a_chat_taken_off_the_schedule_while_the_send_went_out_is_not_tried_again(
    ctx, monkeypatch
):
    # While the send pauses after Ann, the owner takes Bob off the schedule. The send
    # still goes to him (it began with him), and fails. The report names him, but he
    # is no chat of the schedule any more: there is nobody to try again for.
    state, _owner, api = ctx
    job = _job(state, targets=_THREE)
    api.fail_for = {_B}

    def edit():
        state.update_schedule(job["id"], {
            "accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
            "runAt": "2026-01-01T09:00", "targets": [_THREE[0], _THREE[2]],
        })

    _in_the_pause(state, monkeypatch, edit)
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    left = copy.deepcopy(state._find_schedule(job["id"]))
    assert left["lastError"] == "Sent to 2/3 chats. Bob: blocked"
    assert [target["name"] for target in left["targets"]] == ["Ann", "Cat"]
    assert ("Bob", "failed", "blocked") in _report(left)
    api.fail_for = set()
    with pytest.raises(WebError) as refused:
        _try_again(state, job)
    assert refused.value.code == "schedule_nothing_missed" and _sent_to(api) == [_A, _C]
    assert state._find_schedule(job["id"]) == left


@pytest.mark.parametrize("cleared", ["in the pause", "while a message is on its way"])
@pytest.mark.parametrize("stop", ["ctrl-c", "the system"])
def test_clear_stuck_jobs_then_a_stop_leaves_no_failure_behind(ctx, monkeypatch, cleared, stop):
    # Bob and Cat missed the send, and the Try again's message to Bob fails once more.
    # The owner clears the failure (while that message is on its way, or in the pause
    # after it), and LinePassport is stopped before Cat's turn. The Try again reached
    # nobody and is undone, but not back to "failed": the failure and its report were
    # cleared, and a schedule marked as failed with nothing to go by would offer a Try
    # again to every chat.
    state, owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C), mode="repeat",
                                 intervalMinutes=60, exactTime=True)
    tried = []

    def send(to, text):
        if cleared == "while a message is on its way" and not tried:
            state.clear_stuck_schedules("acct", owner)
        tried.append(to)
        raise RuntimeError("blocked")

    def stops():
        if cleared == "in the pause":
            state.clear_stuck_schedules("acct", owner)
        state.stop_pauses_sends = stop == "the system"
        state.scheduler.stop_event.set()

    api.send_text = send
    _in_a_senders_pause(state, monkeypatch, stops)
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    after = state._find_schedule(job["id"])
    assert tried == [_B] and _sent_to(api) == [_A]
    assert after["status"] == "waiting" and after["lastError"] is None
    assert not after["running"] and "runToken" not in after
    assert "runReport" not in after and "runProgress" not in after
    assert _saved(state, job["id"]) == after


@pytest.mark.parametrize(
    "what", ["a Try again", "a Send now", "a Send now that has come to no chat yet"]
)
def test_clear_stuck_jobs_then_a_kill_leaves_no_run_marked_on_the_job(
    ctx, restart, monkeypatch, what
):
    # The owner clears stuck jobs while the first message of a Try again (or of a Send
    # now) is on its way. That send fails, and LinePassport is killed in the pause
    # before the next chat. Or they clear them as a Send now makes its message, and
    # LinePassport is killed right then. The run reached nobody, so the next start has
    # nothing to go on with, and the job says nothing of a run any more, in the store
    # either: it is not marked as running, and keeps no token of a run that no sender
    # holds.
    state, owner, api = ctx
    again_run = what == "a Try again"
    early = what == "a Send now that has come to no chat yet"
    if again_run:
        job = _sent_with_one_blocked(state, api, blocked=(_B, _C), mode="repeat",
                                     intervalMinutes=60, exactTime=True)
    else:
        job = _job(state, targets=_THREE, mode="repeat", intervalMinutes=60, exactTime=True)
    got_before = _sent_to(api)
    original = api.send_text
    making = webapp_module._resolve_job_contents
    tried = []

    def send(to, text):
        if not tried:
            state.clear_stuck_schedules("acct", owner)
        tried.append(to)
        raise RuntimeError("blocked")

    def cleared_and_killed():
        state.clear_stuck_schedules("acct", owner)
        _kill()

    if early:
        _while_its_message_is_made(monkeypatch, cleared_and_killed)
    else:
        api.send_text = send
        _in_a_senders_pause(state, monkeypatch, _kill)
    assert state.run_schedule_now(job["id"], "acct", retry=again_run)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    left = _saved(state, job["id"])
    assert tried == ([] if early else [_B if again_run else _A])
    assert left["running"] is False and left["runToken"] and left["lastError"] is None
    if early:
        assert "runProgress" not in left
    else:
        assert _turns(left)[-1] == ("Bob" if again_run else "Ann", "failed")
    monkeypatch.setattr(webapp_module, "_resolve_job_contents", making)
    api.send_text = original
    api.fail_for = set()
    again = restart(api)
    back, stored = dict(again._find_schedule(job["id"])), _saved(again, job["id"])
    assert back.pop("ownerId") == stored.pop("ownerId")  # (written at each start)
    assert back == stored
    assert not back["running"] and "runToken" not in back and "runningSince" not in back
    assert "runProgress" not in back and "runReport" not in back
    assert back["status"] == "waiting" and back["lastError"] is None
    if again_run:
        _round(again)  # (the schedule's next run is not due yet: nothing goes on by itself)
    assert _sent_to(api) == got_before == ([_A] if again_run else [])
    # Its next run is a run of its own, to every chat.
    assert again._execute_schedule(job["id"], manual=False)["ok"] is True
    done = again._find_schedule(job["id"])
    assert _sent_to(api) == [*got_before, _A, _B, _C]
    assert done["sentCount"] == (2 if again_run else 1) and done["lastError"] is None
    assert not done["running"] and "runToken" not in done and "runProgress" not in done


def test_a_try_again_that_fails_after_clear_stuck_jobs_is_not_marked_failed(ctx, restart):
    # No chat is known to have got the send, and the owner tries again for both. While
    # Ann's message is on its way the failure is cleared, and then both sends fail. The
    # try that failed has its line, and the schedule stays as Clear stuck jobs left it.
    state, owner, api = ctx
    again, job = _nobody_known_to_have_got_it(state, api, restart)
    owner = again.web_auth._find_user(owner["id"])
    tried = []

    def send(to, text):
        if not tried:
            again.clear_stuck_schedules("acct", owner)
        tried.append(to)
        raise RuntimeError("blocked")

    api.send_text = send
    assert again.run_schedule_now(job["id"], "acct", retry=True, include_unsure=True)["queued"]
    assert _wait_until(lambda: not again.schedule_inflight)
    left = again._find_schedule(job["id"])
    assert tried == [_A, _B] and left["status"] == "paused" and left["lastError"] is None
    assert left["history"][-1] == {
        "at": left["history"][-1]["at"], "ok": False, "error": "blocked", "again": True,
    }
    assert not left["running"] and "runReport" not in left and "runProgress" not in left


def test_a_try_again_whose_chats_were_all_taken_off_the_schedule_says_so(ctx, restart):
    # A Try again for both chats waits for a free sender when an edit replaces the
    # schedule's chats: it has nobody to send to, and says so in its line.
    state, _owner, api = ctx
    again, job = _nobody_known_to_have_got_it(state, api, restart)
    api.fail_for = set()
    release = _hold_senders(again)
    assert again.run_schedule_now(job["id"], "acct", retry=True, include_unsure=True)["queued"]
    again.update_schedule(job["id"], {
        "accountId": "acct", "name": "promo", "text": "hi {name}", "mode": "once",
        "runAt": "2026-01-01T09:00", "targets": [_THREE[2], {"mid": "u" + "4" * 32, "name": "Dan"}],
    })
    release.set()
    assert _wait_until(lambda: not again.schedule_inflight)
    left = again._find_schedule(job["id"])
    assert left["history"][-1] == {
        "at": left["history"][-1]["at"], "ok": False, "error": "no chat is left to send to",
        "again": True,
    }
    assert _sent_to(api) == [] and not left["running"] and "runProgress" not in left


# -- Clear stuck jobs, a pause and a sign-in while it is tried again -------------------------


@pytest.mark.parametrize("when", ["as it waits for a sender", "as it makes its message"])
def test_clear_stuck_jobs_calls_off_a_try_again_that_has_reached_no_chat(
    ctx, monkeypatch, when
):
    # The owner clears the failure while its Try again has not come to a chat yet: the
    # failure and its report are gone, so nothing is tried again any more.
    state, owner, api = ctx
    waits = when == "as it waits for a sender"
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C) if waits else (_B,))
    api.fail_for = set()
    if waits:
        release = _hold_senders(state)
        assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
        assert state.clear_stuck_schedules("acct", owner)["cleared"] == 1
        release.set()
        assert _wait_until(lambda: not state.schedule_inflight)
    else:
        _while_its_message_is_made(
            monkeypatch, lambda: state.clear_stuck_schedules("acct", owner)
        )
        with pytest.raises(WebError) as refused:
            state.run_schedule_now(job["id"], "acct", retry=True)
        assert refused.value.status == 409
        assert str(refused.value) == "Not sent: the schedule changed meanwhile. Try again."
    assert _sent_to(api) == ([_A] if waits else [_A, _C])
    cleared = state._find_schedule(job["id"])
    assert cleared["lastError"] is None and cleared["status"] == "paused"
    assert not cleared["running"] and "runToken" not in cleared
    assert "runProgress" not in cleared and "runReport" not in cleared
    assert _saved(state, job["id"]) == cleared
    _round(state)
    assert len(api.sent) == (1 if waits else 2)


def test_a_try_again_goes_on_to_its_other_chats_after_clear_stuck_jobs(ctx, monkeypatch):
    # Cleared while the Try again pauses after Bob: like any send that has reached a
    # chat, it goes on, to Cat, and ends as the Try again it is.
    state, owner, api = ctx
    job = _sent_with_one_blocked(state, api, blocked=(_B, _C))
    api.fail_for = set()
    _in_a_senders_pause(state, monkeypatch, lambda: state.clear_stuck_schedules("acct", owner))
    assert state.run_schedule_now(job["id"], "acct", retry=True)["queued"] is True
    assert _wait_until(lambda: not state.schedule_inflight)
    assert _sent_to(api) == [_A, _B, _C]
    done = state._find_schedule(job["id"])
    assert done["history"][-1] == {
        "at": done["history"][-1]["at"], "ok": True, "messageIds": ["m2", "m3"], "again": True,
    }
    assert done["history"][-2]["action"] == "clear_stuck"
    assert done["sentCount"] == 1 and done["lastError"] is None and not done["running"]
    assert done["status"] == "paused" and "runProgress" not in done and "runReport" not in done


def test_a_schedule_paused_while_it_is_tried_again_stays_paused(ctx, monkeypatch):
    # The owner switches the schedule off while its Try again runs: the Try again does
    # not put back the status the send left.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api, mode="repeat", intervalMinutes=60, exactTime=True)
    api.fail_for = set()
    _while_its_message_is_made(
        monkeypatch, lambda: state.toggle_schedule(job["id"], False, "acct")
    )
    _try_again(state, job)
    done = state._find_schedule(job["id"])
    assert _sent_to(api) == [_A, _C, _B] and done["lastError"] is None
    assert done["enabled"] is False and done["status"] == "paused" and not done["running"]


def test_try_again_after_a_sign_in_cut_a_repeating_send_puts_its_status_back(ctx):
    # LINE asked to sign in again after Ann: the schedule waits for the account (its
    # status says so). Once the account is connected again, Try again sends to Bob and
    # Cat, and the schedule is on again, for its next run as before.
    state, _owner, api = ctx
    job = _job(state, targets=_THREE, mode="repeat", intervalMinutes=60, exactTime=True)
    original = api.send_text

    def send(to, text):
        if to == _A:
            return original(to, text)
        state.account_store.mark_session_reauth_required("acct", "revoked")
        raise webapp_module.LineAuthError("session revoked")

    api.send_text = send
    assert state._execute_schedule(job["id"], manual=False)["ok"] is True
    _round(state)
    waiting = state._find_schedule(job["id"])
    assert waiting["status"] == "login required"
    assert waiting["lastError"] == (
        "Sent to 1/3 chats. Bob: not sent, LINE asked to sign in again; "
        "Cat: not sent, LINE asked to sign in again"
    )
    assert waiting["runReport"]["status"] == "waiting"
    next_run = waiting["nextRunAt"]
    state.account_store.mark_session_connected("acct")
    del api.send_text
    _try_again(state, job)
    done = state._find_schedule(job["id"])
    assert _sent_to(api) == [_A, _B, _C] and done["lastError"] is None
    assert done["status"] == "waiting" and done["nextRunAt"] == next_run
    assert done["sentCount"] == 1 and "runReport" not in done


def test_a_try_again_that_cannot_begin_is_refused(ctx, monkeypatch):
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    before = copy.deepcopy(state._find_schedule(job["id"]))
    api.fail_for = set()
    _store_fails(state, monkeypatch, lambda key: key == "schedules")
    with pytest.raises(WebError) as refused:
        state.run_schedule_now(job["id"], "acct", retry=True)
    assert refused.value.code == "schedules_unsaved" and _sent_to(api) == [_A, _C]
    assert state._find_schedule(job["id"]) == before and state.schedule_inflight == set()


def test_try_again_on_a_send_that_was_cut_short_goes_on_with_it(ctx, restart, monkeypatch):
    # The job has no report, but a send cut short after Ann: asked to try again, it
    # goes on with that send, as Send now does.
    state, owner, api = ctx
    job = _job(state, targets=_THREE)
    _killed_after_the_first_chat(state, monkeypatch, job)
    again = restart(api)
    again.set_schedules_paused(
        {"accountId": "acct", "paused": True}, again.web_auth._find_user(owner["id"])
    )
    _try_again(again, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["sentCount"] == 1 and done["history"][-1]["resumed"] is True
    assert "again" not in done["history"][-1]


def test_a_send_cut_short_and_ended_leaves_a_report_to_try_again_with(
    ctx, restart, monkeypatch
):
    # A once-a-day send was cut short 13 hours ago, too late now for the rest of it
    # (see the restart tests): it ends as it stands. Its report lets the owner send to
    # the two chats it did not reach, and the send still goes out at its next start.
    state, _owner, api = ctx
    import datetime as dt

    from test_schedule_restart import _rewind
    from test_schedule_safety import _daily, _minute

    missed = _minute(dt.datetime.now() - dt.timedelta(hours=13))
    job = _daily(state, missed.strftime("%H:%M"), targets=_THREE)
    state._find_schedule(job["id"])["nextRunAt"] = missed.timestamp()
    state.save_schedules()
    _killed_after_the_first_chat(state, monkeypatch, job)
    cut_at = _rewind(state, job["id"], 13 * 3600 - 120)
    again = restart(api)
    _round(again)
    ended = again._find_schedule(job["id"])
    assert _sent_to(api) == [_A]
    assert _report(ended) == [("Ann", "sent", ""), ("Bob", "unsent", "LinePassport stopped"),
                              ("Cat", "unsent", "LinePassport stopped")]
    assert ended["runReport"]["at"] == cut_at == ended["lastRunAt"]
    next_run = ended["nextRunAt"]
    _try_again(again, job)
    assert _sent_to(api) == [_A, _B, _C]
    done = again._find_schedule(job["id"])
    assert done["lastError"] is None and done["status"] == "waiting"
    assert done["lastRunAt"] == cut_at and done["nextRunAt"] == next_run


# -- the route and the page -------------------------------------------------------------


def test_the_run_now_route_tries_again_for_the_chats_it_is_told_to(ctx, restart):
    # Ann's send failed, and Bob may not have got his. A request body that is not
    # plainly true or false is read as the one that sends to fewer chats: any "retry"
    # is a Try again (never a send to everyone), and only a true "unsure" adds Bob.
    state, _owner, api = ctx
    again, job = _nobody_known_to_have_got_it(state, api, restart)
    api.fail_for = set()
    server = OkLineWebServer(("127.0.0.1", 0), OkLineWebHandler)
    server.state = again
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        owner = requests.Session()
        owner.post(f"{base}/api/auth/login",
                   json={"email": "owner@example.com", "password": "owner-pass"},
                   timeout=10).raise_for_status()
        body = {"id": job["id"], "accountId": "acct"}

        def run_now(**flags):
            return owner.post(f"{base}/api/schedules/run-now", json={**body, **flags},
                              timeout=10)

        missed = run_now(retry="yes", unsure="yes")
        assert missed.status_code == 200 and missed.json()["messageIds"] == ["m1"]
        assert _sent_to(api) == [_A]
        assert missed.json()["schedule"]["lastError"] == f"Sent to 1/2 chats. Bob: {_UNKNOWN}"
        none_left = run_now(retry=True, unsure=1)
        assert none_left.status_code == 409
        assert none_left.json()["code"] == "schedule_nothing_missed"
        assert _sent_to(api) == [_A]
        # "report" names the report the page showed: another one is refused.
        stale = run_now(retry=True, unsure=True, report="not this one")
        assert stale.status_code == 409 and stale.json()["code"] == "schedule_report_changed"
        assert _sent_to(api) == [_A]
        shown = again._find_schedule(job["id"])["runReport"]["id"]
        unsure = run_now(retry=True, unsure=True, report=shown)
        assert unsure.status_code == 200 and unsure.json()["schedule"]["lastError"] is None
        assert _sent_to(api) == [_A, _B]
        # Without "retry" it is Send now: to both.
        assert run_now().json()["queued"] is True
        assert _wait_until(lambda: not again.schedule_inflight)
        assert _sent_to(api) == [_A, _B, _A, _B]
        assert again._find_schedule(job["id"])["sentCount"] == 2
    finally:
        server.shutdown()
        server.server_close()


def test_the_schedules_page_tries_again_with_the_chats_that_missed_the_send():
    html = webapp_module.INDEX_HTML
    assert 'fix.addEventListener("click", () => retryMissedChats(job).catch(toastError));' in html
    assert ('data = await post("/api/schedules/run-now", {id: job.id, accountId, retry: true, '
            'unsure: choice.unsure, report: (job.runReport && job.runReport.id) || ""});') in html
    assert '"errors.schedule_report_changed": {th: "' in html
    assert 'if (!choice || (!last.missed.length && !choice.unsure)) return;' in html
    # Send now, in the schedule's menu, stays a send to every chat, and says so when
    # some of them got the last send.
    assert 'add("jobs.send_now", () => runScheduleNow(job.id).catch(toastError));' in html
    assert 'confirm(got ? t("confirm.run_now_again", {n: got}) : t("confirm.run_now"))' in html
    # (On a send that was cut short, Send now goes on with that send: no chat gets it
    # again, and the question does not say so. A send from before reports were kept
    # says how many got it in its error.)
    assert ('const partial = /^Sent to (\\d+)\\/\\d+ chats\\. /.exec('
            '(job && job.lastError) || "");') in html
    assert ("const got = job && sendCutShort(job) ? 0 : (lastSendChats(job).got "
            "|| (partial ? Number(partial[1]) : 0));") in html
    # What the banner offers is worked out from the send's report and the account.
    assert ("const offer = failedJobFix(job, status, accountIsDisconnected(job.accountId));"
            in html)
    assert 'if (offer !== "none") banner.append(fix);' in html
    assert 'if (status === "login_required") {' not in html
    assert '${entry.again ? " · " + t("jobs.history_again") : ""}' in html
    for key in ("jobs.retry_missed", "jobs.retry_unsure", "jobs.retry_title", "jobs.retry_note",
                "jobs.retry_none", "jobs.retry_unsure_box", "jobs.retry_confirm",
                "jobs.history_again", "confirm.run_now_again", "toast.retry_left",
                "errors.schedule_nothing_missed", "botlog.action.schedule.run.again"):
        assert f'"{key}": {{th: "' in html, key


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_schedules_page_reads_who_missed_the_last_send(tmp_path):
    html = webapp_module.INDEX_HTML
    source = html[html.index("    function lastSendChats(job) {"):
                  html.index("    // Send now goes to every chat of the schedule")]
    report = {"sentCount": 3, "chats": [
        {"mid": _A, "name": "Ann", "state": "sent"},
        {"mid": _B, "name": "Bob", "state": "failed", "error": "blocked"},
        {"mid": _C, "name": "", "state": "unsent", "error": "LinePassport stopped"},
        {"mid": "u4", "name": "Dan", "state": "sending"},
        {"mid": "u5", "name": "Eve", "state": "part", "error": "the picture upload failed"},
    ]}
    targets = [{"mid": chat["mid"], "name": chat["name"]} for chat in report["chats"]]
    jobs = [
        {"sentCount": 3, "targets": targets, "runReport": report},
        # Bob and Eve were taken off the schedule while the send went out: not tried
        # again, and not counted.
        {"sentCount": 3, "targets": [targets[0], targets[2], targets[3]], "runReport": report},
        # Another run was counted since (by an earlier version): the report is of an
        # older send. One that does not say its count is no better.
        {"sentCount": 4, "targets": targets, "runReport": report},
        {"sentCount": 3, "targets": targets, "runReport": {"chats": report["chats"]}},
        # A schedule from before it could have several chats.
        {"sentCount": 3, "to": _B, "runReport": report},
        {},
        None,
    ]
    path = tmp_path / "last_send.js"
    path.write_text(
        source
        + f"\nconst jobs = {json.dumps(jobs)};\n"
        + "console.log(JSON.stringify(jobs.map(lastSendChats)));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    nobody = {"missed": [], "unsure": [], "got": 0}
    assert json.loads(result.stdout) == [
        {"missed": ["Bob", _C], "unsure": ["Dan"], "got": 2},
        {"missed": [_C], "unsure": ["Dan"], "got": 1},
        nobody,
        nobody,
        {"missed": ["Bob"], "unsure": [], "got": 0},
        nobody,
        nobody,
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_failure_banner_offers_try_again_for_the_chats_that_missed_the_send(tmp_path):
    # What the banner of a failed schedule offers: to try again for the chats its last
    # send left out; nothing when every chat got it, or part of it; a send to every
    # chat when nothing says who got it; and to connect the account first, while it
    # has to be (a send that the sign-in cut short can be tried again after that, though
    # its status still says "login required" until its next run).
    html = webapp_module.INDEX_HTML
    source = html[html.index("    function lastSendChats(job) {"):
                  html.index("    // Send now goes to every chat of the schedule")]

    def job(*states):
        chats = [
            {"mid": f"u{n}", "name": f"chat {n}", "state": state}
            for n, state in enumerate(states)
        ]
        return {"sentCount": 1, "targets": chats, "runReport": {"sentCount": 1, "chats": chats}}

    missed, unsure = job("sent", "failed", "unsent"), job("sent", "sending")
    got, unknown = job("sent", "part"), {"lastError": "blocked"}
    cases = [
        (missed, "error", False, "missed"),
        (missed, "error", True, "reconnect"),
        (missed, "login_required", False, "missed"),
        (missed, "login_required", True, "reconnect"),
        (unsure, "error", False, "missed"),
        (unsure, "login_required", True, "reconnect"),
        (got, "error", False, "none"),
        (got, "error", True, "none"),
        (got, "login_required", False, "reconnect"),
        (unknown, "error", False, "all"),
        (unknown, "error", True, "all"),
        (unknown, "login_required", False, "reconnect"),
        (unknown, "login_required", True, "reconnect"),
    ]
    path = tmp_path / "banner.js"
    path.write_text(
        source
        + f"\nconst cases = {json.dumps([case[:3] for case in cases])};\n"
        + "console.log(JSON.stringify(cases.map((c) => failedJobFix(c[0], c[1], c[2]))));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [case[3] for case in cases]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_send_now_asks_first_when_chats_would_get_the_send_again(tmp_path):
    # Send now goes to every chat. When some of them got the schedule's last send, its
    # question says how many get it again: from the send's report, or, for a send from
    # before reports were kept, from its error. Not for a send that was cut short
    # (Send now goes on with that one), and not when nobody got it.
    html = webapp_module.INDEX_HTML
    source = (
        html[html.index("    function sendCutShort(job) {"):
             html.index("    function jobStatus(job) {")]
        + html[html.index("    function lastSendChats(job) {"):
               html.index("    // Try again after a send that left chats out")]
    )
    sent = {"mid": _A, "state": "sent"}
    three = [{"mid": _A}, {"mid": _B}, {"mid": _C}]
    jobs = [
        {"id": "report", "lastError": "Sent to 2/3 chats. Cat: blocked", "sentCount": 2,
         "targets": three,
         "runReport": {"sentCount": 2, "chats": [sent, {"mid": _B, "state": "part"},
                                                 {"mid": _C, "state": "failed"}]}},
        {"id": "before reports", "lastError": "Sent to 1/3 chats. Bob: blocked; Cat: blocked"},
        {"id": "nobody", "lastError": "Sent to 0/2 chats. Ann: blocked; Bob: blocked"},
        {"id": "failed", "lastError": "blocked"},
        {"id": "cut short", "running": False, "lastError": "Sent to 1/2 chats. Bob: blocked",
         "sentCount": 1, "targets": three[:2], "runProgress": {"chats": [sent]},
         "runReport": {"sentCount": 1, "chats": [sent, {"mid": _B, "state": "failed"}]}},
        {"id": "fine"},
    ]
    path = tmp_path / "send_now.js"
    path.write_text(
        "const asked = [];\n"
        f"const state = {{schedules: {json.dumps(jobs)}}};\n"
        "const requireAccount = () => 'acct';\n"
        "const t = (key, vars) => key + (vars ? ':' + vars.n : '');\n"
        "const confirm = (text) => { asked.push(text); return false; };\n"
        + source
        + "\n(async () => {\n"
        "  for (const job of state.schedules) await runScheduleNow(job.id);\n"
        "  await runScheduleNow('deleted meanwhile');\n"
        "  console.log(JSON.stringify(asked));\n"
        "})();\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "confirm.run_now_again:2", "confirm.run_now_again:1", "confirm.run_now",
        "confirm.run_now", "confirm.run_now", "confirm.run_now", "confirm.run_now",
    ]


def test_a_try_again_takes_no_longer_than_its_chats(ctx):
    # One chat to try again: sent while the request waits, like a send to one chat.
    state, _owner, api = ctx
    job = _sent_with_one_blocked(state, api)
    api.fail_for = set()
    started = time.monotonic()
    result = state.run_schedule_now(job["id"], "acct", retry=True)
    assert "queued" not in result and state.schedule_inflight == set()
    assert _sent_to(api) == [_A, _C, _B] and time.monotonic() - started < 30
