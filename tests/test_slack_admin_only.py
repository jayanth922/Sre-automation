"""Only a Slack account carrying an admin's email can decide anything.

Everyone in the channel may talk to the agent. A yes or no from anyone else
changes nothing, and the fix goes on waiting for an admin.
"""

import asyncio
import sys
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from backend import crud, database, models, schemas
from sre_agent import war_room as wr
from sre_agent import war_room_service as service
from sre_agent.api.v1 import members
from sre_agent.multitenant import slack_oauth
from sre_agent.multitenant.slack_oauth import SlackOAuthError, trusted_slack_email

ORG = uuid.uuid4()
INCIDENT = str(uuid.uuid4())
ADMIN, MEMBER = models.UserRole.ADMIN, models.UserRole.MEMBER


def _account(**over):
    return {
        "id": "U1",
        "team_id": "T1",
        "is_email_confirmed": True,
        "profile": {"email": "admin@example.com"},
        **over,
    }


@pytest.mark.parametrize(
    "account",
    [
        _account(team_id="T2"),
        _account(is_stranger=True),
        _account(is_email_confirmed=False),
        _account(deleted=True),
        _account(is_bot=True),
        _account(profile={}),
        {},
        None,
    ],
)
def test_an_account_slack_does_not_vouch_for_has_no_email(account):
    assert trusted_slack_email(account, "T1") is None


def test_a_confirmed_account_in_the_connected_workspace_has_its_email():
    assert trusted_slack_email(_account(), "T1") == "admin@example.com"


# -- the whole path, from a Slack event to the decision ----------------------


class _Db:
    """Finds a user the way the query does: by lowered email, inside one org."""

    def __init__(self, users):
        self.users = users

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def get(self, _model, _key):
        return SimpleNamespace(id=INCIDENT, cluster_id=uuid.uuid4(), status=None)

    async def execute(self, statement):
        wanted = set(statement.compile().params.values())
        found = [u for u in self.users if u.email.lower() in wanted and u.org_id in wanted]
        return SimpleNamespace(scalar_one_or_none=lambda: found[0] if found else None)


def _user(email, role, *, active=True, org=ORG):
    return SimpleNamespace(id=uuid.uuid4(), email=email, role=role, is_active=active, org_id=org)


def _say(monkeypatch, text, account, users):
    """Send `text` in the incident's thread; return (posts, decisions, chats)."""
    decisions, chats, posts = [], [], []

    async def cluster(_db, _id):
        return SimpleNamespace(org_id=ORG)

    def record(name, value):
        async def fn(**_kw):
            decisions.append(name)
            return value

        return fn

    async def pending(**_kw):
        return "pending-1"

    async def chat(message, _incident_id, _email):
        chats.append(message)
        return {"status": "RESPONDED", "response": "an answer"}

    from sre_agent import approval_flow
    from sre_agent.integrations import slack_bot

    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: _Db(users))
    monkeypatch.setattr(crud, "get_cluster_by_id", cluster)
    for name, value in {
        "decide_action_approval": "APPROVED",
        "decline_action_approval": True,
        "acknowledge_incident_resolution": object(),
        "mark_incident_resolved_by_human": object(),
        "decide_and_signal_gate": (object(), True),
    }.items():
        monkeypatch.setattr(approval_flow, name, record(name, value))
    monkeypatch.setattr(approval_flow, "find_latest_pending_action_approval", pending)
    monkeypatch.setattr(approval_flow, "find_latest_pending_gate", pending)
    monkeypatch.setattr(wr, "_default_handler", chat)

    class App:
        def __init__(self, **_kw):
            self.handlers = {}
            self.client = SimpleNamespace(users_info=self._info)

        async def _info(self, user):
            return {"ok": True, "user": account}

        def event(self, name):
            return lambda fn: self.handlers.setdefault(name, fn)

    monkeypatch.setitem(sys.modules, "slack_bolt.async_app", SimpleNamespace(AsyncApp=App))
    registry = wr.WarRoomRegistry()
    registry.open(INCIDENT, wr.ThreadRef("C1", "T1"))
    app = slack_bot.build_slack_app(
        registry, organization=SimpleNamespace(slack_bot_token="xoxb-x", slack_team_id="T1")
    )

    async def say(text, thread_ts):
        posts.append(text)

    event = {"channel": "C1", "thread_ts": "T1", "user": "U1", "text": text}
    asyncio.run(app.handlers["message"](event, say))
    return posts, decisions, chats


DECISIONS = [
    "approve fix",
    "cancel fix",
    "acknowledge",
    "mark resolved",
    "approve start-fix",
    "deny start-fix",
]
NEAR_MISSES = ["approved", "go ahead", "lgtm", "cancel", "don't run it"]
NOT_AN_ADMIN = {
    "member": (_account(), [_user("admin@example.com", MEMBER)]),
    "no account here": (_account(), []),
    "deactivated admin": (_account(), [_user("admin@example.com", ADMIN, active=False)]),
    "admin of another organization": (
        _account(),
        [_user("admin@example.com", ADMIN, org=uuid.uuid4())],
    ),
    "admin's email in another workspace": (
        _account(team_id="T2"),
        [_user("admin@example.com", ADMIN)],
    ),
    "admin's email, not confirmed": (
        _account(is_email_confirmed=False),
        [_user("admin@example.com", ADMIN)],
    ),
}


@pytest.mark.parametrize("text", DECISIONS + NEAR_MISSES)
@pytest.mark.parametrize("who", NOT_AN_ADMIN)
def test_nobody_else_can_decide(monkeypatch, text, who):
    posts, decisions, chats = _say(monkeypatch, text, *NOT_AN_ADMIN[who])
    assert decisions == [] and chats == []
    assert len(posts) == 1
    assert posts[0].startswith("Only admins can ")
    assert "nothing has changed" in posts[0]
    assert posts[0].endswith("This still needs an admin.")


@pytest.mark.parametrize("text", DECISIONS)
def test_the_admin_can_whatever_the_capitals(monkeypatch, text):
    account = _account(profile={"email": "Admin@Example.com"})
    _posts, decisions, _chats = _say(
        monkeypatch, text, account, [_user("admin@example.com", ADMIN)]
    )
    assert len(decisions) == 1


@pytest.mark.parametrize("text", NEAR_MISSES)
def test_an_admin_who_is_not_exact_is_told_the_words(monkeypatch, text):
    posts, decisions, _ = _say(monkeypatch, text, _account(), [_user("admin@example.com", ADMIN)])
    assert decisions == []
    assert "exact phrase" in posts[0]


@pytest.mark.parametrize("who", NOT_AN_ADMIN)
def test_everyone_can_talk(monkeypatch, who):
    posts, decisions, chats = _say(
        monkeypatch, "what is using the memory?", *NOT_AN_ADMIN[who]
    )
    assert decisions == [] and chats == ["what is using the memory?"]
    assert posts == ["an answer"]


# -- connecting ---------------------------------------------------------------


def _slack(monkeypatch, answers, scopes=None):
    calls = []

    async def call(_token, method, **data):
        calls.append((method, data))
        return httpx.Response(
            200, json=answers[method], headers={"x-oauth-scopes": scopes} if scopes else {}
        )

    monkeypatch.setattr(slack_oauth, "_call", call)
    return calls


def test_a_bot_that_cannot_read_emails_is_refused(monkeypatch):
    _slack(
        monkeypatch,
        {"auth.test": {"ok": True, "team_id": "T1"}},
        "app_mentions:read,chat:write,users:read,channels:history",
    )
    with pytest.raises(SlackOAuthError, match="users:read.email"):
        asyncio.run(slack_oauth.verify_bot_token("xoxb-1"))


def test_swapped_tokens_are_named():
    with pytest.raises(SlackOAuthError, match="xoxb-"):
        asyncio.run(slack_oauth.verify_bot_token("xapp-1"))
    with pytest.raises(SlackOAuthError, match="xapp-"):
        asyncio.run(slack_oauth.verify_app_token("xoxb-1"))


def test_the_page_can_say_which_admins_slack_knows(monkeypatch):
    _slack(monkeypatch, {"users.lookupByEmail": {"ok": True, "user": _account()}})
    who = asyncio.run(slack_oauth.who_can_approve("xoxb-1", "T1", ["ADMIN@example.com"]))
    assert who == [{"email": "ADMIN@example.com", "in_slack": True, "slack_id": "U1"}]
    _slack(monkeypatch, {"users.lookupByEmail": {"ok": False, "error": "users_not_found"}})
    who = asyncio.run(slack_oauth.who_can_approve("xoxb-1", "T1", ["a@example.com"]))
    assert who[0]["in_slack"] is False


def _connect(monkeypatch, answers, org, **payload):
    calls = _slack(monkeypatch, answers)
    saved, started, audit = {}, [], []

    async def get_org(_db, _id):
        return org

    async def users(_db, _id):
        return []

    async def save(_db, _id, **kw):
        saved.update(kw)
        org.slack_bot_token, org.slack_app_token = kw["bot_token"], kw["app_token"]
        org.slack_team_id, org.slack_channel = kw["team_id"], kw["channel"]
        return org

    async def start(o):
        started.append(o)

    async def listening(_id):
        return bool(started)

    monkeypatch.setattr(crud, "get_org_by_id", get_org)
    monkeypatch.setattr(crud, "get_users_for_org", users)
    monkeypatch.setattr(crud, "set_org_slack_installation", save)
    monkeypatch.setattr(service, "start_slack_bot", start)
    monkeypatch.setattr(service, "slack_bot_listening", listening)
    admin = SimpleNamespace(id=uuid.uuid4(), org_id=ORG)
    run = members.connect_slack(
        schemas.SlackConnect(**payload), admin, SimpleNamespace(add=audit.append)
    )
    return run, saved, started, audit, calls


def _org(**over):
    base = dict(id=ORG, slack_bot_token=None, slack_app_token=None, slack_team_id=None, slack_channel=None)
    return SimpleNamespace(**{**base, **over})


GOOD = {
    "auth.test": {"ok": True, "team_id": "T1"},
    "apps.connections.open": {"ok": True, "url": "wss://x"},
    "chat.postMessage": {"ok": True},
}


def test_connecting_starts_the_bot_and_never_returns_a_token(monkeypatch):
    run, saved, started, audit, _ = _connect(
        monkeypatch, GOOD, _org(), bot_token="xoxb-secret", app_token="xapp-secret", channel="#incidents"
    )
    status = asyncio.run(run)
    assert started and status["listening"] and status["connected"]
    assert saved["channel"] == "#incidents"
    assert "secret" not in repr(status) and "secret" not in audit[0].details
    assert audit[0].action_type == "ORG_SLACK_CONNECTED"


def test_a_channel_the_bot_cannot_post_in_saves_nothing(monkeypatch):
    answers = {**GOOD, "chat.postMessage": {"ok": False, "error": "not_in_channel"}}
    run, saved, started, audit, _ = _connect(
        monkeypatch, answers, _org(), bot_token="xoxb-1", app_token="xapp-1", channel="#incidents"
    )
    with pytest.raises(HTTPException) as refused:
        asyncio.run(run)
    assert "/invite" in refused.value.detail
    assert not saved and not started and not audit


def test_the_channel_can_change_without_pasting_the_tokens_again(monkeypatch):
    org = _org(slack_bot_token="xoxb-kept", slack_app_token="xapp-kept")
    run, saved, *_ = _connect(monkeypatch, GOOD, org, channel="#ops")
    asyncio.run(run)
    assert (saved["bot_token"], saved["app_token"], saved["channel"]) == ("xoxb-kept", "xapp-kept", "#ops")


def test_reconnecting_replaces_the_old_connection(monkeypatch):
    closed = []

    class Handler:
        def __init__(self, _app, token):
            self.token = token

        async def connect_async(self):
            pass

        async def close_async(self):
            closed.append(self.token)

    async def registry():
        return None

    monkeypatch.setattr(service, "_get_registry", registry)
    monkeypatch.setattr(service, "_bots", {})
    monkeypatch.setitem(
        sys.modules,
        "slack_bolt.adapter.socket_mode.async_handler",
        SimpleNamespace(AsyncSocketModeHandler=Handler),
    )
    monkeypatch.setattr("sre_agent.integrations.slack_bot.build_slack_app", lambda *a, **k: None)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-never-used")

    async def go():
        assert not await service.start_slack_bot(_org(slack_bot_token="xoxb-1"))
        for token in ("xapp-1", "xapp-2"):
            assert await service.start_slack_bot(_org(slack_bot_token="xoxb-1", slack_app_token=token))
        await asyncio.sleep(0)

    asyncio.run(go())
    assert closed == ["xapp-1"]
    assert len(service._bots) == 1
